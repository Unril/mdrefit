"""Shared real-disk helpers for publication, lock, and compensation tests."""

from asyncio import CancelledError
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
        pytest.skip(f"Symlink creation unavailable: {error}")


def raise_cancelled() -> None:
    """Raise CancelledError for cancellation-hook monkeypatches."""
    raise CancelledError


def three_file_batch(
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
