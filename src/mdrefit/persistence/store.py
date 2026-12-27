"""Lock-free SQLite + JSONB global transaction store with WAL, TTL, and busy guards."""

import json
import logging
import secrets
import sqlite3
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, closing, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import ClassVar, Protocol, cast

from ..common import EditId, is_valid_edit_id
from ..engine import CommittedTransaction, PendingTransaction, TransactionRecord
from ..errors import (
    CommitError,
    InputError,
    InputErrorCode,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from ..storage.locks import is_cancellation
from ..storage.workspace import (
    canonical_workspace_key,
    ensure_real_directory,
    state_db_path,
)
from . import normalize_utc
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

DEFAULT_TRANSACTION_TTL: timedelta = timedelta(days=1)
SCHEMA_VERSION: int = 8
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
ORDER BY updated_at DESC, rowid DESC
"""


class TransactionStatus(StrEnum):
    """Persisted transaction lifecycle status."""

    PENDING = "pending"
    COMMITTED = "committed"


@dataclass(frozen=True, slots=True, kw_only=True)
class TransactionSummary:
    """Public metadata projection for CLI status without exposing internal batches or guards."""

    edit_id: EditId
    workspace_root: str
    status: TransactionStatus
    busy: bool
    created_at: datetime
    updated_at: datetime
    uncertain_paths: tuple[str, ...] = ()
    diff_stats: str = ""


class PublicationGuard(Protocol):
    """Scoped store guard managing busy state and post-publication completion."""

    def mark_published(self) -> None:
        """Record that workspace writes succeeded so subsequent cancellation never clears busy=0."""
        ...

    def complete_commit(self, committed: CommittedTransaction) -> None:
        """Atomically persist CommittedTransaction and clear busy=0."""
        ...

    def complete_undo(self) -> None:
        """Atomically delete the transaction row and cascading payload_blobs."""
        ...


class TransactionStore(Protocol):
    """Lock-free persistence port for pending and committed transactions with TTL and busy guards."""

    @property
    def workspace_root(self) -> str:
        """Canonical workspace root key scoped by this store instance."""
        ...

    def register(self, tx: PendingTransaction, *, diff_stats: str = "") -> EditId:
        """Persist a new pending transaction and return its allocated 8-hex EditId."""
        ...

    def require(self, edit_id: EditId) -> TransactionRecord:
        """Pure read: load an active record or raise INVALID_OPERATION/EDIT_EXPIRED/EDIT_INCOMPLETE."""
        ...

    def get_if_present(self, edit_id: EditId) -> TransactionRecord | None:
        """Pure read: return None if absent/expired non-busy, raise EDIT_EXPIRED on wrong workspace."""
        ...

    def discard(self, edit_id: EditId) -> None:
        """Delete a pending or committed row and cascading blobs without touching workspace files."""
        ...

    def publication(self, edit_id: EditId) -> AbstractContextManager[PublicationGuard]:
        """Scope busy=1 state and atomic commit or deletion for one publication."""
        ...

    def list_records(
        self, *, workspace_root: str | None = None
    ) -> tuple[TransactionSummary, ...]:
        """Return live and busy transaction summaries ordered by updated_at DESC, rowid DESC."""
        ...

    def sweep_expired(
        self,
        *,
        workspace_root: str | None = None,
        older_than: timedelta | None = None,
        include_busy: bool = False,
        compact: bool = False,
    ) -> int:
        """Delete expired rows (plus busy rows when include_busy=True) and optionally VACUUM."""
        ...


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _generate_edit_id() -> EditId:
    return EditId(secrets.token_hex(4))


def _validate_edit_id(edit_id: EditId) -> EditId:
    if not is_valid_edit_id(edit_id):
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"Malformed edit ID '{edit_id}'. Expected 8 lowercase hexadecimal characters.",
        )
    return edit_id


def _is_expired(updated_at: datetime, now: datetime, ttl: timedelta | None) -> bool:
    if ttl is None:
        return False
    return (normalize_utc(now) - normalize_utc(updated_at)) > ttl


def _is_verified_non_destructive_failure(error: BaseException | None) -> bool:
    if error is None:
        return False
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
    names = ", ".join(f"'{p}'" for p in uncertain)
    prefix = f"Inspect {names} manually; " if names else "Inspect workspace manually; "
    return TransactionError(
        TransactionCode.EDIT_INCOMPLETE,
        f"{prefix}transaction '{edit_id}' requires manual recovery.",
        uncertain_paths=uncertain,
    )


class _PublicationGuard:
    """Scoped PublicationGuard tracking published state and single-use completion."""

    def __init__(
        self,
        on_commit: Callable[[CommittedTransaction], None],
        on_undo: Callable[[], None],
    ) -> None:
        self._on_commit = on_commit
        self._on_undo = on_undo
        self.published = False
        self.finished = False

    def mark_published(self) -> None:
        """See PublicationGuard.mark_published."""
        self.published = True

    def complete_commit(self, committed: CommittedTransaction) -> None:
        """See PublicationGuard.complete_commit."""
        if self.finished:
            raise RuntimeError("PublicationGuard already completed.")
        self._on_commit(committed)
        self.finished = True

    def complete_undo(self) -> None:
        """See PublicationGuard.complete_undo."""
        if self.finished:
            raise RuntimeError("PublicationGuard already completed.")
        self._on_undo()
        self.finished = True


def _is_edit_id_collision(exc: sqlite3.IntegrityError) -> bool:
    """Return True when an IntegrityError reports a primary-key collision on edit_id."""
    return (
        exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY
        or "transactions.edit_id" in str(exc)
    )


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
    """Lock-free SQLite + JSONB transaction store backing `~/.mdrefit/state.db`."""

    def __init__(
        self,
        workspace_root: Path,
        db_path: Path | None = None,
        *,
        clock: Callable[[], datetime] = _utc_now,
        id_generator: Callable[[], EditId] | None = None,
        ttl: timedelta | None = DEFAULT_TRANSACTION_TTL,
    ) -> None:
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

    def _ensure_schema(self) -> None:
        with self._connection(f"on '{self._db_path}'") as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            with _immediate(conn):
                version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                if version != SCHEMA_VERSION:
                    self._reset_schema(conn, version)

    def _reset_schema(self, conn: sqlite3.Connection, found_version: int) -> None:
        """Reset tables on PRAGMA user_version mismatch, failing closed if any busy=1 row exists."""
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='transactions'"
        ).fetchone()
        if has_table is not None:
            cols = {
                str(row[1]) for row in conn.execute("PRAGMA table_info(transactions)")
            }
            if "busy" in cols:
                busy_row = conn.execute(
                    "SELECT 1 FROM transactions WHERE busy = 1 LIMIT 1"
                ).fetchone()
                if busy_row is not None:
                    raise StorageError(
                        StorageErrorCode.STORE_ERROR,
                        f"Cannot reset '{self._db_path}' (schema {found_version} != {SCHEMA_VERSION}): "
                        "active busy=1 recovery rows exist.",
                    )
            else:
                has_rows = conn.execute("SELECT 1 FROM transactions LIMIT 1").fetchone()
                if has_rows is not None:
                    raise StorageError(
                        StorageErrorCode.STORE_ERROR,
                        f"Cannot reset '{self._db_path}' (schema {found_version} != {SCHEMA_VERSION}): "
                        "transactions table lacks 'busy' column and is non-empty.",
                    )
            logger.warning(
                "Resetting %s due to schema version mismatch (%s != %s).",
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

    def _opportunistic_sweep(self) -> None:
        """Best-effort workspace-scoped sweep with short busy timeout."""
        if self._ttl is None:
            return
        cutoff = (normalize_utc(self._clock()) - self._ttl).isoformat()
        try:
            with (
                closing(self._connect(timeout_ms=_OPPORTUNISTIC_TIMEOUT_MS)) as conn,
                _immediate(conn),
            ):
                conn.execute(
                    "DELETE FROM transactions WHERE workspace_root = ? AND busy = 0 AND updated_at < ?",
                    (self._workspace_root, cutoff),
                )
        except sqlite3.OperationalError:
            return

    def _try_insert_pending(
        self,
        conn: sqlite3.Connection,
        edit_id: EditId,
        now: str,
        json_text: str,
        blobs: list[bytes],
        diff_stats: str,
    ) -> bool:
        """Attempt one atomic pending insert; return False only on edit_id PK collision."""
        try:
            with _immediate(conn):
                conn.execute(
                    "INSERT INTO transactions (edit_id, workspace_root, status, busy, created_at, updated_at, uncertain_paths, diff_stats, payload) "
                    "VALUES (?, ?, ?, 0, ?, ?, '[]', ?, jsonb(?))",
                    (
                        edit_id,
                        self._workspace_root,
                        TransactionStatus.PENDING.value,
                        now,
                        now,
                        diff_stats,
                        json_text,
                    ),
                )
                _insert_blobs(conn, edit_id, blobs)
            return True
        except sqlite3.IntegrityError as exc:
            if _is_edit_id_collision(exc):
                return False
            raise StorageError(
                StorageErrorCode.STORE_ERROR,
                f"Failed to persist transaction: {exc}",
            ) from exc

    def register(self, tx: PendingTransaction, *, diff_stats: str = "") -> EditId:
        """Persist a new pending transaction with collision retry and return its 8-hex EditId."""
        self._opportunistic_sweep()
        json_text, blobs = encode_record(tx)
        now = normalize_utc(self._clock()).isoformat()
        with self._connection("registering edit") as conn:
            for _ in range(_MAX_ID_ATTEMPTS):
                edit_id = _validate_edit_id(self._id_generator())
                if self._try_insert_pending(
                    conn, edit_id, now, json_text, blobs, diff_stats
                ):
                    return edit_id
        raise StorageError(
            StorageErrorCode.STORE_ERROR, "Failed to allocate a unique 8-hex EditId."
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
            "SELECT data FROM payload_blobs WHERE edit_id = ? ORDER BY ordinal",
            (edit_id,),
        ).fetchall()
        return [bytes(r[0]) for r in rows]

    def _read_checked(
        self, edit_id: EditId, *, allow_absent: bool
    ) -> TransactionRecord | None:
        """Pure read enforcing precedence: malformed -> wrong-workspace -> busy=1 -> expired -> absent."""
        edit_id = _validate_edit_id(edit_id)
        with self._connection(f"reading '{edit_id}'") as conn:
            row = self._fetch_row(conn, edit_id)
            if row is None:
                if allow_absent:
                    return None
                raise TransactionError(
                    TransactionCode.EDIT_EXPIRED,
                    f"Edit ID '{edit_id}' not found or expired.",
                )
            ws, _status, busy, updated_raw, uncertain_raw, payload_json = row
            self._check_row_access(edit_id, ws, busy, uncertain_raw)
            if _is_expired(_parse_ts(updated_raw), self._clock(), self._ttl):
                if allow_absent:
                    return None
                raise TransactionError(
                    TransactionCode.EDIT_EXPIRED, f"Edit ID '{edit_id}' expired."
                )
            blobs = self._fetch_blobs(conn, edit_id)
        return decode_record(payload_json, blobs)

    def require(self, edit_id: EditId) -> TransactionRecord:
        """See TransactionStore.require."""
        record = self._read_checked(edit_id, allow_absent=False)
        assert record is not None
        return record

    def get_if_present(self, edit_id: EditId) -> TransactionRecord | None:
        """See TransactionStore.get_if_present."""
        return self._read_checked(edit_id, allow_absent=True)

    def discard(self, edit_id: EditId) -> None:
        """Delete a pending or committed row + cascading blobs without touching workspace files."""
        edit_id = _validate_edit_id(edit_id)
        with self._transaction(f"discarding '{edit_id}'") as conn:
            row = conn.execute(
                "SELECT workspace_root, busy, uncertain_paths FROM transactions WHERE edit_id = ?",
                (edit_id,),
            ).fetchone()
            if row is not None:
                ws, busy, uncertain_raw = row
                self._check_row_access(edit_id, ws, busy, uncertain_raw)
                conn.execute(
                    "DELETE FROM transactions WHERE edit_id = ? AND workspace_root = ?",
                    (edit_id, self._workspace_root),
                )

    def _enter_publication(self, edit_id: EditId) -> str:
        now = normalize_utc(self._clock())
        with self._transaction("entering publication") as conn:
            row = conn.execute(
                "SELECT workspace_root, busy, updated_at, uncertain_paths FROM transactions WHERE edit_id = ?",
                (edit_id,),
            ).fetchone()
            if row is None:
                raise TransactionError(
                    TransactionCode.EDIT_EXPIRED,
                    f"Edit ID '{edit_id}' not found or expired.",
                )
            ws, busy, updated_raw, uncertain_raw = row
            self._check_row_access(edit_id, ws, busy, uncertain_raw)
            if _is_expired(_parse_ts(updated_raw), now, self._ttl):
                raise TransactionError(
                    TransactionCode.EDIT_EXPIRED, f"Edit ID '{edit_id}' expired."
                )
            cur = conn.execute(
                "UPDATE transactions SET busy = 1, updated_at = ? WHERE edit_id = ? AND workspace_root = ? AND busy = 0",
                (now.isoformat(), edit_id, self._workspace_root),
            )
            if cur.rowcount != 1:
                raise TransactionError(
                    TransactionCode.EDIT_EXPIRED,
                    f"Edit ID '{edit_id}' became unavailable.",
                )
            return str(updated_raw)

    def _finish_commit(self, edit_id: EditId, committed: CommittedTransaction) -> None:
        json_text, blobs = encode_record(committed)
        now = normalize_utc(self._clock()).isoformat()
        with self._transaction(f"committing '{edit_id}'") as conn:
            cur = conn.execute(
                "UPDATE transactions SET status = ?, busy = 0, updated_at = ?, uncertain_paths = '[]', payload = jsonb(?) "
                "WHERE edit_id = ? AND workspace_root = ?",
                (
                    TransactionStatus.COMMITTED.value,
                    now,
                    json_text,
                    edit_id,
                    self._workspace_root,
                ),
            )
            if cur.rowcount != 1:
                raise StorageError(
                    StorageErrorCode.STORE_ERROR,
                    f"Lost transaction row '{edit_id}' on commit.",
                )
            conn.execute("DELETE FROM payload_blobs WHERE edit_id = ?", (edit_id,))
            _insert_blobs(conn, edit_id, blobs)

    def _finish_undo(self, edit_id: EditId) -> None:
        with self._transaction(f"undoing '{edit_id}'") as conn:
            cur = conn.execute(
                "DELETE FROM transactions WHERE edit_id = ? AND workspace_root = ?",
                (edit_id, self._workspace_root),
            )
            if cur.rowcount != 1:
                raise StorageError(
                    StorageErrorCode.STORE_ERROR,
                    f"Lost transaction row '{edit_id}' on undo.",
                )

    def _clear_busy(self, edit_id: EditId, original_updated_at: str) -> None:
        with self._connection(f"clearing busy flag for '{edit_id}'") as conn:
            conn.execute(
                "UPDATE transactions SET busy = 0, updated_at = ? WHERE edit_id = ? AND workspace_root = ?",
                (original_updated_at, edit_id, self._workspace_root),
            )

    def _record_uncertain(self, edit_id: EditId, uncertain: tuple[str, ...]) -> None:
        now = normalize_utc(self._clock()).isoformat()
        with self._connection(f"recording uncertainty for '{edit_id}'") as conn:
            conn.execute(
                "UPDATE transactions SET uncertain_paths = ?, updated_at = ? WHERE edit_id = ? AND workspace_root = ?",
                (json.dumps(list(uncertain)), now, edit_id, self._workspace_root),
            )

    @contextmanager
    def publication(self, edit_id: EditId) -> Generator[PublicationGuard]:
        """Scope busy=1 state and atomic commit or deletion for one publication."""
        edit_id = _validate_edit_id(edit_id)
        original_updated_at = self._enter_publication(edit_id)
        guard = _PublicationGuard(
            on_commit=lambda committed: self._finish_commit(edit_id, committed),
            on_undo=lambda: self._finish_undo(edit_id),
        )
        try:
            yield guard
        except BaseException as exc:
            if not guard.finished:
                self._handle_publication_exit(edit_id, guard, exc, original_updated_at)
            raise
        if not guard.finished:
            if guard.published:
                raise _edit_incomplete_error(edit_id, ())
            with suppress(StorageError, sqlite3.Error):
                self._clear_busy(edit_id, original_updated_at)

    def _handle_publication_exit(
        self,
        edit_id: EditId,
        guard: _PublicationGuard,
        exc: BaseException,
        original_updated_at: str,
    ) -> None:
        """Clear busy=0 only for verified non-destructive failures prior to mark_published()."""
        if not guard.published and _is_verified_non_destructive_failure(exc):
            with suppress(StorageError, sqlite3.Error):
                self._clear_busy(edit_id, original_updated_at)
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
        """Return live and busy transaction summaries ordered by updated_at DESC, rowid DESC."""
        with self._connection("listing records") as conn:
            if workspace_root is None:
                rows = conn.execute(
                    "SELECT edit_id, workspace_root, status, busy, diff_stats, created_at, updated_at, uncertain_paths "
                    "FROM transactions ORDER BY updated_at DESC, rowid DESC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT edit_id, workspace_root, status, busy, diff_stats, created_at, updated_at, uncertain_paths "
                    "FROM transactions WHERE workspace_root = ? ORDER BY updated_at DESC, rowid DESC",
                    (workspace_root,),
                ).fetchall()
        now = normalize_utc(self._clock())
        summaries: list[TransactionSummary] = []
        for edit_id, ws, status, busy, diff_stats, created, updated, uncertain in rows:
            is_busy = bool(busy)
            updated_at = _parse_ts(str(updated))
            if not is_busy and _is_expired(updated_at, now, self._ttl):
                continue
            summaries.append(
                TransactionSummary(
                    edit_id=EditId(str(edit_id)),
                    workspace_root=str(ws),
                    status=TransactionStatus(str(status)),
                    busy=is_busy,
                    created_at=_parse_ts(str(created)),
                    updated_at=updated_at,
                    uncertain_paths=_parse_uncertain(str(uncertain)),
                    diff_stats=str(diff_stats),
                )
            )
        return tuple(summaries)

    _SWEEP_SQL: ClassVar[dict[tuple[bool, bool, bool, bool], str]] = {
        # (has_ws, has_cutoff, include_busy, immediate_busy=include_busy and older_than is None)
        (
            True,
            False,
            True,
            True,
        ): "DELETE FROM transactions WHERE workspace_root = ? AND busy = 1",
        (
            True,
            True,
            True,
            True,
        ): "DELETE FROM transactions WHERE workspace_root = ? AND (busy = 1 OR updated_at < ?)",
        (False, False, True, True): "DELETE FROM transactions WHERE busy = 1",
        (
            False,
            True,
            True,
            True,
        ): "DELETE FROM transactions WHERE busy = 1 OR updated_at < ?",
        (
            True,
            True,
            True,
            False,
        ): "DELETE FROM transactions WHERE workspace_root = ? AND updated_at < ?",
        (
            True,
            True,
            False,
            False,
        ): "DELETE FROM transactions WHERE workspace_root = ? AND busy = 0 AND updated_at < ?",
        (False, True, True, False): "DELETE FROM transactions WHERE updated_at < ?",
        (
            False,
            True,
            False,
            False,
        ): "DELETE FROM transactions WHERE busy = 0 AND updated_at < ?",
    }

    @classmethod
    def _sweep_query(
        cls,
        *,
        workspace_root: str | None,
        now: datetime,
        ttl: timedelta | None,
        older_than: timedelta | None,
        include_busy: bool,
    ) -> tuple[str, tuple[object, ...]] | None:
        """Select a static parameterized DELETE statement for sweep_expired."""
        effective_ttl = ttl if older_than is None else older_than
        if effective_ttl is None:
            cutoff = None
        elif effective_ttl == timedelta(0):
            cutoff = (now + timedelta(microseconds=1)).isoformat()
        else:
            cutoff = (now - effective_ttl).isoformat()
        immediate_busy = include_busy and older_than is None
        sql = cls._SWEEP_SQL.get(
            (
                workspace_root is not None,
                cutoff is not None,
                include_busy,
                immediate_busy,
            )
        )
        if sql is None:
            return None
        params = tuple(item for item in (workspace_root, cutoff) if item is not None)
        return sql, params

    def sweep_expired(
        self,
        *,
        workspace_root: str | None = None,
        older_than: timedelta | None = None,
        include_busy: bool = False,
        compact: bool = False,
    ) -> int:
        """Delete expired rows (plus busy rows when include_busy=True) and optionally VACUUM."""
        plan = self._sweep_query(
            workspace_root=workspace_root,
            now=normalize_utc(self._clock()),
            ttl=self._ttl,
            older_than=older_than,
            include_busy=include_busy,
        )
        if plan is None:
            if compact:
                with self._connection("compacting transactions") as conn:
                    conn.execute("VACUUM")
            return 0
        sql, params = plan
        with self._connection("sweeping transactions") as conn:
            with _immediate(conn):
                cur = conn.execute(sql, params)
                deleted = max(cur.rowcount, 0)
            if compact:
                conn.execute("VACUUM")
        return deleted
