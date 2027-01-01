"""Verify committed physical effects against one session of filesystem observations."""

from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from .._compat import freeze
from ..domain.changes import FileDigest, UndoScope
from ..domain.paths import VfsPath
from ..errors import ConflictError, Reason
from .batch import (
    UNTRACKED,
    FileGuard,
    FsEntry,
    FsMove,
    LiveInventory,
    PhysicalEvidence,
    StoredInventory,
)
from .workspace import (
    FileIdentity,
    FileRevision,
    path_to_vfs,
    reject_symlink,
    vfs_to_path,
)

if TYPE_CHECKING:
    from .filesystem import FileSystem

__all__ = [
    "capture_exact_files",
    "verify_created_files",
    "verify_evidence",
    "verify_evidence_postimages",
    "verify_fs_relocation",
    "verify_physical_guards",
]


def verify_evidence(fs: FileSystem, evidence: PhysicalEvidence) -> UndoScope:
    """Verify the published tree and keep only directories still owned by this edit."""
    owned: list[PurePosixPath] = []
    for path, expected in evidence.created.items():
        entry = fs.resolve_physical(path)
        if entry is None:
            continue
        if not FsEntry(path, expected, True).matches_observed(entry):
            raise ConflictError(Reason.MODIFIED, f"Created directory changed: {path}")
        owned.append(path)
    committed_aliases: dict[PurePosixPath, FsEntry | FileGuard] = {
        path: entry for path, entry in evidence.revisions.items() if entry is not None
    }
    committed_aliases.update(
        {path: FsEntry(path, evidence.created[path], True) for path in owned}
    )
    verify_physical_guards(
        fs,
        evidence.revisions,
        committed_aliases=committed_aliases,
    )
    replacements = evidence.replacements(path_key=fs.path_key)
    for move in evidence.relocations:
        verify_fs_relocation(
            fs,
            move,
            replacements=replacements.get(move.source, {}),
            committed_aliases=committed_aliases,
        )
    return evidence.undo_scope(owned)


def _verify_guard(
    fs: FileSystem,
    path: PurePosixPath,
    expected: FsEntry | FileRevision | FileGuard | None,
    *,
    committed_aliases: LiveInventory | StoredInventory,
) -> None:
    """Assert a tracked path keeps its identity and kind, or an absent path stays unoccupied."""
    if expected is None:
        occupant = fs.occupied_path(path)
        if occupant is not None:
            if (
                occupant.path != path
                and committed_aliases.get(occupant.path) is not None
            ):
                return
            raise ConflictError.occupied(str(path), str(occupant.path))
        return
    if expected.identity == UNTRACKED:
        return
    actual = fs.resolve_physical(path)
    if actual is None or actual.identity != expected.identity:
        raise ConflictError(Reason.MODIFIED, f"Physical identity changed: {path}")
    if actual.is_directory != (isinstance(expected, FsEntry) and expected.is_directory):
        raise ConflictError(Reason.MODIFIED, f"Physical entry kind changed: {path}")


def verify_physical_guards(
    fs: FileSystem,
    guards: LiveInventory | StoredInventory,
    *,
    all_strict: bool = False,
    committed_aliases: LiveInventory | StoredInventory | None = None,
) -> None:
    """Check vacancy on replay. Publication also requires the current identities."""
    aliases = guards if committed_aliases is None else committed_aliases
    for path, expected in guards.items():
        if all_strict or expected is None:
            _verify_guard(fs, path, expected, committed_aliases=aliases)


def _verify_inventory(
    fs: FileSystem,
    root: PurePosixPath,
    expected: Mapping[tuple[str, bool], FileIdentity],
) -> None:
    """Verify exact membership and identities of one published tree."""
    actual: dict[tuple[str, bool], FileIdentity] = {}
    for entry in fs.walk_entries(root):
        if entry.is_directory and isinstance(fs.source, Path):
            for child in fs.raw_direct_children(entry.path):
                reject_symlink(fs.source / child, child.as_posix())
        actual[entry.path.as_posix(), entry.is_directory] = entry.identity
    if actual.keys() != expected.keys() or any(
        identity != UNTRACKED and actual[key] != identity
        for key, identity in expected.items()
    ):
        raise ConflictError(Reason.MODIFIED, "Relocation inventory changed")


def _verify_replacements_at(
    fs: FileSystem,
    root: PurePosixPath,
    replacements: Mapping[PurePosixPath, FsEntry | FileGuard],
) -> None:
    """Verify committed replacement inventory and file digests at root."""
    _verify_inventory(
        fs,
        root,
        {
            (
                path.as_posix(),
                isinstance(entry, FsEntry) and entry.is_directory,
            ): entry.identity
            for path, entry in replacements.items()
        },
    )
    for path, entry in replacements.items():
        if isinstance(entry, FileGuard) and fs.observed_digest(path) != entry.digest:
            raise ConflictError(
                Reason.MODIFIED,
                f"Exact file content changed or is missing: {path_to_vfs(path)}",
            )


def _verify_moved_file(fs: FileSystem, path: PurePosixPath) -> None:
    """Require the exact destination but allow an editor to replace its file."""
    entry = fs.resolve_physical(path)
    if entry is None:
        raise ConflictError(Reason.MISSING, f"Moved file missing: {path}")
    if entry.is_directory:
        raise ConflictError(
            Reason.MODIFIED, f"Expected a file at {path}, found a directory"
        )


def verify_fs_relocation(
    fs: FileSystem,
    move: FsMove,
    *,
    replacements: Mapping[PurePosixPath, FsEntry | FileGuard] | None = None,
    committed_aliases: Mapping[PurePosixPath, FsEntry | FileGuard] | None = None,
) -> None:
    """Follow a regular file by path. Keep directory and archive inventories strict."""
    if move.is_single_file and not replacements:
        _verify_moved_file(fs, move.destination)
    else:
        _verify_inventory(fs, move.destination, move.destination_inventory())
    occupant = fs.occupied_path(move.source)
    if replacements:
        root = (
            occupant.path
            if occupant is not None and occupant.path != move.destination
            else move.source
        )
        _verify_replacements_at(fs, root, replacements)
    elif occupant is not None and occupant.path != move.destination:
        if (
            committed_aliases is not None
            and occupant.path != move.source
            and occupant.path in committed_aliases
        ):
            alias_entries = {
                path: entry
                for path, entry in committed_aliases.items()
                if path.is_relative_to(occupant.path)
            }
            _verify_replacements_at(fs, occupant.path, alias_entries)
            return
        raise ConflictError.occupied(
            str(move.source), str(occupant.path), role="Original move source"
        )


def capture_exact_files(
    fs: FileSystem, paths: Iterable[VfsPath]
) -> frozendict[VfsPath, FileDigest]:
    """Capture exact byte digests for occurrence-indexed virtual files before apply."""
    captured: dict[VfsPath, FileDigest] = {}
    for vfs_path in paths:
        digest = fs.observed_digest(vfs_to_path(vfs_path))
        if digest is not None:
            captured[vfs_path] = digest
    return freeze(captured)


def verify_created_files(
    fs: FileSystem,
    evidence: PhysicalEvidence,
    paths: Iterable[VfsPath],
) -> None:
    """Verify surviving physical-restore files still match their committed digests."""
    for vfs_path in paths:
        path = vfs_to_path(vfs_path)
        expected = evidence.revisions.get(path)
        if (
            not isinstance(expected, FileGuard)
            or fs.observed_digest(path) != expected.digest
        ):
            raise ConflictError(Reason.MODIFIED, "Created file changed or is missing")


def verify_evidence_postimages(
    fs: FileSystem,
    evidence: PhysicalEvidence,
    paths: Iterable[VfsPath],
    *,
    reason: Reason,
    message: str,
) -> None:
    """Reject drift on committed files via stored FileGuard digests."""
    for vfs_path in paths:
        path = vfs_to_path(vfs_path)
        expected = evidence.revisions.get(path)
        if (
            isinstance(expected, FileGuard)
            and fs.observed_digest(path) != expected.digest
        ):
            raise ConflictError(reason, message)
