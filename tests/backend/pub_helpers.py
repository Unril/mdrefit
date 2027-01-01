"""Shared real-disk helpers for publication, lock, and compensation tests."""

import errno
import os
import sys
from asyncio import CancelledError
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Literal

import pytest

from mdrefit.storage import fs_staging, publication
from mdrefit.storage.batch import FileBatch, FileChange, FsEntry, FsMove
from mdrefit.storage.workspace import (
    FileIdentity,
    FilePermissions,
    FileRevision,
    read_revision,
)


def fail_revision_assembly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force rollback after the batch writes, while collecting the resulting revisions."""

    def fail(_publisher: publication.BatchPublisher) -> None:
        raise OSError("revision assembly failed")

    monkeypatch.setattr(publication.BatchPublisher, "_assemble_revisions", fail)


def disable_hard_links(
    monkeypatch: pytest.MonkeyPatch, link_errno: int = errno.ENOTSUP
) -> None:
    """Force the supported exclusive-open fallback for file creation."""

    def unsupported_link(*_args: object, **_kwargs: object) -> None:
        raise OSError(link_errno, "hard links unsupported")

    monkeypatch.setattr(os, "link", unsupported_link)


def dir_entry(root: Path, rel: PurePosixPath) -> FsEntry:
    """Capture a live directory FsEntry for workspace-relative path."""
    target = root / rel if rel.parts else root
    return FsEntry(rel, FileIdentity.from_stat(target.lstat()), True)


def file_entry(root: Path, rel: PurePosixPath) -> FsEntry:
    """Capture a live regular-file FsEntry for workspace-relative path."""
    return FsEntry(rel, FileIdentity.from_stat((root / rel).lstat()), False)


def rev(root: Path, rel: PurePosixPath) -> FileRevision:
    """Capture a live FileRevision for workspace-relative path."""
    return read_revision(root / rel)


def create_symlink_or_skip(
    link: Path, target: Path, *, is_dir: bool = False
) -> Literal["symlink", "junction"]:
    """Create a symlink (falling back to a Windows junction for dirs) or skip when unavailable."""
    try:
        link.symlink_to(target, target_is_directory=is_dir)
    except OSError as error:
        if is_dir and sys.platform == "win32" and error.winerror == 1314:
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
            return "junction"
        pytest.skip(f"Symlink creation unavailable: {error}")
    return "symlink"


def raise_cancelled() -> None:
    """Raise CancelledError for cancellation-hook monkeypatches."""
    raise CancelledError


def fail_replace_once(
    monkeypatch: pytest.MonkeyPatch,
    target: Path,
    failure: Callable[[], BaseException],
    *,
    after_replace: bool,
) -> None:
    """Capture the fault before replacement and let rollback use the real operation."""
    real_replace = os.replace

    def replace(source: str | os.PathLike[str], dest: str | os.PathLike[str]) -> None:
        if Path(dest) != target:
            real_replace(source, dest)
            return
        monkeypatch.setattr(os, "replace", real_replace)
        error = failure()
        if after_replace:
            real_replace(source, dest)
        raise error

    monkeypatch.setattr(os, "replace", replace)


def tamper_after_replace_once(
    monkeypatch: pytest.MonkeyPatch,
    trigger: Path,
    effect: Callable[[], object],
    *,
    error: BaseException | None = None,
) -> None:
    """Run real `os.replace` for `trigger`, execute `effect` once, and optionally raise `error`."""
    real_replace = os.replace

    def replace(source: str | os.PathLike[str], dest: str | os.PathLike[str]) -> None:
        real_replace(source, dest)
        if Path(dest) != trigger:
            return
        monkeypatch.setattr(os, "replace", real_replace)
        effect()
        if error is not None:
            raise error

    monkeypatch.setattr(os, "replace", replace)


def replacement_batch(
    root: Path,
    names: tuple[str, ...],
    before_prefix: str,
    after_prefix: str,
) -> FileBatch:
    """Seed each named file and guard its replacement against the initial revision."""
    for name in names:
        (root / name).write_bytes(f"{before_prefix}{name}\n".encode())
    return FileBatch(
        files=tuple(
            FileChange(
                path=PurePosixPath(name),
                before=f"{before_prefix}{name}\n".encode(),
                after=f"{after_prefix}{name}\n".encode(),
            )
            for name in names
        ),
        guards={PurePosixPath(name): rev(root, PurePosixPath(name)) for name in names},
    )


def moved_referrer_batch(
    root: Path,
) -> tuple[FileBatch, PurePosixPath, PurePosixPath, PurePosixPath]:
    """Create old.md and ref.md and build a relocation + rewrite batch."""
    src_rel = PurePosixPath("old.md")
    dst_rel = PurePosixPath("nested/new.md")
    ref_rel = PurePosixPath("ref.md")
    (root / src_rel).write_bytes(b"[img](asset.png)\n")
    (root / ref_rel).write_bytes(b"[doc](old.md)\n")
    move = FsMove(
        source=src_rel, destination=dst_rel, members=(file_entry(root, src_rel),)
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
            src_rel: rev(root, src_rel),
            ref_rel: rev(root, ref_rel),
            dst_rel: None,
            PurePosixPath("nested"): None,
            PurePosixPath(): dir_entry(root, PurePosixPath()),
        },
    )
    return batch, src_rel, dst_rel, ref_rel


def _patch_fstat_denied(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    """Fail the first os.fstat call on target's newly opened descriptor."""
    real_open = fs_staging.exclusive_open
    real_fstat = os.fstat
    target_fd: int | None = None

    @contextmanager
    def record_target_fd(
        path: Path, mode: FilePermissions | None
    ) -> Generator[BinaryIO]:
        nonlocal target_fd
        with real_open(path, mode) as stream:
            if path == target:
                target_fd = stream.fileno()
            try:
                yield stream
            finally:
                if path == target:
                    target_fd = None

    def fail_target_fstat(fd: int) -> os.stat_result:
        if target_fd is not None and fd == target_fd:
            monkeypatch.setattr(os, "fstat", real_fstat)
            raise PermissionError("fstat denied")
        return real_fstat(fd)

    monkeypatch.setattr(fs_staging, "exclusive_open", record_target_fd)
    monkeypatch.setattr(os, "fstat", fail_target_fstat)


def _patch_write_denied_seek_failed(
    monkeypatch: pytest.MonkeyPatch, target: Path
) -> None:
    """Write 2 partial bytes to target, fail os.lseek on that descriptor, and raise PermissionError."""
    real_write = fs_staging.write_contents
    real_lseek = os.lseek

    def partial_write_then_deny(
        stream: BinaryIO, path: Path, raw: bytes, mode: FilePermissions | None
    ) -> None:
        if path != target:
            real_write(stream, path, raw, mode)
            return
        stream.write(raw[:2])
        stream.flush()
        target_fd = stream.fileno()

        def fail_seek(fd: int, pos: int, how: int) -> int:
            if fd == target_fd:
                monkeypatch.setattr(os, "lseek", real_lseek)
                raise OSError("lseek failed")
            return real_lseek(fd, pos, how)

        monkeypatch.setattr(os, "lseek", fail_seek)
        raise PermissionError("write denied")

    monkeypatch.setattr(fs_staging, "write_contents", partial_write_then_deny)


def patch_uncertain_creation(
    monkeypatch: pytest.MonkeyPatch,
    target: Path,
    failure: Literal["fstat-denied", "write-denied-lseek-failed"],
) -> None:
    """Disable hard links and inject a post-creation fstat failure or 2-byte partial write with failed lseek."""
    disable_hard_links(monkeypatch)
    if failure == "fstat-denied":
        _patch_fstat_denied(monkeypatch, target)
    else:
        _patch_write_denied_seek_failed(monkeypatch, target)
