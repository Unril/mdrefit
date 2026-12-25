"""End-to-end Backend and SqliteTransactionStore lifecycle tests."""

import json
import logging
import os
import signal
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Generator, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import mdrefit.backend as backend_mod
from mdrefit.backend import (
    ApplyStatus,
    Backend,
    EditId,
    FileChangeStats,
    PreviewMode,
    PreviewOptions,
    TransactionStatus,
    TransactionStore,
    WorkspaceRoots,
)
from mdrefit.domain.intents import Move, Operation, Remove, Update, UpdateScope
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.domain.preview import DiffMode
from mdrefit.domain.v4a import parse_v4a
from mdrefit.engine import (
    CommitCandidate,
    CommittedTransaction,
    PendingTransaction,
    TransactionRecord,
)
from mdrefit.errors import (
    CommitError,
    ConflictError,
    InputError,
    InputErrorCode,
    Reason,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from mdrefit.persistence.store import (
    DEFAULT_TRANSACTION_TTL,
    SCHEMA_VERSION,
    PublicationGuard,
    SqliteTransactionStore,
    TransactionSummary,
)
from mdrefit.storage.filesystem import (
    FileBatch,
    FileSystem,
    PhysicalEvidence,
    Snapshot,
    StorageSession,
)
from mdrefit.storage.fs_staging import defer_sigint
from mdrefit.storage.locks import WorkspaceLock
from mdrefit.storage.workspace import state_db_path


def _make_store(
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


def _make_backend(root: Path, store: TransactionStore) -> Backend:
    """Wire Backend to a real disk FileSystem opener and WorkspaceLock."""
    return Backend(
        open_session=lambda: FileSystem(root),
        store=store,
        workspace_lock=WorkspaceLock(root),
    )


def _write_text(path: Path, text: str) -> None:
    """Write UTF-8 LF text creating parent directories as needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _body_update(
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


def _blob_count(db_path: Path, edit_id: EditId) -> int:
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM payload_blobs WHERE edit_id = ?", (str(edit_id),)
        ).fetchone()
        return int(row[0])


def _row_count(db_path: Path, edit_id: EditId) -> int:
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE edit_id = ?", (str(edit_id),)
        ).fetchone()
        return int(row[0])


class _DelegatingGuard:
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


class _DelegatingStore:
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
            yield _DelegatingGuard(
                guard, events=self.events, on_complete=self.on_complete
            )
        self._record("pub_exit")


def test_id_collision_retry_exhaustion_and_immediate_delete(tmp_path: Path) -> None:
    """SqliteTransactionStore retries colliding 8-hex IDs up to 16 times and deletes rows immediately."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    store = _make_store(
        ws,
        ids=[
            "00000001",
            "00000001",
            "00000002",
            *(["00000001", "00000002"] * 8),
        ],
    )
    backend = _make_backend(ws, store)
    op = _body_update()

    first = backend.prepare(op)
    assert first.edit_id == EditId("00000001")
    assert first.mode is PreviewMode.PREVIEW
    assert not (ws / ".mdrefit").exists()
    assert store.db_path == state_db_path()

    second = backend.prepare(op)
    assert second.edit_id == EditId("00000002")

    with pytest.raises(StorageError) as exhaust_info:
        backend.prepare(op)
    assert exhaust_info.value.code is StorageErrorCode.STORE_ERROR

    applied = backend.apply(first.edit_id)
    assert applied.status is ApplyStatus.APPLIED
    assert applied.stats == FileChangeStats(modified=1)
    assert applied.replacements == 1

    undone = backend.undo(first.edit_id)
    assert undone.status is ApplyStatus.UNDONE
    assert undone.stats == FileChangeStats(modified=1)
    assert undone.replacements == 1
    assert _row_count(store.db_path, first.edit_id) == 0

    with pytest.raises(TransactionError) as excinfo:
        store.require(first.edit_id)
    assert excinfo.value.code is TransactionCode.EDIT_EXPIRED

    # Undo on genuinely absent valid 8-hex ID returns NOOP idempotently.
    noop = backend.undo(first.edit_id)
    assert noop.status is ApplyStatus.NOOP
    assert noop.stats == FileChangeStats()
    assert noop.warnings == ()


def test_malformed_and_wrong_workspace_ids(tmp_path: Path) -> None:
    """Malformed IDs raise INVALID_OPERATION; wrong-workspace valid 8-hex IDs raise EDIT_EXPIRED."""
    ws_a = tmp_path / "a"
    ws_b = tmp_path / "b"
    _write_text(ws_a / "doc.md", "# Guide\n\nalpha\n")
    _write_text(ws_b / "doc.md", "# Guide\n\nalpha\n")
    backend_a = _make_backend(ws_a, _make_store(ws_a, ids=["deadbeef"]))
    backend_b = _make_backend(ws_b, _make_store(ws_b))

    for bad in ("", "abc", "0001", "ABCD1234", "zzzzzzzz", "../00000001"):
        with pytest.raises(InputError) as excinfo:
            backend_a.apply(EditId(bad))
        assert excinfo.value.code is InputErrorCode.INVALID_OPERATION
        with pytest.raises(InputError) as undo_exc:
            backend_a.undo(EditId(bad))
        assert undo_exc.value.code is InputErrorCode.INVALID_OPERATION
        with pytest.raises(InputError) as prev_exc:
            backend_a.preview_transaction(EditId(bad))
        assert prev_exc.value.code is InputErrorCode.INVALID_OPERATION

    created = backend_a.prepare(_body_update())
    for call in (
        lambda: backend_b.apply(created.edit_id),
        lambda: backend_b.undo(created.edit_id),
        lambda: backend_b.preview_transaction(created.edit_id),
    ):
        with pytest.raises(TransactionError) as ws_exc:
            call()
        assert ws_exc.value.code is TransactionCode.EDIT_EXPIRED
        assert "another workspace" in str(ws_exc.value).lower()


def test_prepare_single_plan_pass_validates_before_register_and_undo_discards_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """prepare locks one plan pass, validates PreviewOptions before register, and undo discards pending rows."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    store = _make_store(ws)
    lock = WorkspaceLock(ws)
    events: list[str] = []

    orig_enter = WorkspaceLock.__enter__
    orig_exit = WorkspaceLock.__exit__

    def tracked_enter(self: WorkspaceLock) -> WorkspaceLock:
        events.append("lock_enter")
        return orig_enter(self)

    def tracked_exit(self: WorkspaceLock, *args: object) -> None:
        events.append("lock_exit")
        orig_exit(self, None, None, None)

    orig_plan = backend_mod.plan
    plan_calls = 0

    def tracked_plan(
        base: Snapshot | StorageSession,
        operations: tuple[Operation, ...],
        *,
        repair_links: bool = True,
        include_ignored_glob: str | None = None,
    ) -> tuple[PendingTransaction, CommitCandidate]:
        nonlocal plan_calls
        plan_calls += 1
        events.append("plan")
        return orig_plan(
            base,
            operations,
            repair_links=repair_links,
            include_ignored_glob=include_ignored_glob,
        )

    monkeypatch.setattr(WorkspaceLock, "__enter__", tracked_enter)
    monkeypatch.setattr(WorkspaceLock, "__exit__", tracked_exit)
    monkeypatch.setattr(backend_mod, "plan", tracked_plan)

    backend = Backend(lambda: FileSystem(ws), store, lock)
    res = backend.prepare(_body_update(), preview=PreviewOptions(diff=DiffMode.FULL))
    assert plan_calls == 1
    assert events == ["lock_enter", "plan", "lock_exit"]
    assert res.replacements == 1
    assert res.diff_stats == "+1 -1 lines"
    assert not (ws / ".mdrefit").exists()

    # Zero-hit files filter rejects BEFORE registering a pending transaction.
    with pytest.raises(InputError) as filter_exc:
        backend.prepare(
            _body_update(),
            preview=PreviewOptions(
                diff=DiffMode.FILES, files=(VfsPath.parse("missing.md"),)
            ),
        )
    assert filter_exc.value.code is InputErrorCode.INVALID_OPERATION
    assert len(backend.list_records()) == 1

    # Undo on pending ID deletes row immediately with DISCARDED status and zero writes.
    discarded = backend.undo(res.edit_id)
    assert discarded.status is ApplyStatus.DISCARDED
    assert discarded.stats == FileChangeStats()
    assert _row_count(store.db_path, res.edit_id) == 0
    assert (ws / "doc.md").read_text(encoding="utf-8") == "# Guide\n\nalpha\n"

    # Failed prepare registers nothing.
    with pytest.raises(ConflictError) as conflict_info:
        backend.prepare(_body_update("nonexistent", "gamma"))
    assert conflict_info.value.reason is Reason.MISSING
    assert backend.list_records() == ()


def test_preview_transaction_never_resets_updated_at_and_renders_undo_preview(
    tmp_path: Path,
) -> None:
    """preview_transaction shows PREVIEW / UNDO_PREVIEW without advancing updated_at."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    now = [datetime(2026, 12, 1, 12, 0, tzinfo=UTC)]
    store = _make_store(ws, clock=lambda: now[0])
    backend = _make_backend(ws, store)

    res = backend.prepare(_body_update())
    created_updated = backend.list_records()[0].updated_at

    now[0] += timedelta(hours=3)
    re_prev = backend.preview_transaction(
        res.edit_id, preview=PreviewOptions(diff=DiffMode.FULL)
    )
    assert re_prev.mode is PreviewMode.PREVIEW
    assert "-alpha" in re_prev.diff
    assert "+beta" in re_prev.diff
    assert backend.list_records()[0].updated_at == created_updated

    backend.apply(res.edit_id)
    applied_updated = backend.list_records()[0].updated_at

    now[0] += timedelta(hours=3)
    undo_prev = backend.preview_transaction(
        res.edit_id, preview=PreviewOptions(diff=DiffMode.FULL)
    )
    assert undo_prev.mode is PreviewMode.UNDO_PREVIEW
    assert "-beta" in undo_prev.diff
    assert "+alpha" in undo_prev.diff
    assert backend.list_records()[0].updated_at == applied_updated


def test_s11_overlapping_edits_atomic_save_and_verified_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S11: overlapping edits survive atomic saves, retry with VERIFIED + zeroed stats, and undo independently."""
    ws = tmp_path / "ws"
    doc = ws / "guide.md"
    _write_text(doc, "# Guide\n\n## Installation\n\nUse SQLite with Python.\n")
    backend = _make_backend(ws, _make_store(ws))
    install = VfsPath.parse("guide.md/# Guide/## Installation")
    a = backend.prepare(
        Update(target=install, scope=UpdateScope.BODY, old="SQLite", new="PostgreSQL")
    )
    b = backend.prepare(
        Update(target=install, scope=UpdateScope.BODY, old="Python", new="Rust")
    )

    backend.apply(a.edit_id)
    replacement = ws / "guide.md.ext"
    _write_text(
        replacement,
        "# Guide\n\n## Installation\n\nUse PostgreSQL with Python.\n\nExtra note.\n",
    )
    os.replace(replacement, doc)
    backend.apply(b.edit_id)

    publish_calls = 0
    orig_publish = FileSystem.publish

    def tracked_publish(self: FileSystem, batch: FileBatch) -> PhysicalEvidence:
        nonlocal publish_calls
        publish_calls += 1
        return orig_publish(self, batch)

    monkeypatch.setattr(FileSystem, "publish", tracked_publish)
    retry_a = backend.apply(a.edit_id)
    retry_b = backend.apply(b.edit_id)
    assert publish_calls == 0
    assert retry_a.status is ApplyStatus.VERIFIED
    assert retry_a.stats == FileChangeStats()
    assert retry_b.status is ApplyStatus.VERIFIED
    assert retry_b.stats == FileChangeStats()

    assert backend.undo(a.edit_id).status is ApplyStatus.UNDONE
    assert backend.undo(b.edit_id).status is ApplyStatus.UNDONE
    assert (
        doc.read_text(encoding="utf-8")
        == "# Guide\n\n## Installation\n\nUse SQLite with Python.\n\nExtra note.\n"
    )
    assert publish_calls == 2


def test_v4a_patch_and_binary_blobs_cascade_and_compact_jsonb(tmp_path: Path) -> None:
    """V4A patch round-trips, binary removals store in payload_blobs with cascade, and committed JSONB is compact."""
    ws = tmp_path / "ws"
    doc = ws / "guide.md"
    binary_path = ws / "assets" / "logo.bin"
    binary = b"\x00\x01\xfe\xffPNG"
    _write_text(doc, "# Guide\n\n## Install\n\nOld.\n")
    binary_path.parent.mkdir(parents=True, exist_ok=True)
    binary_path.write_bytes(binary)
    store = _make_store(ws)
    backend = _make_backend(ws, store)

    ops = parse_v4a(VfsPath.parse("guide.md/# Guide/## Install"), "@@\n-Old.\n+New.\n")
    v4a = backend.prepare(*ops)
    backend.apply(v4a.edit_id)
    assert "New." in doc.read_text(encoding="utf-8")
    with closing(sqlite3.connect(store.db_path)) as conn:
        raw_json = str(
            conn.execute(
                "SELECT json(payload) FROM transactions WHERE edit_id = ?",
                (str(v4a.edit_id),),
            ).fetchone()[0]
        )
    assert "batch" not in json.loads(raw_json)
    backend.undo(v4a.edit_id)
    assert "Old." in doc.read_text(encoding="utf-8")

    rm = backend.prepare(Remove(target=VfsPath.parse("assets/logo.bin")))
    assert _blob_count(store.db_path, rm.edit_id) == 1
    backend.apply(rm.edit_id)
    assert not binary_path.exists()
    assert _blob_count(store.db_path, rm.edit_id) == 1
    backend.undo(rm.edit_id)
    assert binary_path.read_bytes() == binary
    assert _blob_count(store.db_path, rm.edit_id) == 0


def test_sqlite_round_trips_extract_relocation_folder_merge_and_unicode(
    tmp_path: Path,
) -> None:
    """SqliteTransactionStore round-trips structural, relocation, merge, special-dir, and non-ASCII edits."""
    ws = tmp_path / "ws"
    _write_text(ws / "guide.md", "# Café\n\n## Setup\n\nSteps — 日本語.\n")
    _write_text(ws / "index.md", "See [Setup](guide.md#setup).\n")
    _write_text(ws / "notes" / "a.md", "# A\n\nBody A.\n")
    _write_text(ws / "# notes" / "x.md", "# X\n\nBody X.\n")
    backend = _make_backend(ws, _make_store(ws))

    ext = backend.prepare(
        Move(
            source=VfsPath.parse("guide.md/# Café/## Setup"),
            destination=VfsDestination(VfsPath.parse("tutorials/setup.md")),
        )
    )
    backend.apply(ext.edit_id)
    assert (ws / "tutorials" / "setup.md").is_file()
    backend.undo(ext.edit_id)
    assert not (ws / "tutorials").exists()

    rel = backend.prepare(
        Move(
            source=VfsPath.parse("# notes/x.md"),
            destination=VfsDestination(VfsPath.parse("moved/x.md")),
        )
    )
    applied_rel = backend.apply(rel.edit_id)
    assert applied_rel.stats == FileChangeStats(moved=1)
    assert (ws / "moved" / "x.md").is_file()
    backend.undo(rel.edit_id)
    assert (ws / "# notes" / "x.md").is_file()

    # Folder merge & apply/undo
    mrg = backend.prepare(
        Move(
            source=VfsPath.parse("notes"),
            destination=VfsDestination(VfsPath.parse("guide.md/# Café")),
        )
    )
    backend.apply(mrg.edit_id)
    assert not (ws / "notes" / "a.md").exists()
    backend.undo(mrg.edit_id)
    assert (ws / "notes" / "a.md").is_file()


def test_schema_version_reset_and_fail_closed_when_busy(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """PRAGMA user_version mismatch resets non-busy DBs with warning and fails closed if busy=1 exists."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    db = tmp_path / "state.db"
    store = _make_store(ws, db_path=db)
    backend = _make_backend(ws, store)
    first = backend.prepare(_body_update())

    with closing(sqlite3.connect(db)) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
        conn.commit()
    with caplog.at_level(logging.WARNING):
        reopened = _make_store(ws, db_path=db)
    assert reopened.list_records() == ()
    assert any("mismatch" in rec.message for rec in caplog.records)

    # Busy row blocks schema reset with StorageError(STORE_ERROR) naming state.db.
    second = _make_backend(ws, reopened).prepare(_body_update())
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET busy = 1 WHERE edit_id = ?", (str(second.edit_id),)
        )
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        conn.commit()
    with pytest.raises(StorageError, match=r"state\.db") as err:
        _make_store(ws, db_path=db)
    assert err.value.code is StorageErrorCode.STORE_ERROR
    del first


def test_corrupt_jsonb_payload_raises_store_error(tmp_path: Path) -> None:
    """Tampered or unknown-field JSONB rows fail closed with StorageError(STORE_ERROR)."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    store = _make_store(ws)
    res = _make_backend(ws, store).prepare(_body_update())
    with closing(sqlite3.connect(store.db_path)) as conn:
        raw = json.loads(
            conn.execute(
                "SELECT json(payload) FROM transactions WHERE edit_id = ?",
                (str(res.edit_id),),
            ).fetchone()[0]
        )
        raw["unexpected_field"] = 1
        conn.execute(
            "UPDATE transactions SET payload = jsonb(?) WHERE edit_id = ?",
            (json.dumps(raw), str(res.edit_id)),
        )
        conn.commit()
    with pytest.raises(StorageError) as err:
        store.require(res.edit_id)
    assert err.value.code is StorageErrorCode.STORE_ERROR


def test_ttl_pure_reads_opportunistic_sweep_and_gc_guards(tmp_path: Path) -> None:
    """require/get_if_present are pure reads; sweep_expired enforces negative/all+busy guards and locks busy cleanup."""
    ws = tmp_path / "ws"
    other = tmp_path / "other"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    _write_text(other / "doc.md", "# Guide\n\nalpha\n")
    now = [datetime(2026, 12, 1, 12, 0, tzinfo=UTC)]
    store = _make_store(ws, clock=lambda: now[0])
    backend = _make_backend(ws, store)
    old = backend.prepare(_body_update())

    now[0] += timedelta(days=2)
    # Pure read treats expired row as expired/absent WITHOUT deleting it from SQLite.
    with pytest.raises(TransactionError) as exp_err:
        store.require(old.edit_id)
    assert exp_err.value.code is TransactionCode.EDIT_EXPIRED
    assert store.get_if_present(old.edit_id) is None
    assert _row_count(store.db_path, old.edit_id) == 1

    # Registering a new edit opportunistically sweeps expired non-busy rows in the active workspace only.
    _make_backend(other, _make_store(other, clock=lambda: now[0])).prepare(
        _body_update()
    )
    fresh = backend.prepare(_body_update())
    assert _row_count(store.db_path, old.edit_id) == 0
    assert len(backend.list_records(all_workspaces=True)) == 2

    # Validation guards on sweep_expired.
    with pytest.raises(InputError) as neg_err:
        backend.sweep_expired(older_than=timedelta(seconds=-1))
    assert neg_err.value.code is InputErrorCode.INVALID_OPERATION
    with pytest.raises(InputError) as combo_err:
        backend.sweep_expired(include_busy=True, all_workspaces=True)
    assert combo_err.value.code is InputErrorCode.INVALID_OPERATION

    # Mark fresh busy=1 -> exempt from normal sweep, cleared by single-workspace include_busy=True + compact=True.
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute(
            "UPDATE transactions SET busy = 1 WHERE edit_id = ?", (str(fresh.edit_id),)
        )
        conn.commit()
    assert backend.sweep_expired(older_than=timedelta(0), include_busy=False) == 0
    assert backend.sweep_expired(include_busy=True, compact=True) == 1
    assert _row_count(store.db_path, fresh.edit_id) == 0


def test_publication_guard_clears_busy_pre_publish_and_retains_post_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verified non-destructive failures clear busy=0; post-mark_published failures retain busy=1."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    raw_store = _make_store(ws)
    first = _make_backend(ws, raw_store).prepare(_body_update())

    def fail_publish(_self: FileSystem, _batch: FileBatch) -> PhysicalEvidence:
        raise CommitError("rolled back cleanly")

    monkeypatch.setattr(FileSystem, "publish", fail_publish)
    with pytest.raises(CommitError):
        _make_backend(ws, raw_store).apply(first.edit_id)
    assert raw_store.list_records()[0].busy is False

    # Post-mark_published failure leaves busy=1 persisted.
    monkeypatch.undo()
    second = _make_backend(ws, raw_store).prepare(_body_update())

    def fail_complete(_phase: str) -> None:
        raise RuntimeError("sqlite down after publish")

    delegating = _DelegatingStore(raw_store, on_complete=fail_complete)
    with pytest.raises(TransactionError) as rec_err:
        _make_backend(ws, delegating).apply(second.edit_id)
    assert rec_err.value.code is TransactionCode.MANUAL_RECOVERY
    summary = raw_store.list_records()[0]
    assert summary.edit_id == second.edit_id
    assert summary.busy is True
    assert summary.status is TransactionStatus.PENDING


def test_defer_sigint_delivers_interrupt_after_block() -> None:
    """defer_sigint captures SIGINT on the main thread and raises KeyboardInterrupt on exit."""
    completed: list[str] = []

    def _run_deferred() -> None:
        with defer_sigint():
            signal.raise_signal(signal.SIGINT)
            completed.append("finished")

    with pytest.raises(KeyboardInterrupt):
        _run_deferred()
    assert completed == ["finished"]


def test_workspace_roots_precedence_and_explicit_ignored_dir_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WorkspaceRoots honors precedence and FileSystem auto-opts-in non-empty ignored root dirs."""
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.delenv("MCP_WORKSPACE_ROOT", raising=False)
    info = Backend.resolve_workspace_info(
        WorkspaceRoots(
            explicit=str(ws),
            explicit_source="argument",
            require_absolute=True,
        )
    )
    assert info.root == str(ws.resolve())
    assert info.source == "argument"

    with pytest.raises(StorageError):
        Backend.resolve_workspace_info(
            WorkspaceRoots(explicit="relative/path", require_absolute=True)
        )

    uri = ws.resolve().as_uri()
    if os.name == "nt":
        uri = uri.replace(":", "%3A", 1).replace("file%3A///", "file:///")
    client_info = Backend.resolve_workspace_info(
        WorkspaceRoots(client=uri, client_source="client")
    )
    assert client_info.root == str(ws.resolve())
    assert client_info.source == "client"

    # Explicit non-empty .gitignore'd directory auto-opts in while honoring deeper .gitignore.
    _write_text(ws / ".gitignore", "drafts/\n")
    _write_text(ws / "drafts" / "keep.md", "# Keep\n")
    _write_text(ws / "drafts" / ".gitignore", "secret.md\n")
    _write_text(ws / "drafts" / "secret.md", "# Secret\n")
    fs = FileSystem(ws)
    root_children = [e.path.as_posix() for e in fs.list_children(VfsPath())]
    assert "drafts" not in root_children
    drafts_children = [
        e.path.as_posix() for e in fs.list_children(VfsPath.parse("drafts"))
    ]
    assert "drafts/keep.md" in drafts_children
    assert "drafts/secret.md" not in drafts_children


def test_backend_import_keeps_heavy_dependencies_lazy() -> None:
    """Importing mdrefit.backend leaves heavy optional/parser dependencies unloaded."""
    script = (
        "import sys; import mdrefit.backend; "
        "loaded = [m for m in ('markdown_it', 'ruamel', 'purejq', 'rich', 'cyclopts', 'fastmcp') "
        "if any(k == m or k.startswith(m + '.') for k in sys.modules)]; "
        "assert not loaded, loaded"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_phase9_store_codec_and_workspace_regressions(tmp_path: Path) -> None:
    """Cover QR-F03, TR-F13, QR-F08/TR-F05/DRIFT-01, QR-F16/TR-F06, TR-F07, TR-F08, QR-F17."""
    from mdrefit.persistence.codec import (
        _Decoder,  # pyright: ignore[reportPrivateUsage]
        _expect_rel_path,  # pyright: ignore[reportPrivateUsage]
    )
    from mdrefit.storage.workspace import IgnoreCache, resolve_path

    # QR-F03: sweep_expired(include_busy=True, older_than=None) on ttl=None preserves non-busy rows.
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    now = [datetime(2026, 12, 1, 12, 0, tzinfo=UTC)]
    db = tmp_path / "state" / "no_ttl.db"
    no_ttl_store = _make_store(ws, db_path=db, clock=lambda: now[0], ttl=None)
    be = _make_backend(ws, no_ttl_store)
    kept = be.prepare(_body_update())
    busy_res = be.prepare(
        Update(
            target=VfsPath.parse("doc.md/# Guide"),
            scope=UpdateScope.HEADING,
            old="Guide",
            new="Manual",
        )
    )
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET busy = 1 WHERE edit_id = ?",
            (str(busy_res.edit_id),),
        )
        conn.commit()
    assert no_ttl_store.sweep_expired(include_busy=True, older_than=None) == 1
    assert _row_count(db, kept.edit_id) == 1
    assert _row_count(db, busy_res.edit_id) == 0

    # TR-F13: sweep_expired(older_than=timedelta(0)) sweeps rows created at the exact same instant.
    assert no_ttl_store.sweep_expired(older_than=timedelta(0)) == 1
    assert _row_count(db, kept.edit_id) == 0

    # QR-F08 / TR-F05 / AL-DRIFT-01: codec rejects unsafe paths, invalid VfsPath, neg digest, bad tag.
    for bad_path in ("/etc/passwd", "a\x00b", "CON", "foo."):
        with pytest.raises(StorageError) as path_err:
            _expect_rel_path(bad_path, "test")
        assert path_err.value.code is StorageErrorCode.STORE_ERROR

    decoder = _Decoder([], [])
    with pytest.raises(StorageError) as vfs_err:
        decoder.vfs([["..", 2]])
    assert vfs_err.value.code is StorageErrorCode.STORE_ERROR
    with pytest.raises(StorageError) as dig_err:
        decoder.digest({"s": -1, "h": "0" * 64})
    assert dig_err.value.code is StorageErrorCode.STORE_ERROR
    with pytest.raises(StorageError) as tag_err:
        decoder._decode_revision_value({"t": "bogus"})  # pyright: ignore[reportPrivateUsage]
    assert tag_err.value.code is StorageErrorCode.STORE_ERROR

    # QR-F16 / TR-F06 / AL-DRIFT-04: _reset_schema fails closed on non-empty unrecognized table.
    legacy_db = tmp_path / "state" / "legacy.db"
    legacy_db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(legacy_db)) as conn:
        conn.execute(
            "CREATE TABLE transactions (edit_id TEXT PRIMARY KEY, is_busy INT)"
        )
        conn.execute("INSERT INTO transactions VALUES ('0123abcd', 1)")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
        conn.commit()
    with pytest.raises(StorageError) as reset_err:
        _make_store(ws, db_path=legacy_db)
    assert reset_err.value.code is StorageErrorCode.STORE_ERROR

    # TR-F07: publication helpers wrap sqlite3.Error into StorageError(STORE_ERROR).
    drop_db = tmp_path / "state" / "drop.db"
    drop_store = _make_store(ws, db_path=drop_db)
    dropped = _make_backend(ws, drop_store).prepare(_body_update())
    with closing(sqlite3.connect(drop_db)) as conn:
        conn.execute("DROP TABLE transactions")
        conn.commit()
    with pytest.raises(StorageError) as pub_err:
        drop_store._finish_undo(dropped.edit_id)  # pyright: ignore[reportPrivateUsage]
    assert pub_err.value.code is StorageErrorCode.STORE_ERROR

    # TR-F08: resolve_path reports PATH_OUTSIDE_WORKSPACE for .. traversal.
    with pytest.raises(StorageError) as out_err:
        resolve_path(ws.resolve(), "../outside.md")
    assert out_err.value.code is StorageErrorCode.PATH_OUTSIDE_WORKSPACE

    # QR-F17: malformed .gitignore raises IO_ERROR (not INVALID_WORKSPACE).
    bad_ign_ws = tmp_path / "bad_ign"
    _write_text(bad_ign_ws / ".gitignore", "trailing\\\n")
    with pytest.raises(StorageError) as ign_err:
        IgnoreCache(bad_ign_ws.resolve()).is_ignored(Path("a.md"), is_dir=False)
    assert ign_err.value.code is StorageErrorCode.IO_ERROR


def test_failed_pre_publish_apply_preserves_updated_at(tmp_path: Path) -> None:
    """TR-F22: failed pre-publish apply restores original updated_at without extending TTL."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    db = tmp_path / "state" / "ttl.db"
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    store = SqliteTransactionStore(ws, db_path=db, clock=lambda: now)
    backend = _make_backend(ws, store)
    prepared = backend.prepare(_body_update())
    before_row = store.list_records(workspace_root=store.workspace_root)[0]

    # Advance clock and cause pre-publish FILE_CHANGED conflict.
    now = now + timedelta(hours=6)
    _write_text(ws / "doc.md", "# Guide\n\nExternal change\n")
    with pytest.raises(TransactionError) as err:
        backend.apply(prepared.edit_id)
    assert err.value.code is TransactionCode.FILE_CHANGED

    after_row = store.list_records(workspace_root=store.workspace_root)[0]
    assert after_row.updated_at == before_row.updated_at
    assert not after_row.busy


def test_normalize_client_root_accepts_uppercase_file_scheme(tmp_path: Path) -> None:
    """F01: _normalize_client_root accepts uppercase FILE:// URIs."""
    from mdrefit.storage.workspace import _normalize_client_root  # pyright: ignore[reportPrivateUsage]

    uri = tmp_path.resolve().as_uri()
    upper = "FILE://" + uri[len("file://") :]
    assert _normalize_client_root(upper) == tmp_path.resolve()


def test_update_context_counts_toward_undo_payload_limit() -> None:
    """F15: UpdateContext before/after bytes count toward MAX_UNDO_PAYLOAD_BYTES."""
    from mdrefit.domain.changes import ChangeSet
    from mdrefit.domain.intents import Update, UpdateContext, UpdateScope
    from mdrefit.engine import _check_undo_payload_size  # pyright: ignore[reportPrivateUsage]
    from mdrefit.errors import MAX_UNDO_PAYLOAD_BYTES

    huge = "x" * (MAX_UNDO_PAYLOAD_BYTES + 1)
    with pytest.raises(StorageError) as err:
        _check_undo_payload_size(
            ChangeSet(write_set=()),
            (
                Update(
                    target=VfsPath.parse("doc.md/# Guide"),
                    scope=UpdateScope.BODY,
                    old="alpha",
                    new="beta",
                    context=UpdateContext(before=huge),
                ),
            ),
        )
    assert err.value.code is StorageErrorCode.FILE_TOO_LARGE


def test_store_register_fails_immediately_on_non_pk_integrity_error(
    tmp_path: Path,
) -> None:
    """F16: Non-PK IntegrityError raises STORE_ERROR instead of retrying 16 times."""
    import sqlite3
    from contextlib import closing

    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    db = tmp_path / "state" / "integrity.db"
    calls = 0

    def counting_id() -> EditId:
        nonlocal calls
        calls += 1
        return EditId(f"{calls:08x}")

    store = SqliteTransactionStore(ws, db_path=db, id_generator=counting_id)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "CREATE TRIGGER reject_insert BEFORE INSERT ON transactions "
            "BEGIN SELECT RAISE(ABORT, 'custom constraint'); END;"
        )
        conn.commit()
    backend = _make_backend(ws, store)
    with pytest.raises(StorageError, match="Failed to persist transaction"):
        backend.prepare(_body_update())
    assert calls == 1


def test_payload_blobs_cascade_deleted_on_discard_and_undo(tmp_path: Path) -> None:
    """F38: Binary payload_blobs rows are deleted via ON DELETE CASCADE on discard and undo."""
    import sqlite3
    from contextlib import closing

    from mdrefit.domain.intents import Remove

    ws = tmp_path / "ws"
    ws.mkdir()
    blob_path = ws / "asset.bin"
    blob_path.write_bytes(b"\x00\x01\x02binary")
    db = tmp_path / "state" / "blobs.db"
    store = SqliteTransactionStore(ws, db_path=db)
    backend = _make_backend(ws, store)

    # Pending discard deletes blob row.
    pending_discard = backend.prepare(Remove(target=VfsPath.parse("asset.bin")))
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM payload_blobs").fetchone() == (1,)
    backend.undo(pending_discard.edit_id)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM payload_blobs").fetchone() == (0,)

    # Committed undo deletes blob row.
    pending_apply = backend.prepare(Remove(target=VfsPath.parse("asset.bin")))
    backend.apply(pending_apply.edit_id)
    assert not blob_path.exists()
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM payload_blobs").fetchone() == (1,)
    backend.undo(pending_apply.edit_id)
    assert blob_path.read_bytes() == b"\x00\x01\x02binary"
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM payload_blobs").fetchone() == (0,)


def test_store_ttl_none_compact_corrupt_metadata_and_guard_errors(
    tmp_path: Path,
) -> None:
    """Exercise ttl=None, VACUUM compaction, corrupt SQLite columns, and publication guard edges."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    db = tmp_path / "state" / "edges.db"
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    store = SqliteTransactionStore(ws, db_path=db, clock=lambda: now, ttl=None)
    backend = _make_backend(ws, store)
    prepared = backend.prepare(_body_update())

    # ttl=None keeps records alive indefinitely and compact=True still compacts cleanly.
    now = now + timedelta(days=365)
    assert store.sweep_expired(workspace_root=store.workspace_root, compact=True) == 0
    assert store.get_if_present(prepared.edit_id) is not None

    # publication() errors on absent ID and busy=1 ID.
    with (
        pytest.raises(TransactionError) as missing_pub,
        store.publication(EditId("deadbeef")),
    ):
        pass
    assert missing_pub.value.code is TransactionCode.EDIT_EXPIRED

    # Exiting publication() after mark_published() without finishing raises MANUAL_RECOVERY.
    with (
        pytest.raises(TransactionError) as unfin_pub,
        store.publication(prepared.edit_id) as guard,
    ):
        guard.mark_published()
    assert unfin_pub.value.code is TransactionCode.MANUAL_RECOVERY

    # Subsequent publication() on the busy=1 row raises MANUAL_RECOVERY.
    with (
        pytest.raises(TransactionError) as busy_pub,
        store.publication(prepared.edit_id),
    ):
        pass
    assert busy_pub.value.code is TransactionCode.MANUAL_RECOVERY

    # Clear busy row and test expired publication(), double-finish guard, and lost row.
    assert (
        store.sweep_expired(
            workspace_root=store.workspace_root, include_busy=True, compact=True
        )
        == 1
    )

    ttl_store = SqliteTransactionStore(
        ws, db_path=db, clock=lambda: now, ttl=timedelta(hours=1)
    )
    ttl_backend = _make_backend(ws, ttl_store)
    exp_tx = ttl_backend.prepare(_body_update())
    now = now + timedelta(hours=2)
    with (
        pytest.raises(TransactionError) as exp_pub,
        ttl_store.publication(exp_tx.edit_id),
    ):
        pass
    assert exp_pub.value.code is TransactionCode.EDIT_EXPIRED

    # Calling complete_undo / complete_commit twice on the same guard raises RuntimeError.
    from mdrefit.storage.filesystem import PhysicalEvidence

    fresh_tx = ttl_backend.prepare(_body_update())
    fresh_rec = ttl_store.require(fresh_tx.edit_id)
    with ttl_store.publication(fresh_tx.edit_id) as guard:
        guard.complete_undo()
        with pytest.raises(RuntimeError, match="already completed"):
            guard.complete_undo()
        with pytest.raises(RuntimeError, match="already completed"):
            guard.complete_commit(
                CommittedTransaction(
                    operations=fresh_rec.operations,
                    effects=fresh_rec.effects,
                    evidence=PhysicalEvidence(),
                )
            )

    # Corrupt timestamp and uncertain_paths JSON raise STORE_ERROR.
    corrupt_tx = ttl_backend.prepare(_body_update())
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET updated_at = 'not-a-timestamp' WHERE edit_id = ?",
            (str(corrupt_tx.edit_id),),
        )
        conn.commit()
    with pytest.raises(StorageError) as ts_err:
        ttl_store.list_records(workspace_root=ttl_store.workspace_root)
    assert ts_err.value.code is StorageErrorCode.STORE_ERROR

    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET updated_at = ?, uncertain_paths = '{bad' WHERE edit_id = ?",
            (now.isoformat(), str(corrupt_tx.edit_id)),
        )
        conn.commit()
    with pytest.raises(StorageError) as json_err:
        ttl_store.list_records(workspace_root=ttl_store.workspace_root)
    assert json_err.value.code is StorageErrorCode.STORE_ERROR

    for bad_uncertain in ('{"not": "list"}', "[123]"):
        with closing(sqlite3.connect(db)) as conn:
            conn.execute(
                "UPDATE transactions SET uncertain_paths = ? WHERE edit_id = ?",
                (bad_uncertain, str(corrupt_tx.edit_id)),
            )
            conn.commit()
        with pytest.raises(StorageError) as list_err:
            ttl_store.list_records(workspace_root=ttl_store.workspace_root)
        assert list_err.value.code is StorageErrorCode.STORE_ERROR


def test_store_lost_row_on_finish_commit_and_undo(tmp_path: Path) -> None:
    """Deleting a transaction row mid-publication raises STORE_ERROR on commit or undo."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    db = tmp_path / "state" / "lost.db"
    store = SqliteTransactionStore(ws, db_path=db)
    backend = _make_backend(ws, store)
    prepared = backend.prepare(_body_update())
    record = store.require(prepared.edit_id)
    assert isinstance(record, PendingTransaction)

    from mdrefit.storage.filesystem import PhysicalEvidence

    with store.publication(prepared.edit_id) as guard:
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("DELETE FROM transactions")
            conn.commit()
        with pytest.raises(StorageError) as undo_err:
            guard.complete_undo()
    assert undo_err.value.code is StorageErrorCode.STORE_ERROR

    tx2 = backend.prepare(_body_update())
    committed_payload = CommittedTransaction(
        operations=record.operations,
        effects=record.effects,
        evidence=PhysicalEvidence(),
    )
    with store.publication(tx2.edit_id) as guard:
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("DELETE FROM transactions")
            conn.commit()
        with pytest.raises(StorageError) as commit_err:
            guard.complete_commit(committed_payload)
    assert commit_err.value.code is StorageErrorCode.STORE_ERROR


def test_codec_decode_rejects_corrupt_payloads(tmp_path: Path) -> None:
    """decode_record strictly rejects malformed JSON, wrong types, unsafe paths, and bad indices."""
    from mdrefit.persistence.codec import decode_record, encode_record

    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    db = tmp_path / "state" / "codec.db"
    store = SqliteTransactionStore(ws, db_path=db)
    backend = _make_backend(ws, store)
    prepared = backend.prepare(_body_update())
    record = store.require(prepared.edit_id)
    assert isinstance(record, PendingTransaction)
    valid_json, valid_blobs = encode_record(record)
    base_obj = json.loads(valid_json)

    for raw in ("{bad", "[]"):
        with pytest.raises(StorageError) as err:
            decode_record(raw, valid_blobs)
        assert err.value.code is StorageErrorCode.STORE_ERROR

    mutations: list[dict[str, object]] = []
    for key, val in (
        ("k", "unknown"),
        ("ig", "../bad"),
        ("rl", "yes"),
        ("src", "not-a-list"),
    ):
        copy = json.loads(valid_json)
        copy[key] = val
        mutations.append(copy)

    # Bad operation tag / Insert content / VfsPathPart / unsafe physical segment.
    bad_op = json.loads(valid_json)
    bad_op["ops"] = [{"t": "bogus"}]
    mutations.append(bad_op)

    bad_ins_type = json.loads(valid_json)
    bad_ins_type["ops"] = [{"t": "insert", "c": "raw", "d": {"p": [], "b": None}}]
    mutations.append(bad_ins_type)

    bad_ins_len = json.loads(valid_json)
    bad_ins_len["ops"] = [
        {"t": "insert", "c": {"s": "a", "p": []}, "d": {"p": [], "b": None}}
    ]
    mutations.append(bad_ins_len)

    bad_part = json.loads(valid_json)
    bad_part["ops"] = [{"t": "remove", "p": [["only-one"]]}]
    mutations.append(bad_part)

    bad_unsafe_seg = json.loads(valid_json)
    bad_unsafe_seg["ops"] = [{"t": "remove", "p": [["..", None]]}]
    mutations.append(bad_unsafe_seg)

    bad_part_name = json.loads(valid_json)
    bad_part_name["ops"] = [{"t": "remove", "p": [["", None]]}]
    mutations.append(bad_part_name)

    bad_scope = json.loads(valid_json)
    bad_scope["ops"][0]["sc"] = "INVALID_SCOPE"
    mutations.append(bad_scope)

    bad_op_target_type = json.loads(valid_json)
    bad_op_target_type["ops"][0]["n"] = 123
    mutations.append(bad_op_target_type)

    # Bad source_idx, bad Span length, and bad Change tag.
    assert base_obj["src"]
    bad_src_idx = json.loads(valid_json)
    bad_src_idx["eff"]["w"][0]["t"] = "unknown_change"
    mutations.append(bad_src_idx)

    # Bad ReviewFingerprint pair length and bad source_idx.
    bad_fp = json.loads(valid_json)
    bad_fp["fp"]["ri"] = [["only-one"]]
    mutations.append(bad_fp)

    bad_src_type = json.loads(valid_json)
    bad_src_type["fp"]["md"] = "not-a-list"
    mutations.append(bad_src_type)

    for mutated in mutations:
        with pytest.raises(StorageError) as err:
            decode_record(json.dumps(mutated), valid_blobs)
        assert err.value.code is StorageErrorCode.STORE_ERROR

    # Out-of-range blob index on binary Remove payload.
    bin_file = ws / "asset.bin"
    bin_file.write_bytes(b"\x01\x02")
    rm_tx = backend.prepare(Remove(target=VfsPath.parse("asset.bin")))
    rm_rec = store.require(rm_tx.edit_id)
    assert isinstance(rm_rec, PendingTransaction)
    rm_json, _rm_blobs = encode_record(rm_rec)
    with pytest.raises(StorageError) as blob_err:
        decode_record(rm_json, [])
    assert blob_err.value.code is StorageErrorCode.STORE_ERROR


def test_workspace_guards_gitignore_inheritance_and_file_limits(
    tmp_path: Path,
) -> None:
    """Exercise root/NUL/client_roots guards, parent .gitignore inheritance, and size/dir errors."""
    from mdrefit.errors import MAX_FILE_BYTES
    from mdrefit.storage.workspace import (
        IgnoreCache,
        resolve_workspace_detail,
        resolve_workspace_root,
    )

    # Filesystem root is rejected.
    with pytest.raises(StorageError) as root_err:
        resolve_workspace_root(explicit=tmp_path.anchor)
    assert root_err.value.code is StorageErrorCode.INVALID_WORKSPACE

    # NUL byte in workspace path is rejected.
    with pytest.raises(StorageError) as nul_err:
        resolve_workspace_root(explicit="bad\x00path")
    assert nul_err.value.code is StorageErrorCode.INVALID_WORKSPACE

    # Relative client root is rejected.
    with pytest.raises(StorageError) as rel_err:
        resolve_workspace_root(client_roots=("relative/path",))
    assert rel_err.value.code is StorageErrorCode.INVALID_WORKSPACE

    # client_cwd fallback when cwd matches one of client_roots.
    ws = tmp_path / "client_ws"
    ws.mkdir()
    resolved, source = resolve_workspace_detail(
        client_roots=(str(ws),), client_source="client_cwd", cwd=ws
    )
    assert resolved == ws.resolve()
    assert source == "client_cwd"

    # Nested workspace inherits parent .gitignore rules and detects parent-ignored root.
    parent = tmp_path / "repo"
    nested = parent / "ignored_sub" / "nested"
    nested.mkdir(parents=True)
    _write_text(parent / ".gitignore", "ignored_sub/\n*.log\n")
    _write_text(nested / "app.log", "log")
    cache = IgnoreCache(nested.resolve())
    assert cache.is_ignored(Path("app.log"), is_dir=False) is True

    # Oversized file (> 5 MiB) and directory read raise StorageError.
    real_ws = tmp_path / "limits_ws"
    (real_ws / "sub").mkdir(parents=True)
    big_file = real_ws / "huge.bin"
    big_file.write_bytes(b"a" * (MAX_FILE_BYTES + 1))
    fs = FileSystem(real_ws)
    with pytest.raises(StorageError) as big_err:
        fs.read_bytes(VfsPath.parse("huge.bin"))
    assert big_err.value.code is StorageErrorCode.FILE_TOO_LARGE
    with pytest.raises(ValueError, match="Cannot read directory"):
        fs.read_text(VfsPath.parse("sub"))
