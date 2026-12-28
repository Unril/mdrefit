"""Tests for atomic real-disk publication, directory cleanup, and TOCTOU guards."""

import errno
import os
import signal
import stat
from collections.abc import Callable, Generator, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import BinaryIO

import pytest

from mdrefit.errors import (
    CommitError,
    Reason,
    StorageError,
    StorageErrorCode,
    TransactionCode,
)
from mdrefit.storage import fs_staging
from mdrefit.storage.batch import FileGuard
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
    verify_fs_relocation,
)
from mdrefit.storage.workspace import (
    FileIdentity,
    FilePermissions,
    FileRevision,
)
from tests.assertions import raises_conflict, raises_storage, raises_transaction

from .pub_helpers import dir_entry as _dir_entry
from .pub_helpers import fail_replace_once, replacement_batch
from .pub_helpers import file_entry as _file_entry
from .pub_helpers import rev as _rev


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
    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.MODIFIED):
        fs.publish(FileBatch(files=(), guards={Path("doc.md"): before}))

    doc.unlink()
    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.MISSING):
        fs.publish(FileBatch(files=(), guards={Path("doc.md"): before}))

    occupied = root / "new.md"
    occupied.write_bytes(b"taken\n")
    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.OCCUPIED):
        fs.publish(FileBatch(files=(), guards={Path("new.md"): None}))

    cased = root / "Readme.md"
    cased.write_bytes(b"# Title\n")
    rev_guard = _rev(root, Path("Readme.md"))
    entry_guard = FsEntry(Path("Readme.md"), rev_guard.identity, False)
    cased.rename(root / "readme.md")
    reason = Reason.MODIFIED if cased.exists() else Reason.MISSING
    for guard in (rev_guard, entry_guard):
        with raises_transaction(TransactionCode.FILE_CHANGED, reason=reason):
            fs.publish(FileBatch(files=(), guards={Path("Readme.md"): guard}))


def test_guard_preflight_scans_each_directory_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    directory = root / "docs"
    directory.mkdir()
    guards: dict[Path, FsEntry | FileRevision | None] = {}
    for index in range(20):
        rel = Path("docs") / f"{index}.md"
        (root / rel).write_bytes(b"content\n")
        revision = _rev(root, rel)
        guards[rel] = revision if index % 2 else FsEntry(rel, revision.identity, False)

    scans: list[Path] = []
    scandir = os.scandir

    def tracked_scandir(
        path: str | os.PathLike[str] = ".",
    ) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
        scans.append(Path(path))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", tracked_scandir)
    fs_staging.verify_guards(root, FileBatch(files=(), guards=guards))
    assert scans.count(root) == 1
    assert scans.count(directory) == 1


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
    assert existing.read_bytes() == raw_after
    assert (root / new_rel).read_bytes() == new_raw
    assert result.revisions[new_rel] == FileGuard.from_revision(_rev(root, new_rel))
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


def _disable_hard_links(
    monkeypatch: pytest.MonkeyPatch, link_errno: int = errno.ENOTSUP
) -> None:
    def unsupported_link(*_args: object, **_kwargs: object) -> None:
        raise OSError(link_errno, "hard links unsupported")

    monkeypatch.setattr(os, "link", unsupported_link)


@pytest.mark.parametrize(
    "link_errno", [errno.ENOTSUP, errno.EPERM], ids=["enotsup", "eperm"]
)
def test_publish_creation_falls_back_to_exclusive_open_without_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link_errno: int
) -> None:
    root = tmp_path.resolve()
    dest_rel = Path("new.md")

    def reject_fsync(_fd: int) -> None:
        raise AssertionError("publish must not call os.fsync")

    _disable_hard_links(monkeypatch, link_errno)
    monkeypatch.setattr(os, "fsync", reject_fsync)

    batch = FileBatch(
        files=(FileChange(path=dest_rel, before=None, after=b"# Fresh\n"),),
        guards={dest_rel: None, Path(): _dir_entry(root, Path())},
    )
    FileSystem(root).publish(batch)
    assert (root / dest_rel).read_bytes() == b"# Fresh\n"
    assert not list(root.glob(".mdrefit.tmp-*"))


def _fail_exclusive_close(
    monkeypatch: pytest.MonkeyPatch, target: Path, fail: Callable[[], None]
) -> None:
    open_exclusive = fs_staging.exclusive_open

    @contextmanager
    def fail_close(path: Path, mode: FilePermissions | None) -> Generator[BinaryIO]:
        with open_exclusive(path, mode) as stream:
            yield stream
        if path == target:
            fail()

    _disable_hard_links(monkeypatch)
    monkeypatch.setattr(fs_staging, "exclusive_open", fail_close)


@pytest.mark.parametrize("replaced", [False, True], ids=["owned", "foreign"])
@pytest.mark.parametrize(
    "phase", ["verification", "exclusive-write", "exclusive-close"]
)
def test_failed_creation_removes_only_the_owned_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, *, replaced: bool
) -> None:
    root = tmp_path.resolve()
    rel = Path("new.md")
    target = root / rel
    batch = FileBatch(
        files=(FileChange(path=rel, before=None, after=b"created"),),
        guards={rel: None, Path(): _dir_entry(root, Path())},
    )

    def fail_verification(*_args: object) -> None:
        assert target.read_bytes() == b"created"
        if replaced:
            foreign = root / "foreign.md"
            foreign.write_bytes(b"independent")
            foreign.replace(target)
        raise OSError("verification failed after creation")

    if phase == "exclusive-close":
        _fail_exclusive_close(monkeypatch, target, fail_verification)
    elif phase == "exclusive-write":
        write = fs_staging.write_contents

        def partial_write(
            stream: BinaryIO, path: Path, raw: bytes, mode: FilePermissions | None
        ) -> None:
            if path != target:
                write(stream, path, raw, mode)
                return
            stream.write(raw[:3])
            stream.flush()
            if replaced:
                target.write_bytes(b"independent")
            raise OSError(errno.ENOSPC, "disk full")

        _disable_hard_links(monkeypatch)
        monkeypatch.setattr(fs_staging, "write_contents", partial_write)
    else:
        monkeypatch.setattr(
            "mdrefit.storage.publication_session.verify_publication", fail_verification
        )
    if replaced:
        with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as error:
            FileSystem(root).publish(batch)
        assert rel.as_posix() in error.value.uncertain_paths
        assert target.read_bytes() == b"independent"
    else:
        with pytest.raises(CommitError) as error_owned:
            FileSystem(root).publish(batch)
        assert error_owned.value.path == rel.as_posix()
        assert not target.exists()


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
        with pytest.raises(CommitError) as exc_info:
            FileSystem(root).publish(batch)
        assert exc_info.value.code is TransactionCode.WRITE_FAILED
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


@pytest.mark.parametrize("phase", ["partial-write", "before-replace", "after-replace"])
def test_three_file_middle_write_failure_attributes_middle_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    root = tmp_path.resolve()
    names = ("first.md", "middle.md", "third.md")
    batch = replacement_batch(root, names, "old-", "new-")

    observed_first_at_fault: list[bytes] = []

    def fail_middle() -> OSError:
        observed_first_at_fault.append((root / "first.md").read_bytes())
        if phase == "partial-write":
            return OSError(errno.ENOSPC, "disk full")
        return OSError("injected middle write failure")

    if phase == "partial-write":
        write = fs_staging.write_contents

        def partial_write(
            stream: BinaryIO, path: Path, raw: bytes, mode: FilePermissions | None
        ) -> None:
            if raw == b"new-middle.md\n":
                stream.write(raw[:4])
                raise fail_middle()
            write(stream, path, raw, mode)

        monkeypatch.setattr(fs_staging, "write_contents", partial_write)
    else:
        fail_replace_once(
            monkeypatch,
            root / "middle.md",
            fail_middle,
            after_replace=phase == "after-replace",
        )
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
    state_at_fault: list[tuple[bool, bytes, bool]] = []

    def fail_last() -> OSError:
        state_at_fault.append(
            (
                (root / "created.md").exists(),
                (root / "replaced.md").read_bytes(),
                (root / "deleted.md").exists(),
            )
        )
        return OSError("last write failed")

    fail_replace_once(monkeypatch, root / "failed.md", fail_last, after_replace=False)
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
    assert any(p.name == "readme.md" for p in root.iterdir())
    assert not any(p.name == "Readme.md" for p in root.iterdir())
    assert result.revisions[dst_rel] == _file_entry(root, dst_rel)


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
    assert created_res.revisions[Path("dir/sub")] == _dir_entry(root, Path("dir/sub"))
    assert (root / "dir/sub/a.md").read_bytes() == b"hello\n"
    assert not created_res.created

    def fresh_remove_batch() -> FileBatch:
        return FileBatch(
            files=(
                FileChange(path=Path("dir/sub/a.md"), before=b"hello\n", after=None),
            ),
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
            FileSystem(root).publish(fresh_remove_batch())
    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == "dir"
    assert (root / "dir/sub/a.md").read_bytes() == b"hello\n"

    remove_batch = fresh_remove_batch()
    removed_res = FileSystem(root).publish(remove_batch)
    assert removed_res.revisions == {
        Path("dir/sub/a.md"): None,
        Path("dir/sub"): None,
        Path("dir"): None,
    }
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


@pytest.mark.parametrize(
    ("drift", "expected_reason"),
    [
        ("modified", Reason.MODIFIED),
        ("deleted", Reason.MISSING),
        ("occupied", Reason.OCCUPIED),
        ("dir_changed", Reason.MODIFIED),
    ],
    ids=["modified", "deleted", "occupied", "dir-changed"],
)
def test_toctou_guards_reject_pre_write_drift(
    tmp_path: Path, drift: str, expected_reason: Reason
) -> None:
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
    with raises_transaction(TransactionCode.FILE_CHANGED, reason=expected_reason):
        FileSystem(root).publish(batch)
    if drift == "occupied":
        assert (root / "absent.md").read_bytes() == b"claimed\n"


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
    with raises_transaction(TransactionCode.FILE_CHANGED):
        FileSystem(root).publish(batch)
    assert dest.read_bytes() == b"foreign\n"
    assert not list(root.glob(".mdrefit.tmp-*"))


def test_unlink_file_rejects_case_only_rename_before_deletion(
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
    with raises_storage(StorageErrorCode.INVALID_WORKSPACE):
        read_revision(target)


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

    def fail_read(
        _root: Path, _abs: Path, *, names: dict[tuple[str, ...], set[str]] | None = None
    ) -> FileRevision:
        raise StorageError(code, "non-drift error")

    batch = FileBatch(
        files=(FileChange(path=Path("doc.md"), before=b"hello\n", after=b"new\n"),),
        guards={Path("doc.md"): expected},
    )
    monkeypatch.setattr(fs_staging, "read_current", fail_read)
    with raises_storage(code):
        FileSystem(tmp_path).publish(batch)


@pytest.mark.skipif(
    Path("A") != Path("a"),
    reason="Case-folding alias check applies only on case-insensitive hosts",
)
def test_verify_relocation_rejects_case_alias_reoccupation() -> None:
    move = FsMove(
        source=Path("docs"),
        destination=Path("guides"),
        members=(
            FsEntry(Path("docs"), FileIdentity(0, 0), True),
            FsEntry(Path("docs/a.md"), FileIdentity(0, 0), False),
        ),
    )
    reoccupied = Snapshot({Path("guides/a.md"): b"# A\n", Path("DOCS/b.md"): b"# B\n"})
    with raises_conflict(Reason.OCCUPIED):
        verify_fs_relocation(FileSystem(reoccupied), move)

    nested = FsMove(
        source=Path("Docs/a.md"),
        destination=Path("other/a.md"),
        members=(FsEntry(Path("Docs/a.md"), FileIdentity(0, 0), False),),
    )
    ancestor_alias = Snapshot(
        {Path("other/a.md"): b"# A\n", Path("docs/a.md"): b"# A\n"}
    )
    with raises_conflict(Reason.OCCUPIED):
        verify_fs_relocation(FileSystem(ancestor_alias), nested)
