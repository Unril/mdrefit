"""Compile logical renames into disjoint physical moves and original-path deletions."""

from itertools import combinations
from pathlib import Path
from typing import TYPE_CHECKING

from .._compat import freeze
from ..domain.changes import FileDigest, Relocation, net_relocations
from ..domain.paths import VfsPath
from ..errors import ConflictError, Reason
from .batch import BatchSpec, FsEntry, FsMove, same_physical_entry
from .workspace import has_exact_prefix, vfs_to_path

if TYPE_CHECKING:
    from .filesystem import FileSystem

__all__ = ["compile_relocations", "physical_origin"]


def physical_origin(path: Path, relocations: tuple[FsMove, ...]) -> Path | None:
    """Return None for a vacated name. Check the exact destination first for case-only renames."""
    for move in relocations:
        if has_exact_prefix(path, move.destination):
            return move.original_path(path)
        if has_exact_prefix(path, move.source):
            return None
    return path


def _endpoint_aliases(
    fs: FileSystem,
    first: Path,
    second: Path,
    first_entry: FsEntry | None,
    second_entry: FsEntry | None,
) -> bool:
    """Detect overlapping or case-aliased paths while preserving distinct-path hard links."""
    shared = min(len(first.parts), len(second.parts))
    left, right = first.parts[:shared], second.parts[:shared]
    if left == right:
        return True
    if any(a.casefold() != b.casefold() for a, b in zip(left, right, strict=True)):
        return False
    entry_a = (
        first_entry if len(first.parts) == shared else fs.resolve_physical(Path(*left))
    )
    entry_b = (
        second_entry
        if len(second.parts) == shared
        else fs.resolve_physical(Path(*right))
    )
    return entry_a is None or entry_b is None or same_physical_entry(entry_a, entry_b)


type _RelocationEndpoint = tuple[FsEntry, Path, FsEntry | None]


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


def _checked_endpoints(
    fs: FileSystem, moves: tuple[Relocation, ...], vacate: frozenset[Path]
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
            and occupied.path.parts != src.parts
            and dst not in vacate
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
    fs: FileSystem, spec: BatchSpec, *, vacate: frozenset[Path]
) -> tuple[tuple[FsMove, ...], frozendict[VfsPath, FileDigest | None]]:
    """Capture surviving inventories and redirect deletions to their physical origins."""
    if not spec.relocations:
        return (), spec.removals
    endpoints = _checked_endpoints(fs, spec.relocations, vacate)
    removals = dict(spec.removals)
    moves: list[FsMove] = []
    for move, (entry, destination, _) in endpoints.items():
        source = entry.path
        if move.destination in removals:
            fs.read_physical_bytes(source)
            removals[move.source] = removals.pop(move.destination)
            continue
        members = tuple(fs.walk_entries(source))
        if not members:
            raise ConflictError(Reason.MISSING, f"Physical source missing: {source}")
        moves.append(FsMove(source=source, destination=destination, members=members))
    return tuple(moves), freeze(removals)
