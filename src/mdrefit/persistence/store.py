"""Retained SQLite + JSONB global transaction store with WAL, TTL, and busy guards."""

import json
import logging
import secrets
import sqlite3
from collections.abc import Callable, Generator
from contextlib import (
    AbstractContextManager,
    ExitStack,
    closing,
    contextmanager,
    suppress,
)
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from itertools import batched
from pathlib import Path
from typing import Protocol, cast

from ..common import EditId
from ..engine import CommittedTransaction, PendingTransaction, TransactionRecord
from ..errors import (
    CommitError,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from ..storage.locks import WorkspaceLock, is_cancellation, try_workspace_lock
from ..storage.roots import canonical_workspace_key, state_db_path
from ..storage.workspace import ensure_real_directory
from . import DEFAULT_TRANSACTION_TTL, normalize_utc
from .codec import decode_record, encode_record

__all__ = [
    "DEFAULT_TRANSACTION_TTL",
    "SCHEMA_VERSION",
    "PublicationGuard",
    "SqliteTransactionStore",
    "TransactionStatus",
    "TransactionStore",
    "TransactionSummary",
]

logger = logging.getLogger(__name__)

SCHEMA_VERSION: int = 16
_HISTORY_TARGET_BYTES = 1 << 30
_PRUNE_BATCH_SIZE = 128
_MAX_ID_ATTEMPTS: int = 16
_BUSY_TIMEOUT_MS: int = 5000
_OPPORTUNISTIC_TIMEOUT_MS: int = 50

_DDL_TRANSACTIONS = """
CREATE TABLE transactions (
    edit_id TEXT PRIMARY KEY,
    workspace_root TEXT NOT NULL,
    status TEXT NOT NULL,
    busy INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    uncertain_paths TEXT NOT NULL,
    diff_stats TEXT NOT NULL DEFAULT '',
    payload BLOB NOT NULL
)
"""

_DDL_BLOBS = """
CREATE TABLE payload_blobs (
    edit_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    data BLOB NOT NULL,
    PRIMARY KEY (edit_id, ordinal),
    FOREIGN KEY (edit_id) REFERENCES transactions(edit_id) ON DELETE CASCADE
)
"""

_DDL_IDX = "CREATE INDEX idx_transactions_ws_updated ON transactions(workspace_root, busy, updated_at)"

_DDL_VIEW_READABLE = """
CREATE VIEW transactions_readable AS
SELECT
    edit_id,
    workspace_root,
    status,
    busy,
    strftime('%Y-%m-%d %H:%M:%S', created_at, 'localtime') AS created_at,
    strftime('%Y-%m-%d %H:%M:%S', updated_at, 'localtime') AS updated_at,
    diff_stats,
    json_pretty(uncertain_paths) AS uncertain_paths,
    json_pretty(payload) AS payload
FROM transactions
ORDER BY transactions.created_at DESC, rowid DESC
"""


class TransactionStatus(StrEnum):
    """Persisted transaction lifecycle status."""

    PENDING = "pending"
    COMMITTED = "committed"
    UNDONE = "undone"

    @classmethod
    def parse(cls, raw: str) -> TransactionStatus:
        """Report unknown persisted states as store corruption."""
        if raw not in cls:
            raise StorageError(
                StorageErrorCode.STORE_ERROR,
                f"Corrupt edit status in state.db: {raw!r}",
            )
        return cls(raw)


@dataclass(frozen=True, slots=True, kw_only=True)
class TransactionSummary:
    """Public metadata projection for CLI status without exposing internal batches or guards.

    `incomplete` defaults to `False` from the store; `Backend.list_records` sets it to
    `True` after confirming via `try_workspace_lock` that a `busy=True` edit is abandoned.
    """

    edit_id: EditId
    workspace_root: str
    status: TransactionStatus
    busy: bool
    incomplete: bool = False
    created_at: datetime
    updated_at: datetime
    uncertain_paths: tuple[str, ...] = ()
    diff_stats: str = ""

    def to_dict(self, *, ref: str | None = None) -> dict[str, object]:
        """Return the structured JSON wire dictionary for status listings."""
        return {
            "ref": ref,
            "edit_id": self.edit_id,
            "workspace_root": self.workspace_root,
            "status": self.status.value,
            "busy": self.busy,
            "incomplete": self.incomplete,
            "diff_stats": self.diff_stats,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "uncertain_paths": list(self.uncertain_paths),
        }


@dataclass(frozen=True, slots=True)
class _HistoryRow:
    """Projection of one transaction row for history-size eviction."""

    edit_id: str
    workspace_root: str
    busy: int
    is_recent: int
    size: int


class PublicationGuard(Protocol):
    """Scoped store guard managing busy state and post-publication completion."""

    def mark_published(self) -> None:
        """Record that workspace writes succeeded so subsequent cancellation never clears busy=0."""
        ...

    def complete_commit(self, committed: CommittedTransaction) -> None:
        """Atomically persist CommittedTransaction and clear busy=0."""
        ...

    def complete_undo(self, pending: PendingTransaction) -> None:
        """Atomically retain the forward review as undone and clear busy."""
        ...


class TransactionStore(Protocol):
    """Persistence port for retained reviews, publication and garbage collection."""

    @property
    def workspace_root(self) -> str:
        """Canonical workspace root key scoped by this store instance."""
        ...

    def register(
        self, tx: PendingTransaction, *, diff_stats: str
    ) -> tuple[EditId, tuple[str, ...]]:
        """Return the full ID and any warnings about recently collected history."""
        ...

    def require(self, edit_id: EditId) -> tuple[TransactionStatus, TransactionRecord]:
        """Read status and record from one snapshot without refreshing retention."""
        ...

    def get_if_present(self, edit_id: EditId) -> TransactionRecord | None:
        """Pure read: return None if globally absent, raise EDIT_EXPIRED on wrong workspace."""
        ...

    def begin_undo(self, edit_id: EditId) -> TransactionStatus | None:
        """Return the prior state and mark a pending review undone without loading it."""
        ...

    def publication(self, edit_id: EditId) -> AbstractContextManager[PublicationGuard]:
        """Scope busy=1 state and atomic commit or undo for one publication."""
        ...

    def list_records(
        self, *, workspace_root: str | None = None
    ) -> tuple[TransactionSummary, ...]:
        """Return retained transaction summaries ordered by created_at DESC, rowid DESC."""
        ...

    def sweep_expired(
        self,
        *,
        workspace_root: str | None = None,
        older_than: timedelta | None = None,
        compact: bool = False,
    ) -> int:
        """Delete eligible rows under the publication lock rules and optionally VACUUM."""
        ...


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _generate_edit_id() -> EditId:
    return EditId(secrets.token_hex(4))


def _is_verified_non_destructive_failure(error: BaseException) -> bool:
    """Report errors guaranteed to occur before publication or after verified rollback.

    Callers of `store.publication()` must route every post-write failure through
    `BatchCompensator` (which converts uncertain writes into `EDIT_INCOMPLETE`) so
    any `StorageError` or cancellation escaping before `mark_published()` is safe to
    clear `busy = 0`.
    """
    if isinstance(error, (CommitError, StorageError)) or is_cancellation(error):
        return True
    return isinstance(error, TransactionError) and error.code in (
        TransactionCode.FILE_CHANGED,
        TransactionCode.UNDO_FILE_CHANGED,
    )


def _parse_ts(raw: str) -> datetime:
    try:
        return normalize_utc(datetime.fromisoformat(raw))
    except ValueError as exc:
        raise StorageError(
            StorageErrorCode.STORE_ERROR, f"Corrupt timestamp in state.db: {raw!r}"
        ) from exc


def _parse_uncertain(raw: str) -> tuple[str, ...]:
    try:
        parsed: object = json.loads(raw)
    except ValueError as exc:
        raise StorageError(
            StorageErrorCode.STORE_ERROR, "Corrupt uncertain_paths JSON in state.db"
        ) from exc
    if not isinstance(parsed, list) or not all(
        isinstance(x, str) for x in cast(list[object], parsed)
    ):
        raise StorageError(
            StorageErrorCode.STORE_ERROR, "uncertain_paths must be a list of strings"
        )
    return tuple(cast(list[str], parsed))


def _edit_incomplete_error(
    edit_id: EditId, uncertain: tuple[str, ...]
) -> TransactionError:
    return TransactionError.incomplete(
        f"Transaction '{edit_id}' requires manual recovery.",
        uncertain_paths=uncertain,
    )


class _PublicationGuard:
    """Scoped PublicationGuard tracking published state and single-use completion."""

    def __init__(self, finish: Callable[[TransactionRecord], None]) -> None:
        self._finish = finish
        self.published = False
        self.finished = False

    def mark_published(self) -> None:
        """See PublicationGuard.mark_published."""
        self.published = True

    def complete_commit(self, committed: CommittedTransaction) -> None:
        """See PublicationGuard.complete_commit."""
        self._complete(committed)

    def complete_undo(self, pending: PendingTransaction) -> None:
        """See PublicationGuard.complete_undo."""
        self._complete(pending)

    def _complete(self, record: TransactionRecord) -> None:
        if self.finished:
            raise RuntimeError("PublicationGuard already completed.")
        self._finish(record)
        self.finished = True


@contextmanager
def _immediate(conn: sqlite3.Connection) -> Generator[sqlite3.Connection]:
    """Run a BEGIN IMMEDIATE transaction with COMMIT and safe ROLLBACK on failure."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _insert_blobs(
    conn: sqlite3.Connection, edit_id: EditId, blobs: list[bytes]
) -> None:
    """Persist binary payload blobs keyed by ordinal for edit_id."""
    if blobs:
        conn.executemany(
            "INSERT INTO payload_blobs (edit_id, ordinal, data) VALUES (?, ?, ?)",
            [(edit_id, idx, data) for idx, data in enumerate(blobs)],
        )


class SqliteTransactionStore:
    """Retained SQLite + JSONB transaction store backing `~/.mdrefit/state.db`."""

    def __init__(
        self,
        workspace_root: Path,
        db_path: Path | None = None,
        *,
        clock: Callable[[], datetime] = _utc_now,
        id_generator: Callable[[], EditId] | None = None,
        ttl: timedelta | None = DEFAULT_TRANSACTION_TTL,
        held_lock: WorkspaceLock | None = None,
    ) -> None:
        self._held_lock = held_lock
        self._workspace_root = canonical_workspace_key(workspace_root)
        self._db_path = (db_path or state_db_path()).resolve()
        self._clock = clock
        self._id_generator = id_generator or _generate_edit_id
        self._ttl = ttl
        self._ensure_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def workspace_root(self) -> str:
        return self._workspace_root

    def _connect(self, *, timeout_ms: int = _BUSY_TIMEOUT_MS) -> sqlite3.Connection:
        ensure_real_directory(
            self._db_path.parent, parents=True, label=self._db_path.parent.name
        )
        conn = sqlite3.connect(
            self._db_path, timeout=timeout_ms / 1000.0, isolation_level=None
        )
        conn.execute(f"PRAGMA busy_timeout = {timeout_ms}")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def _connection(
        self, action: str, *, timeout_ms: int = _BUSY_TIMEOUT_MS
    ) -> Generator[sqlite3.Connection]:
        try:
            with closing(self._connect(timeout_ms=timeout_ms)) as conn:
                yield conn
        except sqlite3.Error as exc:
            raise StorageError(
                StorageErrorCode.STORE_ERROR, f"SQLite error {action}: {exc}"
            ) from exc

    @contextmanager
    def _transaction(
        self, action: str, *, timeout_ms: int = _BUSY_TIMEOUT_MS
    ) -> Generator[sqlite3.Connection]:
        with self._connection(action, timeout_ms=timeout_ms) as conn, _immediate(conn):
            yield conn

    def _check_row_access(
        self, edit_id: EditId, ws: str, busy: int, uncertain_raw: str
    ) -> None:
        if ws != self._workspace_root:
            raise TransactionError(
                TransactionCode.EDIT_EXPIRED,
                "Transaction belongs to another workspace.",
            )
        if busy:
            raise _edit_incomplete_error(edit_id, _parse_uncertain(uncertain_raw))

    @contextmanager
    def _lock_roots(self, roots: set[str]) -> Generator[set[str]]:
        """Borrow the caller's active lock and probe the others before taking a writer."""
        held: set[str] = set()
        borrowed = self._held_lock.held_root if self._held_lock else None
        borrowed_key = (
            canonical_workspace_key(borrowed) if borrowed is not None else None
        )
        with ExitStack() as stack:
            for root in roots:
                if canonical_workspace_key(
                    Path(root)
                ) == borrowed_key or stack.enter_context(
                    try_workspace_lock(Path(root))
                ):
                    held.add(root)
            yield held

    def _busy_roots(self, conn: sqlite3.Connection) -> set[str]:
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(transactions)").fetchall()
        }
        if not columns:
            return set()
        if not {"workspace_root", "busy"} <= columns:
            if (
                conn.execute("SELECT 1 FROM transactions LIMIT 1").fetchone()
                is not None
            ):
                raise StorageError(
                    StorageErrorCode.STORE_ERROR,
                    f"Cannot safely reset '{self._db_path}': unrecognized non-empty transactions table.",
                )
            return set()
        return {
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT workspace_root FROM transactions WHERE busy = 1"
            )
        }

    def _ensure_schema(self) -> None:
        with self._connection(f"on '{self._db_path}'") as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version == SCHEMA_VERSION:
                return
            roots = self._busy_roots(conn)
            with self._lock_roots(roots) as held, _immediate(conn):
                if conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
                    return
                if self._busy_roots(conn) - held:
                    raise StorageError(
                        StorageErrorCode.STORE_ERROR,
                        f"Cannot reset '{self._db_path}' while publication may be active.",
                    )
                self._reset_schema(conn, version)

    def _reset_schema(self, conn: sqlite3.Connection, found_version: int) -> None:
        if conn.execute("PRAGMA table_info(transactions)").fetchone() is not None:
            logger.warning(
                "Resetting %s due to schema version mismatch (%s != %s). Clearing history across all workspaces.",
                self._db_path,
                found_version,
                SCHEMA_VERSION,
            )
        conn.execute("DROP VIEW IF EXISTS transactions_readable")
        conn.execute("DROP TABLE IF EXISTS payload_blobs")
        conn.execute("DROP TABLE IF EXISTS transactions")
        conn.execute(_DDL_TRANSACTIONS)
        conn.execute(_DDL_BLOBS)
        conn.execute(_DDL_IDX)
        conn.execute(_DDL_VIEW_READABLE)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def register(
        self, tx: PendingTransaction, *, diff_stats: str
    ) -> tuple[EditId, tuple[str, ...]]:
        """Save the review and any size-based evictions in one transaction."""
        json_text, blobs = encode_record(tx)
        now = normalize_utc(self._clock()).isoformat()
        cutoff = self._cutoff(self._ttl)
        self._opportunistic_sweep(cutoff)
        with (
            self._connection("registering edit") as conn,
            self._registration(conn, cutoff) as warnings,
        ):
            for _ in range(_MAX_ID_ATTEMPTS):
                edit_id = EditId.parse(self._id_generator())
                result = conn.execute(
                    "INSERT INTO transactions (edit_id, workspace_root, status, busy, created_at, updated_at, uncertain_paths, diff_stats, payload) "
                    "VALUES (?, ?, 'pending', 0, ?, ?, '[]', ?, jsonb(?)) "
                    "ON CONFLICT(edit_id) DO NOTHING",
                    (edit_id, self._workspace_root, now, now, diff_stats, json_text),
                )
                if result.rowcount:
                    _insert_blobs(conn, edit_id, blobs)
                    return edit_id, warnings
            raise StorageError(
                StorageErrorCode.STORE_ERROR,
                "Failed to allocate a unique 8-hex EditId.",
            )

    def _fetch_row(
        self, conn: sqlite3.Connection, edit_id: EditId
    ) -> tuple[str, str, int, str, str, str] | None:
        row = conn.execute(
            "SELECT workspace_root, status, busy, updated_at, uncertain_paths, json(payload) "
            "FROM transactions WHERE edit_id = ?",
            (edit_id,),
        ).fetchone()
        return None if row is None else cast(tuple[str, str, int, str, str, str], row)

    def _fetch_blobs(self, conn: sqlite3.Connection, edit_id: EditId) -> list[bytes]:
        rows = conn.execute(
            "SELECT ordinal, data FROM payload_blobs WHERE edit_id = ? ORDER BY ordinal",
            (edit_id,),
        )
        blobs: list[bytes] = []
        for ordinal, data in rows:
            if ordinal != len(blobs) or not isinstance(data, bytes):
                raise StorageError(
                    StorageErrorCode.STORE_ERROR,
                    f"Corrupt payload blob for edit '{edit_id}' at index {len(blobs)}.",
                )
            blobs.append(data)
        return blobs

    def _read_checked(
        self, edit_id: EditId
    ) -> tuple[TransactionStatus, TransactionRecord] | None:
        """Read metadata, payload and blobs in the same snapshot even during GC."""
        edit_id = EditId.parse(edit_id)
        with self._connection(f"reading '{edit_id}'") as conn:
            conn.execute("BEGIN")
            row = self._fetch_row(conn, edit_id)
            if row is None:
                return None
            ws, status, busy, updated_raw, uncertain_raw, payload_json = row
            self._check_row_access(edit_id, ws, busy, uncertain_raw)
            state = TransactionStatus.parse(status)
            _parse_ts(updated_raw)
            blobs = self._fetch_blobs(conn, edit_id)
        record = decode_record(payload_json, blobs)
        if (state is TransactionStatus.COMMITTED) != isinstance(
            record, CommittedTransaction
        ):
            raise StorageError(
                StorageErrorCode.STORE_ERROR, "Transaction status and payload disagree."
            )
        return state, record

    def require(self, edit_id: EditId) -> tuple[TransactionStatus, TransactionRecord]:
        """See TransactionStore.require."""
        loaded = self._read_checked(edit_id)
        if loaded is None:
            raise TransactionError(
                TransactionCode.EDIT_EXPIRED,
                f"Edit ID '{edit_id}' not found or expired.",
            )
        return loaded

    def get_if_present(self, edit_id: EditId) -> TransactionRecord | None:
        """See TransactionStore.get_if_present."""
        loaded = self._read_checked(edit_id)
        return loaded[1] if loaded is not None else None

    def begin_undo(self, edit_id: EditId) -> TransactionStatus | None:
        """Check metadata and retain the original review, including binary attachments."""
        edit_id = EditId.parse(edit_id)
        with self._transaction(f"starting undo of '{edit_id}'") as conn:
            row = conn.execute(
                "SELECT workspace_root, busy, uncertain_paths, status, updated_at "
                "FROM transactions WHERE edit_id = ?",
                (edit_id,),
            ).fetchone()
            if row is None:
                return None
            ws, busy, uncertain, status, updated = row
            self._check_row_access(edit_id, ws, busy, uncertain)
            _parse_ts(updated)
            prior = TransactionStatus.parse(status)
            if prior is TransactionStatus.PENDING:
                conn.execute(
                    "UPDATE transactions SET status = 'undone', updated_at = ? WHERE edit_id = ?",
                    (normalize_utc(self._clock()).isoformat(), edit_id),
                )
            return prior

    def _enter_publication(self, edit_id: EditId) -> None:
        with self._transaction("entering publication") as conn:
            cur = conn.execute(
                "UPDATE transactions SET busy = 1 WHERE edit_id = ? AND workspace_root = ? AND busy = 0",
                (edit_id, self._workspace_root),
            )
            if cur.rowcount == 1:
                return
            row = conn.execute(
                "SELECT workspace_root, busy, uncertain_paths FROM transactions WHERE edit_id = ?",
                (edit_id,),
            ).fetchone()
            if row is not None:
                self._check_row_access(edit_id, *row)
            raise TransactionError(
                TransactionCode.EDIT_EXPIRED, f"Edit ID '{edit_id}' is unavailable."
            )

    def _finish_publication(self, edit_id: EditId, record: TransactionRecord) -> None:
        json_text, blobs = encode_record(record)
        now = normalize_utc(self._clock()).isoformat()
        status = (
            TransactionStatus.COMMITTED
            if isinstance(record, CommittedTransaction)
            else TransactionStatus.UNDONE
        )
        totals = record.diff_stats if isinstance(record, CommittedTransaction) else None
        with self._transaction(f"completing '{edit_id}'") as conn:
            cur = conn.execute(
                "UPDATE transactions SET status = ?, busy = 0, updated_at = ?, uncertain_paths = '[]', "
                "diff_stats = coalesce(?, diff_stats), payload = jsonb(?) "
                "WHERE edit_id = ? AND workspace_root = ? AND busy = 1",
                (status, now, totals, json_text, edit_id, self._workspace_root),
            )
            if cur.rowcount != 1:
                raise StorageError(
                    StorageErrorCode.STORE_ERROR,
                    f"Lost transaction row '{edit_id}' during publication.",
                )
            conn.execute("DELETE FROM payload_blobs WHERE edit_id = ?", (edit_id,))
            _insert_blobs(conn, edit_id, blobs)

    def _clear_busy(self, edit_id: EditId) -> None:
        with self._connection(f"clearing busy flag for '{edit_id}'") as conn:
            conn.execute(
                "UPDATE transactions SET busy = 0 WHERE edit_id = ? AND workspace_root = ?",
                (edit_id, self._workspace_root),
            )

    def _record_uncertain(self, edit_id: EditId, uncertain: tuple[str, ...]) -> None:
        with self._connection(f"recording uncertainty for '{edit_id}'") as conn:
            conn.execute(
                "UPDATE transactions SET uncertain_paths = ? WHERE edit_id = ? AND workspace_root = ?",
                (json.dumps(list(uncertain)), edit_id, self._workspace_root),
            )

    @contextmanager
    def publication(self, edit_id: EditId) -> Generator[PublicationGuard]:
        """Scope busy=1 state and atomic commit or undo for one publication."""
        edit_id = EditId.parse(edit_id)
        self._enter_publication(edit_id)
        guard = _PublicationGuard(
            lambda record: self._finish_publication(edit_id, record)
        )
        try:
            yield guard
        except BaseException as exc:
            if not guard.finished:
                self._handle_publication_exit(edit_id, guard, exc)
            raise
        if not guard.finished:
            if guard.published:
                raise _edit_incomplete_error(edit_id, ())
            with suppress(StorageError, sqlite3.Error):
                self._clear_busy(edit_id)

    def _handle_publication_exit(
        self,
        edit_id: EditId,
        guard: _PublicationGuard,
        exc: BaseException,
    ) -> None:
        """Clear busy=0 only for verified non-destructive failures prior to mark_published()."""
        if not guard.published and _is_verified_non_destructive_failure(exc):
            with suppress(StorageError, sqlite3.Error):
                self._clear_busy(edit_id)
            return
        if (
            isinstance(exc, TransactionError)
            and exc.code is TransactionCode.EDIT_INCOMPLETE
        ):
            with suppress(StorageError, sqlite3.Error):
                self._record_uncertain(edit_id, exc.uncertain_paths)
            return
        if guard.published:
            raise _edit_incomplete_error(edit_id, ()) from exc

    def list_records(
        self, *, workspace_root: str | None = None
    ) -> tuple[TransactionSummary, ...]:
        """Return retained transaction summaries ordered by created_at DESC, rowid DESC."""
        sql = (
            "SELECT edit_id, workspace_root, status, busy, diff_stats, created_at, updated_at, uncertain_paths "
            "FROM transactions"
        )
        params: tuple[str, ...] = ()
        if workspace_root is not None:
            sql += " WHERE workspace_root = ?"
            params = (workspace_root,)
        sql += " ORDER BY created_at DESC, rowid DESC"
        with self._connection("listing records") as conn:
            rows = conn.execute(sql, params).fetchall()
        summaries: list[TransactionSummary] = []
        for edit_id, ws, status, busy, diff_stats, created, updated, uncertain in rows:
            is_busy = bool(busy)
            updated_at = _parse_ts(str(updated))
            summaries.append(
                TransactionSummary(
                    edit_id=EditId(str(edit_id)),
                    workspace_root=str(ws),
                    status=TransactionStatus.parse(str(status)),
                    busy=is_busy,
                    created_at=_parse_ts(str(created)),
                    updated_at=updated_at,
                    uncertain_paths=_parse_uncertain(str(uncertain)),
                    diff_stats=str(diff_stats),
                )
            )
        return tuple(summaries)

    def _cutoff(self, age: timedelta | None) -> str | None:
        if age is None:
            return None
        now = normalize_utc(self._clock())
        if age == timedelta(0):
            return (now + timedelta(microseconds=1)).isoformat()
        return (now - age).isoformat()

    def _collect_age(
        self, conn: sqlite3.Connection, workspace: str | None, cutoff: str | None
    ) -> int:
        """Delete aged rows; non-busy (`busy = 0`) rows may be collected without WorkspaceLock."""
        if cutoff is None:
            return 0
        scope = {"workspace": workspace, "cutoff": cutoff}
        roots = {
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT workspace_root FROM transactions WHERE busy = 1 "
                "AND (:workspace IS NULL OR workspace_root = :workspace) AND updated_at < :cutoff",
                scope,
            )
        }
        with self._lock_roots(roots) as held, _immediate(conn):
            deleted = conn.execute(
                "DELETE FROM transactions WHERE (:workspace IS NULL OR workspace_root = :workspace) "
                "AND updated_at < :cutoff AND (busy = 0 OR workspace_root IN (SELECT value FROM json_each(:held)))",
                {**scope, "held": json.dumps(sorted(held))},
            )
            return deleted.rowcount

    @contextmanager
    def _registration(
        self, conn: sqlite3.Connection, cutoff: str | None
    ) -> Generator[tuple[str, ...]]:
        """Estimate pressure before taking the writer. Roll back evictions if insertion fails."""
        version = conn.execute("PRAGMA data_version").fetchone()[0]
        rows = self._history_sizes(conn, cutoff)
        excess = sum(row.size for row in rows) - _HISTORY_TARGET_BYTES
        roots: set[str] = (
            {row.workspace_root for row in rows if row.busy} if excess > 0 else set()
        )
        with self._lock_roots(roots) as held, _immediate(conn):
            # Another writer invalidates both ordering and size. Defer to the next registration.
            if (
                excess <= 0
                or version != conn.execute("PRAGMA data_version").fetchone()[0]
            ):
                yield ()
                return
            victims, recent = self._evictions(rows, held, excess)
            for batch in batched(victims, _PRUNE_BATCH_SIZE, strict=False):
                conn.execute(
                    "DELETE FROM transactions WHERE edit_id IN (SELECT value FROM json_each(?))",
                    (json.dumps(batch),),
                )
            yield (
                (
                    f"History size limit removed {recent} recent edit(s) across workspaces.",
                )
                if recent
                else ()
            )

    @staticmethod
    def _evictions(
        rows: list[_HistoryRow], held: set[str], excess: int
    ) -> tuple[list[str], int]:
        """Collect old records first, then just enough recent records to meet the target."""
        recent = 0
        victims: list[str] = []
        for row in rows:
            if row.busy and row.workspace_root not in held:
                continue
            if row.is_recent and excess <= 0:
                break
            victims.append(row.edit_id)
            recent += row.is_recent
            excess -= row.size
        return victims, recent

    @staticmethod
    def _history_sizes(
        conn: sqlite3.Connection, cutoff: str | None
    ) -> list[_HistoryRow]:
        """Allocated pages rule out pressure cheaply. Only live payload bytes justify pruning."""
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        if pages * page_size <= _HISTORY_TARGET_BYTES:
            return []
        raw_rows = conn.execute(
            "SELECT edit_id, workspace_root, busy, (:cutoff IS NULL OR updated_at >= :cutoff), "
            "length(payload) + coalesce("
            "(SELECT sum(length(data)) FROM payload_blobs b WHERE b.edit_id = t.edit_id), 0) "
            "FROM transactions t ORDER BY updated_at, rowid",
            {"cutoff": cutoff},
        ).fetchall()
        return [_HistoryRow(*row) for row in raw_rows]

    def _opportunistic_sweep(self, cutoff: str | None) -> None:
        """Defer age-based cleanup on SQLite contention."""
        try:
            with closing(self._connect(timeout_ms=_OPPORTUNISTIC_TIMEOUT_MS)) as conn:
                self._collect_age(conn, self._workspace_root, cutoff)
        except sqlite3.Error as exc:
            if exc.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY:
                raise StorageError(
                    StorageErrorCode.STORE_ERROR, f"SQLite collection failed: {exc}"
                ) from exc

    def sweep_expired(
        self,
        *,
        workspace_root: str | None = None,
        older_than: timedelta | None = None,
        compact: bool = False,
    ) -> int:
        """Collect eligible reviews in the selected scope and optionally compact the database."""
        cutoff = self._cutoff(self._ttl if older_than is None else older_than)
        with self._connection("sweeping transactions") as conn:
            deleted = self._collect_age(conn, workspace_root, cutoff)
            if compact:
                conn.execute("VACUUM")
        return deleted
