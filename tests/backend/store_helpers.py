"""SQLite store and backend setup for lifecycle tests."""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mdrefit.backend import Backend, EditId, TransactionStore
from mdrefit.domain.intents import Update, UpdateScope
from mdrefit.domain.paths import VfsPath
from mdrefit.persistence import DEFAULT_TRANSACTION_TTL
from mdrefit.persistence.store import SqliteTransactionStore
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


def _count_rows(db_path: Path, edit_id: EditId, query: str) -> int:
    with closing(sqlite3.connect(db_path)) as conn:
        return int(conn.execute(query, (str(edit_id),)).fetchone()[0])


def blob_count(db_path: Path, edit_id: EditId) -> int:
    return _count_rows(
        db_path, edit_id, "SELECT COUNT(*) FROM payload_blobs WHERE edit_id = ?"
    )


def row_count(db_path: Path, edit_id: EditId) -> int:
    return _count_rows(
        db_path, edit_id, "SELECT COUNT(*) FROM transactions WHERE edit_id = ?"
    )
