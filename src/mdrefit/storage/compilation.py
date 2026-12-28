"""Compile a draft against one filesystem session's observations before publication."""

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from more_itertools import unique_everseen

from ..domain.changes import FileDigest
from ..domain.paths import VfsPath
from ..errors import ConflictError, Reason, StorageError
from .batch import (
    BatchSpec,
    CommittedFile,
    CommittedFileAction,
    CreatedDirectories,
    DirectoryAction,
    DirectoryChange,
    FileBatch,
    FileChange,
    FileTextFormat,
    FsEntry,
    FsMove,
    PhysicalEvidence,
    WriteDependency,
)
from .relocations import compile_relocations
from .workspace import has_exact_prefix, path_to_vfs, vfs_to_path

if TYPE_CHECKING:
    from .filesystem import FileSystem


def compile_batch(
    fs: FileSystem, spec: BatchSpec, *, prior: PhysicalEvidence | None
) -> FileBatch:
    """Resolve moves and file formats before collecting final publication guards."""
    vacate = _vacated_replacements(fs, prior)
    spec, relocations = _net_changes(fs, spec, frozenset(vacate))
    restore_formats = _restore_formats_from(fs, spec, prior)
    if prior is not None:
        prior.verify_inverse_relocations(relocations)
    directories = (
        *(
            DirectoryChange(path=path, action=DirectoryAction.CREATE)
            for path in map(vfs_to_path, spec.created_directories)
            if (origin := _origin(path, relocations)) is None
            or fs.resolve_physical(origin) is None
        ),
        *(
            DirectoryChange(path=vfs_to_path(p), action=DirectoryAction.REMOVE)
            for p in spec.removed_directories
        ),
    )
    files = _compile_file_changes(fs, relocations, spec, restore_formats)
    dependencies = _write_dependencies(spec, files)
    cleanup = _cleanup_directories(spec, prior)
    relevant = _guard_paths(files, directories, relocations)
    relevant.update(cleanup)
    relevant.update(vacate)
    relevant.update(vfs_to_path(p) for p in spec.absent_guards)
    return FileBatch(
        files,
        relocations,
        dependencies,
        fs.guards(relevant),
        directories=directories,
        cleanup=cleanup,
        vacate=vacate,
    )


def _origin(path: Path, relocations: tuple[FsMove, ...]) -> Path | None:
    """Net endpoints are disjoint. Check the destination first for case-only renames."""
    for move in relocations:
        if has_exact_prefix(path, move.destination):
            return move.source / path.relative_to(move.destination)
        if has_exact_prefix(path, move.source):
            return None
    return path


def _vacated_replacements(
    fs: FileSystem, prior: PhysicalEvidence | None
) -> tuple[Path, ...]:
    """Capture guarded bytes for undo before a rename can cover the same address."""
    if prior is None:
        return ()
    paths: list[Path] = []
    for move in prior.relocations:
        for path, entry in prior.replacements(move).items():
            if not isinstance(entry, FsEntry):
                fs.read_physical_bytes(path)
            paths.append(path)
    return tuple(sorted(paths, key=lambda p: -len(p.parts)))


def _write_dependencies(
    spec: BatchSpec, files: tuple[FileChange, ...]
) -> tuple[WriteDependency, ...]:
    """Order writes only when both sides still change in the final batch."""
    changed = {item.path.parts for item in files}
    edges = (
        WriteDependency(
            donor=vfs_to_path(dep.donor), receiver=vfs_to_path(dep.receiver)
        )
        for dep in spec.write_dependencies
    )
    return tuple(
        unique_everseen(
            edge
            for edge in edges
            if edge.donor.parts in changed and edge.receiver.parts in changed
        )
    )


def _cleanup_directories(
    spec: BatchSpec, prior: PhysicalEvidence | None
) -> CreatedDirectories:
    """Keep cleanup limited to directories owned by the prior publication."""
    if prior is None:
        return {}
    return {
        path: prior.created[path]
        for vfs in spec.cleanup_dirs
        if (path := vfs_to_path(vfs)) in prior.created
    }


def _guard_paths(
    files: tuple[FileChange, ...],
    directories: tuple[DirectoryChange, ...],
    relocations: tuple[FsMove, ...],
) -> set[Path]:
    """Guard physical origins, relocation members and ancestors of new paths."""
    paths: set[Path] = set()
    for file in files:
        paths.add(_origin(file.path, relocations) or file.path)
        if file.before is None:
            paths.update(file.path.parents)
    for directory in directories:
        paths.add(_origin(directory.path, relocations) or directory.path)
        if directory.action is DirectoryAction.CREATE:
            paths.update(directory.path.parents)
    for move in relocations:
        paths.update((move.destination, move.source))
        paths.update(move.destination.parents)
        paths.update(member.path for member in move.members)
    return paths


def _net_changes(
    fs: FileSystem, spec: BatchSpec, vacate: frozenset[Path]
) -> tuple[BatchSpec, tuple[FsMove, ...]]:
    """Separate physical moves from the remaining file and directory changes."""
    if (
        not spec.relocations
        and not spec.removed_directories
        and not spec.created_directories
    ):
        return spec, ()
    moves, removals = compile_relocations(fs, spec, vacate=vacate)
    created = set(spec.created_directories)
    removed = set(spec.removed_directories)
    removed_dirs: list[VfsPath] = []
    for directory in spec.removed_directories:
        if directory in created:
            continue
        path = vfs_to_path(directory)
        if fs.resolve_physical(_origin(path, moves) or path) is not None:
            removed_dirs.append(directory)
    remaining = replace(
        spec,
        relocations=(),
        removals=removals,
        created_directories=tuple(
            p for p in spec.created_directories if p not in removed
        ),
        removed_directories=tuple(removed_dirs),
    )
    return remaining, moves


def _verify_removed_digest(
    path: VfsPath, expected: FileDigest | None, before: bytes | None
) -> None:
    """Require exact donor bytes before removing a consumed document."""
    if expected is None:
        return
    if before is None or FileDigest.of(before) != expected:
        raise ConflictError(
            Reason.MODIFIED,
            f"Merge donor deletion is not exact: {path}",
        )


def _should_restore_format(fs: FileSystem, item: CommittedFile) -> bool:
    """Restore prior BOM/EOL only for deleted files or newline-less CRLF survivors."""
    if item.action is CommittedFileAction.DELETED:
        return True
    if item.action is not CommittedFileAction.MODIFIED or item.format.newline != "\r\n":
        return False
    try:
        return b"\n" not in fs.read_physical_bytes(item.path)
    except StorageError:
        return False


def _restore_formats_from(
    fs: FileSystem, spec: BatchSpec, prior: PhysicalEvidence | None
) -> Mapping[Path, FileTextFormat]:
    """Select prior formats for writes that need them during undo."""
    if prior is None:
        return {}
    return {
        item.path: item.format
        for item in prior.files
        if path_to_vfs(item.path) in spec.writes and _should_restore_format(fs, item)
    }


def _observed_origin(fs: FileSystem, source: Path | None) -> FsEntry | None:
    """A vacated source is empty. A different spelling is occupied, never a preimage."""
    if source is None:
        return None
    entry = fs.occupied_path(source)
    if entry is not None and entry.path.parts != source.parts:
        raise ConflictError(Reason.OCCUPIED, f"Path occupied by {entry.path}: {source}")
    return entry


def _compile_file_changes(
    fs: FileSystem,
    relocations: tuple[FsMove, ...],
    spec: BatchSpec,
    restore_formats: Mapping[Path, FileTextFormat],
) -> tuple[FileChange, ...]:
    """Read each affected file at its physical origin before encoding the final bytes."""
    candidates = (
        spec.writes.keys() | spec.removals.keys() | spec.restores.keys()
    ).difference(spec.removed_directories)
    files: list[FileChange] = []
    for vfs_path in sorted(candidates, key=vfs_to_path):
        path = vfs_to_path(vfs_path)
        source = _origin(path, relocations)
        entry = _observed_origin(fs, source)
        if entry is not None and entry.is_directory:
            if vfs_path in spec.writes or vfs_path in spec.restores:
                raise ConflictError(
                    Reason.OCCUPIED, f"Directory occupies file path: {path}"
                )
            continue
        before = fs.read_physical_bytes(entry.path) if entry is not None else None
        _verify_removed_digest(vfs_path, spec.removals.get(vfs_path), before)
        after, fmt = _encode_spec_file(
            fs,
            spec,
            vfs_path,
            source or path,
            before,
            restore_formats.get(path),
        )
        if before != after:
            files.append(FileChange(path=path, before=before, after=after, format=fmt))
    return tuple(files)


def _encode_spec_file(
    fs: FileSystem,
    spec: BatchSpec,
    path: VfsPath,
    origin: Path,
    before: bytes | None,
    restore_format: FileTextFormat | None,
) -> tuple[bytes | None, FileTextFormat]:
    """Choose exact restore bytes, encoded text or deletion with undo formatting."""
    if path in spec.restores:
        return spec.restores[path], FileTextFormat()
    if path in spec.writes:
        fmt = restore_format or (
            fs.text_format(origin)
            if before is not None
            else fs.donor_text_format(spec.format_sources.get(path))
        )
        return fmt.encode(spec.writes[path]), fmt
    if before is not None and origin.suffix.lower() == ".md":
        try:
            return None, fs.text_format(origin)
        except StorageError:
            # Opaque bytes can still be restored exactly without a text format.
            return None, FileTextFormat()
    return None, FileTextFormat()
