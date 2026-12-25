"""Track physical filesystem observations, overlaps, and relocations inside storage."""

from collections.abc import Callable, Iterator
from operator import attrgetter
from pathlib import Path
from typing import Protocol

from ..domain.paths import VfsPath, walk_filtered_tree
from ..errors import ConflictError, Reason
from .batch import UNTRACKED, FsEntry
from .workspace import case_insensitive_fs, vfs_to_path

__all__ = [
    "PhysicalOverlay",
    "PhysicalTree",
    "endpoint_aliases",
    "occupied_path",
    "paths_overlap",
    "same_physical_entry",
    "under",
    "validate_relocation_pairs",
    "walk_entries",
]


class PhysicalTree(Protocol):
    """Internal storage-layer read view of physical entries and ignore state."""

    def resolve_physical(self, path: Path) -> FsEntry | None:
        """Resolve a workspace-relative path to its entry, or None when absent or aliased."""
        ...

    def list_physical_directory(self, path: Path) -> tuple[FsEntry, ...]:
        """Return sorted direct non-link children of a directory, raising if not one."""
        ...

    def is_physical_ignored(self, path: Path) -> bool:
        """Report whether repository ignore rules exclude the path."""
        ...


def under(path: Path, prefix: Path) -> bool:
    """Return True if path equals or is under prefix using exact case-sensitive path parts."""
    return path.parts[: len(prefix.parts)] == prefix.parts


def paths_overlap(first: Path, second: Path, *, fold_case: bool = False) -> bool:
    """Report whether two relative paths are equal or one is an ancestor of the other."""
    left = tuple(part.casefold() for part in first.parts) if fold_case else first.parts
    right = (
        tuple(part.casefold() for part in second.parts) if fold_case else second.parts
    )
    return left[: len(right)] == right or right[: len(left)] == left


def occupied_path(fs: PhysicalTree, path: Path) -> FsEntry | None:
    """Return any physical entry occupying path, including case aliases on Windows."""
    entry = fs.resolve_physical(path)
    if entry is not None or not case_insensitive_fs() or not path.parts:
        return entry
    parent = occupied_path(fs, path.parent)
    if parent is None or not parent.is_directory:
        return None
    return next(
        (item for item in fs.list_physical_directory(parent.path) if item.path == path),
        None,
    )


def walk_entries(
    fs: PhysicalTree,
    root: Path = Path(),
    *,
    include_ignored: bool = True,
    match_ignored: Callable[[Path], bool] | None = None,
    descend_ignored: Callable[[Path], bool] | None = None,
) -> Iterator[FsEntry]:
    """Walk physical entries under root in depth-first sorted order."""
    yield from walk_filtered_tree(
        root,
        resolve=fs.resolve_physical,
        path_of=attrgetter("path"),
        is_dir=attrgetter("is_directory"),
        children=fs.list_physical_directory,
        is_ignored=fs.is_physical_ignored,
        include_ignored=include_ignored,
        match_ignored=match_ignored,
        descend_ignored=descend_ignored,
    )


def same_physical_entry(first: FsEntry | None, second: FsEntry | None) -> bool:
    """Return True when both entries exist with matching tracked physical identities."""
    return (
        first is not None
        and second is not None
        and first.identity != UNTRACKED
        and first.identity == second.identity
    )


def endpoint_aliases(
    fs: PhysicalTree,
    first: Path,
    second: Path,
    first_entry: FsEntry | None,
    second_entry: FsEntry | None,
) -> bool:
    """Detect overlapping or case-aliased paths while preserving distinct-path hard links."""
    if paths_overlap(first, second, fold_case=False):
        return True
    if not paths_overlap(first, second, fold_case=True):
        return False
    if case_insensitive_fs():
        return True
    shared = min(len(first.parts), len(second.parts))
    entry_a = (
        first_entry
        if len(first.parts) == shared
        else fs.resolve_physical(Path(*first.parts[:shared]))
    )
    entry_b = (
        second_entry
        if len(second.parts) == shared
        else fs.resolve_physical(Path(*second.parts[:shared]))
    )
    return entry_a is None or entry_b is None or same_physical_entry(entry_a, entry_b)


type _RelocationEndpoint = tuple[Path, FsEntry | None, Path, FsEntry | None]


def _resolve_endpoint(
    fs: PhysicalTree, pair: tuple[VfsPath, VfsPath]
) -> _RelocationEndpoint:
    """Resolve one relocation's source and effective destination entries before mutation."""
    src = vfs_to_path(pair[0])
    dst = vfs_to_path(pair[1])
    src_entry = fs.resolve_physical(src)
    dst_entry = fs.resolve_physical(dst)
    if dst_entry is not None and dst_entry.is_directory and src.parts != dst.parts:
        dst = dst / src.name
        dst_entry = fs.resolve_physical(dst)
    return src, src_entry, dst, dst_entry


def _check_relocation_pair(
    fs: PhysicalTree, first: _RelocationEndpoint, second: _RelocationEndpoint
) -> None:
    """Reject overlapping, aliased, chained, or cyclic endpoints between two relocations."""
    src_a, src_a_entry, dst_a, dst_a_entry = first
    src_b, src_b_entry, dst_b, dst_b_entry = second
    if endpoint_aliases(fs, src_a, src_b, src_a_entry, src_b_entry):
        raise ConflictError(
            Reason.CONSTRAINT,
            "Grouped relocations have overlapping or aliased sources",
        )
    if endpoint_aliases(fs, dst_a, dst_b, dst_a_entry, dst_b_entry):
        raise ConflictError(
            Reason.CONSTRAINT,
            "Grouped relocations have overlapping or aliased destinations",
        )
    if endpoint_aliases(fs, src_a, dst_b, src_a_entry, dst_b_entry) or endpoint_aliases(
        fs, src_b, dst_a, src_b_entry, dst_a_entry
    ):
        raise ConflictError(
            Reason.CONSTRAINT,
            "Grouped relocations cannot chain, cycle, or overlap",
        )


def validate_relocation_pairs(
    fs: PhysicalTree, pairs: tuple[tuple[VfsPath, VfsPath], ...]
) -> None:
    """Reject overlapping, chained, cyclic, or case-aliased grouped physical moves."""
    resolved = [_resolve_endpoint(fs, pair) for pair in pairs]
    for i, first in enumerate(resolved):
        for second in resolved[i + 1 :]:
            _check_relocation_pair(fs, first, second)


class PhysicalOverlay:
    """Replay staged relocations over a physical reader during batch compilation."""

    def __init__(self, base: PhysicalTree) -> None:
        """Initialize an empty relocation overlay over base."""
        self._base = base
        self._relocations: list[tuple[Path, Path]] = []

    def origin(self, path: Path) -> Path | None:
        """Map a staged path back through recorded relocations, or None if moved away."""
        for source, destination in reversed(self._relocations):
            if under(path, destination):
                path = source / path.relative_to(destination)
            elif under(path, source):
                return None
        return path

    def capture_relocation(
        self, source_vfs: VfsPath, destination_vfs: VfsPath
    ) -> tuple[FsEntry, ...]:
        """Capture physical member entries for a move against base and record it in overlay order."""
        source = vfs_to_path(source_vfs)
        destination = vfs_to_path(destination_vfs)
        origin = self.origin(source)
        if origin is None:
            raise ConflictError(Reason.MISSING, f"Physical source missing: {source}")
        members = tuple(
            FsEntry(
                source / entry.path.relative_to(origin),
                entry.identity,
                entry.is_directory,
            )
            for entry in walk_entries(self._base, origin)
        )
        if not members:
            raise ConflictError(Reason.MISSING, f"Physical source missing: {source}")
        self._relocations.append((source, destination))
        return members
