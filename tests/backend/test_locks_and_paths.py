"""Tests for path resolution, WorkspaceLock and Windows junctions."""

import os
import sys
from asyncio import CancelledError
from contextlib import ExitStack
from pathlib import Path, PurePosixPath

import pytest
from filelock import FileLock

from mdrefit.errors import (
    StorageErrorCode,
    TransactionCode,
)
from mdrefit.storage import locks
from mdrefit.storage.locks import WorkspaceLock
from mdrefit.storage.roots import (
    LOCKS_DIR_NAME,
    STATE_DIR_ENV,
    WORKSPACE_ROOT_ENV,
    canonical_workspace_key,
    discover_workspace,
    global_state_dir,
)
from mdrefit.storage.workspace import (
    require_unchanged_root,
    resolve_rename_path,
)
from tests.assertions import raises_storage, raises_transaction

from .pub_helpers import create_symlink_or_skip as _create_symlink_or_skip
from .pub_helpers import raise_cancelled as _raise_cancelled
from .support import lock_file_path


@pytest.mark.parametrize(
    "bad_path", ["../escape.md", "sub/../../escape.md", "", ".", "__OUTSIDE__"]
)
def test_resolve_rename_path_rejects_outside_or_root(
    tmp_path: Path, bad_path: str
) -> None:
    root = (tmp_path / "ws").resolve()
    root.mkdir()
    target = (
        str((tmp_path / "other.md").resolve())
        if bad_path == "__OUTSIDE__"
        else bad_path
    )
    with raises_storage(StorageErrorCode.PATH_OUTSIDE_WORKSPACE):
        resolve_rename_path(root, target)


@pytest.mark.parametrize("reserved", ["CON", "NUL.txt", "trailing.", "space "])
def test_resolve_rename_path_rejects_reserved_names(
    tmp_path: Path, reserved: str
) -> None:
    root = tmp_path.resolve()
    with raises_storage(StorageErrorCode.PATH_RESERVED):
        resolve_rename_path(root, reserved)


def test_resolve_rename_path_rejects_symlink_component(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    real_dir = root / "real"
    real_dir.mkdir()
    link_dir = root / "alias"
    _create_symlink_or_skip(link_dir, real_dir, is_dir=True)
    with raises_storage(StorageErrorCode.SYMLINK_UNSUPPORTED):
        resolve_rename_path(root, "alias/doc.md")


def test_resolve_rename_path_retains_final_component_spelling(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    existing = root / "Readme.md"
    existing.write_bytes(b"# Title\n")
    resolved = resolve_rename_path(root, "readme.md")
    assert resolved.name == "readme.md"
    assert resolved.parent == root


def test_workspace_lock_uses_global_locks_dir_and_detects_contention(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    lock = WorkspaceLock(root, timeout=0)
    with lock:
        assert lock.path == lock_file_path(root)
        assert lock.path.parent == global_state_dir() / LOCKS_DIR_NAME
        assert lock.path.exists()
        assert not (root / ".mdrefit").exists()
    with lock:
        pass

    with (
        FileLock(lock.path, preserve_lock_file=True),
        raises_transaction(TransactionCode.WORKSPACE_BUSY),
        lock,
    ):
        pass

    with lock:
        pass


@pytest.mark.parametrize("override", ["", "   ", "~missing/state"])
def test_invalid_state_directory(
    override: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable_home(_path: Path) -> Path:
        raise RuntimeError("no home directory")

    monkeypatch.setenv(STATE_DIR_ENV, override)
    if override.startswith("~"):
        monkeypatch.setattr(Path, "expanduser", unavailable_home)
    with raises_storage(StorageErrorCode.STORE_ERROR):
        global_state_dir()


def test_alias_name_recovers_disk_spelling_when_folding_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mdrefit.storage.workspace import disk_spelling

    (tmp_path / "actual").touch()
    original = Path.lstat

    def alias_stat(path: Path) -> os.stat_result:
        return original(tmp_path / "actual" if path == tmp_path / "alias" else path)

    monkeypatch.setattr(Path, "lstat", alias_stat)
    assert disk_spelling(tmp_path, PurePosixPath("alias")) == PurePosixPath("actual")
    cached = {tmp_path.parts: {"actual", "vanished"}}
    assert disk_spelling(tmp_path, PurePosixPath("alias"), cached) == PurePosixPath(
        "actual"
    )
    with pytest.raises(FileNotFoundError):
        disk_spelling(tmp_path, PurePosixPath("vanished-target"), cached)


def test_duplicate_client_roots_select_one_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(WORKSPACE_ROOT_ENV, raising=False)
    assert (
        discover_workspace((str(tmp_path), tmp_path.as_uri())).root
        == tmp_path.resolve()
    )


def test_historical_probe_uses_stored_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    key = canonical_workspace_key(root)
    original = Path.resolve

    def resolve(path: Path, *, strict: bool = False) -> Path:
        if path == root:
            pytest.fail("Historical root accessed")
        return original(path, strict=strict)

    with WorkspaceLock(root):
        monkeypatch.setattr(Path, "resolve", resolve)
        with locks.try_workspace_lock(key) as acquired:
            assert not acquired


def test_release_does_not_detach_next_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = WorkspaceLock(tmp_path, timeout=0)
    with ExitStack() as waiter, monkeypatch.context() as patch:
        release = FileLock.release

        def handoff(active: FileLock) -> None:
            release(active)
            patch.undo()
            waiter.enter_context(lock)

        patch.setattr(FileLock, "release", handoff)
        with lock:
            pass
        with locks.try_workspace_lock(canonical_workspace_key(tmp_path)) as acquired:
            assert not acquired
    with locks.try_workspace_lock(canonical_workspace_key(tmp_path)) as acquired:
        assert acquired


def test_workspace_lock_rejects_non_empty_lock_entry(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    lock_path = lock_file_path(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_bytes(b"non-empty")
    with (
        raises_storage(
            StorageErrorCode.INVALID_WORKSPACE, match="Unsafe workspace lock"
        ),
        WorkspaceLock(root, timeout=0),
    ):
        pass


def test_workspace_lock_rejects_symlink_lock_entry(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    lock_path = lock_file_path(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "real_lock"
    target.write_bytes(b"")
    _create_symlink_or_skip(lock_path, target)
    with (
        raises_storage(
            StorageErrorCode.SYMLINK_UNSUPPORTED, match="Unsafe workspace lock"
        ),
        WorkspaceLock(root, timeout=0),
    ):
        pass


def test_workspace_lock_releases_lock_when_cancelled_after_acquire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    lock = WorkspaceLock(root, timeout=0)

    with monkeypatch.context() as patch:
        patch.setattr(locks, "check_cancellation", _raise_cancelled)
        with pytest.raises(CancelledError), lock:
            pass
    # Lock must have been released so a fresh acquisition succeeds immediately.
    with lock:
        pass


def test_workspace_lock_rejects_regular_file_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WorkspaceLock translates a regular-file MDREFIT_STATE_DIR to INVALID_WORKSPACE."""
    ws = tmp_path / "ws"
    ws.mkdir()
    state_file = tmp_path / "state-file"
    state_file.write_bytes(b"not a dir")
    monkeypatch.setenv(STATE_DIR_ENV, str(state_file))

    with (
        raises_storage(StorageErrorCode.INVALID_WORKSPACE),
        WorkspaceLock(ws, timeout=0),
    ):
        pass


def test_workspace_lock_translates_acquire_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WorkspaceLock translates FileLock.acquire PermissionError to IO_ERROR."""
    ws = tmp_path / "ws"
    ws.mkdir()
    state_dir = tmp_path / "state-dir"
    state_dir.mkdir()
    monkeypatch.setenv(STATE_DIR_ENV, str(state_dir))

    def fail_acquire(self: FileLock, **_kwargs: object) -> None:
        raise PermissionError("access denied")

    monkeypatch.setattr(FileLock, "acquire", fail_acquire)

    with raises_storage(StorageErrorCode.IO_ERROR), WorkspaceLock(ws, timeout=0):
        pass


def test_workspace_lock_translates_lock_entry_lstat_os_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WorkspaceLock translates unexpected lock-entry lstat OSError to IO_ERROR."""
    ws = tmp_path / "ws"
    ws.mkdir()
    lock_path = lock_file_path(ws)
    real_lstat = Path.lstat

    def fail_lock_lstat(self: Path) -> os.stat_result:
        if self == lock_path:
            raise PermissionError("cannot stat lock")
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", fail_lock_lstat)

    with raises_storage(StorageErrorCode.IO_ERROR), WorkspaceLock(ws, timeout=0):
        pass


def test_require_unchanged_root_translates_resolve_os_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """require_unchanged_root translates Path.resolve OSError to INVALID_WORKSPACE."""
    ws = tmp_path / "ws"
    ws.mkdir()

    def fail_resolve(self: Path, strict: bool = False) -> Path:
        del strict
        raise OSError("unreadable root")

    monkeypatch.setattr(Path, "resolve", fail_resolve)

    with raises_storage(StorageErrorCode.INVALID_WORKSPACE):
        require_unchanged_root(ws)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows NTFS junction test")
def test_windows_junction_rejected_by_resolve_and_lock(
    tmp_path: Path,
) -> None:
    assert (
        sys.platform == "win32"
    )  # Type checkers cannot narrow through pytest markers.

    import _winapi

    root = tmp_path.resolve()
    real_dir = root / "real"
    real_dir.mkdir()
    junction = root / "alias"
    try:
        _winapi.CreateJunction(str(real_dir), str(junction))
    except OSError as error:
        pytest.skip(f"Junction creation unavailable: {error}")
    with raises_storage(StorageErrorCode.SYMLINK_UNSUPPORTED):
        resolve_rename_path(root, "alias/doc.md")

    state_target = root / "state_target"
    state_target.mkdir()
    lock_junction = lock_file_path(root)
    lock_junction.parent.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(state_target), str(lock_junction))
    with (
        raises_storage(StorageErrorCode.SYMLINK_UNSUPPORTED),
        WorkspaceLock(root, timeout=0),
    ):
        pass


def test_junction_guards_reject_reported_junctions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    alias = root / "alias"
    alias.mkdir()

    def fake_is_junction(path: Path) -> bool:
        return path == alias

    monkeypatch.setattr(Path, "is_junction", fake_is_junction)
    with raises_storage(StorageErrorCode.SYMLINK_UNSUPPORTED):
        resolve_rename_path(root, "alias/doc.md")

    lock_path = lock_file_path(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_bytes(b"")

    def fake_lock_junction(path: Path) -> bool:
        return path == lock_path

    monkeypatch.setattr(Path, "is_junction", fake_lock_junction)
    with (
        raises_storage(StorageErrorCode.SYMLINK_UNSUPPORTED),
        WorkspaceLock(root, timeout=0),
    ):
        pass


def test_directory_tracker_rejects_case_aliased_parent_and_uses_exact_prefix(
    folding_workspace: Path,
) -> None:
    from mdrefit.storage.fs_staging import DirectoryTracker

    root = folding_workspace.resolve()
    (root / "docs").mkdir()
    resolved = resolve_rename_path(root, "Docs/sub/a.md")
    assert resolved.relative_to(root).parts == ("Docs", "sub", "a.md")
    tracker = DirectoryTracker()
    with raises_storage(StorageErrorCode.INVALID_WORKSPACE):
        tracker.ensure_parents(root, resolve_rename_path(root, "Docs/a.md"))
    with raises_storage(StorageErrorCode.INVALID_WORKSPACE):
        tracker.ensure_parents(root, resolved)

    tracker.ensure_parents(root, resolve_rename_path(root, "Alpha/nested/a.md"))
    tracker.cleanup_below(root, PurePosixPath("alpha"))
    assert (root / "Alpha" / "nested").is_dir()


def test_probe_case_folding_ignores_unicode_expansion_like_sharp_s(
    tmp_path: Path,
) -> None:
    """Unicode swapcase expansion like ß -> SS does not disable case-folding detection."""
    from mdrefit.storage.filesystem import FileSystem

    expected = FileSystem(tmp_path).folds_case_at(PurePosixPath())
    ws = tmp_path / "unicode_ws"
    ws.mkdir()
    (ws / "straße.md").write_bytes(b"sharp s\n")
    (ws / "normal.md").write_bytes(b"ascii\n")
    assert FileSystem(ws).folds_case_at(PurePosixPath()) is expected

    ws_non_ascii_first = tmp_path / "non_ascii_ws"
    ws_non_ascii_first.mkdir()
    (ws_non_ascii_first / "ß").write_bytes(b"only non-ascii\n")
    (ws_non_ascii_first / "normal.md").write_bytes(b"ascii\n")
    assert FileSystem(ws_non_ascii_first).folds_case_at(PurePosixPath()) is expected


def test_explicit_workspace_expansion_error_uses_caller_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MCP explicit_workspace errors name 'workspace' instead of CLI '--workspace'."""
    from mdrefit.storage.roots import (
        WorkspaceSource,
        explicit_workspace,
        resolve_cli_workspace,
    )

    def fail_expanduser(_self: Path) -> Path:
        raise RuntimeError("Could not determine home directory")

    monkeypatch.setattr(Path, "expanduser", fail_expanduser)
    with raises_storage(
        StorageErrorCode.INVALID_WORKSPACE, match="Cannot expand workspace"
    ):
        explicit_workspace("~/proj", source=WorkspaceSource.ARGUMENT)
    with raises_storage(
        StorageErrorCode.INVALID_WORKSPACE, match="Cannot expand --workspace"
    ):
        resolve_cli_workspace("~/proj")
