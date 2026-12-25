"""Test real-disk guarded publication, locking, cleanup, and S15 recovery."""

import errno
import os
import signal
import stat
import sys
from asyncio import CancelledError
from collections.abc import Callable
from pathlib import Path

import pytest
from filelock import FileLock

from mdrefit.domain.intents import Move
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.engine import plan
from mdrefit.errors import (
    CommitError,
    Reason,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from mdrefit.storage import compensation, locks, publication
from mdrefit.storage.batch import verify_batch_result
from mdrefit.storage.filesystem import (
    DirectoryAction,
    DirectoryChange,
    FileBatch,
    FileChange,
    FileSystem,
    FileTextFormat,
    FsEntry,
    FsMove,
    PhysicalEvidence,
    Snapshot,
    WriteDependency,
)
from mdrefit.storage.locks import WorkspaceLock
from mdrefit.storage.workspace import (
    LOCKS_DIR_NAME,
    FileIdentity,
    FileRevision,
    global_state_dir,
    lock_file_path,
    read_revision,
    resolve_rename_path,
)


def _dir_entry(root: Path, rel: Path) -> FsEntry:
    """Capture a live directory FsEntry for workspace-relative path."""
    target = root / rel if rel.parts else root
    return FsEntry(rel, FileIdentity.from_stat(target.lstat()), True)


def _file_entry(root: Path, rel: Path) -> FsEntry:
    """Capture a live regular-file FsEntry for workspace-relative path."""
    return FsEntry(rel, FileIdentity.from_stat((root / rel).lstat()), False)


def _rev(root: Path, rel: Path) -> FileRevision:
    """Capture a live FileRevision for workspace-relative path."""
    return read_revision(root / rel)


def _create_symlink_or_skip(link: Path, target: Path, *, is_dir: bool = False) -> None:
    """Create a symlink for testing or skip when platform privileges disallow it."""
    try:
        link.symlink_to(target, target_is_directory=is_dir)
    except OSError as error:
        pytest.skip(f"Symlink creation unavailable: {error}")


def _raise_cancelled() -> None:
    """Raise CancelledError for cancellation-hook monkeypatches."""
    raise CancelledError


def _three_file_batch(
    root: Path,
    names: tuple[str, str, str],
    before_prefix: str,
    after_prefix: str,
) -> FileBatch:
    """Create three files and a FileBatch replacing before_prefix with after_prefix."""
    for name in names:
        (root / name).write_bytes(f"{before_prefix}{name}\n".encode())
    return FileBatch(
        files=tuple(
            FileChange(
                path=Path(name),
                before=f"{before_prefix}{name}\n".encode(),
                after=f"{after_prefix}{name}\n".encode(),
            )
            for name in names
        ),
        guards={Path(name): _rev(root, Path(name)) for name in names},
    )


def _moved_referrer_batch(root: Path) -> tuple[FileBatch, Path, Path, Path]:
    """Create old.md and ref.md and build a relocation + rewrite batch."""
    src_rel = Path("old.md")
    dst_rel = Path("nested/new.md")
    ref_rel = Path("ref.md")
    (root / src_rel).write_bytes(b"[img](asset.png)\n")
    (root / ref_rel).write_bytes(b"[doc](old.md)\n")
    move = FsMove(
        source=src_rel, destination=dst_rel, members=(_file_entry(root, src_rel),)
    )
    batch = FileBatch(
        files=(
            FileChange(
                path=ref_rel, before=b"[doc](old.md)\n", after=b"[doc](nested/new.md)\n"
            ),
            FileChange(
                path=dst_rel,
                before=b"[img](asset.png)\n",
                after=b"[img](../asset.png)\n",
            ),
        ),
        relocations=(move,),
        guards={
            src_rel: _rev(root, src_rel),
            ref_rel: _rev(root, ref_rel),
            dst_rel: None,
            Path("nested"): None,
            Path(): _dir_entry(root, Path()),
        },
    )
    return batch, src_rel, dst_rel, ref_rel


# ---------------------------------------------------------------------------
# R-08: Direct resolve_rename_path tests
# ---------------------------------------------------------------------------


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
    with pytest.raises(StorageError, match="PATH_OUTSIDE_WORKSPACE"):
        resolve_rename_path(root, target)


@pytest.mark.parametrize("reserved", ["CON", "NUL.txt", "trailing.", "space "])
def test_resolve_rename_path_rejects_reserved_names(
    tmp_path: Path, reserved: str
) -> None:
    root = tmp_path.resolve()
    with pytest.raises(StorageError, match="PATH_RESERVED"):
        resolve_rename_path(root, reserved)


def test_resolve_rename_path_rejects_symlink_component(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    real_dir = root / "real"
    real_dir.mkdir()
    link_dir = root / "alias"
    _create_symlink_or_skip(link_dir, real_dir, is_dir=True)
    with pytest.raises(StorageError, match="SYMLINK_UNSUPPORTED"):
        resolve_rename_path(root, "alias/doc.md")


def test_resolve_rename_path_retains_final_component_spelling(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    existing = root / "Readme.md"
    existing.write_bytes(b"# Title\n")
    resolved = resolve_rename_path(root, "readme.md")
    assert resolved.name == "readme.md"
    assert resolved.parent == root


# ---------------------------------------------------------------------------
# Global ~/.mdrefit/locks/ & WorkspaceLock (zero per-workspace .mdrefit/)
# ---------------------------------------------------------------------------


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

    with FileLock(lock.path, preserve_lock_file=True):
        with pytest.raises(TransactionError) as exc_info, lock:
            pass
        assert exc_info.value.code is TransactionCode.WORKSPACE_BUSY

    with lock:
        pass


def test_workspace_lock_rejects_non_empty_lock_entry(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    lock_path = lock_file_path(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_bytes(b"non-empty")
    with (
        pytest.raises(StorageError, match="Unsafe workspace lock") as exc_info,
        WorkspaceLock(root, timeout=0),
    ):
        pass
    assert exc_info.value.code is StorageErrorCode.INVALID_WORKSPACE


def test_workspace_lock_rejects_symlink_lock_entry(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    lock_path = lock_file_path(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "real_lock"
    target.write_bytes(b"")
    _create_symlink_or_skip(lock_path, target)
    with (
        pytest.raises(StorageError, match="Unsafe workspace lock") as exc_info,
        WorkspaceLock(root, timeout=0),
    ):
        pass
    assert exc_info.value.code is StorageErrorCode.SYMLINK_UNSUPPORTED


# ---------------------------------------------------------------------------
# Basic FileSystem.publish contracts
# ---------------------------------------------------------------------------


def test_publish_rejects_snapshot_reader() -> None:
    fs = FileSystem(Snapshot({Path("a.md"): b"hello\n"}))
    batch = FileBatch(files=())
    with pytest.raises(RuntimeError, match="Snapshot"):
        fs.publish(batch)


def test_empty_batch_skips_signal_change_and_verifies_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    doc = root / "doc.md"
    doc.write_bytes(b"hello\n")
    before = _rev(root, Path("doc.md"))

    def default_handler(_signum: int) -> object:
        return signal.default_int_handler

    def unexpected_signal_change(_signum: int, _handler: object) -> None:
        pytest.fail("An empty batch must not change signal handlers")

    monkeypatch.setattr(signal, "getsignal", default_handler)
    monkeypatch.setattr(signal, "signal", unexpected_signal_change)

    fs = FileSystem(root)
    result = fs.publish(FileBatch(files=(), guards={Path("doc.md"): before}))
    assert result == PhysicalEvidence()

    doc.write_bytes(b"drifted\n")
    with pytest.raises(TransactionError) as exc_info:
        fs.publish(FileBatch(files=(), guards={Path("doc.md"): before}))
    assert exc_info.value.code is TransactionCode.FILE_CHANGED
    assert exc_info.value.reason is Reason.MODIFIED

    doc.unlink()
    with pytest.raises(TransactionError) as missing_info:
        fs.publish(FileBatch(files=(), guards={Path("doc.md"): before}))
    assert missing_info.value.code is TransactionCode.FILE_CHANGED
    assert missing_info.value.reason is Reason.MISSING

    occupied = root / "new.md"
    occupied.write_bytes(b"taken\n")
    with pytest.raises(TransactionError) as occupied_info:
        fs.publish(FileBatch(files=(), guards={Path("new.md"): None}))
    assert occupied_info.value.code is TransactionCode.FILE_CHANGED
    assert occupied_info.value.reason is Reason.OCCUPIED

    if os.name == "nt":
        cased = root / "Readme.md"
        cased.write_bytes(b"# Title\n")
        rev_guard = _rev(root, Path("Readme.md"))
        entry_guard = FsEntry(Path("Readme.md"), rev_guard.identity, False)
        os.rename(cased, root / "readme.md")
        for guard in (rev_guard, entry_guard):
            with pytest.raises(TransactionError) as casing_info:
                fs.publish(FileBatch(files=(), guards={Path("Readme.md"): guard}))
            assert casing_info.value.code is TransactionCode.FILE_CHANGED
            assert casing_info.value.reason is Reason.MODIFIED


def test_publish_preserves_bom_crlf_and_creates_tracked_parents(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    existing = root / "doc.md"
    raw_before = b"\xef\xbb\xbf# Title\r\n\r\nOld.\r\n"
    raw_after = b"\xef\xbb\xbf# Title\r\n\r\nNew.\r\n"
    existing.write_bytes(raw_before)
    before_rev = _rev(root, Path("doc.md"))

    new_rel = Path("nested/deep/created.md")
    new_raw = b"# Created\n"
    batch = FileBatch(
        files=(
            FileChange(
                path=Path("doc.md"),
                before=raw_before,
                after=raw_after,
                format=FileTextFormat(bom=True, newline="\r\n"),
            ),
            FileChange(path=new_rel, before=None, after=new_raw),
        ),
        guards={
            Path("doc.md"): before_rev,
            new_rel: None,
            Path("nested/deep"): None,
            Path("nested"): None,
            Path(): _dir_entry(root, Path()),
        },
    )

    result = FileSystem(root).publish(batch)
    verify_batch_result(batch, result.revisions)
    assert existing.read_bytes() == raw_after
    assert (root / new_rel).read_bytes() == new_raw
    assert set(result.created) == {Path("nested"), Path("nested/deep")}
    assert result.cleanup_warnings == ()
    assert not list(root.rglob(".mdrefit.tmp-*"))


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX permission bits")
def test_publish_preserves_posix_mode(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    doc = root / "doc.md"
    doc.write_bytes(b"old\n")
    doc.chmod(0o640)
    before = _rev(root, Path("doc.md"))
    batch = FileBatch(
        files=(FileChange(path=Path("doc.md"), before=b"old\n", after=b"new\n"),),
        guards={Path("doc.md"): before},
    )
    FileSystem(root).publish(batch)
    assert doc.read_bytes() == b"new\n"
    assert stat.S_IMODE(doc.stat().st_mode) == 0o640


@pytest.mark.parametrize(
    "link_errno", [errno.ENOTSUP, errno.EPERM], ids=["enotsup", "eperm"]
)
def test_publish_creation_falls_back_to_exclusive_open_without_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link_errno: int
) -> None:
    root = tmp_path.resolve()
    dest_rel = Path("new.md")

    def unsupported_link(*_args: object, **_kwargs: object) -> None:
        raise OSError(link_errno, "hard links unsupported")

    def reject_fsync(_fd: int) -> None:
        raise AssertionError("publish must not call os.fsync")

    monkeypatch.setattr(os, "link", unsupported_link)
    monkeypatch.setattr(os, "fsync", reject_fsync)

    batch = FileBatch(
        files=(FileChange(path=dest_rel, before=None, after=b"# Fresh\n"),),
        guards={dest_rel: None, Path(): _dir_entry(root, Path())},
    )
    result = FileSystem(root).publish(batch)
    verify_batch_result(batch, result.revisions)
    assert (root / dest_rel).read_bytes() == b"# Fresh\n"
    assert not list(root.glob(".mdrefit.tmp-*"))


@pytest.mark.skipif(os.name != "nt", reason="Windows S_IWRITE read-only check")
def test_publish_windows_readonly_file_compensates_and_attributes(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    first = root / "a.md"
    readonly = root / "b.md"
    first.write_bytes(b"first-old\n")
    readonly.write_bytes(b"ro-old\n")
    readonly.chmod(stat.S_IREAD)
    try:
        guards = {
            Path("a.md"): _rev(root, Path("a.md")),
            Path("b.md"): _rev(root, Path("b.md")),
        }
        batch = FileBatch(
            files=(
                FileChange(
                    path=Path("a.md"), before=b"first-old\n", after=b"first-new\n"
                ),
                FileChange(path=Path("b.md"), before=b"ro-old\n", after=b"ro-new\n"),
            ),
            guards=guards,
        )
        with pytest.raises(CommitError, match=r"WRITE_FAILED.*b\.md") as exc_info:
            FileSystem(root).publish(batch)
        assert exc_info.value.path == "b.md"
        assert first.read_bytes() == b"first-old\n"
        assert readonly.read_bytes() == b"ro-old\n"
    finally:
        readonly.chmod(stat.S_IWRITE | stat.S_IREAD)


def test_partial_parent_creation_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    parent = root / "new"
    child = parent / "nested"
    real_mkdir = Path.mkdir
    parent_existed: list[bool] = []

    def fail_child(path: Path) -> None:
        if path == child:
            parent_existed.append(parent.is_dir())
            raise OSError("cannot create child")
        real_mkdir(path)

    monkeypatch.setattr(Path, "mkdir", fail_child)
    dest_rel = Path("new/nested/doc.md")
    batch = FileBatch(
        files=(FileChange(path=dest_rel, before=None, after=b"new\n"),),
        guards={
            dest_rel: None,
            Path("new/nested"): None,
            Path("new"): None,
            Path(): _dir_entry(root, Path()),
        },
    )
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)
    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == dest_rel.as_posix()
    assert parent_existed == [True]
    assert not parent.exists()


# ---------------------------------------------------------------------------
# 3-file mid-batch attribution & compensation tests (per lessons.md)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "after_replace", [False, True], ids=["before-replace", "after-replace"]
)
def test_three_file_middle_write_failure_attributes_middle_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_replace: bool
) -> None:
    root = tmp_path.resolve()
    names = ("first.md", "middle.md", "third.md")
    batch = _three_file_batch(root, names, "old-", "new-")

    real_replace = os.replace
    armed = True
    observed_first_at_fault: list[bytes] = []

    def fail_middle(
        source: str | os.PathLike[str], dest: str | os.PathLike[str]
    ) -> None:
        nonlocal armed
        if Path(dest) == root / "middle.md" and armed:
            armed = False
            observed_first_at_fault.append((root / "first.md").read_bytes())
            if after_replace:
                real_replace(source, dest)
            raise OSError("injected middle write failure")
        real_replace(source, dest)

    monkeypatch.setattr(os, "replace", fail_middle)
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)

    assert observed_first_at_fault == [b"new-first.md\n"]
    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == "middle.md"
    assert "middle.md" in str(exc_info.value)
    assert "first.md" not in str(exc_info.value)
    assert "third.md" not in str(exc_info.value)
    for name in names:
        assert (root / name).read_bytes() == f"old-{name}\n".encode()
    assert not list(root.glob(".mdrefit.tmp-*"))


def test_rollback_restores_create_replace_and_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    for name in ("replaced.md", "deleted.md", "failed.md"):
        (root / name).write_bytes(f"old-{name}\n".encode())
    guards: dict[Path, FileRevision | FsEntry | None] = {
        Path("created.md"): None,
        Path(): _dir_entry(root, Path()),
        Path("replaced.md"): _rev(root, Path("replaced.md")),
        Path("deleted.md"): _rev(root, Path("deleted.md")),
        Path("failed.md"): _rev(root, Path("failed.md")),
    }
    batch = FileBatch(
        files=(
            FileChange(path=Path("created.md"), before=None, after=b"created\n"),
            FileChange(
                path=Path("replaced.md"),
                before=b"old-replaced.md\n",
                after=b"new-replaced.md\n",
            ),
            FileChange(path=Path("deleted.md"), before=b"old-deleted.md\n", after=None),
            FileChange(
                path=Path("failed.md"),
                before=b"old-failed.md\n",
                after=b"new-failed.md\n",
            ),
        ),
        guards=guards,
    )
    real_replace = os.replace
    state_at_fault: list[tuple[bool, bytes, bool]] = []

    def fail_last(source: str | os.PathLike[str], dest: str | os.PathLike[str]) -> None:
        if Path(dest) == root / "failed.md":
            state_at_fault.append(
                (
                    (root / "created.md").exists(),
                    (root / "replaced.md").read_bytes(),
                    (root / "deleted.md").exists(),
                )
            )
            raise OSError("last write failed")
        real_replace(source, dest)

    monkeypatch.setattr(os, "replace", fail_last)
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)

    assert state_at_fault == [(True, b"new-replaced.md\n", False)]
    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == "failed.md"
    assert not (root / "created.md").exists()
    assert (root / "replaced.md").read_bytes() == b"old-replaced.md\n"
    assert (root / "deleted.md").read_bytes() == b"old-deleted.md\n"
    assert (root / "failed.md").read_bytes() == b"old-failed.md\n"
    assert not list(root.glob(".mdrefit.tmp-*"))


# ---------------------------------------------------------------------------
# S15: WriteDependency ordering, last-copy checks, MANUAL_RECOVERY, cancel
# ---------------------------------------------------------------------------


def test_s15_write_dependency_publishes_receiver_before_donor_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    donor_rel = Path("a_donor.md")
    receiver_rel = Path("tutorials/z_receiver.md")
    (root / donor_rel).write_bytes(b"# Guide\n\n## Setup\n\nBody.\n")
    donor_before = _rev(root, donor_rel)

    # Deliberately list donor before receiver in batch.files to verify topological ordering.
    batch = FileBatch(
        files=(
            FileChange(path=donor_rel, before=donor_before.raw, after=b"# Guide\n"),
            FileChange(path=receiver_rel, before=None, after=b"# Setup\n\nBody.\n"),
        ),
        dependencies=(WriteDependency(donor=donor_rel, receiver=receiver_rel),),
        guards={
            donor_rel: donor_before,
            receiver_rel: None,
            Path("tutorials"): None,
            Path(): _dir_entry(root, Path()),
        },
    )

    real_replace = os.replace
    receiver_present_before_donor: list[bytes] = []

    def fail_donor(
        source: str | os.PathLike[str], dest: str | os.PathLike[str]
    ) -> None:
        if Path(dest) == root / donor_rel:
            receiver_present_before_donor.append((root / receiver_rel).read_bytes())
            raise OSError("donor write failed")
        real_replace(source, dest)

    monkeypatch.setattr(os, "replace", fail_donor)
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)

    assert receiver_present_before_donor == [b"# Setup\n\nBody.\n"]
    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == donor_rel.as_posix()
    assert (root / donor_rel).read_bytes() == donor_before.raw
    assert not (root / receiver_rel).exists()
    assert not (root / "tutorials").exists()


def test_forward_guard_blocks_donor_mutation_when_receiver_drifts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    donor_rel = Path("donor.md")
    receiver_rel = Path("receiver.md")
    (root / donor_rel).write_bytes(b"section\n")
    (root / receiver_rel).write_bytes(b"existing\n")
    guards = {
        donor_rel: _rev(root, donor_rel),
        receiver_rel: _rev(root, receiver_rel),
    }
    batch = FileBatch(
        files=(
            FileChange(path=donor_rel, before=b"section\n", after=b""),
            FileChange(
                path=receiver_rel,
                before=b"existing\n",
                after=b"existing\nsection\n",
            ),
        ),
        dependencies=(WriteDependency(donor=donor_rel, receiver=receiver_rel),),
        guards=guards,
    )
    real_replace = os.replace

    def tamper_receiver_after_write(
        source: str | os.PathLike[str], dest: str | os.PathLike[str]
    ) -> None:
        real_replace(source, dest)
        if Path(dest) == root / receiver_rel:
            (root / receiver_rel).write_bytes(b"foreign-edit\n")

    monkeypatch.setattr(os, "replace", tamper_receiver_after_write)
    with pytest.raises(TransactionError) as exc_info:
        FileSystem(root).publish(batch)

    assert exc_info.value.code is TransactionCode.MANUAL_RECOVERY
    assert receiver_rel.as_posix() in exc_info.value.uncertain_paths
    assert (root / donor_rel).read_bytes() == b"section\n"
    assert (root / receiver_rel).read_bytes() == b"foreign-edit\n"


def test_compensation_guard_preserves_receiver_when_donor_drifts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    a_rel, b_rel, merged_rel = Path("a.md"), Path("b.md"), Path("merged.md")
    (root / a_rel).write_bytes(b"one\n")
    (root / b_rel).write_bytes(b"two\n")
    (root / merged_rel).write_bytes(b"intro\n")
    guards = {rel: _rev(root, rel) for rel in (a_rel, b_rel, merged_rel)}
    batch = FileBatch(
        files=(
            FileChange(path=a_rel, before=b"one\n", after=b""),
            FileChange(path=b_rel, before=b"two\n", after=b""),
            FileChange(path=merged_rel, before=b"intro\n", after=b"intro\none\ntwo\n"),
        ),
        dependencies=(
            WriteDependency(donor=a_rel, receiver=merged_rel),
            WriteDependency(donor=b_rel, receiver=merged_rel),
        ),
        guards=guards,
    )
    real_replace = os.replace

    def tamper_b_when_a_fails(
        source: str | os.PathLike[str], dest: str | os.PathLike[str]
    ) -> None:
        if Path(dest) == root / a_rel:
            (root / b_rel).write_bytes(b"external\n")
            raise OSError("a failed")
        real_replace(source, dest)

    monkeypatch.setattr(os, "replace", tamper_b_when_a_fails)
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)

    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert (root / a_rel).read_bytes() == b"one\n"
    assert (root / b_rel).read_bytes() == b"external\n"
    assert (root / merged_rel).read_bytes() == b"intro\n"


@pytest.mark.parametrize(
    "exc_factory",
    [
        pytest.param(lambda: KeyboardInterrupt("ctrl-c"), id="keyboard-interrupt"),
        pytest.param(lambda: CancelledError("anyio-cancel"), id="cancelled-error"),
    ],
)
@pytest.mark.parametrize("after_replace", [False, True], ids=["before", "after"])
def test_mid_batch_interrupt_or_cancellation_compensates_in_reverse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc_factory: Callable[[], BaseException],
    after_replace: bool,
) -> None:
    root = tmp_path.resolve()
    names = ("a.md", "b.md", "c.md")
    batch = _three_file_batch(root, names, "before-", "after-")
    real_replace = os.replace
    armed = True

    def interrupt_middle(
        source: str | os.PathLike[str], dest: str | os.PathLike[str]
    ) -> None:
        nonlocal armed
        if Path(dest) == root / "b.md" and armed:
            armed = False
            if after_replace:
                real_replace(source, dest)
            raise exc_factory()
        real_replace(source, dest)

    monkeypatch.setattr(os, "replace", interrupt_middle)
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)

    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == "b.md"
    assert isinstance(exc_info.value.__cause__, (KeyboardInterrupt, CancelledError))
    for name in names:
        assert (root / name).read_bytes() == f"before-{name}\n".encode()


def test_pre_write_cancellation_propagates_without_touching_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    dest_rel = Path("new/doc.md")
    batch = FileBatch(
        files=(FileChange(path=dest_rel, before=None, after=b"new\n"),),
        guards={
            dest_rel: None,
            Path("new"): None,
            Path(): _dir_entry(root, Path()),
        },
    )

    monkeypatch.setattr(publication, "check_cancellation", _raise_cancelled)
    with pytest.raises(CancelledError):
        FileSystem(root).publish(batch)
    assert not (root / "new").exists()


# ---------------------------------------------------------------------------
# Relocations, moved-and-rewritten ordering, case-only renames
# ---------------------------------------------------------------------------


def test_moved_and_rewritten_orders_referrer_then_rename_then_moved_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    batch, src_rel, dst_rel, ref_rel = _moved_referrer_batch(root)

    events: list[str] = []
    real_replace = os.replace
    real_rename = os.rename

    def record_replace(
        source: str | os.PathLike[str], dest: str | os.PathLike[str]
    ) -> None:
        events.append(f"replace:{Path(dest).relative_to(root).as_posix()}")
        real_replace(source, dest)

    def record_rename(
        source: str | os.PathLike[str], dest: str | os.PathLike[str]
    ) -> None:
        events.append(
            f"rename:{Path(source).relative_to(root).as_posix()}->"
            f"{Path(dest).relative_to(root).as_posix()}"
        )
        real_rename(source, dest)

    monkeypatch.setattr(os, "replace", record_replace)
    monkeypatch.setattr(os, "rename", record_rename)

    result = FileSystem(root).publish(batch)
    verify_batch_result(batch, result.revisions)
    assert events == [
        "replace:ref.md",
        "rename:old.md->nested/new.md",
        "replace:nested/new.md",
    ]
    assert not (root / src_rel).exists()
    assert (root / dst_rel).read_bytes() == b"[img](../asset.png)\n"
    assert (root / ref_rel).read_bytes() == b"[doc](nested/new.md)\n"
    assert set(result.created) == {Path("nested")}


def test_moved_file_rewrite_failure_reverses_rename_and_referrer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    batch, src_rel, dst_rel, ref_rel = _moved_referrer_batch(root)

    real_replace = os.replace

    def fail_moved_write(
        source: str | os.PathLike[str], dest: str | os.PathLike[str]
    ) -> None:
        if Path(dest) == root / dst_rel:
            raise OSError("moved rewrite failed")
        real_replace(source, dest)

    monkeypatch.setattr(os, "replace", fail_moved_write)
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)

    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == dst_rel.as_posix()
    assert (root / src_rel).read_bytes() == b"[img](asset.png)\n"
    assert (root / ref_rel).read_bytes() == b"[doc](old.md)\n"
    assert not (root / "nested").exists()


def test_moved_file_foreign_bytes_block_reverse_rename_with_manual_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    batch, src_rel, dst_rel, _ref_rel = _moved_referrer_batch(root)

    real_replace = os.replace

    def corrupt_after_moved_replace(
        source: str | os.PathLike[str], dest: str | os.PathLike[str]
    ) -> None:
        real_replace(source, dest)
        if Path(dest) == root / dst_rel:
            (root / dst_rel).write_bytes(b"foreign\n")

    monkeypatch.setattr(os, "replace", corrupt_after_moved_replace)
    with pytest.raises(TransactionError) as exc_info:
        FileSystem(root).publish(batch)

    assert exc_info.value.code is TransactionCode.MANUAL_RECOVERY
    assert dst_rel.as_posix() in exc_info.value.uncertain_paths
    assert not (root / src_rel).exists()
    assert (root / dst_rel).read_bytes() == b"foreign\n"


def test_case_only_rename_publishes_and_verifies_result(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src_rel = Path("Readme.md")
    dst_rel = Path("readme.md")
    (root / src_rel).write_bytes(b"# Readme\n")
    entry = _file_entry(root, src_rel)
    move = FsMove(source=src_rel, destination=dst_rel, members=(entry,))
    batch = FileBatch(
        files=(),
        relocations=(move,),
        guards={src_rel: entry, Path(): _dir_entry(root, Path())},
    )

    result = FileSystem(root).publish(batch)
    verify_batch_result(batch, result.revisions)
    assert any(p.name == "readme.md" for p in root.iterdir())
    assert not any(p.name == "Readme.md" for p in root.iterdir())
    if os.name == "nt":
        assert result.revisions[dst_rel] is not None


# ---------------------------------------------------------------------------
# Explicit DirectoryChange and CreatedDirectories cleanup warnings
# ---------------------------------------------------------------------------


def test_explicit_directory_create_remove_and_compensation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    create_batch = FileBatch(
        files=(FileChange(path=Path("dir/sub/a.md"), before=None, after=b"hello\n"),),
        directories=(
            DirectoryChange(path=Path("dir"), action=DirectoryAction.CREATE),
            DirectoryChange(path=Path("dir/sub"), action=DirectoryAction.CREATE),
        ),
        guards={
            Path("dir"): None,
            Path("dir/sub"): None,
            Path("dir/sub/a.md"): None,
            Path(): _dir_entry(root, Path()),
        },
    )
    created_res = FileSystem(root).publish(create_batch)
    verify_batch_result(create_batch, created_res.revisions)
    assert (root / "dir/sub/a.md").read_bytes() == b"hello\n"
    assert not created_res.created

    remove_batch = FileBatch(
        files=(FileChange(path=Path("dir/sub/a.md"), before=b"hello\n", after=None),),
        directories=(
            DirectoryChange(path=Path("dir/sub"), action=DirectoryAction.REMOVE),
            DirectoryChange(path=Path("dir"), action=DirectoryAction.REMOVE),
        ),
        guards={
            Path("dir/sub/a.md"): _rev(root, Path("dir/sub/a.md")),
            Path("dir/sub"): _dir_entry(root, Path("dir/sub")),
            Path("dir"): _dir_entry(root, Path("dir")),
        },
    )

    real_rmdir = Path.rmdir

    def fail_outer_rmdir(path: Path) -> None:
        if path == root / "dir":
            raise OSError("cannot rmdir outer")
        real_rmdir(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rmdir", fail_outer_rmdir)
        with pytest.raises(CommitError) as exc_info:
            FileSystem(root).publish(remove_batch)
    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == "dir"
    assert (root / "dir/sub/a.md").read_bytes() == b"hello\n"

    # Now succeed cleanly.
    remove_batch_fresh = FileBatch(
        files=remove_batch.files,
        directories=remove_batch.directories,
        guards={
            Path("dir/sub/a.md"): _rev(root, Path("dir/sub/a.md")),
            Path("dir/sub"): _dir_entry(root, Path("dir/sub")),
            Path("dir"): _dir_entry(root, Path("dir")),
        },
    )
    removed_res = FileSystem(root).publish(remove_batch_fresh)
    verify_batch_result(remove_batch_fresh, removed_res.revisions)
    assert not (root / "dir").exists()


def test_created_directories_cleanup_skips_populated_and_reports_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    empty_dir = root / "empty"
    populated_dir = root / "populated"
    replaced_dir = root / "replaced"
    warn_dir = root / "warn"
    for folder in (empty_dir, populated_dir, replaced_dir, warn_dir):
        folder.mkdir()
    (populated_dir / "keep.txt").write_bytes(b"keep")
    created = {
        Path("empty"): FileIdentity.from_stat(empty_dir.lstat()),
        Path("populated"): FileIdentity.from_stat(populated_dir.lstat()),
        Path("replaced"): FileIdentity(0, 999_999_999),
        Path("warn"): FileIdentity.from_stat(warn_dir.lstat()),
    }

    real_rmdir = Path.rmdir

    def fail_warn_rmdir(path: Path) -> None:
        if path == warn_dir:
            raise PermissionError("access denied")
        real_rmdir(path)

    monkeypatch.setattr(Path, "rmdir", fail_warn_rmdir)
    batch = FileBatch(files=(), cleanup=created)
    result = FileSystem(root).publish(batch)
    assert not empty_dir.exists()
    assert populated_dir.is_dir()
    assert (populated_dir / "keep.txt").read_bytes() == b"keep"
    assert replaced_dir.is_dir()
    assert warn_dir.is_dir()
    assert len(result.cleanup_warnings) == 1
    assert "warn" in result.cleanup_warnings[0]


# ---------------------------------------------------------------------------
# Additional edge cases: Windows junctions, post-replace recovery, grouped moves,
# TOCTOU guard matrix, foreign compensation, fallback collision, lock cancel
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="Windows NTFS junction test")
def test_windows_junction_rejected_by_resolve_state_dir_and_lock(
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
    with pytest.raises(StorageError, match="SYMLINK_UNSUPPORTED"):
        resolve_rename_path(root, "alias/doc.md")

    state_target = root / "state_target"
    state_target.mkdir()
    lock_junction = lock_file_path(root)
    lock_junction.parent.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(state_target), str(lock_junction))
    with (
        pytest.raises(StorageError, match="Unsafe workspace lock"),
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
    with pytest.raises(StorageError, match="SYMLINK_UNSUPPORTED"):
        resolve_rename_path(root, "alias/doc.md")

    lock_path = lock_file_path(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_bytes(b"")

    def fake_lock_junction(path: Path) -> bool:
        return path == lock_path

    monkeypatch.setattr(Path, "is_junction", fake_lock_junction)
    with (
        pytest.raises(StorageError, match="Unsafe workspace lock"),
        WorkspaceLock(root, timeout=0),
    ):
        pass


def test_end_to_end_s15_extract_and_f03_cleanup_on_real_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    guide = root / "guide.md"
    index = root / "index.md"
    guide_raw = b"# Guide\n\n## Installation\n\n### Linux\n\nRun uv.\n"
    index_raw = b"[Linux](guide.md#linux)\n"
    guide.write_bytes(guide_raw)
    index.write_bytes(index_raw)

    move = Move(
        source=VfsPath.parse("guide.md/# Guide/## Installation"),
        destination=VfsDestination(VfsPath.parse("tutorials/setup.md")),
    )
    tx, _ = plan(FileSystem(root), (move,), repair_links=True)
    candidate = tx.revalidate(FileSystem(root))

    # Inject S15 failure on donor write after receiver & tutorials/ were created.
    real_replace = os.replace
    seen_receiver: list[bool] = []
    with monkeypatch.context() as patch:

        def fail_donor(
            src: str | os.PathLike[str], dst: str | os.PathLike[str]
        ) -> None:
            if Path(dst) == guide:
                seen_receiver.append((root / "tutorials/setup.md").exists())
                raise OSError("S15 donor write failure")
            real_replace(src, dst)

        patch.setattr(os, "replace", fail_donor)
        with pytest.raises(CommitError) as exc_info:
            FileSystem(root).publish(candidate.candidate.batch)
    assert seen_receiver == [True]
    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == "guide.md"
    assert guide.read_bytes() == guide_raw
    assert index.read_bytes() == index_raw
    assert not (root / "tutorials").exists()

    # Apply cleanly now.
    validated = tx.revalidate(FileSystem(root))
    result = FileSystem(root).publish(validated.candidate.batch)
    committed = validated.commit(result)
    assert set(result.created) == {Path("tutorials")}
    assert (root / "tutorials/setup.md").exists()
    assert b"tutorials/setup.md#linux" in index.read_bytes()

    # Adding a new link to the extracted receiver warns on undo rather than blocking it.
    extra = root / "extra.md"
    extra.write_bytes(b"See [Setup](tutorials/setup.md).\n")
    warned_inv = committed.prepare_undo(FileSystem(root))
    assert any("Unresolved reference" in w for w in warned_inv.inverse.effects.warnings)
    assert (root / "tutorials/setup.md").exists()
    extra.unlink()

    # Undo cleanly removes receiver and tracked empty tutorials/ parent.
    inverse = committed.prepare_undo(FileSystem(root))
    FileSystem(root).publish(inverse.inverse.batch)
    assert guide.read_bytes() == guide_raw
    assert index.read_bytes() == index_raw
    assert not (root / "tutorials").exists()


@pytest.mark.parametrize(
    "after_replace", [False, True], ids=["before-replace", "after-replace"]
)
def test_two_donor_merge_second_donor_failure_restores_all_with_refreshed_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_replace: bool
) -> None:
    root = tmp_path.resolve()
    a_rel, b_rel, merged_rel = Path("a.md"), Path("b.md"), Path("merged.md")
    (root / a_rel).write_bytes(b"one\n")
    (root / b_rel).write_bytes(b"two\n")
    (root / merged_rel).write_bytes(b"intro\n")
    guards = {rel: _rev(root, rel) for rel in (a_rel, b_rel, merged_rel)}
    batch = FileBatch(
        files=(
            FileChange(path=a_rel, before=b"one\n", after=None),
            FileChange(path=b_rel, before=b"two\n", after=b""),
            FileChange(path=merged_rel, before=b"intro\n", after=b"intro\none\ntwo\n"),
        ),
        dependencies=(
            WriteDependency(donor=a_rel, receiver=merged_rel),
            WriteDependency(donor=b_rel, receiver=merged_rel),
        ),
        guards=guards,
    )
    real_replace = os.replace
    armed = True
    observations: list[tuple[bool, bytes]] = []

    def fail_b(source: str | os.PathLike[str], dest: str | os.PathLike[str]) -> None:
        nonlocal armed
        if Path(dest) == root / b_rel and armed:
            armed = False
            observations.append(
                ((root / a_rel).exists(), (root / merged_rel).read_bytes())
            )
            if after_replace:
                real_replace(source, dest)
            raise OSError("b failed")
        real_replace(source, dest)

    monkeypatch.setattr(os, "replace", fail_b)
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)
    assert observations == [(False, b"intro\none\ntwo\n")]
    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == b_rel.as_posix()
    assert (root / a_rel).read_bytes() == b"one\n"
    assert (root / b_rel).read_bytes() == b"two\n"
    assert (root / merged_rel).read_bytes() == b"intro\n"


def test_moved_file_rewrite_failure_after_replace_reverses_directory_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    src_dir = root / "docs"
    src_dir.mkdir()
    (src_dir / "a.md").write_bytes(b"[img](x.png)\n")
    (src_dir / "b.md").write_bytes(b"[img](y.png)\n")
    (src_dir / "asset.png").write_bytes(b"PNG")
    ref_rel = Path("ref.md")
    (root / ref_rel).write_bytes(b"[a](docs/a.md)\n")
    move = FsMove(
        source=Path("docs"),
        destination=Path("learning"),
        members=(
            _dir_entry(root, Path("docs")),
            _file_entry(root, Path("docs/a.md")),
            _file_entry(root, Path("docs/b.md")),
            _file_entry(root, Path("docs/asset.png")),
        ),
    )
    batch = FileBatch(
        files=(
            FileChange(
                path=ref_rel,
                before=b"[a](docs/a.md)\n",
                after=b"[a](learning/a.md)\n",
            ),
            FileChange(
                path=Path("learning/a.md"),
                before=b"[img](x.png)\n",
                after=b"[img](../x.png)\n",
            ),
            FileChange(
                path=Path("learning/b.md"),
                before=b"[img](y.png)\n",
                after=b"[img](../y.png)\n",
            ),
        ),
        relocations=(move,),
        guards={
            ref_rel: _rev(root, ref_rel),
            Path("docs/a.md"): _rev(root, Path("docs/a.md")),
            Path("docs/b.md"): _rev(root, Path("docs/b.md")),
            Path("docs/asset.png"): _file_entry(root, Path("docs/asset.png")),
            Path("docs"): _dir_entry(root, Path("docs")),
            Path("learning"): None,
            Path(): _dir_entry(root, Path()),
        },
    )
    real_replace = os.replace
    armed = True

    def fail_b_after_replace(
        source: str | os.PathLike[str], dest: str | os.PathLike[str]
    ) -> None:
        nonlocal armed
        if Path(dest) == root / "learning/b.md" and armed:
            armed = False
            real_replace(source, dest)
            raise OSError("b post-replace failed")
        real_replace(source, dest)

    monkeypatch.setattr(os, "replace", fail_b_after_replace)
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)
    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == "learning/b.md"
    assert not (root / "learning").exists()
    assert (root / "docs/a.md").read_bytes() == b"[img](x.png)\n"
    assert (root / "docs/b.md").read_bytes() == b"[img](y.png)\n"
    assert (root / "docs/asset.png").read_bytes() == b"PNG"
    assert (root / ref_rel).read_bytes() == b"[a](docs/a.md)\n"


def test_grouped_relocations_compensate_first_move_when_second_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    (root / "a.md").write_bytes(b"A\n")
    (root / "b.md").write_bytes(b"B\n")
    move_a = FsMove(
        source=Path("a.md"),
        destination=Path("learning/a.md"),
        members=(_file_entry(root, Path("a.md")),),
    )
    move_b = FsMove(
        source=Path("b.md"),
        destination=Path("learning/b.md"),
        members=(_file_entry(root, Path("b.md")),),
    )
    batch = FileBatch(
        files=(),
        relocations=(move_a, move_b),
        guards={
            Path("a.md"): _file_entry(root, Path("a.md")),
            Path("b.md"): _file_entry(root, Path("b.md")),
            Path("learning"): None,
            Path("learning/a.md"): None,
            Path("learning/b.md"): None,
            Path(): _dir_entry(root, Path()),
        },
    )
    real_rename = os.rename
    moved_first: list[bytes] = []

    def fail_second_move(
        src: str | os.PathLike[str], dst: str | os.PathLike[str]
    ) -> None:
        if Path(src) == root / "b.md":
            moved_first.append((root / "learning/a.md").read_bytes())
            raise OSError("second rename failed")
        real_rename(src, dst)

    monkeypatch.setattr(os, "rename", fail_second_move)
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)
    assert moved_first == [b"A\n"]
    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == "b.md"
    assert (root / "a.md").read_bytes() == b"A\n"
    assert (root / "b.md").read_bytes() == b"B\n"
    assert not (root / "learning").exists()


@pytest.mark.parametrize("drift", ["modified", "deleted", "occupied", "dir_changed"])
def test_toctou_guards_reject_pre_write_drift(tmp_path: Path, drift: str) -> None:
    root = tmp_path.resolve()
    doc = root / "doc.md"
    doc.write_bytes(b"old\n")
    sub = root / "sub"
    sub.mkdir()
    guards: dict[Path, FileRevision | FsEntry | None] = {
        Path("doc.md"): _rev(root, Path("doc.md")),
        Path("absent.md"): None,
        Path("sub"): _dir_entry(root, Path("sub")),
    }
    if drift == "modified":
        doc.write_bytes(b"external\n")
    elif drift == "deleted":
        doc.unlink()
    elif drift == "occupied":
        (root / "absent.md").write_bytes(b"claimed\n")
    else:
        sub.rmdir()
        sub.write_bytes(b"now a file")

    batch = FileBatch(
        files=(FileChange(path=Path("doc.md"), before=b"old\n", after=b"new\n"),),
        guards=guards,
    )
    with pytest.raises(TransactionError) as exc_info:
        FileSystem(root).publish(batch)
    assert exc_info.value.code is TransactionCode.FILE_CHANGED
    if drift == "occupied":
        assert (root / "absent.md").read_bytes() == b"claimed\n"


def test_foreign_replacement_before_compensation_raises_manual_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    (root / "first.md").write_bytes(b"one\n")
    (root / "second.md").write_bytes(b"two\n")
    guards = {
        Path("first.md"): _rev(root, Path("first.md")),
        Path("second.md"): _rev(root, Path("second.md")),
    }
    batch = FileBatch(
        files=(
            FileChange(path=Path("first.md"), before=b"one\n", after=b"one-new\n"),
            FileChange(path=Path("second.md"), before=b"two\n", after=b"two-new\n"),
        ),
        guards=guards,
    )
    real_replace = os.replace

    def tamper_first_and_fail_second(
        source: str | os.PathLike[str], dest: str | os.PathLike[str]
    ) -> None:
        if Path(dest) == root / "second.md":
            (root / "first.md").write_bytes(b"foreign-writer\n")
            raise OSError("second write failed")
        real_replace(source, dest)

    monkeypatch.setattr(os, "replace", tamper_first_and_fail_second)
    with pytest.raises(TransactionError) as exc_info:
        FileSystem(root).publish(batch)
    assert exc_info.value.code is TransactionCode.MANUAL_RECOVERY
    assert "first.md" in exc_info.value.uncertain_paths
    assert (root / "first.md").read_bytes() == b"foreign-writer\n"
    assert (root / "second.md").read_bytes() == b"two\n"


def test_exclusive_fallback_collision_reports_file_changed_and_preserves_foreign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    dest = root / "new.md"

    def collide_link(*_args: object, **_kwargs: object) -> None:
        dest.write_bytes(b"foreign\n")
        raise OSError(errno.ENOTSUP, "hard links unsupported")

    monkeypatch.setattr(os, "link", collide_link)
    batch = FileBatch(
        files=(FileChange(path=Path("new.md"), before=None, after=b"ours\n"),),
        guards={Path("new.md"): None, Path(): _dir_entry(root, Path())},
    )
    with pytest.raises(TransactionError) as exc_info:
        FileSystem(root).publish(batch)
    assert exc_info.value.code is TransactionCode.FILE_CHANGED
    assert dest.read_bytes() == b"foreign\n"
    assert not list(root.glob(".mdrefit.tmp-*"))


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


@pytest.mark.parametrize(
    "tamper_target", ["receiver", "donor"], ids=["tamper-receiver", "tamper-donor"]
)
def test_s01_transfer_manual_recovery_still_rolls_back_unrelated_referrer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper_target: str
) -> None:
    root = tmp_path.resolve()
    guide_rel = Path("guide.md")
    index_rel = Path("index.md")
    receiver_rel = Path("tutorials/setup.md")
    guide_raw = b"# Guide\n\n## Install\n\nBody.\n"
    index_raw = b"[Install](guide.md#install)\n"
    (root / guide_rel).write_bytes(guide_raw)
    (root / index_rel).write_bytes(index_raw)
    batch = FileBatch(
        files=(
            FileChange(path=guide_rel, before=guide_raw, after=b"# Guide\n"),
            FileChange(
                path=index_rel,
                before=index_raw,
                after=b"[Install](tutorials/setup.md#install)\n",
            ),
            FileChange(path=receiver_rel, before=None, after=b"# Install\n\nBody.\n"),
        ),
        dependencies=(WriteDependency(donor=guide_rel, receiver=receiver_rel),),
        guards={
            guide_rel: _rev(root, guide_rel),
            index_rel: _rev(root, index_rel),
            receiver_rel: None,
            Path("tutorials"): None,
            Path(): _dir_entry(root, Path()),
        },
    )
    real_replace = os.replace
    armed = True

    def inject_tamper(
        source: str | os.PathLike[str], dest: str | os.PathLike[str]
    ) -> None:
        nonlocal armed
        if tamper_target == "receiver" and Path(dest) == root / index_rel and armed:
            armed = False
            real_replace(source, dest)
            (root / receiver_rel).write_bytes(b"foreign-receiver\n")
            return
        if tamper_target == "donor" and Path(dest) == root / guide_rel and armed:
            armed = False
            real_replace(source, dest)
            (root / guide_rel).write_bytes(b"foreign-donor\n")
            raise OSError("donor replace failed")
        real_replace(source, dest)

    monkeypatch.setattr(os, "replace", inject_tamper)
    if tamper_target == "receiver":
        # Without post-write survivor re-reads (F17), concurrent receiver edits after write
        # do not abort publication or overwrite the foreign bytes.
        FileSystem(root).publish(batch)
        assert (root / receiver_rel).read_bytes() == b"foreign-receiver\n"
        assert (root / guide_rel).read_bytes() == b"# Guide\n"
        assert (
            root / index_rel
        ).read_bytes() == b"[Install](tutorials/setup.md#install)\n"
        return

    with pytest.raises(TransactionError) as exc_info:
        FileSystem(root).publish(batch)

    assert exc_info.value.code is TransactionCode.MANUAL_RECOVERY
    # Unrelated referrer index.md and untouched receiver roll back cleanly when donor drifts.
    assert (root / index_rel).read_bytes() == index_raw
    assert not (root / receiver_rel).exists()
    assert guide_rel.as_posix() in exc_info.value.uncertain_paths
    assert (root / guide_rel).read_bytes() == b"foreign-donor\n"


@pytest.mark.parametrize(
    "verification_fault", ["mismatch", "oserror"], ids=["drift", "oserror"]
)
def test_post_rollback_verification_failure_records_uncertain_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verification_fault: str
) -> None:
    root = tmp_path.resolve()
    first_rel, second_rel = Path("first.md"), Path("second.md")
    (root / first_rel).write_bytes(b"old-1\n")
    (root / second_rel).write_bytes(b"old-2\n")
    batch = FileBatch(
        files=(
            FileChange(path=first_rel, before=b"old-1\n", after=b"new-1\n"),
            FileChange(path=second_rel, before=b"old-2\n", after=b"new-2\n"),
        ),
        guards={
            first_rel: _rev(root, first_rel),
            second_rel: _rev(root, second_rel),
        },
    )
    real_replace = os.replace
    real_read_opt = compensation.read_optional_current
    rolled_back_first = False

    def fail_second(
        source: str | os.PathLike[str], dest: str | os.PathLike[str]
    ) -> None:
        nonlocal rolled_back_first
        if Path(dest) == root / second_rel:
            raise OSError("second write failed")
        real_replace(source, dest)
        if (
            Path(dest) == root / first_rel
            and (root / first_rel).read_bytes() == b"old-1\n"
        ):
            rolled_back_first = True

    def disrupt_verify(
        base: Path, target: Path, *, check_casing: bool = False
    ) -> FileRevision | None:
        if rolled_back_first and target == root / first_rel:
            if verification_fault == "oserror":
                raise OSError("cannot stat rolled-back file")
            target.write_bytes(b"late-drift\n")
        return real_read_opt(base, target, check_casing=check_casing)

    monkeypatch.setattr(os, "replace", fail_second)
    monkeypatch.setattr(compensation, "read_optional_current", disrupt_verify)
    with pytest.raises(TransactionError) as exc_info:
        FileSystem(root).publish(batch)
    assert exc_info.value.code is TransactionCode.MANUAL_RECOVERY
    assert first_rel.as_posix() in exc_info.value.uncertain_paths


@pytest.mark.skipif(os.name != "nt", reason="Windows case-only rename check")
def test_unlink_file_rejects_windows_case_only_rename_before_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    first_rel = Path("first.md")
    victim_rel = Path("Readme.md")
    (root / first_rel).write_bytes(b"old\n")
    (root / victim_rel).write_bytes(b"# Victim\n")
    batch = FileBatch(
        files=(
            FileChange(path=first_rel, before=b"old\n", after=b"new\n"),
            FileChange(path=victim_rel, before=b"# Victim\n", after=None),
        ),
        guards={
            first_rel: _rev(root, first_rel),
            victim_rel: _rev(root, victim_rel),
        },
    )
    real_replace = os.replace

    def case_rename_victim_after_first(
        source: str | os.PathLike[str], dest: str | os.PathLike[str]
    ) -> None:
        real_replace(source, dest)
        if (
            Path(dest) == root / first_rel
            and (root / first_rel).read_bytes() == b"new\n"
        ):
            os.rename(root / "Readme.md", root / "readme.md")

    monkeypatch.setattr(os, "replace", case_rename_victim_after_first)
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)
    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == victim_rel.as_posix()
    assert (root / first_rel).read_bytes() == b"old\n"
    assert any(p.name == "readme.md" for p in root.iterdir())
    assert (root / "readme.md").read_bytes() == b"# Victim\n"


def test_read_revision_rejects_identity_change_between_lstat_and_fstat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F04: read_revision detects file replacement between lstat and open."""
    from mdrefit.storage.workspace import read_revision

    target = tmp_path / "doc.md"
    target.write_bytes(b"hello\n")
    real_fstat = os.fstat

    def shifted_fstat(fd: int) -> os.stat_result:
        values = list(real_fstat(fd))
        values[stat.ST_INO] += 1
        return os.stat_result(values)

    monkeypatch.setattr(os, "fstat", shifted_fstat)
    with pytest.raises(StorageError) as exc:
        read_revision(target)
    assert exc.value.code is StorageErrorCode.INVALID_WORKSPACE


@pytest.mark.parametrize(
    "code", [StorageErrorCode.SYMLINK_UNSUPPORTED, StorageErrorCode.FILE_TOO_LARGE]
)
def test_verify_revision_guard_propagates_non_drift_storage_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: StorageErrorCode
) -> None:
    """F05: SYMLINK_UNSUPPORTED and FILE_TOO_LARGE are not masked as FILE_CHANGED."""
    from mdrefit.storage import fs_staging

    target = tmp_path / "doc.md"
    target.write_bytes(b"hello\n")
    expected = _rev(tmp_path, Path("doc.md"))

    def fail_read(_root: Path, _abs: Path) -> FileRevision:
        raise StorageError(code, "non-drift error")

    monkeypatch.setattr(fs_staging, "read_current", fail_read)
    with pytest.raises(StorageError) as exc:
        fs_staging._verify_revision_guard(tmp_path, Path("doc.md"), target, expected)  # pyright: ignore[reportPrivateUsage]
    assert exc.value.code is code


def test_compensation_rolls_back_earlier_write_when_move_resolution_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F06: Attempted move resolution errors still roll back completed earlier writes."""
    root = tmp_path.resolve()
    a_rel, b_rel = Path("a.md"), Path("b.md")
    (root / a_rel).write_bytes(b"before-a\n")
    (root / b_rel).write_bytes(b"before-b\n")
    batch = FileBatch(
        files=(FileChange(path=a_rel, before=b"before-a\n", after=b"after-a\n"),),
        relocations=(
            FsMove(
                source=b_rel,
                destination=Path("moved.md"),
                members=(_file_entry(root, b_rel),),
            ),
        ),
        guards={
            a_rel: _rev(root, a_rel),
            b_rel: _file_entry(root, b_rel),
            Path("moved.md"): None,
            Path(): _dir_entry(root, Path()),
        },
    )
    real_rename = os.rename

    def fail_rename(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(src) == root / b_rel:
            raise OSError("rename failed")
        real_rename(src, dst)

    def fail_resolve(self: compensation.BatchCompensator) -> None:
        del self
        raise OSError("cannot inspect attempted move")

    monkeypatch.setattr(os, "rename", fail_rename)
    monkeypatch.setattr(
        compensation.BatchCompensator, "_resolve_attempted_move", fail_resolve
    )
    with pytest.raises(TransactionError) as exc:
        FileSystem(root).publish(batch)
    assert exc.value.code is TransactionCode.MANUAL_RECOVERY
    assert (root / a_rel).read_bytes() == b"before-a\n"


def test_publication_guards_reject_drift_and_compensate_created_dirs(
    tmp_path: Path,
) -> None:
    """Reject drifted revision/guard before write, foreign create collision, and roll back created dirs."""
    root = tmp_path.resolve()
    doc = Path("doc.md")
    (root / doc).write_bytes(b"original\n")
    stale_rev = _rev(root, doc)
    (root / doc).write_bytes(b"changed\n")

    # Replacing a file whose FileRevision drifted raises FILE_CHANGED without overwriting.
    drift_batch = FileBatch(
        files=(FileChange(path=doc, before=b"original\n", after=b"new\n"),),
        guards={doc: stale_rev},
    )
    with pytest.raises(TransactionError) as drift_err:
        FileSystem(root).publish(drift_batch)
    assert drift_err.value.code is TransactionCode.FILE_CHANGED
    assert (root / doc).read_bytes() == b"changed\n"

    # Creating a file when a foreign file occupies the vacant destination raises FILE_CHANGED.
    vacant = Path("new.md")
    (root / vacant).write_bytes(b"foreign\n")
    create_batch = FileBatch(
        files=(FileChange(path=vacant, before=None, after=b"ours\n"),),
        guards={vacant: None},
    )
    with pytest.raises(TransactionError) as occ_err:
        FileSystem(root).publish(create_batch)
    assert occ_err.value.code is TransactionCode.FILE_CHANGED
    assert (root / vacant).read_bytes() == b"foreign\n"

    # Explicit directory creation rolls back cleanly when a subsequent file write fails.
    new_dir = Path("created_dir")
    blocker = root / "blocker"
    blocker.write_bytes(b"not-a-dir")
    bad_rel = Path("blocker/file.md")
    rollback_batch = FileBatch(
        files=(FileChange(path=bad_rel, before=None, after=b"x\n"),),
        directories=(DirectoryChange(path=new_dir, action=DirectoryAction.CREATE),),
        guards={new_dir: None, bad_rel: None},
    )
    with pytest.raises((TransactionError, CommitError, StorageError)):
        FileSystem(root).publish(rollback_batch)
    assert not (root / new_dir).exists()


def test_undo_detects_kind_change_and_recreated_removed_entries(
    tmp_path: Path,
) -> None:
    """Undo refuses when a file becomes a directory or a removed entry was recreated."""
    from mdrefit.backend import Backend
    from mdrefit.domain.intents import Remove

    ws = tmp_path / "undo_ws"
    ws.mkdir()
    doc = ws / "note.md"
    doc.write_text("# Note\n\nBody.\n", encoding="utf-8")
    backend = Backend.for_workspace(ws)
    rm = backend.prepare(Remove(target=VfsPath.parse("note.md")))
    backend.apply(rm.edit_id)
    assert not doc.exists()

    # Recreating removed file as a directory blocks undo with UNDO_FILE_CHANGED.
    doc.mkdir()
    with pytest.raises(TransactionError) as kind_err:
        backend.undo(rm.edit_id)
    assert kind_err.value.code is TransactionCode.UNDO_FILE_CHANGED
    assert doc.is_dir()
