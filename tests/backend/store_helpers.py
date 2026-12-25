"""Shared SQLite store, Backend wiring, and spy helpers for backend lifecycle tests."""

import sqlite3
from collections.abc import Callable, Generator, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mdrefit.backend import Backend, EditId, TransactionStore
from mdrefit.domain.intents import Update, UpdateScope
from mdrefit.domain.paths import VfsPath
from mdrefit.engine import CommittedTransaction, PendingTransaction, TransactionRecord
from mdrefit.persistence.store import (
    DEFAULT_TRANSACTION_TTL,
    PublicationGuard,
    SqliteTransactionStore,
    TransactionSummary,
)
from mdrefit.storage.filesystem import FileSystem
from mdrefit.storage.locks import WorkspaceLock


def build_store(
    root: Path,
    *,
    db_path: Path | None = None,
    ids: list[str] | None = None,
    ttl: timedelta | None = DEFAULT_TRANSACTION_TTL,
    clock: Callable[[], datetime] | None = None,
) -> SqliteTransactionStore:
    """Create a SqliteTransactionStore with optional fixed 8-hex IDs, db_path, and clock."""
    id_iter: Iterator[EditId] | None = (
        iter(EditId(value) for value in ids) if ids is not None else None
    )
    gen = (lambda: next(id_iter)) if id_iter is not None else None
    now_fn = clock or (lambda: datetime.now(UTC))
    return SqliteTransactionStore(
        root, db_path=db_path, ttl=ttl, clock=now_fn, id_generator=gen
    )


def build_backend(root: Path, store: TransactionStore) -> Backend:
    """Wire Backend to a real disk FileSystem opener and WorkspaceLock."""
    return Backend(
        open_session=lambda: FileSystem(root),
        store=store,
        workspace_lock=WorkspaceLock(root),
    )


def write_text(path: Path, text: str) -> None:
    """Write UTF-8 LF text creating parent directories as needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def body_update(
    old: str = "alpha",
    new: str = "beta",
    target: str = "doc.md/# Guide",
) -> Update:
    """Build a standard BODY Update against a virtual section address."""
    return Update(
        target=VfsPath.parse(target),
        scope=UpdateScope.BODY,
        old=old,
        new=new,
    )


def blob_count(db_path: Path, edit_id: EditId) -> int:
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM payload_blobs WHERE edit_id = ?", (str(edit_id),)
        ).fetchone()
        return int(row[0])


def row_count(db_path: Path, edit_id: EditId) -> int:
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE edit_id = ?", (str(edit_id),)
        ).fetchone()
        return int(row[0])


class DelegatingGuard:
    """Wrap PublicationGuard to record and optionally fail completion."""

    def __init__(
        self,
        inner: PublicationGuard,
        *,
        events: list[str] | None,
        on_complete: Callable[[str], None] | None,
    ) -> None:
        self._inner = inner
        self._events = events
        self._on_complete = on_complete

    def mark_published(self) -> None:
        if self._events is not None:
            self._events.append("mark_published")
        self._inner.mark_published()

    def complete_commit(self, committed: CommittedTransaction) -> None:
        if self._events is not None:
            self._events.append("complete_commit")
        if self._on_complete is not None:
            self._on_complete("commit")
        self._inner.complete_commit(committed)

    def complete_undo(self) -> None:
        if self._events is not None:
            self._events.append("complete_undo")
        if self._on_complete is not None:
            self._on_complete("undo")
        self._inner.complete_undo()


class DelegatingStore:
    """Forward TransactionStore calls with optional event recording and failure hooks."""

    def __init__(
        self,
        inner: SqliteTransactionStore,
        *,
        events: list[str] | None = None,
        on_complete: Callable[[str], None] | None = None,
    ) -> None:
        self.inner = inner
        self.events = events
        self.on_complete = on_complete

    @property
    def workspace_root(self) -> str:
        return self.inner.workspace_root

    def _record(self, event: str) -> None:
        if self.events is not None:
            self.events.append(event)

    def register(self, tx: PendingTransaction) -> EditId:
        self._record("register")
        return self.inner.register(tx)

    def require(self, edit_id: EditId) -> TransactionRecord:
        return self.inner.require(edit_id)

    def get_if_present(self, edit_id: EditId) -> TransactionRecord | None:
        return self.inner.get_if_present(edit_id)

    def discard(self, edit_id: EditId) -> None:
        self.inner.discard(edit_id)

    def list_records(
        self, *, workspace_root: str | None = None
    ) -> tuple[TransactionSummary, ...]:
        return self.inner.list_records(workspace_root=workspace_root)

    def sweep_expired(
        self,
        *,
        workspace_root: str | None = None,
        older_than: timedelta | None = None,
        include_busy: bool = False,
        compact: bool = False,
    ) -> int:
        return self.inner.sweep_expired(
            workspace_root=workspace_root,
            older_than=older_than,
            include_busy=include_busy,
            compact=compact,
        )

    @contextmanager
    def publication(self, edit_id: EditId) -> Generator[PublicationGuard]:
        self._record("pub_enter")
        with self.inner.publication(edit_id) as guard:
            yield DelegatingGuard(
                guard, events=self.events, on_complete=self.on_complete
            )
        self._record("pub_exit")
