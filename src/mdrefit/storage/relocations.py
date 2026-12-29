"""Compile logical renames into disjoint physical moves and original-path deletions."""

from collections.abc import Mapping
from itertools import combinations
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from .._compat import freeze
from ..domain.changes import FileDigest, Relocation, net_relocations
from ..domain.paths import VfsPath
from ..errors import ConflictError, Reason
from .batch import BatchSpec, FsEntry, FsMove, same_physical_entry
from .workspace import filename_key, path_to_vfs, vfs_to_path

if TYPE_CHECKING:
    from .filesystem import FileSystem

__all__ = ["compile_relocations"]


def _endpoint_aliases(
    fs: FileSystem,
    first: PurePosixPath,
    second: PurePosixPath,
    first_entry: FsEntry | None,
    second_entry: FsEntry | None,
) -> bool:
    """Detect overlapping or case-aliased paths while preserving distinct-path hard links."""
    shared = min(len(first.parts), len(second.parts))
    left, right = first.parts[:shared], second.parts[:shared]
    if left == right:
        return True
    if any(
        filename_key(a) != filename_key(b) for a, b in zip(left, right, strict=True)
    ):
        return False
    entry_a = (
        first_entry
        if len(first.parts) == shared
        else fs.resolve_physical(PurePosixPath(*left))
    )
    entry_b = (
        second_entry
        if len(second.parts) == shared
        else fs.resolve_physical(PurePosixPath(*right))
    )
    if entry_a is None or entry_b is None:
        return fs.path_key(PurePosixPath(*left)) == fs.path_key(PurePosixPath(*right))
    return entry_a.path == entry_b.path or (
        entry_a.is_directory and same_physical_entry(entry_a, entry_b)
    )


type _RelocationEndpoint = tuple[FsEntry, PurePosixPath, FsEntry | None]


def _check_relocation_pair(
    fs: FileSystem, first: _RelocationEndpoint, second: _RelocationEndpoint
) -> None:
    """Reject overlapping, aliased, chained, or cyclic endpoints between two relocations."""
    src_a, dst_a, dst_a_entry = first
    src_b, dst_b, dst_b_entry = second
    if _endpoint_aliases(fs, src_a.path, src_b.path, src_a, src_b):
        raise ConflictError(
            Reason.CONSTRAINT,
            "Grouped relocations have overlapping or aliased sources",
        )
    if _endpoint_aliases(fs, dst_a, dst_b, dst_a_entry, dst_b_entry):
        raise ConflictError(
            Reason.CONSTRAINT,
            "Grouped relocations have overlapping or aliased destinations",
        )
    if _endpoint_aliases(
        fs, src_a.path, dst_b, src_a, dst_b_entry
    ) or _endpoint_aliases(fs, src_b.path, dst_a, src_b, dst_a_entry):
        raise ConflictError(
            Reason.CONSTRAINT,
            "Grouped relocations cannot chain, cycle, or overlap",
        )


def _is_vacated_alias(
    occupied: FsEntry,
    dst: PurePosixPath,
    vacate: frozenset[PurePosixPath],
    removals: Mapping[VfsPath, FileDigest | None],
    removed_directories: frozenset[VfsPath],
) -> bool:
    """Allow relocation into an alias whose current occupant is removed before the rename."""
    if dst in vacate or occupied.path in vacate:
        return True
    if occupied.path == dst:
        return False
    vfs = path_to_vfs(occupied.path)
    return vfs in removed_directories if occupied.is_directory else vfs in removals


def _checked_endpoints(
    fs: FileSystem,
    moves: tuple[Relocation, ...],
    vacate: frozenset[PurePosixPath],
    removals: Mapping[VfsPath, FileDigest | None],
    removed_directories: frozenset[VfsPath],
) -> dict[Relocation, _RelocationEndpoint]:
    """Validate the entire group before a deletion can hide an overlap."""
    resolved: dict[Relocation, _RelocationEndpoint] = {}
    for move in net_relocations(moves):
        src = vfs_to_path(move.source)
        entry = fs.resolve_physical(src)
        if entry is None:
            continue
        dst = vfs_to_path(move.destination)
        occupied = fs.occupied_path(dst)
        if (
            occupied is not None
            and occupied.path != src
            and not _is_vacated_alias(
                occupied, dst, vacate, removals, removed_directories
            )
        ):
            raise ConflictError(
                Reason.CONSTRAINT,
                f"Move destination {move.destination} is occupied before publication. Use separate edits.",
            )
        resolved[move] = entry, dst, occupied
    for first, second in combinations(resolved.values(), 2):
        _check_relocation_pair(fs, first, second)
    return resolved


def compile_relocations(
    fs: FileSystem, spec: BatchSpec, *, vacate: frozenset[PurePosixPath]
) -> tuple[
    tuple[FsMove, ...],
    frozendict[VfsPath, FileDigest | None],
    frozendict[VfsPath, VfsPath],
]:
    """Capture surviving inventories and redirect deletions to their physical origins."""
    if not spec.relocations:
        return (), spec.removals, frozendict()
    endpoints = _checked_endpoints(
        fs, spec.relocations, vacate, spec.removals, frozenset(spec.removed_directories)
    )
    removals = dict(spec.removals)
    redirected: dict[VfsPath, VfsPath] = {}
    moves: list[FsMove] = []
    for move, (entry, destination, _) in endpoints.items():
        source = entry.path
        if move.destination in removals:
            fs.guard_file(source)
            removals[move.source] = removals.pop(move.destination)
            redirected[move.destination] = move.source
            continue
        members = tuple(fs.walk_entries(source))
        if not members:
            raise ConflictError(Reason.MISSING, f"Physical source missing: {source}")
        moves.append(FsMove(source=source, destination=destination, members=members))
    return tuple(moves), freeze(removals), freeze(redirected)
