"""Tests for atomic real-disk publication, directory cleanup, and TOCTOU guards."""

import errno
import os
import signal
import stat
from collections.abc import Callable, Generator, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Literal

import pytest

from mdrefit.domain.text import FileTextFormat
from mdrefit.errors import (
    CommitError,
    Reason,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from mdrefit.storage import fs_staging
from mdrefit.storage.batch import (
    DirectoryAction,
    DirectoryChange,
    FileBatch,
    FileChange,
    FileGuard,
    FsEntry,
    FsMove,
    PhysicalEvidence,
)
from mdrefit.storage.evidence import verify_fs_relocation
from mdrefit.storage.filesystem import FileSystem, Snapshot
from mdrefit.storage.workspace import (
    FileIdentity,
    FilePermissions,
    FileRevision,
)
from tests.assertions import (
    raises_conflict,
    raises_storage,
    raises_transaction,
    snapshot_tree,
)

from .pub_helpers import (
    create_symlink_or_skip,
    dir_entry,
    fail_replace_once,
    patch_uncertain_creation,
    replacement_batch,
)
from .pub_helpers import disable_hard_links as _disable_hard_links
from .pub_helpers import file_entry as _file_entry
from .pub_helpers import rev as _rev


def test_publish_rejects_snapshot_reader() -> None:
    fs = FileSystem(Snapshot({PurePosixPath("a.md"): b"hello\n"}))
    batch = FileBatch(files=())
    with pytest.raises(RuntimeError, match="Snapshot"):
        fs.publish(batch)


def test_empty_batch_skips_signal_change_and_verifies_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    doc = root / "doc.md"
    doc.write_bytes(b"hello\n")
    before = _rev(root, PurePosixPath("doc.md"))

    def default_handler(_signum: int) -> object:
        return signal.default_int_handler

    def unexpected_signal_change(_signum: int, _handler: object) -> None:
        pytest.fail("An empty batch must not change signal handlers")

    monkeypatch.setattr(signal, "getsignal", default_handler)
    monkeypatch.setattr(signal, "signal", unexpected_signal_change)

    fs = FileSystem(root)
    result = fs.publish(FileBatch(files=(), guards={PurePosixPath("doc.md"): before}))
    assert result == PhysicalEvidence()

    doc.write_bytes(b"drifted\n")
    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.MODIFIED):
        fs.publish(FileBatch(files=(), guards={PurePosixPath("doc.md"): before}))

    doc.unlink()
    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.MISSING):
        fs.publish(FileBatch(files=(), guards={PurePosixPath("doc.md"): before}))

    occupied = root / "new.md"
    occupied.write_bytes(b"taken\n")
    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.OCCUPIED):
        fs.publish(FileBatch(files=(), guards={PurePosixPath("new.md"): None}))

    cased = root / "Readme.md"
    cased.write_bytes(b"# Title\n")
    rev_guard = _rev(root, PurePosixPath("Readme.md"))
    entry_guard = FsEntry(PurePosixPath("Readme.md"), rev_guard.identity, False)
    cased.rename(root / "readme.md")
    reason = Reason.MODIFIED if cased.exists() else Reason.MISSING
    for guard in (rev_guard, entry_guard):
        with raises_transaction(TransactionCode.FILE_CHANGED, reason=reason):
            fs.publish(FileBatch(files=(), guards={PurePosixPath("Readme.md"): guard}))


def test_guard_preflight_scans_each_directory_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    directory = root / "docs"
    directory.mkdir()
    guards: dict[PurePosixPath, FsEntry | FileRevision | None] = {}
    for index in range(20):
        rel = PurePosixPath("docs") / f"{index}.md"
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
    before_rev = _rev(root, PurePosixPath("doc.md"))

    new_rel = PurePosixPath("nested/deep/created.md")
    new_raw = b"# Created\n"
    batch = FileBatch(
        files=(
            FileChange(
                path=PurePosixPath("doc.md"),
                before=raw_before,
                after=raw_after,
                format=FileTextFormat(bom=True, newline="\r\n"),
            ),
            FileChange(path=new_rel, before=None, after=new_raw),
        ),
        guards={
            PurePosixPath("doc.md"): before_rev,
            new_rel: None,
            PurePosixPath("nested/deep"): None,
            PurePosixPath("nested"): None,
            PurePosixPath(): dir_entry(root, PurePosixPath()),
        },
    )

    result = FileSystem(root).publish(batch)
    assert existing.read_bytes() == raw_after
    assert (root / new_rel).read_bytes() == new_raw
    assert result.revisions[new_rel] == FileGuard.from_revision(_rev(root, new_rel))
    assert set(result.created) == {
        PurePosixPath("nested"),
        PurePosixPath("nested/deep"),
    }
    assert result.cleanup_warnings == ()
    assert not list(root.rglob(".mdrefit.tmp-*"))


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX permission bits")
def test_publish_preserves_posix_mode(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    doc = root / "doc.md"
    doc.write_bytes(b"old\n")
    doc.chmod(0o640)
    before = _rev(root, PurePosixPath("doc.md"))
    batch = FileBatch(
        files=(
            FileChange(path=PurePosixPath("doc.md"), before=b"old\n", after=b"new\n"),
        ),
        guards={PurePosixPath("doc.md"): before},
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
    dest_rel = PurePosixPath("new.md")

    def reject_fsync(_fd: int) -> None:
        raise AssertionError("publish must not call os.fsync")

    _disable_hard_links(monkeypatch, link_errno)
    monkeypatch.setattr(os, "fsync", reject_fsync)

    batch = FileBatch(
        files=(FileChange(path=dest_rel, before=None, after=b"# Fresh\n"),),
        guards={dest_rel: None, PurePosixPath(): dir_entry(root, PurePosixPath())},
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


def _fail_exclusive_write(
    monkeypatch: pytest.MonkeyPatch,
    target: Path,
    *,
    replaced: bool,
    unknown_offset: bool,
) -> None:
    write = fs_staging.write_contents

    def unavailable_offset(*_args: object) -> int:
        raise OSError("cannot seek")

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
        if unknown_offset:
            monkeypatch.setattr(os, "lseek", unavailable_offset)
        raise OSError(errno.ENOSPC, "disk full")

    _disable_hard_links(monkeypatch)
    monkeypatch.setattr(fs_staging, "write_contents", partial_write)


@pytest.mark.parametrize("replaced", [False, True], ids=["owned", "foreign"])
@pytest.mark.parametrize(
    "phase", ["verification", "exclusive-write", "exclusive-close", "unknown-offset"]
)
def test_failed_creation_removes_only_the_owned_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, *, replaced: bool
) -> None:
    root = tmp_path.resolve()
    rel = PurePosixPath("new.md")
    target = root / rel
    batch = FileBatch(
        files=(FileChange(path=rel, before=None, after=b"created"),),
        guards={rel: None, PurePosixPath(): dir_entry(root, PurePosixPath())},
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
    elif phase in {"exclusive-write", "unknown-offset"}:
        _fail_exclusive_write(
            monkeypatch,
            target,
            replaced=replaced,
            unknown_offset=phase == "unknown-offset",
        )
    else:
        monkeypatch.setattr(
            "mdrefit.storage.publication_session.verify_publication", fail_verification
        )
    if replaced or phase == "unknown-offset":
        with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as error:
            FileSystem(root).publish(batch)
        assert error.value.uncertain_paths == (rel.as_posix(),)
        assert target.read_bytes() == (b"independent" if replaced else b"cre")
        if phase == "unknown-offset":
            assert error.value.__cause__ is not None
            assert "disk full" in str(error.value.__cause__.__cause__)
    else:
        with pytest.raises(CommitError) as error_owned:
            FileSystem(root).publish(batch)
        assert error_owned.value.path == rel.as_posix()
        assert not target.exists()


def _install_dir_creation_race(
    monkeypatch: pytest.MonkeyPatch, target: Path, *, via_fallback: bool
) -> None:
    """Create a racing directory at target right before hard-link or exclusive-open creation."""
    if via_fallback:
        real_open = fs_staging.exclusive_open

        def race_open(path: Path, mode: FilePermissions | None) -> BinaryIO:
            if path == target:
                target.mkdir()
            return real_open(path, mode)

        _disable_hard_links(monkeypatch)
        monkeypatch.setattr(fs_staging, "exclusive_open", race_open)
        return

    real_link = os.link

    def race_link(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst) == target:
            target.mkdir()
        real_link(src, dst)

    monkeypatch.setattr(os, "link", race_link)


@pytest.mark.parametrize(
    "via_fallback", [False, True], ids=["os-link", "exclusive-open"]
)
def test_publish_single_creation_race_with_directory_raises_occupied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, via_fallback: bool
) -> None:
    """A racing directory at a single creation target fails OCCUPIED without removing the dir."""
    root = tmp_path.resolve()
    target_rel = PurePosixPath("new.md")
    target = root / target_rel
    batch = FileBatch(
        files=(FileChange(path=target_rel, before=None, after=b"# New\n"),),
        guards={target_rel: None},
    )
    _install_dir_creation_race(monkeypatch, target, via_fallback=via_fallback)

    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.OCCUPIED):
        FileSystem(root).publish(batch)

    assert target.is_dir()


@pytest.mark.parametrize(
    "via_fallback", [False, True], ids=["os-link", "exclusive-open"]
)
def test_publish_multi_creation_race_with_directory_rolls_back_earlier_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, via_fallback: bool
) -> None:
    """A racing directory after an earlier write rolls back safely and reports OCCUPIED cause."""
    root = tmp_path.resolve()
    earlier_rel = PurePosixPath("a.md")
    target_rel = PurePosixPath("new.md")
    target = root / target_rel
    (root / earlier_rel).write_bytes(b"before\n")
    batch = FileBatch(
        files=(
            FileChange(path=earlier_rel, before=b"before\n", after=b"after\n"),
            FileChange(path=target_rel, before=None, after=b"# New\n"),
        ),
        guards={earlier_rel: _rev(root, earlier_rel), target_rel: None},
    )
    _install_dir_creation_race(monkeypatch, target, via_fallback=via_fallback)

    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)

    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == target_rel.as_posix()
    cause = exc_info.value.__cause__
    assert isinstance(cause, TransactionError)
    assert cause.code is TransactionCode.FILE_CHANGED
    assert cause.reason is Reason.OCCUPIED
    assert (root / earlier_rel).read_bytes() == b"before\n"
    assert target.is_dir()


def test_publish_try_link_fallback_detects_racing_directory_as_occupied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ENOTSUP fallback after a racing directory appears reports OCCUPIED without reading it."""
    root = tmp_path.resolve()
    target_rel = PurePosixPath("new.md")
    target = root / target_rel
    batch = FileBatch(
        files=(FileChange(path=target_rel, before=None, after=b"# New\n"),),
        guards={target_rel: None},
    )

    def race_dir_and_enotsup(
        _src: str | os.PathLike[str], dst: str | os.PathLike[str]
    ) -> None:
        if Path(dst) == target:
            target.mkdir()
        raise OSError(errno.ENOTSUP, "hard links unsupported")

    monkeypatch.setattr(os, "link", race_dir_and_enotsup)

    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.OCCUPIED):
        FileSystem(root).publish(batch)

    assert target.is_dir()


def test_publish_try_link_eperm_with_genuine_foreign_file_reports_occupied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EPERM colliding with a genuine pre-existing foreign file reports OCCUPIED."""
    root = tmp_path.resolve()
    target_rel = PurePosixPath("new.md")
    target = root / target_rel
    batch = FileBatch(
        files=(FileChange(path=target_rel, before=None, after=b"# New\n"),),
        guards={target_rel: None},
    )

    def foreign_file_and_eperm(
        _src: str | os.PathLike[str], dst: str | os.PathLike[str]
    ) -> None:
        if Path(dst) == target:
            target.write_bytes(b"foreign\n")
        raise PermissionError(errno.EPERM, "access denied")

    monkeypatch.setattr(os, "link", foreign_file_and_eperm)

    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.OCCUPIED):
        FileSystem(root).publish(batch)

    assert target.read_bytes() == b"foreign\n"


def test_publish_creation_race_with_unreadable_foreign_file_reports_occupied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FileExistsError colliding with an unreadable foreign regular file reports OCCUPIED."""
    root = tmp_path.resolve()
    target_rel = PurePosixPath("new.md")
    target = root / target_rel
    batch = FileBatch(
        files=(FileChange(path=target_rel, before=None, after=b"# New\n"),),
        guards={target_rel: None},
    )
    real_link = os.link

    def race_foreign_file(
        src: str | os.PathLike[str], dst: str | os.PathLike[str]
    ) -> None:
        if Path(dst) == target:
            target.write_bytes(b"foreign\n")
        real_link(src, dst)

    def unreadable(*_args: object, **_kwargs: object) -> FileRevision | None:
        raise StorageError(StorageErrorCode.FILE_TOO_LARGE, "too big")

    monkeypatch.setattr(os, "link", race_foreign_file)
    monkeypatch.setattr(
        "mdrefit.storage.publication_session.read_optional_current", unreadable
    )

    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.OCCUPIED):
        FileSystem(root).publish(batch)

    assert target.read_bytes() == b"foreign\n"


@pytest.mark.parametrize(
    ("failure", "expected_bytes"),
    [
        pytest.param("fstat-denied", b"", id="fstat-denied"),
        pytest.param(
            "write-denied-lseek-failed", b"# ", id="write-denied-lseek-failed"
        ),
    ],
)
def test_multi_file_uncertain_creation_rolls_back_earlier_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: Literal["fstat-denied", "write-denied-lseek-failed"],
    expected_bytes: bytes,
) -> None:
    """Post-creation uncertainty on a second file rolls back earlier writes and preserves the partial file."""
    root = tmp_path.resolve()
    earlier_rel = PurePosixPath("a.md")
    target_rel = PurePosixPath("new.md")
    target = root / target_rel
    (root / earlier_rel).write_bytes(b"before\n")
    batch = FileBatch(
        files=(
            FileChange(path=earlier_rel, before=b"before\n", after=b"after\n"),
            FileChange(path=target_rel, before=None, after=b"# New\n"),
        ),
        guards={
            earlier_rel: _rev(root, earlier_rel),
            target_rel: None,
            PurePosixPath(): dir_entry(root, PurePosixPath()),
        },
    )
    patch_uncertain_creation(monkeypatch, target, failure)

    with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as failed:
        FileSystem(root).publish(batch)

    assert failed.value.uncertain_paths == (target_rel.as_posix(),)
    assert (root / earlier_rel).read_bytes() == b"before\n"
    assert target.read_bytes() == expected_bytes


def _patch_stage_file_once(
    monkeypatch: pytest.MonkeyPatch,
    target_path: Path,
    on_staged: Callable[[], None],
) -> None:
    """Invoke on_staged once immediately after stage_file yields for target_path."""
    real_stage = fs_staging.stage_file
    triggered = False

    @contextmanager
    def wrapped_stage(
        target: Path,
        raw: bytes,
        mode: FilePermissions | None,
        *,
        cleanup_warnings: list[str] | None = None,
    ) -> Generator[fs_staging.StagedFile]:
        nonlocal triggered
        with real_stage(target, raw, mode, cleanup_warnings=cleanup_warnings) as staged:
            if target == target_path and not triggered:
                triggered = True
                on_staged()
            yield staged

    monkeypatch.setattr("mdrefit.storage.publication_session.stage_file", wrapped_stage)


def test_create_file_rejects_parent_swapped_for_symlink_during_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Swapping a destination parent to a symlink/junction during staging must not escape."""
    root = (tmp_path / "ws").resolve()
    outside = (tmp_path / "outside").resolve()
    sub = root / "sub"
    sub_old = root / "sub_old"
    sub.mkdir(parents=True)
    outside.mkdir()
    rel = PurePosixPath("sub/escape.md")
    batch = FileBatch(
        files=(FileChange(path=rel, before=None, after=b"ESCAPED!\n"),),
        guards={
            rel: None,
            PurePosixPath("sub"): dir_entry(root, PurePosixPath("sub")),
            PurePosixPath(): dir_entry(root, PurePosixPath()),
        },
    )
    link_kind: list[str] = []

    def swap_parent() -> None:
        sub.rename(sub_old)
        link_kind.append(create_symlink_or_skip(sub, outside, is_dir=True))

    _patch_stage_file_once(monkeypatch, root / rel, swap_parent)
    try:
        with pytest.raises(CommitError) as exc_info:
            FileSystem(root).publish(batch)

        assert exc_info.value.code is TransactionCode.WRITE_FAILED
        assert exc_info.value.path == rel.as_posix()
        cause = exc_info.value.__cause__
        assert isinstance(cause, StorageError)
        assert cause.code is StorageErrorCode.SYMLINK_UNSUPPORTED
        assert not (outside / "escape.md").exists()
        assert list(outside.iterdir()) == []
    finally:
        if link_kind == ["junction"]:
            sub.rmdir()
        elif link_kind == ["symlink"]:
            sub.unlink()
        if sub_old.exists() and not sub.exists():
            sub_old.rename(sub)


def test_create_file_rejects_parent_replaced_by_regular_file_during_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replacing a destination parent with a regular file during staging fails with INVALID_WORKSPACE."""
    root = tmp_path.resolve()
    sub = root / "sub"
    sub_old = root / "sub_old"
    sub.mkdir()
    rel = PurePosixPath("sub/new.md")
    batch = FileBatch(
        files=(FileChange(path=rel, before=None, after=b"# New\n"),),
        guards={
            rel: None,
            PurePosixPath("sub"): dir_entry(root, PurePosixPath("sub")),
            PurePosixPath(): dir_entry(root, PurePosixPath()),
        },
    )

    def replace_parent() -> None:
        sub.rename(sub_old)
        sub.write_bytes(b"not a dir\n")

    _patch_stage_file_once(monkeypatch, root / rel, replace_parent)
    try:
        with pytest.raises(CommitError) as exc_info:
            FileSystem(root).publish(batch)

        assert exc_info.value.code is TransactionCode.WRITE_FAILED
        cause = exc_info.value.__cause__
        assert isinstance(cause, StorageError)
        assert cause.code is StorageErrorCode.INVALID_WORKSPACE
        assert "Destination directory changed" in str(cause)
        assert sub.read_bytes() == b"not a dir\n"
    finally:
        if sub.is_file():
            sub.unlink()
        if sub_old.exists() and not sub.exists():
            sub_old.rename(sub)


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
            PurePosixPath("a.md"): _rev(root, PurePosixPath("a.md")),
            PurePosixPath("b.md"): _rev(root, PurePosixPath("b.md")),
        }
        batch = FileBatch(
            files=(
                FileChange(
                    path=PurePosixPath("a.md"),
                    before=b"first-old\n",
                    after=b"first-new\n",
                ),
                FileChange(
                    path=PurePosixPath("b.md"), before=b"ro-old\n", after=b"ro-new\n"
                ),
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
    dest_rel = PurePosixPath("new/nested/doc.md")
    batch = FileBatch(
        files=(FileChange(path=dest_rel, before=None, after=b"new\n"),),
        guards={
            dest_rel: None,
            PurePosixPath("new/nested"): None,
            PurePosixPath("new"): None,
            PurePosixPath(): dir_entry(root, PurePosixPath()),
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
    original = b"old-replaced.md\r\nsecond\n"
    (root / "replaced.md").write_bytes(original)
    for name in ("deleted.md", "failed.md"):
        (root / name).write_bytes(f"old-{name}\n".encode())
    guards: dict[PurePosixPath, FileRevision | FsEntry | None] = {
        PurePosixPath("created.md"): None,
        PurePosixPath(): dir_entry(root, PurePosixPath()),
        PurePosixPath("replaced.md"): _rev(root, PurePosixPath("replaced.md")),
        PurePosixPath("deleted.md"): _rev(root, PurePosixPath("deleted.md")),
        PurePosixPath("failed.md"): _rev(root, PurePosixPath("failed.md")),
    }
    batch = FileBatch(
        files=(
            FileChange(
                path=PurePosixPath("created.md"), before=None, after=b"created\n"
            ),
            FileChange(
                path=PurePosixPath("replaced.md"),
                before=original,
                after=b"new-replaced.md\n",
            ),
            FileChange(
                path=PurePosixPath("deleted.md"), before=b"old-deleted.md\n", after=None
            ),
            FileChange(
                path=PurePosixPath("failed.md"),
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
    assert (root / "replaced.md").read_bytes() == original
    assert (root / "deleted.md").read_bytes() == b"old-deleted.md\n"
    assert (root / "failed.md").read_bytes() == b"old-failed.md\n"
    assert not list(root.glob(".mdrefit.tmp-*"))


def test_case_only_rename_publishes_and_verifies_result(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src_rel = PurePosixPath("Readme.md")
    dst_rel = PurePosixPath("readme.md")
    (root / src_rel).write_bytes(b"# Readme\n")
    entry = _file_entry(root, src_rel)
    move = FsMove(source=src_rel, destination=dst_rel, members=(entry,))
    batch = FileBatch(
        files=(),
        relocations=(move,),
        guards={src_rel: entry, PurePosixPath(): dir_entry(root, PurePosixPath())},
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
        files=(
            FileChange(
                path=PurePosixPath("dir/sub/a.md"), before=None, after=b"hello\n"
            ),
        ),
        directories=(
            DirectoryChange(path=PurePosixPath("dir"), action=DirectoryAction.CREATE),
            DirectoryChange(
                path=PurePosixPath("dir/sub"), action=DirectoryAction.CREATE
            ),
        ),
        guards={
            PurePosixPath("dir"): None,
            PurePosixPath("dir/sub"): None,
            PurePosixPath("dir/sub/a.md"): None,
            PurePosixPath(): dir_entry(root, PurePosixPath()),
        },
    )
    created_res = FileSystem(root).publish(create_batch)
    assert created_res.revisions[PurePosixPath("dir/sub")] == dir_entry(
        root, PurePosixPath("dir/sub")
    )
    assert (root / "dir/sub/a.md").read_bytes() == b"hello\n"
    assert not created_res.created

    def fresh_remove_batch() -> FileBatch:
        return FileBatch(
            files=(
                FileChange(
                    path=PurePosixPath("dir/sub/a.md"), before=b"hello\n", after=None
                ),
            ),
            directories=(
                DirectoryChange(
                    path=PurePosixPath("dir/sub"), action=DirectoryAction.REMOVE
                ),
                DirectoryChange(
                    path=PurePosixPath("dir"), action=DirectoryAction.REMOVE
                ),
            ),
            guards={
                PurePosixPath("dir/sub/a.md"): _rev(
                    root, PurePosixPath("dir/sub/a.md")
                ),
                PurePosixPath("dir/sub"): dir_entry(root, PurePosixPath("dir/sub")),
                PurePosixPath("dir"): dir_entry(root, PurePosixPath("dir")),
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
        PurePosixPath("dir/sub/a.md"): None,
        PurePosixPath("dir/sub"): None,
        PurePosixPath("dir"): None,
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
        PurePosixPath("empty"): FileIdentity.from_stat(empty_dir.lstat()),
        PurePosixPath("populated"): FileIdentity.from_stat(populated_dir.lstat()),
        PurePosixPath("replaced"): FileIdentity(device=0, inode=999_999_999),
        PurePosixPath("warn"): FileIdentity.from_stat(warn_dir.lstat()),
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
    guards: dict[PurePosixPath, FileRevision | FsEntry | None] = {
        PurePosixPath("doc.md"): _rev(root, PurePosixPath("doc.md")),
        PurePosixPath("absent.md"): None,
        PurePosixPath("sub"): dir_entry(root, PurePosixPath("sub")),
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
        files=(
            FileChange(path=PurePosixPath("doc.md"), before=b"old\n", after=b"new\n"),
        ),
        guards=guards,
    )
    before = snapshot_tree(root)
    with raises_transaction(TransactionCode.FILE_CHANGED, reason=expected_reason):
        FileSystem(root).publish(batch)
    assert snapshot_tree(root) == before
    assert sub.is_dir() == (drift != "dir_changed")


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
        files=(FileChange(path=PurePosixPath("new.md"), before=None, after=b"ours\n"),),
        guards={
            PurePosixPath("new.md"): None,
            PurePosixPath(): dir_entry(root, PurePosixPath()),
        },
    )
    with raises_transaction(TransactionCode.FILE_CHANGED):
        FileSystem(root).publish(batch)
    assert dest.read_bytes() == b"foreign\n"
    assert not list(root.glob(".mdrefit.tmp-*"))


def test_unlink_file_rejects_case_only_rename_before_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    first_rel = PurePosixPath("first.md")
    victim_rel = PurePosixPath("Readme.md")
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
    expected = _rev(tmp_path, PurePosixPath("doc.md"))

    def fail_read(
        _root: Path, _abs: Path, *, names: dict[tuple[str, ...], set[str]] | None = None
    ) -> FileRevision:
        raise StorageError(code, "non-drift error")

    batch = FileBatch(
        files=(
            FileChange(path=PurePosixPath("doc.md"), before=b"hello\n", after=b"new\n"),
        ),
        guards={PurePosixPath("doc.md"): expected},
    )
    monkeypatch.setattr(fs_staging, "read_current", fail_read)
    with raises_storage(code):
        FileSystem(tmp_path).publish(batch)


def test_verify_relocation_rejects_case_alias_reoccupation() -> None:
    move = FsMove(
        source=PurePosixPath("docs"),
        destination=PurePosixPath("guides"),
        members=(
            FsEntry(PurePosixPath("docs"), FileIdentity(device=0, inode=0), True),
            FsEntry(PurePosixPath("docs/a.md"), FileIdentity(device=0, inode=0), False),
        ),
    )
    reoccupied = Snapshot(
        {PurePosixPath("guides/a.md"): b"# A\n", PurePosixPath("DOCS/b.md"): b"# B\n"},
        case_insensitive=True,
    )
    with raises_conflict(Reason.OCCUPIED, match="DOCS"):
        verify_fs_relocation(FileSystem(reoccupied), move)

    nested = FsMove(
        source=PurePosixPath("Docs/a.md"),
        destination=PurePosixPath("other/a.md"),
        members=(
            FsEntry(PurePosixPath("Docs/a.md"), FileIdentity(device=0, inode=0), False),
        ),
    )
    ancestor_alias = Snapshot(
        {PurePosixPath("other/a.md"): b"# A\n", PurePosixPath("docs/a.md"): b"# A\n"},
        case_insensitive=True,
    )
    with raises_conflict(Reason.OCCUPIED):
        verify_fs_relocation(FileSystem(ancestor_alias), nested)


def test_undo_recreates_case_aliased_parent_before_nested_relocation(
    folding_workspace: Path,
) -> None:
    """Undoing move(dst/sub -> src) + remove(dst) + extract(... -> DST/old.md) restores cleanly."""
    from mdrefit.backend import Backend, PreparedEdit
    from mdrefit.domain.intents import Move, Remove, Step
    from mdrefit.domain.paths import VfsDestination, VfsPath

    original = "# Title\n\n## Sec\n\nBody.\n"
    workspace = folding_workspace
    (workspace / "dst" / "sub").mkdir(parents=True)
    (workspace / "dst" / "sub" / "x.md").write_text(original, encoding="utf-8")

    backend = Backend.for_workspace(workspace)
    prepared = backend.prepare(
        (
            Step(
                operation=Move(
                    source=VfsPath.parse("dst/sub"),
                    destination=VfsDestination.parse("src"),
                )
            ),
            Step(operation=Remove(target=VfsPath.parse("dst"))),
            Step(
                operation=Move(
                    source=VfsPath.parse("src/x.md/# Title/## Sec"),
                    destination=VfsDestination.parse("DST/old.md"),
                )
            ),
        )
    )
    assert isinstance(prepared, PreparedEdit)
    backend.apply(prepared.edit_id)
    assert (workspace / "DST" / "old.md").exists()
    assert (workspace / "src" / "x.md").exists()

    backend.undo(prepared.edit_id)
    assert (workspace / "dst" / "sub" / "x.md").read_text(encoding="utf-8") == original
    assert {entry.name for entry in workspace.iterdir()} == {"dst"}


def test_cleanup_below_retains_populated_tracked_directory_until_empty(
    tmp_path: Path,
) -> None:
    """cleanup_below must keep still-populated tracked directories until a later cleanup."""
    tracker = fs_staging.DirectoryTracker()
    nested = tmp_path / "dst" / "other.md"
    tracker.ensure_parents(tmp_path, nested)
    nested.write_bytes(b"temp")
    assert PurePosixPath("dst") in tracker.snapshot()

    tracker.cleanup_below(tmp_path, PurePosixPath("dst"))
    assert PurePosixPath("dst") in tracker.snapshot()
    assert (tmp_path / "dst").is_dir()

    nested.unlink()
    assert fs_staging.cleanup_directories(tmp_path, tracker.snapshot()) == ()
    assert not (tmp_path / "dst").exists()
