"""Shared real-disk helpers for publication, lock, and compensation tests."""

import os
import sys
from asyncio import CancelledError
from collections.abc import Callable
from pathlib import Path

import pytest

from mdrefit.storage.filesystem import FileBatch, FileChange, FsEntry, FsMove
from mdrefit.storage.workspace import FileIdentity, FileRevision, read_revision


def dir_entry(root: Path, rel: Path) -> FsEntry:
    """Capture a live directory FsEntry for workspace-relative path."""
    target = root / rel if rel.parts else root
    return FsEntry(rel, FileIdentity.from_stat(target.lstat()), True)


def file_entry(root: Path, rel: Path) -> FsEntry:
    """Capture a live regular-file FsEntry for workspace-relative path."""
    return FsEntry(rel, FileIdentity.from_stat((root / rel).lstat()), False)


def rev(root: Path, rel: Path) -> FileRevision:
    """Capture a live FileRevision for workspace-relative path."""
    return read_revision(root / rel)


def create_symlink_or_skip(link: Path, target: Path, *, is_dir: bool = False) -> None:
    """Create a symlink for testing or skip when platform privileges disallow it."""
    try:
        link.symlink_to(target, target_is_directory=is_dir)
    except OSError as error:
        if is_dir and sys.platform == "win32" and error.winerror == 1314:
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
            return
        pytest.skip(f"Symlink creation unavailable: {error}")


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
                path=Path(name),
                before=f"{before_prefix}{name}\n".encode(),
                after=f"{after_prefix}{name}\n".encode(),
            )
            for name in names
        ),
        guards={Path(name): rev(root, Path(name)) for name in names},
    )


def moved_referrer_batch(root: Path) -> tuple[FileBatch, Path, Path, Path]:
    """Create old.md and ref.md and build a relocation + rewrite batch."""
    src_rel = Path("old.md")
    dst_rel = Path("nested/new.md")
    ref_rel = Path("ref.md")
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
            Path("nested"): None,
            Path(): dir_entry(root, Path()),
        },
    )
    return batch, src_rel, dst_rel, ref_rel
