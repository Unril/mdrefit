"""End-to-end Backend lifecycle, workspace root resolution, and layering tests."""

import errno
import json
import os
import signal
import sqlite3
import subprocess
import sys
from contextlib import AbstractContextManager, closing
from datetime import UTC, datetime, timedelta
from itertools import permutations
from pathlib import Path, PurePosixPath
from threading import Thread
from types import TracebackType
from typing import Literal
from unittest.mock import patch

import pytest

import mdrefit.backend as backend_mod
from mdrefit.backend import (
    ApplyStatus,
    Backend,
    EditId,
    FileChangeStats,
    PreviewMode,
    TransactionStatus,
    resolve_cli_workspace,
)
from mdrefit.common import EditRef
from mdrefit.domain.intents import (
    Insert,
    Move,
    Operation,
    Remove,
    Step,
    Update,
    UpdateScope,
)
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.domain.v4a import parse_v4a
from mdrefit.domain.workspace import ListingOptions
from mdrefit.engine import (
    CommitCandidate,
    PendingTransaction,
)
from mdrefit.errors import (
    InputErrorCode,
    Reason,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from mdrefit.persistence import PublicationGuard
from mdrefit.persistence import store as history_mod
from mdrefit.storage import fs_staging
from mdrefit.storage.batch import (
    FileBatch,
    PhysicalEvidence,
    RestoredPublicationError,
)
from mdrefit.storage.filesystem import FileSystem, Snapshot
from mdrefit.storage.locks import WorkspaceLock, try_workspace_lock
from mdrefit.storage.roots import canonical_workspace_key
from mdrefit.storage.signals import defer_sigint
from tests.assertions import (
    raises_conflict,
    raises_input,
    raises_storage,
    raises_transaction,
    snapshot_tree,
)
from tests.backend.support import inspect_edit, prepare

from .pub_helpers import fail_revision_assembly, patch_uncertain_creation
from .store_helpers import blob_count as _blob_count
from .store_helpers import body_update as _body_update
from .store_helpers import build_backend
from .store_helpers import build_store as _make_store
from .store_helpers import write_text as _write_text
from .support import lock_file_path, move_file


@pytest.mark.parametrize(
    "bad_id",
    ["", "abc", "0001", "ABCD1234", "zzzzzzzz", "../00000001"],
    ids=["empty", "short", "four-hex", "uppercase", "non-hex", "path-traversal"],
)
def test_malformed_full_ids_raise_invalid_operation(bad_id: str) -> None:
    with raises_input(InputErrorCode.INVALID_OPERATION):
        EditId(bad_id)


@pytest.mark.parametrize("method", ["apply", "undo", "query"])
def test_wrong_workspace_id_raises_edit_expired(tmp_path: Path, method: str) -> None:
    """Valid 8-hex IDs from another workspace raise EDIT_EXPIRED."""
    ws_a = tmp_path / "a"
    ws_b = tmp_path / "b"
    _write_text(ws_a / "doc.md", "# Guide\n\nalpha\n")
    _write_text(ws_b / "doc.md", "# Guide\n\nalpha\n")
    backend_a = build_backend(ws_a, _make_store(ws_a, ids=["deadbeef"]))
    backend_b = build_backend(ws_b, _make_store(ws_b))
    created = prepare(backend_a, _body_update())
    with raises_transaction(TransactionCode.EDIT_EXPIRED):
        if method == "query":
            inspect_edit(backend_b, created.edit_id)
        else:
            getattr(backend_b, method)(created.edit_id)


@pytest.mark.parametrize("text", ["", "a", "-01", "-x", "abc\n", "-1\n", "abc11111\n"])
def test_invalid_reference_cannot_undo_the_only_edit(tmp_path: Path, text: str) -> None:
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    backend = build_backend(ws, _make_store(ws, ids=["abc11111"]))
    edit = prepare(backend, _body_update())
    with raises_input(InputErrorCode.INVALID_OPERATION):
        backend.undo(EditRef(text))
    assert backend.list_records()[0].status is TransactionStatus.PENDING
    assert inspect_edit(backend, edit.edit_id).edit_id == edit.edit_id


def test_only_full_references_bypass_history_lookup() -> None:
    assert isinstance(EditRef.parse("abc11111"), EditId)
    with raises_input(InputErrorCode.INVALID_OPERATION):
        EditRef("-0")
    for short in ("abc", "-1"):
        assert not isinstance(EditRef.parse(short), EditId)
        assert not EditId.is_valid(short)
        with raises_input(InputErrorCode.INVALID_OPERATION):
            EditId.parse(short)


def test_explicit_resolution_checks_full_id_membership() -> None:
    edit_id = EditId("abc11111")
    assert edit_id.resolve([edit_id]) == edit_id
    with raises_transaction(TransactionCode.EDIT_EXPIRED):
        edit_id.resolve([])


def test_short_reference_is_resolved_inside_the_workspace_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    store = _make_store(ws, ids=["abc11111", "abc22222"])
    backend = build_backend(ws, store)
    first = prepare(backend, _body_update())
    second = prepare(backend, _body_update())

    original_list = store.list_records
    list_calls: list[str | None] = []

    def list_while_locked(
        *, workspace_root: str | None = None
    ) -> tuple[backend_mod.TransactionSummary, ...]:
        with (
            raises_transaction(TransactionCode.WORKSPACE_BUSY),
            WorkspaceLock(ws, timeout=0),
        ):
            pytest.fail("Reference resolution ran outside the workspace lock")
        list_calls.append(workspace_root)
        return original_list(workspace_root=workspace_root)

    monkeypatch.setattr(store, "list_records", list_while_locked)
    assert backend.undo(EditRef("deadbeef")).status is ApplyStatus.NOOP
    assert list_calls == []
    with raises_transaction(TransactionCode.EDIT_EXPIRED):
        backend.undo(EditRef.parse("-" + "9" * 5_000))
    assert list_calls == [store.workspace_root]
    list_calls.clear()
    assert inspect_edit(backend, EditRef.parse("-2")).edit_id == first.edit_id
    assert list_calls == [store.workspace_root]
    with raises_conflict(Reason.AMBIGUOUS, match=r"abc22222.*abc11111"):
        backend.apply(EditRef.parse("abc"))
    assert backend.undo(EditRef.parse("abc2")).edit_id == second.edit_id
    assert (ws / "doc.md").read_bytes() == b"# Guide\n\nalpha\n"


@pytest.mark.parametrize("ref", ["-1", "-5", "fff"])
@pytest.mark.parametrize("action", ["query", "apply", "undo"])
def test_missing_short_reference_expires(tmp_path: Path, ref: str, action: str) -> None:
    backend = build_backend(tmp_path, _make_store(tmp_path, ids=["abc11111"]))
    if ref != "-1":
        _write_text(tmp_path / "doc.md", "# Guide\n\nalpha\n")
        prepare(backend, _body_update())
    parsed = EditRef.parse(ref)
    with raises_transaction(TransactionCode.EDIT_EXPIRED):
        if action == "query":
            inspect_edit(backend, parsed)
        elif action == "apply":
            backend.apply(parsed)
        else:
            backend.undo(parsed)


@pytest.mark.parametrize("undo", [False, True], ids=["apply", "undo"])
def test_preflight_io_failure_allows_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, undo: bool
) -> None:
    doc = tmp_path / "doc.md"
    _write_text(doc, "# Guide\n\nalpha\n")
    backend = build_backend(tmp_path, _make_store(tmp_path))
    edit_id = prepare(backend, _body_update()).edit_id
    if undo:
        backend.apply(edit_id)
    original = doc.read_bytes()
    action = backend.undo if undo else backend.apply

    def denied(*_args: object) -> None:
        raise PermissionError("preflight")

    with monkeypatch.context() as patch:
        patch.setattr("mdrefit.storage.publication.verify_guards", denied)
        with raises_storage(StorageErrorCode.IO_ERROR):
            action(edit_id)
    assert doc.read_bytes() == original
    expected = ApplyStatus.UNDONE if undo else ApplyStatus.APPLIED
    assert action(edit_id).status is expected


def test_sqlite_failure_after_publication_blocks_replay(tmp_path: Path) -> None:
    doc = tmp_path / "doc.md"
    _write_text(doc, "# Guide\n\nalpha\n")
    store = _make_store(tmp_path)
    backend = build_backend(tmp_path, store)
    edit_id = prepare(backend, _body_update()).edit_id
    db = store.db_path
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "CREATE TRIGGER fail_commit_update BEFORE UPDATE OF status ON transactions "
            "WHEN NEW.status = 'committed' "
            "BEGIN SELECT RAISE(ABORT, 'Simulated post-publish SQLite failure.'); END;"
        )
        conn.commit()
    with raises_transaction(TransactionCode.EDIT_INCOMPLETE):
        backend.apply(edit_id)
    assert doc.read_bytes() == b"# Guide\n\nbeta\n"
    assert not (tmp_path / ".mdrefit").exists()
    reopened = build_backend(tmp_path, _make_store(tmp_path))
    (row,) = reopened.list_records()
    assert row.edit_id == edit_id
    assert row.busy
    assert row.status is TransactionStatus.PENDING
    for action in (reopened.apply, reopened.undo):
        with raises_transaction(TransactionCode.EDIT_INCOMPLETE):
            action(edit_id)


def test_reoccupied_directory_after_removal_blocks_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "archive"
    directory.mkdir()
    backend = build_backend(tmp_path, _make_store(tmp_path))
    edit_id = prepare(backend, Remove(target=VfsPath.parse("archive"))).edit_id
    rmdir = Path.rmdir

    def reoccupy(path: Path) -> None:
        rmdir(path)
        if path == directory:
            path.mkdir()
            (path / "foreign.md").write_bytes(b"external")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rmdir", reoccupy)
        with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as failed:
            backend.apply(edit_id)
    assert failed.value.uncertain_paths == ("archive",)
    assert (directory / "foreign.md").read_bytes() == b"external"
    (row,) = _make_store(tmp_path).list_records()
    assert row.busy
    assert row.status is TransactionStatus.PENDING
    assert row.uncertain_paths == ("archive",)


@pytest.mark.parametrize(
    "target", ["archive", "archive/doc.md"], ids=["explicit", "implicit"]
)
def test_unverified_directory_creation_during_undo_blocks_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    directory = tmp_path / "archive"
    directory.mkdir()
    if target == "archive/doc.md":
        (directory / "doc.md").write_bytes(b"restore")
    backend = build_backend(tmp_path, _make_store(tmp_path))
    edit_id = prepare(backend, Remove(target=VfsPath.parse(target))).edit_id
    backend.apply(edit_id)
    if target == "archive/doc.md":
        directory.rmdir()
    lstat = Path.lstat

    def fail_identity(path: Path) -> os.stat_result:
        if path == directory and path.exists():
            monkeypatch.setattr(Path, "lstat", lstat)
            raise PermissionError("cannot read created directory identity")
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", fail_identity)
    with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as failed:
        backend.undo(edit_id)
    assert failed.value.uncertain_paths == ("archive",)
    assert directory.is_dir()
    (row,) = _make_store(tmp_path).list_records()
    assert row.busy
    assert row.status is TransactionStatus.COMMITTED
    assert row.uncertain_paths == ("archive",)


def test_created_directory_replaced_by_file_requires_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "archive"
    directory.mkdir()
    backend = build_backend(tmp_path, _make_store(tmp_path))
    edit_id = prepare(backend, Remove(target=VfsPath.parse("archive"))).edit_id
    backend.apply(edit_id)
    mkdir = Path.mkdir

    def replace_created(
        path: Path, mode: int = 0o777, *, parents: bool = False, exist_ok: bool = False
    ) -> None:
        mkdir(path, mode, parents=parents, exist_ok=exist_ok)
        if path == directory:
            path.rmdir()
            path.write_bytes(b"external")

    monkeypatch.setattr(Path, "mkdir", replace_created)
    with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as failed:
        backend.undo(edit_id)
    assert failed.value.uncertain_paths == ("archive",)
    assert directory.read_bytes() == b"external"


def test_uncertain_publication_paths_survive_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_text(tmp_path / "doc.md", "# Guide\n\nalpha\n")
    backend = build_backend(tmp_path, _make_store(tmp_path))
    edit_id = prepare(backend, _body_update()).edit_id

    def uncertain_publish(_self: FileSystem, _batch: FileBatch) -> PhysicalEvidence:
        raise TransactionError(
            TransactionCode.EDIT_INCOMPLETE,
            "Inspect doc.md.",
            uncertain_paths=("doc.md",),
        )

    with monkeypatch.context() as patch:
        patch.setattr(FileSystem, "publish", uncertain_publish)
        with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as failed:
            backend.apply(edit_id)
    assert failed.value.uncertain_paths == ("doc.md",)
    reopened = build_backend(tmp_path, _make_store(tmp_path))
    (row,) = reopened.list_records()
    assert row.busy
    assert row.uncertain_paths == ("doc.md",)
    with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as blocked:
        reopened.apply(edit_id)
    assert blocked.value.uncertain_paths == ("doc.md",)


@pytest.mark.parametrize(
    ("failure", "expected_bytes"),
    [
        pytest.param("fstat-denied", b"", id="fstat-denied"),
        pytest.param(
            "write-denied-lseek-failed", b"# ", id="write-denied-lseek-failed"
        ),
    ],
)
def test_uncertain_creation_blocks_replay_and_preserves_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: Literal["fstat-denied", "write-denied-lseek-failed"],
    expected_bytes: bytes,
) -> None:
    """Post-creation descriptor or offset failures return EDIT_INCOMPLETE and block replay."""
    ws = (tmp_path / "ws").resolve()
    ws.mkdir()
    db = tmp_path / "state.db"
    target = ws / "new.md"
    backend = build_backend(ws, _make_store(ws, db_path=db))
    edit_id = prepare(
        backend,
        Insert(content="# New\n", destination=VfsDestination.parse("new.md")),
    ).edit_id

    with monkeypatch.context() as patch:
        patch_uncertain_creation(patch, target, failure)
        with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as failed:
            backend.apply(edit_id)

    assert failed.value.uncertain_paths == ("new.md",)
    assert target.read_bytes() == expected_bytes
    reopened = build_backend(ws, _make_store(ws, db_path=db))
    (row,) = reopened.list_records()
    assert row.busy
    assert row.uncertain_paths == ("new.md",)
    with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as blocked:
        reopened.apply(edit_id)
    assert blocked.value.uncertain_paths == ("new.md",)


def test_hard_link_created_before_eperm_and_replaced_blocks_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hard link proven created before EPERM blocks replay even if later replaced."""
    ws = (tmp_path / "ws").resolve()
    ws.mkdir()
    db = tmp_path / "state.db"
    target = ws / "new.md"
    backend = build_backend(ws, _make_store(ws, db_path=db))
    edit_id = prepare(
        backend,
        Insert(content="# New\n", destination=VfsDestination.parse("new.md")),
    ).edit_id
    real_link = os.link
    real_lstat = fs_staging.lstat_rename_endpoint
    replaced = False

    def link_then_eperm(
        src: str | os.PathLike[str], dst: str | os.PathLike[str]
    ) -> None:
        if Path(dst) == target:
            real_link(src, dst)
            raise PermissionError(errno.EPERM, "access denied after link")
        real_link(src, dst)

    def lstat_then_replace(path: Path) -> os.stat_result | None:
        nonlocal replaced
        info = real_lstat(path)
        if path == target and info is not None and not replaced:
            replaced = True
            foreign = ws / ".foreign.tmp"
            foreign.write_bytes(b"foreign\n")
            foreign.replace(target)
        return info

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", link_then_eperm)
        patch.setattr(fs_staging, "lstat_rename_endpoint", lstat_then_replace)
        with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as failed:
            backend.apply(edit_id)

    assert replaced
    assert failed.value.uncertain_paths == ("new.md",)
    assert target.read_bytes() == b"foreign\n"
    reopened = build_backend(ws, _make_store(ws, db_path=db))
    (row,) = reopened.list_records()
    assert row.busy
    assert row.uncertain_paths == ("new.md",)
    with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as blocked:
        reopened.apply(edit_id)
    assert blocked.value.uncertain_paths == ("new.md",)


def test_saved_review_counts_files_only_when_selected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_text(tmp_path / "doc.md", "# Guide\n\nalpha\n")
    backend = build_backend(tmp_path, _make_store(tmp_path))
    edit = prepare(backend, _body_update())
    counts = FileBatch.file_change_counts
    calls = 0

    def count_files(batch: FileBatch) -> FileChangeStats:
        nonlocal calls
        calls += 1
        return counts(batch)

    monkeypatch.setattr(FileBatch, "file_change_counts", count_files)
    assert inspect_edit(backend, edit.edit_id).items == edit.items
    identity = inspect_edit(
        backend, edit.edit_id, select=".edit_id, (describe | .fields.stats)"
    )
    assert identity.items == (str(edit.edit_id), "stats")
    assert calls == 0

    selected = inspect_edit(
        backend, edit.edit_id, select=".stats.modified, .stats.modified"
    )
    assert selected.items == (1, 1)
    assert calls == 1


def test_oversized_review_can_be_requeried_without_preparing_again(
    tmp_path: Path,
) -> None:
    _write_text(tmp_path / "doc.md", "# Guide\n\nalpha\n")
    store = _make_store(tmp_path)
    backend = build_backend(tmp_path, store)
    steps = (Step(operation=_body_update()),)
    with raises_input(InputErrorCode.INVALID_QUERY) as failure:
        backend.prepare(steps, query=backend_mod.VfsQuery(max_page_bytes=8))
    (saved,) = store.list_records()
    assert saved.edit_id in str(failure.value)
    assert backend.query(
        saved.edit_id, query=backend_mod.VfsQuery(select=".changes[].path")
    ).items == ("doc.md",)


@pytest.mark.parametrize(
    "query",
    [
        backend_mod.VfsQuery(no_ignore=True),
        backend_mod.VfsQuery(exclude=("docs/**",)),
    ],
    ids=["no_ignore", "exclude"],
)
def test_prepare_rejects_traversal_query_options_before_locking(
    tmp_path: Path, query: backend_mod.VfsQuery
) -> None:
    """Backend.prepare rejects no_ignore and exclude before entering the workspace lock."""
    _write_text(tmp_path / "doc.md", "# Guide\n\nalpha\n")
    store = _make_store(tmp_path)
    lock_entered = False

    class _FailIfEnteredLock:
        def __enter__(self) -> None:
            nonlocal lock_entered
            lock_entered = True
            raise AssertionError("workspace lock must not be entered")

        def __exit__(self, *_exc: object) -> None:
            return None

    backend = backend_mod.Backend(
        lambda: FileSystem(tmp_path), store, _FailIfEnteredLock()
    )
    with raises_input(InputErrorCode.INVALID_QUERY, match="no_ignore or exclude"):
        backend.prepare((Step(operation=_body_update()),), query=query)
    assert not lock_entered
    assert store.list_records() == ()


def test_prepare_preserves_storage_error_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Backend.prepare retains StorageError.path when re-wrapping query_review errors."""
    ws = tmp_path / "ws"
    _write_text(ws / "a.md", "# A\n\nOld.\n")
    backend = build_backend(ws, _make_store(ws))

    def fail_review(*_args: object, **_kwargs: object) -> object:
        raise StorageError(StorageErrorCode.FILE_TOO_LARGE, "too big", path="a.md")

    monkeypatch.setattr(backend_mod, "query_review", fail_review)

    with raises_storage(StorageErrorCode.FILE_TOO_LARGE, match="a\\.md") as exc_info:
        prepare(
            backend,
            Update(
                target=VfsPath.parse("a.md"),
                scope=UpdateScope.PROSE,
                old="Old.",
                new="New.",
            ),
        )

    assert exc_info.value.path == "a.md"


def test_prepare_validates_before_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preparation plans once under the lock and saves only a valid preview."""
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

    def tracked_exit(
        self: WorkspaceLock,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        events.append("lock_exit")
        orig_exit(self, exc_type, exc_val, exc_tb)

    orig_plan = backend_mod.plan
    plan_calls = 0

    def tracked_plan(
        base: Snapshot | FileSystem,
        steps: tuple[Step, ...],
    ) -> (
        tuple[PendingTransaction, CommitCandidate, tuple[str, ...]]
        | backend_mod.NoopResult
    ):
        nonlocal plan_calls
        plan_calls += 1
        events.append("plan")
        return orig_plan(base, steps)

    monkeypatch.setattr(WorkspaceLock, "__enter__", tracked_enter)
    monkeypatch.setattr(WorkspaceLock, "__exit__", tracked_exit)
    monkeypatch.setattr(backend_mod, "plan", tracked_plan)

    backend = Backend(lambda: FileSystem(ws), store, lock)
    res = prepare(backend, _body_update(), select=".changes[].diff")
    assert plan_calls == 1
    assert events == ["lock_enter", "plan", "lock_exit"]
    assert res.replacements == 1
    assert res.diff_stats == "+1 -1"
    assert not (ws / ".mdrefit").exists()

    with raises_conflict(Reason.MISSING):
        backend.query(
            res.edit_id, path=VfsPath.parse("missing.md"), query=backend_mod.VfsQuery()
        )
    assert len(backend.list_records()) == 1

    with raises_conflict(Reason.MISSING):
        prepare(backend, _body_update("nonexistent", "gamma"))
    assert [row.edit_id for row in backend.list_records()] == [res.edit_id]


@pytest.mark.parametrize("committed", [False, True])
def test_undo_retry_and_reapply_after_restart(tmp_path: Path, committed: bool) -> None:
    doc = tmp_path / "doc.md"
    _write_text(doc, "# Guide\n\nalpha\n")
    backend = Backend.for_workspace(tmp_path)
    first = prepare(backend, _body_update())
    backend.apply(first.edit_id)
    second = prepare(backend, _body_update("beta", "gamma"))
    latest = EditRef.parse("-1")
    if committed:
        backend.apply(latest)
        records = backend.list_records()
        with raises_transaction(TransactionCode.UNDO_FILE_CHANGED):
            backend.undo(first.edit_id)
        assert doc.read_bytes() == b"# Guide\n\ngamma\n"
        assert backend.list_records() == records
    undone = backend.undo(latest)
    assert undone.status is ApplyStatus.UNDONE
    assert undone.stats == FileChangeStats(modified=int(committed))

    restarted = Backend.for_workspace(tmp_path)
    retry = restarted.undo(latest)
    assert retry.edit_id == second.edit_id
    assert retry.status is ApplyStatus.NOOP
    assert doc.read_bytes() == b"# Guide\n\nbeta\n"
    assert [(row.edit_id, row.status) for row in restarted.list_records()] == [
        (second.edit_id, TransactionStatus.UNDONE),
        (first.edit_id, TransactionStatus.COMMITTED),
    ]
    assert inspect_edit(restarted, latest).mode is PreviewMode.PREVIEW
    assert restarted.apply(second.edit_id).status is ApplyStatus.APPLIED
    assert doc.read_bytes() == b"# Guide\n\ngamma\n"


def test_status_distinguishes_interruption_from_active_publication(
    tmp_path: Path,
) -> None:
    _write_text(tmp_path / "doc.md", "# Guide\n\nalpha\n")
    store = _make_store(tmp_path)
    backend = build_backend(tmp_path, store)
    edit = prepare(backend, _body_update())
    saw_active = False
    with (
        raises_transaction(TransactionCode.EDIT_INCOMPLETE),
        WorkspaceLock(tmp_path),
        store.publication(edit.edit_id) as guard,
    ):
        (active,) = backend.list_records()
        assert active.busy
        assert not active.incomplete
        saw_active = True
        guard.mark_published()
    assert saw_active
    (interrupted,) = backend.list_records(all_workspaces=True)
    assert interrupted.busy
    assert interrupted.incomplete
    assert interrupted.status is TransactionStatus.PENDING
    with raises_transaction(TransactionCode.EDIT_INCOMPLETE):
        backend.undo(EditRef.parse("-1"))


@pytest.mark.parametrize("reclaimed", [False, True])
@pytest.mark.parametrize(
    "before_load", [True, False], ids=["before-load", "before-guard"]
)
def test_collection_during_undo_never_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    reclaimed: bool,
    before_load: bool,
) -> None:
    ws = tmp_path / "ws"
    doc = ws / "doc.md"
    _write_text(doc, "# Guide\n\nalpha\n")
    store = _make_store(ws)
    backend = build_backend(ws, store)
    edit = prepare(backend, _body_update())
    backend.apply(edit.edit_id)
    publication = store.publication

    def collect(edit_id: EditId) -> None:
        assert store.sweep_expired(older_than=timedelta(0)) == 1
        if reclaimed:
            other = tmp_path / "other"
            _write_text(other / "doc.md", "# Guide\n\nalpha\n")
            foreign = build_backend(other, _make_store(other, ids=[str(edit_id)]))
            assert prepare(foreign, _body_update()).edit_id == edit_id

    if before_load:
        begin = store.begin_undo

        def collect_after_metadata(edit_id: EditId) -> TransactionStatus | None:
            prior = begin(edit_id)
            collect(edit_id)
            return prior

        monkeypatch.setattr(store, "begin_undo", collect_after_metadata)
    else:

        def collect_before_guard(
            edit_id: EditId,
        ) -> AbstractContextManager[PublicationGuard]:
            collect(edit_id)
            return publication(edit_id)

        monkeypatch.setattr(store, "publication", collect_before_guard)
    if reclaimed:
        with raises_transaction(TransactionCode.EDIT_EXPIRED):
            backend.undo(edit.edit_id)
    else:
        assert backend.undo(edit.edit_id).status is ApplyStatus.NOOP
    assert doc.read_bytes() == b"# Guide\n\nbeta\n"


def test_undone_review_cannot_expand_to_new_matches(tmp_path: Path) -> None:
    doc = tmp_path / "doc.md"
    _write_text(doc, "# Guide\n\nalpha\n")
    backend = Backend.for_workspace(tmp_path)
    edit = prepare(backend, _body_update())
    backend.apply(edit.edit_id)
    backend.undo(edit.edit_id)
    _write_text(doc, "# Guide\n\nalpha alpha\n")
    with raises_transaction(TransactionCode.FILE_CHANGED):
        backend.apply(edit.edit_id)
    assert doc.read_bytes() == b"# Guide\n\nalpha alpha\n"
    assert backend.list_records()[0].status is TransactionStatus.UNDONE


def test_query_never_resets_updated_at_and_renders_undo_preview(
    tmp_path: Path,
) -> None:
    """query shows PREVIEW / UNDO_PREVIEW without advancing updated_at."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    now = [datetime(2026, 12, 1, 12, 0, tzinfo=UTC)]
    store = _make_store(ws, clock=lambda: now[0])
    backend = build_backend(ws, store)

    res = prepare(backend, _body_update())
    created_updated = backend.list_records()[0].updated_at

    now[0] += timedelta(hours=3)
    re_prev = inspect_edit(backend, res.edit_id, select=".diff")
    assert re_prev.mode is PreviewMode.PREVIEW
    assert "-alpha" in str(re_prev.items)
    assert "+beta" in str(re_prev.items)
    assert backend.list_records()[0].updated_at == created_updated

    backend.apply(res.edit_id)
    applied_updated = backend.list_records()[0].updated_at

    now[0] += timedelta(hours=3)
    undo_prev = inspect_edit(backend, res.edit_id, select=".diff")
    assert undo_prev.mode is PreviewMode.UNDO_PREVIEW
    assert "-beta" in str(undo_prev.items)
    assert "+alpha" in str(undo_prev.items)
    assert backend.list_records()[0].updated_at == applied_updated


@pytest.mark.parametrize(
    "undo_order", list(permutations(("heading", "prose", "insert")))
)
def test_atlas_undo_in_any_order_after_restart(
    atlas_dir: Path, undo_order: tuple[str, ...]
) -> None:
    """Reopen persisted edits and preserve every other edit, including repaired links."""
    original = snapshot_tree(atlas_dir)
    operations: dict[str, Operation] = {
        "heading": Update(
            target=VfsPath.parse("docs/setup.md/# Setup/## Install"),
            scope=UpdateScope.HEADING,
            old="Install",
            new="Installation",
        ),
        "prose": Update(
            target=VfsPath.parse("README.md"),
            scope=UpdateScope.PROSE,
            old="connected notes",
            new="linked documents",
        ),
        "insert": Insert(
            destination=VfsDestination.parse("drafts/plan.md"), content="# Plan\n"
        ),
    }
    active: dict[str, EditId] = {}

    def check_workspace() -> None:
        expected = original.copy()
        if "heading" in active:
            expected["docs/setup.md"] = expected["docs/setup.md"].replace(
                b"## Install\n", b"## Installation\n"
            )
            for path in ("README.md", "docs/guide.md"):
                expected[path] = expected[path].replace(
                    b"setup.md#install", b"setup.md#installation"
                )
        if "prose" in active:
            expected["README.md"] = expected["README.md"].replace(
                b"connected notes", b"linked documents"
            )
        if "insert" in active:
            expected["drafts/plan.md"] = b"# Plan\n"
        assert snapshot_tree(atlas_dir) == expected
        assert (atlas_dir / "drafts").exists() == ("insert" in active)

    for name, operation in operations.items():
        edit_id = prepare(Backend.for_workspace(atlas_dir), operation).edit_id
        result = Backend.for_workspace(atlas_dir).apply(edit_id)
        assert result.status is ApplyStatus.APPLIED
        active[name] = edit_id
        check_workspace()

    for name in undo_order:
        result = Backend.for_workspace(atlas_dir).undo(active.pop(name))
        assert result.status is ApplyStatus.UNDONE
        check_workspace()


def test_s11_overlapping_edits_atomic_save_and_verified_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S11: overlapping edits survive atomic saves, retry with VERIFIED + zeroed stats, and undo independently."""
    ws = tmp_path / "ws"
    doc = ws / "guide.md"
    _write_text(doc, "# Guide\n\n## Installation\n\nUse SQLite with Python.\n")
    backend = build_backend(ws, _make_store(ws))
    install = VfsPath.parse("guide.md/# Guide/## Installation")
    a = prepare(
        backend,
        Update(target=install, scope=UpdateScope.BODY, old="SQLite", new="PostgreSQL"),
    )
    b = prepare(
        backend,
        Update(target=install, scope=UpdateScope.BODY, old="Python", new="Rust"),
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


def test_stale_second_hunk_leaves_patch_pending_and_first_hunk_unwritten(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    guide = ws / "guide.md"
    _write_text(
        guide, "# Guide\n\n## Installation\n\nInstall using pip.\nRun python app.py.\n"
    )
    backend = build_backend(ws, _make_store(ws))
    patch = "@@\n-Install using pip.\n+Install using uv.\n@@\n-Run python app.py.\n+Run uv run app.py.\n"
    target = VfsPath.parse("guide.md/# Guide/## Installation")
    edit = prepare(backend, parse_v4a(target, patch))
    external = guide.read_bytes().replace(b"Run python app.py.", b"Run python demo.py.")
    guide.write_bytes(external)

    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.MISSING):
        backend.apply(edit.edit_id)
    assert guide.read_bytes() == external
    assert backend.list_records()[0].status is TransactionStatus.PENDING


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
    backend = build_backend(ws, store)

    patch = parse_v4a(
        VfsPath.parse("guide.md/# Guide/## Install"), "@@\n-Old.\n+New.\n"
    )
    v4a = prepare(backend, patch)
    backend.apply(v4a.edit_id)
    assert doc.read_text(encoding="utf-8") == "# Guide\n\n## Install\n\nNew.\n"
    with closing(sqlite3.connect(store.db_path)) as conn:
        raw_json = str(
            conn.execute(
                "SELECT json(payload) FROM transactions WHERE edit_id = ?",
                (str(v4a.edit_id),),
            ).fetchone()[0]
        )
    payload = json.loads(raw_json)
    assert set(payload) == {"k", "tx", "sources"}
    assert set(payload["tx"]) == {
        "steps",
        "evidence",
        "stats",
        "diff_stats",
        "mixed_originals",
        "normalized_copies",
    }
    assert payload["tx"]["mixed_originals"] == []
    (reviewed,) = payload["tx"]["steps"]
    assert set(reviewed) == {"step", "effects", "fingerprint"}
    backend.undo(v4a.edit_id)
    assert doc.read_text(encoding="utf-8") == "# Guide\n\n## Install\n\nOld.\n"

    rm = prepare(backend, Remove(target=VfsPath.parse("assets/logo.bin")))
    assert _blob_count(store.db_path, rm.edit_id) == 1
    backend.apply(rm.edit_id)
    assert not binary_path.exists()
    assert _blob_count(store.db_path, rm.edit_id) == 1
    backend.undo(rm.edit_id)
    assert binary_path.read_bytes() == binary
    assert _blob_count(store.db_path, rm.edit_id) == 1
    backend.apply(rm.edit_id)
    assert not binary_path.exists()
    backend.sweep_expired(older_than=timedelta(0))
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
    backend = build_backend(ws, _make_store(ws))

    ext = prepare(
        backend,
        Move(
            source=VfsPath.parse("guide.md/# Café/## Setup"),
            destination=VfsDestination.parse("tutorials/setup.md"),
        ),
    )
    extracted = backend.apply(ext.edit_id)
    assert extracted.edit_id == ext.edit_id
    assert extracted.stats.added == 1
    assert (ws / "tutorials" / "setup.md").is_file()
    restored = backend.undo(ext.edit_id)
    assert restored.edit_id == ext.edit_id
    assert restored.stats.deleted == 1
    assert not (ws / "tutorials").exists()

    rel = prepare(
        backend,
        Move(
            source=VfsPath.parse("# notes/x.md"),
            destination=VfsDestination.parse("moved/x.md"),
        ),
    )
    applied_rel = backend.apply(rel.edit_id)
    assert applied_rel.stats == FileChangeStats(moved=1)
    assert (ws / "moved" / "x.md").is_file()
    backend.undo(rel.edit_id)
    assert (ws / "# notes" / "x.md").is_file()

    # Folder merge & apply/undo
    mrg = prepare(
        backend,
        Move(
            source=VfsPath.parse("notes"),
            destination=VfsDestination.parse("guide.md/# Café"),
        ),
    )
    backend.apply(mrg.edit_id)
    assert not (ws / "notes" / "a.md").exists()
    backend.undo(mrg.edit_id)
    assert (ws / "notes" / "a.md").is_file()


def test_undo_reports_cleanup_failure_after_restoring_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    _write_text(ws / "guide.md", "# Guide\n")
    backend = build_backend(ws, _make_store(ws))
    edit = prepare(
        backend,
        Move(
            source=VfsPath.parse("guide.md"),
            destination=VfsDestination.parse("archive/guide.md"),
        ),
    )
    backend.apply(edit.edit_id)

    def deny_cleanup(path: Path) -> None:
        assert path == ws / "archive"
        raise PermissionError("directory in use")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rmdir", deny_cleanup)
        result = backend.undo(edit.edit_id)
    assert (ws / "guide.md").read_bytes() == b"# Guide\n"
    assert (ws / "archive").is_dir()
    assert any("archive" in warning for warning in result.warnings)


def test_remove_ignored_child_requires_explicit_opt_in_across_sessions(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    child = ws / "archive" / "notes.tmp"
    _write_text(ws / ".gitignore", "*.tmp\n")
    _write_text(child, "keep me\n")
    backend = build_backend(ws, _make_store(ws))
    remove = Remove(target=VfsPath.parse("archive"))
    with raises_conflict(Reason.CONSTRAINT):
        prepare(backend, remove)
    assert child.read_bytes() == b"keep me\n"

    edit = prepare(backend, remove, include_ignored_glob="archive/*.tmp")
    build_backend(ws, _make_store(ws)).apply(edit.edit_id)
    assert not child.parent.exists()
    build_backend(ws, _make_store(ws)).undo(edit.edit_id)
    assert child.read_bytes() == b"keep me\n"


def test_split_repairs_mutual_links_and_undo_rejects_an_edited_receiver(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    guide = ws / "guide.md"
    _write_text(
        guide, "# Guide\n\nIntro.\n\n## One\n\n[Two](#two)\n\n## Two\n\n[One](#one)\n"
    )
    backend = build_backend(ws, _make_store(ws))
    moves = (
        Move(
            source=VfsPath.parse(f"guide.md/# Guide/## {title}"),
            destination=VfsDestination(VfsPath.parse(f"out/{title.lower()}.md")),
        )
        for title in ("One", "Two")
    )
    edit = prepare(backend, *moves)
    backend.apply(edit.edit_id)
    one, two = ws / "out/one.md", ws / "out/two.md"
    assert b"[Two](two.md#two)" in one.read_bytes()
    assert b"[One](one.md#one)" in two.read_bytes()
    two.write_bytes(two.read_bytes().replace(b"[One]", b"See [One]"))
    before = (guide.read_bytes(), one.read_bytes(), two.read_bytes())

    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED, reason=Reason.MODIFIED):
        backend.undo(edit.edit_id)
    assert (guide.read_bytes(), one.read_bytes(), two.read_bytes()) == before
    assert backend.list_records()[0].status is TransactionStatus.COMMITTED


def test_case_only_rename_preserves_bytes_and_spelling_through_undo(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    _write_text(ws / "guide.md", "# Guide\n")
    backend = build_backend(ws, _make_store(ws))
    move = move_file(PurePosixPath("guide.md"), PurePosixPath("GUIDE.md"))
    remove = Remove(target=move.destination.path)
    assert isinstance(
        backend.prepare((Step(operation=remove),)), backend_mod.NoopResult
    )
    edit = prepare(backend, move)
    backend.apply(edit.edit_id)
    assert [path.name for path in ws.iterdir()] == ["GUIDE.md"]
    assert backend.apply(edit.edit_id).status is ApplyStatus.VERIFIED
    backend.undo(edit.edit_id)
    assert [path.name for path in ws.iterdir()] == ["guide.md"]
    assert (ws / "guide.md").read_bytes() == b"# Guide\n"


def test_copy_to_another_spelling_requires_a_distinct_destination(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    _write_text(ws / "guide.md", "# Original\n")
    backend = build_backend(ws, _make_store(ws))
    copy = Insert(
        content=VfsPath.parse("guide.md"),
        destination=VfsDestination.parse("GUIDE.md"),
    )
    if (ws / "GUIDE.md").exists():
        with raises_conflict(Reason.OCCUPIED):
            prepare(backend, copy)
        assert not backend.list_records()
    else:
        edit = prepare(backend, copy)
        backend.apply(edit.edit_id)
        assert (ws / "GUIDE.md").read_bytes() == b"# Original\n"
        assert not (ws / "GUIDE.md").samefile(ws / "guide.md")
    assert (ws / "guide.md").read_bytes() == b"# Original\n"


def test_directory_move_rejects_unreviewed_links_on_apply_and_undo(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    _write_text(ws / "docs/tutorials/guide.md", "# Guide\n")
    backend = build_backend(ws, _make_store(ws))
    move = move_file(PurePosixPath("docs/tutorials"), PurePosixPath("learning"))
    pending = prepare(backend, move)
    index = ws / "index.md"
    _write_text(index, "[Guide](docs/tutorials/guide.md)\n")
    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.MODIFIED):
        backend.apply(pending.edit_id)
    assert index.read_bytes() == b"[Guide](docs/tutorials/guide.md)\n"
    assert (ws / "docs/tutorials/guide.md").is_file()
    assert not (ws / "learning").exists()

    reviewed = prepare(backend, move)
    backend.apply(reviewed.edit_id)
    assert index.read_bytes() == b"[Guide](learning/guide.md)\n"
    late = ws / "late.md"
    _write_text(late, "[New](learning/guide.md)\n")
    before = (index.read_bytes(), late.read_bytes())
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED, reason=Reason.MODIFIED):
        inspect_edit(backend, reviewed.edit_id)
    assert (index.read_bytes(), late.read_bytes()) == before
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED, reason=Reason.MODIFIED):
        backend.undo(reviewed.edit_id)
    assert (index.read_bytes(), late.read_bytes()) == before
    assert (ws / "learning/guide.md").is_file()
    assert not (ws / "docs/tutorials").exists()


def test_folder_merge_undo_rejects_later_insert_in_appended_section(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    _write_text(ws / "notes/a.md", "# A\n")
    _write_text(ws / "notes/b.md", "# B\n")
    handbook = ws / "handbook.md"
    _write_text(handbook, "")
    backend = build_backend(ws, _make_store(ws))
    merge = prepare(
        backend, move_file(PurePosixPath("notes"), PurePosixPath("handbook.md"))
    )
    backend.apply(merge.edit_id)
    faq = prepare(
        backend,
        Insert(
            destination=VfsDestination.parse("handbook.md/# A"),
            content="## FAQ\n\nRead this first.\n",
        ),
    )
    backend.apply(faq.edit_id)
    before = handbook.read_bytes()
    assert b"## FAQ" in before

    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED, reason=Reason.MODIFIED):
        backend.undo(merge.edit_id)
    assert handbook.read_bytes() == before
    assert not (ws / "notes/a.md").exists()
    assert not (ws / "notes/b.md").exists()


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


def test_cli_workspace_argument_overrides_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MCP_WORKSPACE_ROOT", str(tmp_path))
    assert resolve_cli_workspace("ws").root == ws.resolve()


def test_explicit_ignored_dir_opt_in_preserves_nested_rules(tmp_path: Path) -> None:
    ws = tmp_path

    _write_text(ws / ".gitignore", "drafts/\n")
    _write_text(ws / "drafts" / "keep.md", "# Keep\n")
    _write_text(ws / "drafts" / ".gitignore", "secret.md\n")
    _write_text(ws / "drafts" / "secret.md", "# Secret\n")
    fs = FileSystem(ws)
    root_children = [e.path.as_posix() for e in fs.workspace.list_children(VfsPath())]
    assert "drafts" not in root_children
    drafts = VfsPath.parse("drafts")
    drafts_children = [
        e.path.as_posix()
        for e in fs.workspace.list_children(drafts, ListingOptions(opt_in=drafts))
    ]
    assert "drafts/keep.md" in drafts_children
    assert "drafts/secret.md" not in drafts_children


def test_backend_import_keeps_heavy_dependencies_lazy() -> None:
    """Listing YAML and TOML documents and their headings needs no metadata decoders."""
    script = r"""
import sys
from pathlib import PurePosixPath

import mdrefit.backend
from mdrefit.query import VfsQuery, query_vfs
from mdrefit.storage.filesystem import FileSystem, Snapshot

lazy = {"ruamel", "tomlkit", "purejq", "rich", "cyclopts", "fastmcp", "markdown_it"}

def assert_unloaded():
    loaded = lazy & sys.modules.keys()
    assert not loaded, loaded

assert_unloaded()
fs = FileSystem(Snapshot({
    PurePosixPath("a.md"): b"---\nkey: value\n---\n# A\n",
    PurePosixPath("b.md"): b'+++\nkey = "value"\n+++\n# B\n',
}))
assert len(query_vfs(fs.workspace).items) == 2
assert_unloaded()
lazy.remove("purejq")
assert query_vfs(fs.workspace, VfsQuery(select="traverse_fs | documents | .path")).items == ("a.md", "b.md")
assert_unloaded()
lazy.remove("markdown_it")
assert query_vfs(fs.workspace, VfsQuery(select="traverse | sections | .title")).items == ("A", "B")
assert_unloaded()
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_update_context_counts_toward_undo_payload_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UpdateContext before/after bytes count toward MAX_UNDO_PAYLOAD_BYTES via public plan()."""
    from mdrefit.domain.intents import UpdateContext
    from tests.backend.support import plan

    monkeypatch.setattr("mdrefit.common.MAX_UNDO_PAYLOAD_BYTES", 600)
    before_ctx = "a" * 64
    after_ctx = "b" * 16
    base = Snapshot(
        {
            PurePosixPath(
                f"doc{i}.md"
            ): f"# Doc\n\nid-{i} {before_ctx}alpha{after_ctx}\n".encode()
            for i in range(3)
        }
    )

    ops_without_ctx = tuple(
        Update(
            target=VfsPath.parse(f"doc{i}.md"),
            scope=UpdateScope.PROSE,
            old="alpha",
            new="beta",
        )
        for i in range(3)
    )
    plan(base, ops_without_ctx)

    ops_with_ctx = tuple(
        Update(
            target=VfsPath.parse(f"doc{i}.md"),
            scope=UpdateScope.PROSE,
            old="alpha",
            new="beta",
            context=UpdateContext(before=before_ctx, after=after_ctx),
        )
        for i in range(3)
    )
    with raises_storage(StorageErrorCode.FILE_TOO_LARGE):
        plan(base, ops_with_ctx)


def test_workspace_root_translates_resolve_value_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise_nul(_self: Path, strict: bool = False) -> Path:
        del strict
        raise ValueError("embedded null character in path")

    monkeypatch.setattr(Path, "resolve", _raise_nul)
    with raises_storage(StorageErrorCode.INVALID_WORKSPACE):
        resolve_cli_workspace(str(tmp_path))


def test_undo_on_surviving_crlf_file_converted_to_lf_preserves_lf(
    tmp_path: Path,
) -> None:
    """Undo on a surviving CRLF file externally converted to LF preserves LF."""
    crlf_file = tmp_path / "note.md"
    crlf_file.write_bytes(b"# Title\r\nhello world\r\n")
    backend = Backend.for_workspace(tmp_path)
    preview = prepare(
        backend,
        Update(
            target=VfsPath.parse("note.md"),
            scope=UpdateScope.PROSE,
            old="hello",
            new="hi",
        ),
    )
    backend.apply(preview.edit_id)
    assert crlf_file.read_bytes() == b"# Title\r\nhi world\r\n"
    crlf_file.write_bytes(b"# Title\nhi world\n")
    backend.undo(preview.edit_id)
    assert crlf_file.read_bytes() == b"# Title\nhello world\n"


def test_undo_detects_kind_change_and_recreated_removed_entries(
    tmp_path: Path,
) -> None:
    """Undo refuses when a removed file is recreated as a directory or as a regular file."""
    ws = tmp_path / "undo_ws"
    ws.mkdir()
    doc = ws / "note.md"
    doc.write_text("# Note\n\nBody.\n", encoding="utf-8")
    backend = Backend.for_workspace(ws)
    rm = prepare(backend, Remove(target=VfsPath.parse("note.md")))
    backend.apply(rm.edit_id)
    assert not doc.exists()

    # Recreating removed file as a directory blocks undo with UNDO_FILE_CHANGED.
    doc.mkdir()
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED, reason=Reason.OCCUPIED):
        backend.undo(rm.edit_id)
    assert doc.is_dir()

    # Recreating removed file as a regular file blocks undo and preserves foreign bytes.
    doc.rmdir()
    doc.write_text("# Foreign\n", encoding="utf-8")
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED, reason=Reason.OCCUPIED):
        backend.undo(rm.edit_id)
    assert doc.read_text(encoding="utf-8") == "# Foreign\n"


def test_try_workspace_lock_skips_busy_but_surfaces_corrupt_lock_entry(
    tmp_path: Path,
) -> None:
    """try_workspace_lock yields False when busy, but propagates tampered lock anchors."""
    ws = tmp_path / "ws"
    ws.mkdir()
    resolved = ws.resolve()
    other_thread_acquired: list[bool] = []

    def probe() -> None:
        with try_workspace_lock(canonical_workspace_key(resolved)) as acq:
            other_thread_acquired.append(acq)

    with WorkspaceLock(resolved):
        worker = Thread(target=probe)
        worker.start()
        worker.join()
    assert other_thread_acquired == [False]

    anchor = lock_file_path(resolved)
    anchor.parent.mkdir(parents=True, exist_ok=True)
    anchor.write_bytes(b"tampered")
    with (
        raises_storage(
            StorageErrorCode.INVALID_WORKSPACE, match="Unsafe workspace lock"
        ),
        try_workspace_lock(canonical_workspace_key(resolved)),
    ):
        pass


def test_f08_backend_undo_preview_and_execution_report_newest_structural_blocker(
    tmp_path: Path,
) -> None:
    """F08: undo preview and undo refuse with newest blocker ID and path; safe reverse restores seed."""
    ws = tmp_path / "ws"
    guide_text = "# Guide\n\n## Setup\n\nInstall.\n\n## Usage\n\nRun.\n"
    _write_text(ws / "guide.md", guide_text)
    store = _make_store(
        ws, db_path=tmp_path / "state.db", ids=["00000001", "00000002", "00000003"]
    )
    backend = build_backend(ws, store)

    e1 = prepare(
        backend,
        Update(
            target=VfsPath.parse("guide.md/# Guide/## Setup"),
            scope=UpdateScope.HEADING,
            old="Setup",
            new="Install",
        ),
    ).edit_id
    backend.apply(e1)

    e2 = prepare(
        backend,
        Insert(
            content="### Prereqs\n\nPython.\n",
            destination=VfsDestination.parse("guide.md/# Guide/## Install"),
        ),
    ).edit_id
    backend.apply(e2)

    e3 = prepare(
        backend,
        Insert(
            content="### Verify\n\nCheck.\n",
            destination=VfsDestination.parse("guide.md/# Guide/## Install"),
        ),
    ).edit_id
    backend.apply(e3)

    before_bytes = (ws / "guide.md").read_bytes()
    expected_pattern = rf"Later edit {e3} changed .*Undo {e3} first, then retry\."
    with raises_transaction(
        TransactionCode.UNDO_FILE_CHANGED,
        reason=Reason.MODIFIED,
        match=expected_pattern,
    ):
        inspect_edit(backend, e1)
    with raises_transaction(
        TransactionCode.UNDO_FILE_CHANGED,
        reason=Reason.MODIFIED,
        match=expected_pattern,
    ):
        backend.undo(e1)

    assert (ws / "guide.md").read_bytes() == before_bytes
    assert {r.edit_id: r.status for r in backend.list_records()} == {
        e1: TransactionStatus.COMMITTED,
        e2: TransactionStatus.COMMITTED,
        e3: TransactionStatus.COMMITTED,
    }

    # Safe reverse order restores exact seed bytes.
    assert backend.undo(e3).status is ApplyStatus.UNDONE
    assert backend.undo(e2).status is ApplyStatus.UNDONE
    assert backend.undo(e1).status is ApplyStatus.UNDONE
    assert (ws / "guide.md").read_bytes() == guide_text.encode("utf-8")


def _row_meta(db: Path, edit_id: EditId) -> tuple[str, int | None, str]:
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute(
            "SELECT status, applied_seq, updated_at FROM transactions WHERE edit_id = ?",
            (str(edit_id),),
        ).fetchone()
    assert row is not None
    return str(row[0]), row[1], str(row[2])


def test_prose_undo_skips_decoding_later_committed_edits(tmp_path: Path) -> None:
    """R08: prose-only undo preview and execution skip decoding later committed rows."""
    ws = tmp_path / "ws"
    _write_text(ws / "guide.md", "# Guide\n\n## Setup\n\nUse alpha here.\n")
    store = _make_store(
        ws, db_path=tmp_path / "state.db", ids=["00000001", "00000002", "00000003"]
    )
    backend = build_backend(ws, store)

    e1 = prepare(
        backend,
        Update(
            target=VfsPath.parse("guide.md/# Guide/## Setup"),
            scope=UpdateScope.BODY,
            old="alpha",
            new="beta",
        ),
    ).edit_id
    backend.apply(e1)
    e2 = prepare(
        backend,
        Insert(
            content="## Extra\n\nAdded.\n",
            destination=VfsDestination.parse("guide.md/# Guide"),
        ),
    ).edit_id
    backend.apply(e2)
    e3 = prepare(
        backend,
        Insert(
            content="## Tail\n\nLast.\n",
            destination=VfsDestination.parse("guide.md/# Guide"),
        ),
    ).edit_id
    backend.apply(e3)

    with patch.object(
        history_mod, "decode_record", wraps=history_mod.decode_record
    ) as decode:
        inspect_edit(backend, e1)
        assert decode.call_count == 1
        decode.reset_mock()
        assert backend.undo(e1).status is ApplyStatus.UNDONE
        assert decode.call_count == 1
    assert b"Use alpha here." in (ws / "guide.md").read_bytes()


@pytest.mark.parametrize("busy", [2, "yes"])
@pytest.mark.parametrize("committed", [False, True], ids=["pending", "committed"])
@pytest.mark.parametrize("preview", [True, False], ids=["preview", "undo"])
def test_corrupt_later_busy_flag_blocks_structural_undo(
    tmp_path: Path, busy: int | str, committed: bool, preview: bool
) -> None:
    ws = tmp_path / "ws"
    guide = ws / "guide.md"
    _write_text(guide, "# Guide\n")
    db = tmp_path / "state.db"
    store = _make_store(ws, db_path=db, ids=["00000001", "00000002"])
    backend = build_backend(ws, store)
    destination = VfsDestination.parse("guide.md/# Guide")
    first = prepare(
        backend, Insert(content="## One\n", destination=destination)
    ).edit_id
    backend.apply(first)
    later = prepare(
        backend, Insert(content="## Two\n", destination=destination)
    ).edit_id
    if committed:
        backend.apply(later)

    before = guide.read_bytes()
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET busy = ? WHERE edit_id = ?", (busy, str(later))
        )
        conn.commit()
        history = "SELECT * FROM transactions ORDER BY edit_id"
        rows = conn.execute(history).fetchall()

        with raises_storage(StorageErrorCode.STORE_ERROR, match="busy"):
            if preview:
                inspect_edit(backend, first)
            else:
                backend.undo(first)

        assert guide.read_bytes() == before
        assert conn.execute(history).fetchall() == rows


def test_later_busy_committed_and_unsequenced_rows_block_undo_before_decoding_later_payloads(
    tmp_path: Path,
) -> None:
    """D4/R08: later busy committed or unsequenced rows fail EDIT_INCOMPLETE before decoding later rows."""
    ws = tmp_path / "ws"
    _write_text(ws / "guide.md", "# Guide\n\n## Setup\n\nSteps.\n")
    db = tmp_path / "state.db"
    store = _make_store(
        ws, db_path=db, ids=["00000001", "00000002", "00000003", "00000004"]
    )
    backend = build_backend(ws, store)

    e1 = prepare(
        backend,
        Insert(
            content="## One\n\n1.\n",
            destination=VfsDestination.parse("guide.md/# Guide"),
        ),
    ).edit_id
    backend.apply(e1)
    e2 = prepare(
        backend,
        Insert(
            content="## Two\n\n2.\n",
            destination=VfsDestination.parse("guide.md/# Guide"),
        ),
    ).edit_id
    backend.apply(e2)
    e3 = prepare(
        backend,
        Insert(
            content="## Three\n\n3.\n",
            destination=VfsDestination.parse("guide.md/# Guide"),
        ),
    ).edit_id
    backend.apply(e3)
    e4_unseq = prepare(
        backend,
        Insert(
            content="## Four\n\n4.\n",
            destination=VfsDestination.parse("guide.md/# Guide"),
        ),
    ).edit_id

    # Mark e3 (later committed) busy=1 with corrupt payload to prove payload is NOT decoded.
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET busy = 1, uncertain_paths = ?, payload = jsonb('{\"bad\":1}') "
            "WHERE edit_id = ?",
            (json.dumps(["guide.md", "notes.md"]), str(e3)),
        )
        conn.commit()

    with patch.object(
        history_mod, "decode_record", wraps=history_mod.decode_record
    ) as decode:
        with raises_transaction(
            TransactionCode.EDIT_INCOMPLETE, match=rf"later edit '{e3}'"
        ) as exc_preview:
            inspect_edit(backend, e1)
        assert exc_preview.value.uncertain_paths == ("guide.md", "notes.md")
        assert decode.call_count == 1
        decode.reset_mock()

        with raises_transaction(
            TransactionCode.EDIT_INCOMPLETE, match=rf"later edit '{e3}'"
        ) as exc_undo:
            backend.undo(e1)
        assert exc_undo.value.uncertain_paths == ("guide.md", "notes.md")
        assert decode.call_count == 1

    # Also mark e4_unseq (unsequenced busy=1, applied_seq IS NULL): newest-first selects e4_unseq and deduplicates paths.
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET busy = 1, uncertain_paths = ? WHERE edit_id = ?",
            (json.dumps(["notes.md", "extra.md"]), str(e4_unseq)),
        )
        conn.commit()

    with patch.object(
        history_mod, "decode_record", wraps=history_mod.decode_record
    ) as decode:
        with raises_transaction(
            TransactionCode.EDIT_INCOMPLETE, match=rf"later edit '{e4_unseq}'"
        ) as exc_unseq:
            backend.undo(e1)
        assert exc_unseq.value.uncertain_paths == ("notes.md", "extra.md", "guide.md")
        assert decode.call_count == 1

    # Clear e3/e4 busy and mark e1 busy: undoing LATER edit e2 is NOT blocked by earlier e1 (applied_seq < e2).
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET busy = 0, uncertain_paths = '[]' WHERE edit_id IN (?, ?)",
            (str(e3), str(e4_unseq)),
        )
        conn.execute("DELETE FROM transactions WHERE edit_id = ?", (str(e3),))
        conn.execute(
            "UPDATE transactions SET busy = 1, uncertain_paths = '[\"guide.md\"]' WHERE edit_id = ?",
            (str(e1),),
        )
        conn.commit()
    assert backend.undo(e2).status is ApplyStatus.UNDONE


def test_applied_seq_lifecycle_reapply_retry_compensated_refresh_and_display_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R02/D2: apply/reapply allocate new seqs; preview/retry preserve seq+ts; compensated undo preserves seq; display order stays created_at DESC."""
    ws = tmp_path / "ws"
    _write_text(
        ws / "guide.md", "# Guide\n\n## Setup\n\nSteps.\n\n## Usage\n\nAlpha.\n"
    )
    _write_text(ws / "index.md", "See [Setup](guide.md#setup).\n")
    now = [datetime(2026, 12, 1, 12, 0, tzinfo=UTC)]
    db = tmp_path / "state.db"
    store = _make_store(
        ws, db_path=db, ids=["00000001", "00000002"], clock=lambda: now[0]
    )
    backend = build_backend(ws, store)

    e1 = prepare(
        backend,
        Update(
            target=VfsPath.parse("guide.md/# Guide/## Setup"),
            scope=UpdateScope.HEADING,
            old="Setup",
            new="Install",
        ),
    ).edit_id
    now[0] += timedelta(minutes=1)
    e2 = prepare(
        backend,
        Update(
            target=VfsPath.parse("guide.md"),
            scope=UpdateScope.PROSE,
            old="Alpha.",
            new="Beta.",
        ),
    ).edit_id

    # Apply e2 BEFORE e1: applied_seq reflects application order, display order stays preparation order.
    now[0] += timedelta(minutes=1)
    backend.apply(e2)
    now[0] += timedelta(minutes=1)
    backend.apply(e1)
    assert _row_meta(db, e2)[:2] == ("committed", 1)
    assert _row_meta(db, e1)[:2] == ("committed", 2)
    assert [row.edit_id for row in backend.list_records()] == [e2, e1]
    with closing(sqlite3.connect(db)) as conn:
        readable = [
            row[0] for row in conn.execute("SELECT edit_id FROM transactions_readable")
        ]
    assert readable == [str(e2), str(e1)]

    # Preview and verified retry leave applied_seq and updated_at unchanged.
    _, seq_before, ts_before = _row_meta(db, e1)
    now[0] += timedelta(hours=1)
    inspect_edit(backend, e1)
    assert backend.apply(e1).status is ApplyStatus.VERIFIED
    assert _row_meta(db, e1) == ("committed", seq_before, ts_before)

    # Compensated undo refresh advances updated_at while preserving applied_seq.
    now[0] += timedelta(hours=1)
    # Pin guide.md's inode outside ws so ext4 cannot recycle it during rollback.
    (tmp_path / "pin-guide.md").hardlink_to(ws / "guide.md")
    with monkeypatch.context() as mp:
        fail_revision_assembly(mp)
        with pytest.raises(RestoredPublicationError):
            backend.undo(e1)
    status_comp, seq_comp, ts_comp = _row_meta(db, e1)
    assert status_comp == "committed"
    assert seq_comp == seq_before
    assert ts_comp > ts_before
    assert not store.list_records()[1].busy

    # Undo clears applied_seq to NULL; reapply allocates a new strictly higher applied_seq.
    now[0] += timedelta(hours=1)
    assert backend.undo(e1).status is ApplyStatus.UNDONE
    assert _row_meta(db, e1)[:2] == ("undone", None)
    now[0] += timedelta(hours=1)
    assert backend.apply(e1).status is ApplyStatus.APPLIED
    status_re, seq_re, _ = _row_meta(db, e1)
    assert status_re == "committed"
    assert seq_re == 2  # max surviving seq was 1 (e2), so next is 2 > 1.

    # Reapply after another higher commit allocates max + 1.
    now[0] += timedelta(hours=1)
    assert backend.undo(e2).status is ApplyStatus.UNDONE
    assert _row_meta(db, e2)[:2] == ("undone", None)
    now[0] += timedelta(hours=1)
    assert backend.apply(e2).status is ApplyStatus.APPLIED
    assert _row_meta(db, e2)[:2] == ("committed", 3)
    assert [row.edit_id for row in backend.list_records()] == [e2, e1]
