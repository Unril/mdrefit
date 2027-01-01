"""Compile a draft against one filesystem session's observations before publication."""

from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from .._compat import freeze
from ..domain.changes import FileDigest
from ..domain.paths import VfsPath, filename_key
from ..domain.text import FileTextFormat
from ..domain.workspace import VfsEntryKind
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
    FileGuard,
    FsEntry,
    FsMove,
    PhysicalEvidence,
    WriteDependency,
    index_path_changes,
    physical_origin,
)
from .relocations import compile_relocations
from .workspace import (
    FileIdentity,
    path_to_vfs,
    vfs_to_path,
)

if TYPE_CHECKING:
    from .filesystem import FileSystem

__all__ = ["compile_batch", "guard_unchanged"]


def guard_unchanged(
    fs: FileSystem,
    batch: FileBatch,
    originals: Mapping[VfsPath, VfsPath],
    *,
    restored: Iterable[VfsPath] = (),
) -> FileBatch:
    """Keep indexed or restored postimages when edits cancel without scheduling a rewrite."""
    guards = dict(batch.guards)
    unchanged: dict[PurePosixPath, FileGuard] = {}
    written = {item.path for item in batch.files}
    targets: dict[PurePosixPath, PurePosixPath] = {
        vfs_to_path(path): vfs_to_path(origin) for path, origin in originals.items()
    }
    for path in restored:
        dest = vfs_to_path(path)
        if dest in written or dest in targets:
            continue
        origin = physical_origin(dest, batch.relocations)
        if origin is not None:
            targets[dest] = origin
    if not targets:
        return batch
    for dest, source in targets.items():
        revision = fs.guard_file(source)
        guards[source] = revision
        unchanged[dest] = FileGuard.from_revision(revision)
    return replace(batch, guards=guards, unchanged=unchanged, path_key=fs.path_key)


def compile_batch(
    fs: FileSystem, spec: BatchSpec, *, prior: PhysicalEvidence | None = None
) -> FileBatch:
    """Resolve moves and file formats before collecting final publication guards.

    Pass `prior` only for inverse/undo compilation to verify reverse relocations,
    vacate replacements, restore prior text formats, and bound directory cleanup.
    """
    vacate = _vacated_replacements(fs, prior)
    vacated = frozenset(vacate)
    spec, relocations, redirected = _net_changes(fs, spec, vacated)
    restore_formats = _restore_formats_from(fs, spec, prior)
    if prior is not None:
        prior.verify_inverse_relocations(relocations)
    directories = (
        *(
            DirectoryChange(path=path, action=DirectoryAction.CREATE)
            for path in map(vfs_to_path, spec.created_directories)
            if (origin := physical_origin(path, relocations)) is None
            or fs.resolve_physical(origin) is None
        ),
        *(
            DirectoryChange(path=vfs_to_path(p), action=DirectoryAction.REMOVE)
            for p in spec.removed_directories
        ),
    )
    files = _compile_file_changes(fs, relocations, spec, restore_formats)
    cleanup = _cleanup_directories(spec, prior, vacated)
    directories, cleanup = _promote_aliased_cleanup(
        fs, files, directories, relocations, cleanup, vacated
    )
    dependencies = _write_dependencies(spec, files, redirected)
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
        normalized=freeze(
            {
                path: file.before
                for file in files
                if file.before is not None
                and (path := path_to_vfs(file.path)) in spec.writes
                and path not in spec.created_files
                and FileTextFormat.detect_newline(file.before) == "mixed"
            }
        ),
        cleanup=cleanup,
        vacate=vacate,
        path_key=fs.path_key,
    )


def _vacated_replacements(
    fs: FileSystem, prior: PhysicalEvidence | None
) -> tuple[PurePosixPath, ...]:
    """Capture guarded bytes for undo before a rename can cover the same address."""
    if prior is None:
        return ()
    paths: list[PurePosixPath] = []
    for entries in prior.replacements(path_key=fs.path_key).values():
        for path, entry in entries.items():
            if isinstance(entry, FsEntry):
                fs.resolve_physical(path)
            else:
                fs.guard_file(path)
            paths.append(path)
    return tuple(sorted(dict.fromkeys(paths), key=lambda p: -len(p.parts)))


def _write_dependencies(
    spec: BatchSpec,
    files: tuple[FileChange, ...],
    redirected: Mapping[VfsPath, VfsPath],
) -> tuple[WriteDependency, ...]:
    """Retain receiver-before-donor constraints between surviving file changes."""
    changed = {item.path for item in files}
    edges = (
        WriteDependency(
            donor=vfs_to_path(redirected.get(dep.donor, dep.donor)),
            receiver=vfs_to_path(redirected.get(dep.receiver, dep.receiver)),
        )
        for dep in spec.write_dependencies
    )
    return tuple(
        dict.fromkeys(
            edge
            for edge in edges
            if edge.donor != edge.receiver
            and edge.donor in changed
            and edge.receiver in changed
        )
    )


def _cleanup_directories(
    spec: BatchSpec, prior: PhysicalEvidence | None, vacate: frozenset[PurePosixPath]
) -> dict[PurePosixPath, FileIdentity]:
    """Keep cleanup limited to directories owned by the prior publication."""
    if prior is None:
        return {}
    return {
        path: prior.created[path]
        for vfs in spec.cleanup_dirs
        if (path := vfs_to_path(vfs)) in prior.created and path not in vacate
    }


def _blocking_directories(
    fs: FileSystem,
    created: Iterable[PurePosixPath],
    cleanup: CreatedDirectories,
) -> set[PurePosixPath]:
    """An owned parent and its descendants must leave before a spelling change."""
    targets = {prefix for path in created for prefix in (path, *path.parents)}
    restored = {fs.path_key(path) for path in targets - cleanup.keys()}
    roots = {path for path in cleanup if fs.path_key(path) in restored}
    return {path for path in cleanup if not roots.isdisjoint((path, *path.parents))}


def _promote_aliased_cleanup(
    fs: FileSystem,
    files: tuple[FileChange, ...],
    directories: tuple[DirectoryChange, ...],
    relocations: tuple[FsMove, ...],
    cleanup: dict[PurePosixPath, FileIdentity],
    vacate: frozenset[PurePosixPath],
) -> tuple[tuple[DirectoryChange, ...], CreatedDirectories]:
    """Remove case-aliased owned cleanup dirs before recreating differently cased targets."""
    if not cleanup:
        return directories, cleanup
    creates, removes = index_path_changes((*files, *directories, *relocations))
    promoted = _blocking_directories(fs, creates, cleanup)
    if not promoted:
        return directories, cleanup
    leaving = removes.keys() | promoted | vacate
    remaining = dict(cleanup)
    extra: list[DirectoryChange] = []
    for path in sorted(promoted):
        fs.resolve_physical(path)
        if any(child not in leaving for child in fs.raw_direct_children(path)):
            raise ConflictError(
                Reason.OCCUPIED, f"Created directory is not empty: {path_to_vfs(path)}"
            )
        del remaining[path]
        extra.append(DirectoryChange(path=path, action=DirectoryAction.REMOVE))
    return (*directories, *extra), remaining


def _guard_paths(
    files: tuple[FileChange, ...],
    directories: tuple[DirectoryChange, ...],
    relocations: tuple[FsMove, ...],
) -> set[PurePosixPath]:
    """Guard physical origins, relocation members and ancestors of new paths."""
    paths: set[PurePosixPath] = set()
    for file in files:
        paths.add(physical_origin(file.path, relocations) or file.path)
        if file.before is None:
            paths.update(file.path.parents)
    for directory in directories:
        paths.add(physical_origin(directory.path, relocations) or directory.path)
        if directory.action is DirectoryAction.CREATE:
            paths.update(directory.path.parents)
    for move in relocations:
        paths.update((move.destination, move.source))
        paths.update(move.destination.parents)
        paths.update(member.path for member in move.members)
    return paths


def _surviving_removed_dirs(
    fs: FileSystem,
    spec: BatchSpec,
    moves: tuple[FsMove, ...],
    vacate: frozenset[PurePosixPath],
) -> tuple[VfsPath, ...]:
    """Keep explicit directory removals that still exist on disk and are not already vacated."""
    created = set(spec.created_directories)
    removed_dirs: list[VfsPath] = []
    for directory in spec.removed_directories:
        if directory in created:
            continue
        path = vfs_to_path(directory)
        origin = physical_origin(path, moves)
        if origin in vacate:
            continue
        if fs.resolve_physical(origin or path) is not None:
            removed_dirs.append(directory)
    return tuple(removed_dirs)


def _net_changes(
    fs: FileSystem, spec: BatchSpec, vacate: frozenset[PurePosixPath]
) -> tuple[BatchSpec, tuple[FsMove, ...], frozendict[VfsPath, VfsPath]]:
    """Separate physical moves from the remaining file and directory changes."""
    if (
        not spec.relocations
        and not spec.removed_directories
        and not spec.created_directories
    ):
        return spec, (), frozendict()
    moves, removals, redirected = compile_relocations(fs, spec, vacate=vacate)
    if vacate:
        removals = freeze(
            {
                path: digest
                for path, digest in removals.items()
                if physical_origin(vfs_to_path(path), moves) not in vacate
            }
        )
    removed = set(spec.removed_directories)
    remaining = replace(
        spec,
        relocations=(),
        removals=removals,
        created_directories=tuple(
            p for p in spec.created_directories if p not in removed
        ),
        removed_directories=_surviving_removed_dirs(fs, spec, moves, vacate),
    )
    return remaining, moves, redirected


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
) -> Mapping[PurePosixPath, FileTextFormat]:
    """Select prior formats for writes that need them during undo."""
    if prior is None:
        return {}
    return {
        item.path: item.format
        for item in prior.files
        if path_to_vfs(item.path) in spec.writes and _should_restore_format(fs, item)
    }


def _observed_origin(
    fs: FileSystem,
    source: PurePosixPath | None,
    spec: BatchSpec,
    relocations: tuple[FsMove, ...],
) -> FsEntry | None:
    """A vacated source is empty. A different spelling is occupied unless vacated in this batch."""
    if source is None:
        return None
    entry = fs.occupied_path(source)
    if entry is not None and entry.path != source:
        if (
            (not entry.is_directory and path_to_vfs(entry.path) in spec.removals)
            or (
                entry.is_directory
                and path_to_vfs(entry.path) in spec.removed_directories
            )
            or any(entry.path.is_relative_to(move.source) for move in relocations)
        ):
            return None
        raise ConflictError(Reason.OCCUPIED, f"Path occupied by {entry.path}: {source}")
    return entry


def _file_order(vfs_path: VfsPath) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Order compiled file changes case-insensitively with exact-case tie-breaks."""
    path = vfs_to_path(vfs_path)
    return (tuple(map(filename_key, path.parts)), path.parts)


def _compile_file_changes(
    fs: FileSystem,
    relocations: tuple[FsMove, ...],
    spec: BatchSpec,
    restore_formats: Mapping[PurePosixPath, FileTextFormat],
) -> tuple[FileChange, ...]:
    """Read each affected file at its physical origin before encoding the final bytes."""
    candidates = (
        spec.writes.keys() | spec.removals.keys() | spec.restores.keys()
    ).difference(spec.removed_directories)
    files: list[FileChange] = []
    for vfs_path in sorted(candidates, key=_file_order):
        path = vfs_to_path(vfs_path)
        source = physical_origin(path, relocations)
        entry = _observed_origin(fs, source, spec, relocations)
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
    origin: PurePosixPath,
    before: bytes | None,
    restore_format: FileTextFormat | None,
) -> tuple[bytes | None, FileTextFormat]:
    """Choose exact restore bytes, encoded text or deletion with undo formatting."""
    if path in spec.restores:
        return spec.restores[path], FileTextFormat()
    if path in spec.writes:
        fmt = restore_format or (
            fs.text_format(origin)
            if before is not None and path not in spec.created_files
            else fs.donor_text_format(spec.format_sources.get(path))
        )
        return fmt.encode(spec.writes[path]), fmt
    if before is not None and VfsEntryKind.for_file(path) is VfsEntryKind.DOCUMENT:
        try:
            return None, fs.text_format(origin)
        except StorageError:
            # Opaque bytes can still be restored exactly without a text format.
            return None, FileTextFormat()
    return None, FileTextFormat()
