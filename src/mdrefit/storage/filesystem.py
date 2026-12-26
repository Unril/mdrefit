"""Read-only physical filesystem observations, BatchSpec compilation, and guarded disk publication."""

import stat
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from more_itertools import unique_everseen

from .._compat import freeze
from ..domain.changes import FileDigest, RemovedFile, UndoScope
from ..domain.paths import (
    EditWorkspace,
    VfsEntry,
    VfsEntryKind,
    VfsPath,
    glob_matches_parts,
    glob_may_match_under_parts,
    validate_glob,
)
from ..errors import (
    MAX_FILE_BYTES,
    MAX_FILE_SIZE_MESSAGE,
    ConflictError,
    Reason,
    StorageError,
    StorageErrorCode,
)
from .batch import (
    UNTRACKED,
    BatchSpec,
    CommittedFile,
    CommittedFileAction,
    CreatedDirectories,
    DirectoryAction,
    DirectoryChange,
    FileBatch,
    FileChange,
    FileGuard,
    FileRemoveSpec,
    FileTextFormat,
    FileWriteSpec,
    FsEntry,
    FsInventory,
    FsMove,
    PhysicalEvidence,
    WriteDependency,
    matches_entry,
)
from .overlay import (
    PhysicalOverlay,
    PhysicalTree,
    occupied_path,
    paths_overlap,
    same_physical_entry,
    under,
    validate_relocation_pairs,
    walk_entries,
)
from .publication import publish_batch
from .workspace import (
    FileIdentity,
    FilePermissions,
    FileRevision,
    IgnoreCache,
    case_insensitive_fs,
    matches_disk_casing,
    path_to_vfs,
    read_revision,
    resolve_rename_path,
    vfs_to_path,
)

__all__ = [
    "UNTRACKED",
    "BatchSpec",
    "CommittedFile",
    "CommittedFileAction",
    "CreatedDirectories",
    "DirectoryAction",
    "DirectoryChange",
    "FileBatch",
    "FileChange",
    "FileGuard",
    "FileRemoveSpec",
    "FileSystem",
    "FileTextFormat",
    "FileWriteSpec",
    "FsEntry",
    "FsInventory",
    "FsMove",
    "PhysicalEvidence",
    "Snapshot",
    "StorageSession",
    "WriteDependency",
    "matches_entry",
    "occupied_path",
    "path_to_vfs",
    "paths_overlap",
    "under",
    "verify_fs_relocation",
    "verify_physical_guards",
    "vfs_to_path",
    "walk_entries",
]

_NO_CLEANUP: CreatedDirectories = freeze({})


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Immutable in-memory workspace snapshot of raw file bytes, directories, and identities."""

    files: Mapping[Path, bytes]
    directories: frozenset[Path] = frozenset()
    identities: Mapping[Path, FileIdentity] = field(default_factory=lambda: freeze({}))

    def __post_init__(self) -> None:
        """Freeze snapshot mappings and directory set against caller mutation."""
        object.__setattr__(self, "files", freeze(dict(self.files)))
        object.__setattr__(self, "directories", frozenset(self.directories))
        object.__setattr__(self, "identities", freeze(dict(self.identities)))


class StorageSession(EditWorkspace, Protocol):
    """Physical boundary compiling storage-neutral BatchSpec into guarded batches and publishing them."""

    def compile(
        self,
        spec: BatchSpec,
        *,
        prior: PhysicalEvidence | None = None,
    ) -> FileBatch:
        """Compile storage-neutral BatchSpec into a guarded FileBatch."""
        ...

    def publish(self, batch: FileBatch) -> PhysicalEvidence:
        """Verify live guards, publish batch atomically, and return finalized compact PhysicalEvidence."""
        ...

    def verify_evidence(self, evidence: PhysicalEvidence) -> None:
        """Validate absent paths, CreatedDirectories, and relocation inventories against live state."""
        ...

    def capture_exact_files(
        self, paths: Iterable[VfsPath]
    ) -> frozendict[VfsPath, FileDigest]:
        """Capture exact byte digests for occurrence-indexed virtual files before apply."""
        ...

    def verify_exact_files(
        self,
        expected: Mapping[VfsPath, FileDigest],
        *,
        reason: Reason = Reason.MODIFIED,
    ) -> None:
        """Raise ConflictError(reason) naming the first missing or mismatched file digest."""
        ...

    def verify_evidence_postimages(
        self,
        evidence: PhysicalEvidence,
        paths: Iterable[VfsPath],
        *,
        reason: Reason = Reason.AMBIGUOUS,
        message: str = "Repeated heading cannot be identified after revision drift",
    ) -> None:
        """Reject drift on committed files via stored FileGuard digests."""
        ...

    def undo_scope(self, prior: PhysicalEvidence) -> UndoScope:
        """Derive pure virtual operands, created receivers, absent paths, and cleanup_dirs."""
        ...


def _is_git_dir(path: Path) -> bool:
    """Return True when path is or sits inside any `.git` directory segment."""
    fold = case_insensitive_fs()
    return any(
        (part.lower() == ".git" if fold else part == ".git") for part in path.parts
    )


def _opt_in_key(parts: tuple[str, ...]) -> tuple[str, ...]:
    """Normalize ignored-root opt-in keys using host filesystem casing."""
    return tuple(part.casefold() for part in parts) if case_insensitive_fs() else parts


def _matches_any_glob(parts: tuple[str, ...], globs: tuple[str, ...]) -> bool:
    """Return True when parts match any exclude glob."""
    ci = case_insensitive_fs()
    return any(
        glob_matches_parts(parts, pattern, case_insensitive=ci) for pattern in globs
    )


def _bypass_matches(parts: tuple[str, ...], is_dir: bool, pattern: str | None) -> bool:
    """Return True when ignore-bypass glob matches path or may match a descendant."""
    if pattern is None:
        return False
    ci = case_insensitive_fs()
    return glob_matches_parts(parts, pattern, case_insensitive=ci) or (
        is_dir and glob_may_match_under_parts(parts, pattern, case_insensitive=ci)
    )


def verify_guard(
    fs: PhysicalTree, path: Path, expected: FsEntry | FileRevision | FileGuard | None
) -> None:
    """Assert a tracked path keeps its identity and kind, or an absent path stays unoccupied."""
    if expected is None:
        if occupied_path(fs, path) is not None:
            raise ConflictError(
                Reason.OCCUPIED, f"Physical destination occupied: {path}"
            )
        return
    if expected.identity == UNTRACKED:
        return
    actual = fs.resolve_physical(path)
    if actual is None or actual.identity != expected.identity:
        raise ConflictError(Reason.MODIFIED, f"Physical identity changed: {path}")
    if actual.is_directory != (isinstance(expected, FsEntry) and expected.is_directory):
        raise ConflictError(Reason.MODIFIED, f"Physical entry kind changed: {path}")


def verify_physical_guards(
    fs: PhysicalTree,
    guards: Mapping[Path, FsEntry | FileRevision | FileGuard | None],
    *,
    strict_paths: frozenset[tuple[str, ...]] = frozenset(),
    all_strict: bool = False,
) -> None:
    """Check absent paths and strict relocation entries while letting surviving text validate logically."""
    for path, expected in guards.items():
        if all_strict or expected is None or path.parts in strict_paths:
            verify_guard(fs, path, expected)


def _relocation_paths(
    relocations: tuple[FsMove, ...], *, destination: bool = False
) -> frozenset[tuple[str, ...]]:
    """Collect path tuples for all relocated members at source or destination."""
    return frozenset(
        (move.map_path(member.path) if destination else member.path).parts
        for move in relocations
        for member in move.members
    )


def verify_fs_relocation(fs: PhysicalTree, move: FsMove) -> None:
    """Verify a relocated tree keeps its inventory and identities and its source stays unoccupied."""
    expected = move.inverse().inventory()
    actual = {
        (entry.path.as_posix(), entry.is_directory): entry.identity
        for entry in walk_entries(fs, move.destination)
    }
    if actual.keys() != expected.keys() or any(
        identity != UNTRACKED and actual[key] != identity
        for key, identity in expected.items()
    ):
        raise ConflictError(Reason.MODIFIED, "Relocation inventory changed")
    if move.source != move.destination and occupied_path(fs, move.source) is not None:
        raise ConflictError(Reason.OCCUPIED, "Original relocation source reoccupied")


def _verify_inverse_relocations(
    relocations: tuple[FsMove, ...], prior: PhysicalEvidence | None
) -> None:
    """Verify inverse batch relocations symmetrically invert prior committed relocations."""
    if prior is None or not prior.relocations:
        return
    if len(relocations) != len(prior.relocations) or not all(
        actual.is_inverse_of(previous)
        for previous, actual in zip(
            reversed(prior.relocations), relocations, strict=True
        )
    ):
        raise ConflictError(Reason.MODIFIED, "Relocation inventory changed before undo")


def _verify_removed_digest(spec: FileRemoveSpec, before: bytes | None) -> None:
    """Verify optional expected_digest on a FileRemoveSpec (e.g. consumed merge donors)."""
    if spec.expected_digest is None:
        return
    if before is None or FileDigest.of(before) != spec.expected_digest:
        raise ConflictError(
            Reason.MODIFIED,
            f"Merge donor deletion is not exact: {spec.path}",
        )


class FileSystem:
    """Observe a disk root or snapshot, implement EditWorkspace and StorageSession, and publish batches."""

    def __init__(self, source: Path | Snapshot) -> None:
        """Initialize per-pass caches over a resolved disk root or fixture snapshot."""
        self._source = source.resolve() if isinstance(source, Path) else source
        self._entries: dict[tuple[str, ...], FsEntry | None] = {}
        self._sizes: dict[tuple[str, ...], int | None] = {}
        self._observed: dict[Path, FsEntry | FileRevision | None] = {}
        self._listings: dict[tuple[str, ...], tuple[FsEntry, ...]] = {}
        self._texts: dict[tuple[str, ...], tuple[str, FileTextFormat]] = {}
        self._ignore = IgnoreCache(
            self._source if isinstance(self._source, Path) else self._source.files
        )
        self._opted_in_roots: set[tuple[str, ...]] = set()

    def _disk_root(self) -> Path:
        """Return the canonical disk root or raise RuntimeError for an in-memory Snapshot."""
        if isinstance(self._source, Snapshot):
            raise RuntimeError(  # noqa: TRY004 - contract mandates RuntimeError for snapshot publish
                "Cannot publish a FileBatch against an in-memory Snapshot."
            )
        return self._source

    def _entry_to_vfs(self, entry: FsEntry) -> VfsEntry:
        """Convert a physical FsEntry into a pure virtual VfsEntry with byte size on files."""
        vfs_path = path_to_vfs(entry.path)
        if entry.is_directory:
            return VfsEntry(vfs_path, VfsEntryKind.DIRECTORY, size=None)
        return VfsEntry(
            vfs_path, vfs_path.file_kind, size=self._sizes.get(entry.path.parts)
        )

    # ------------------------------------------------------------------
    # VirtualWorkspace & EditWorkspace (pure VfsPath surface)
    # ------------------------------------------------------------------

    @property
    def case_insensitive(self) -> bool:
        """Report whether this workspace folds path and glob case."""
        return case_insensitive_fs()

    def resolve(
        self,
        path: VfsPath,
        *,
        on_skipped: Callable[[VfsPath, str], None] | None = None,
    ) -> VfsEntry | None:
        """Resolve a physical entry by VfsPath, invoking on_skipped on symlinks when provided."""
        rel = vfs_to_path(path)
        try:
            entry = self.resolve_physical(rel)
        except StorageError as exc:
            if (
                on_skipped is not None
                and exc.code is StorageErrorCode.SYMLINK_UNSUPPORTED
            ):
                on_skipped(path, "symlink")
                return None
            raise
        return None if entry is None else self._entry_to_vfs(entry)

    def _probe_symlink_child(
        self,
        child: Path,
        vfs_child: VfsPath,
        on_skipped: Callable[[VfsPath, str], None] | None,
    ) -> bool:
        """Return True if child is a symlink/junction handled by on_skipped; else raise."""
        if not isinstance(self._source, Path):
            return False
        abs_child = self._source / child
        if not (abs_child.is_symlink() or abs_child.is_junction()):
            return False
        if on_skipped is not None:
            on_skipped(vfs_child, "symlink")
            return True
        raise StorageError(
            StorageErrorCode.SYMLINK_UNSUPPORTED,
            f"'{child.as_posix()}' cannot be a symlink or junction.",
        )

    def _opt_in_root(self, rel: Path) -> Path | None:
        """Return the shortest opted-in ignored strict ancestor directory containing rel, if any."""
        parts = rel.parts
        for length in range(1, len(parts)):
            if _opt_in_key(parts[:length]) in self._opted_in_roots:
                return Path(*parts[:length])
        return None

    def _is_excluded_child(
        self,
        child: Path,
        *,
        include_ignored: bool,
        pattern: str | None,
        excludes: tuple[str, ...],
    ) -> bool:
        """Return True when child is excluded by .git, exclude_globs, or .gitignore rules."""
        if _is_git_dir(child) or _matches_any_glob(child.parts, excludes):
            return True
        if include_ignored:
            return False
        is_dir_hint = self._is_dir_no_follow(child)
        opt_in = self._opt_in_root(child)
        ignored = (
            self._ignore.is_ignored_from(child, root=opt_in, is_dir=is_dir_hint)
            if opt_in is not None
            else self._ignore.is_ignored(child, is_dir=is_dir_hint)
        )
        return ignored and not _bypass_matches(child.parts, is_dir_hint, pattern)

    def _check_child_entry(
        self,
        child: Path,
        *,
        include_ignored: bool,
        pattern: str | None,
        excludes: tuple[str, ...],
        on_skipped: Callable[[VfsPath, str], None] | None,
        on_excluded: Callable[[VfsPath], None] | None,
    ) -> VfsEntry | None:
        """Evaluate .git/excludes/.gitignore BEFORE symlink probing for one direct child."""
        if _is_git_dir(child):
            return None
        vfs_child = path_to_vfs(child)
        if self._is_excluded_child(
            child, include_ignored=include_ignored, pattern=pattern, excludes=excludes
        ):
            if on_excluded is not None:
                on_excluded(vfs_child)
            return None
        if self._probe_symlink_child(child, vfs_child, on_skipped):
            return None
        entry = self.resolve_physical(child)
        return None if entry is None else self._entry_to_vfs(entry)

    def _is_dir_no_follow(self, path: Path) -> bool:
        """Return True if path is a real directory without following symlinks."""
        source = self._source
        if isinstance(source, Snapshot):
            return any(under(p, path) for p in source.directories) or any(
                under(p, path) and p.parts != path.parts for p in source.files
            )
        try:
            info = (source / path).lstat()
        except OSError:
            return False
        return stat.S_ISDIR(info.st_mode)

    def _raw_direct_children(self, path: Path) -> list[Path]:
        """Collect sorted direct child relative paths without filtering symlinks up front."""
        source = self._source
        if isinstance(source, Snapshot):
            return sorted(
                {
                    path / p.parts[len(path.parts)]
                    for p in source.files.keys() | source.directories
                    if under(p, path) and len(p.parts) > len(path.parts)
                }
            )
        abs_dir = resolve_rename_path(source, str(path)) if path.parts else source
        return sorted(path / child.name for child in abs_dir.iterdir())

    def list_children(
        self,
        path: VfsPath,
        *,
        include_ignored: bool = False,
        include_ignored_glob: str | None = None,
        exclude_globs: tuple[str, ...] = (),
        on_skipped: Callable[[VfsPath, str], None] | None = None,
        on_excluded: Callable[[VfsPath], None] | None = None,
    ) -> tuple[VfsEntry, ...]:
        """List direct physical children evaluating ignore/exclude globs before symlink probing."""
        pattern = validate_glob(include_ignored_glob)
        excludes = tuple(
            valid for raw in exclude_globs if (valid := validate_glob(raw)) is not None
        )
        rel = vfs_to_path(path)
        parent = self.resolve_physical(rel)
        if parent is None or not parent.is_directory:
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE, f"Not a directory: {rel}"
            )
        raw_children = self._raw_direct_children(rel)
        if (
            not include_ignored
            and pattern is None
            and rel.parts
            and raw_children
            and self._opt_in_root(rel) is None
            and self._ignore.is_ignored(rel, is_dir=True)
        ):
            self._opted_in_roots.add(_opt_in_key(rel.parts))
        result: list[VfsEntry] = []
        for child in raw_children:
            item = self._check_child_entry(
                child,
                include_ignored=include_ignored,
                pattern=pattern,
                excludes=excludes,
                on_skipped=on_skipped,
                on_excluded=on_excluded,
            )
            if item is not None:
                result.append(item)
        return tuple(result)

    def is_ignored(self, path: VfsPath) -> bool:
        """Report whether repository ignore rules exclude the physical path."""
        return self.is_physical_ignored(vfs_to_path(path))

    def _require_file_path(self, path: VfsPath, kind: str) -> Path:
        """Resolve path and confirm it is an existing regular file for read_text/read_bytes."""
        rel = vfs_to_path(path)
        entry = self.resolve_physical(rel)
        if entry is None:
            raise StorageError(
                StorageErrorCode.IO_ERROR, f"path '{rel.as_posix()}' does not exist."
            )
        if entry.is_directory:
            raise ValueError(f"Cannot read directory as {kind}: {rel.as_posix()}")
        return rel

    def read_text(self, path: VfsPath) -> str:
        """Return cached LF-normalized text; raise ValueError on dir, IO_ERROR on missing/unreadable."""
        return self.read_physical_text(self._require_file_path(path, "text"))

    def read_bytes(self, path: VfsPath) -> bytes:
        """Return raw bytes up to MAX_FILE_BYTES; raise ValueError on dir, IO_ERROR on missing/unreadable."""
        return self.read_physical_bytes(self._require_file_path(path, "bytes"))

    def is_same_entry(self, first: VfsPath, second: VfsPath) -> bool:
        """Report whether two existing physical paths share the same tracked identity."""
        return same_physical_entry(
            self.resolve_physical(vfs_to_path(first)),
            self.resolve_physical(vfs_to_path(second)),
        )

    def occupied_entry(self, path: VfsPath) -> VfsEntry | None:
        """Return any physical entry occupying path, including case aliases on case-insensitive hosts."""
        entry = occupied_path(self, vfs_to_path(path))
        return None if entry is None else self._entry_to_vfs(entry)

    def paths_overlap(self, first: VfsPath, second: VfsPath) -> bool:
        """Report whether two physical VfsPaths are equal or ancestor/descendant under host casing."""
        return paths_overlap(
            vfs_to_path(first), vfs_to_path(second), fold_case=case_insensitive_fs()
        )

    def validate_relocations(self, pairs: tuple[tuple[VfsPath, VfsPath], ...]) -> None:
        """Reject overlapping, chained, cyclic, or case-aliased grouped physical moves."""
        validate_relocation_pairs(self, pairs)

    # ------------------------------------------------------------------
    # StorageSession (7-method contract)
    # ------------------------------------------------------------------

    def _should_restore_format(self, item: CommittedFile, fmt: FileTextFormat) -> bool:
        """Restore prior BOM/EOL only for deleted files or newline-less CRLF survivors."""
        if item.action is CommittedFileAction.DELETED:
            return True
        if item.action is not CommittedFileAction.MODIFIED or fmt.newline != "\r\n":
            return False
        try:
            return b"\n" not in self.read_physical_bytes(item.path)
        except StorageError:
            return False

    def _restore_formats_from(
        self, spec: BatchSpec, prior: PhysicalEvidence | None
    ) -> Mapping[Path, FileTextFormat]:
        """Compute restored file formats only for deleted files or newline-less surviving files."""
        if prior is None:
            return {}
        if not prior.files:
            return prior.restore_formats
        written = {item.path for item in spec.writes}
        result: dict[Path, FileTextFormat] = {}
        for item in prior.files:
            if path_to_vfs(item.path) not in written:
                continue
            fmt = prior.restore_formats.get(item.path, item.format)
            if self._should_restore_format(item, fmt):
                result[item.path] = fmt
        return result

    def _donor_text_format(self, donor: VfsPath | None) -> FileTextFormat:
        """Inherit a single donor's BOM/newline format for newly created files, else LF."""
        if donor is None:
            return FileTextFormat()
        try:
            return self.text_format(vfs_to_path(donor))
        except StorageError:
            return FileTextFormat()

    def _deleted_text_format(self, origin: Path) -> FileTextFormat:
        """Capture text formatting for a deleted text file, falling back for opaque bytes."""
        if origin.suffix.lower() != ".md":
            return FileTextFormat()
        try:
            return self.text_format(origin)
        except StorageError:
            return FileTextFormat()

    def _compile_file_changes(
        self,
        overlay: PhysicalOverlay,
        spec: BatchSpec,
        restore_formats: Mapping[Path, FileTextFormat],
    ) -> tuple[FileChange, ...]:
        """Compile writes, removals, and restores into at most one FileChange per path."""
        observed = self.guards()
        writes = {item.path: item for item in spec.writes}
        removals = {item.path: item for item in spec.removals}
        restores = {item.path: item for item in spec.restores}
        removed_dirs = set(spec.removed_directories)
        candidates = (writes.keys() | removals.keys() | restores.keys()) - removed_dirs
        files: list[FileChange] = []
        for vfs_path in sorted(candidates, key=vfs_to_path):
            path = vfs_to_path(vfs_path)
            origin = overlay.origin(path) or path
            entry = observed.get(origin)
            if isinstance(entry, FsEntry) and entry.is_directory:
                continue
            before = entry.raw if isinstance(entry, FileRevision) else None
            if (removal := removals.get(vfs_path)) is not None:
                _verify_removed_digest(removal, before)
            after, fmt = self._encode_spec_file(
                vfs_path,
                origin,
                before,
                writes.get(vfs_path),
                restores.get(vfs_path),
                restore_formats,
            )
            if before != after:
                files.append(
                    FileChange(path=path, before=before, after=after, format=fmt)
                )
        return tuple(files)

    def _encode_spec_file(
        self,
        vfs_path: VfsPath,
        origin: Path,
        before: bytes | None,
        write_spec: FileWriteSpec | None,
        restore_spec: RemovedFile | None,
        restore_formats: Mapping[Path, FileTextFormat],
    ) -> tuple[bytes | None, FileTextFormat]:
        """Encode one BatchSpec write, restore, or deletion into `(after_bytes, format)`."""
        path = vfs_to_path(vfs_path)
        if restore_spec is not None:
            return restore_spec.raw, FileTextFormat()
        if write_spec is not None:
            fmt = restore_formats.get(path) or (
                self.text_format(origin)
                if before is not None
                else self._donor_text_format(write_spec.format_source)
            )
            return fmt.encode(write_spec.content), fmt
        fmt = restore_formats.get(path) or (
            self._deleted_text_format(origin)
            if before is not None
            else FileTextFormat()
        )
        return None, fmt

    def _file_and_dir_guard_paths(
        self,
        overlay: PhysicalOverlay,
        files: tuple[FileChange, ...],
        directories: tuple[DirectoryChange, ...],
    ) -> set[Path]:
        """Collect file, directory, and creation-ancestor paths needing guards."""
        paths: set[Path] = {overlay.origin(file.path) or file.path for file in files}
        for file in files:
            if file.before is None:
                paths.update(file.path.parents)
        for directory in directories:
            paths.add(directory.path)
            if directory.action is DirectoryAction.CREATE:
                paths.update(directory.path.parents)
        return paths

    def _relocation_guard_paths(self, relocations: tuple[FsMove, ...]) -> set[Path]:
        """Collect source, destination, destination-parent, and member paths for moves."""
        paths: set[Path] = set()
        for move in relocations:
            paths.update((move.destination, move.source))
            paths.update(move.destination.parents)
            paths.update(member.path for member in move.members)
        return paths

    def _relevant_guards(
        self,
        overlay: PhysicalOverlay,
        files: tuple[FileChange, ...],
        relocations: tuple[FsMove, ...],
        directories: tuple[DirectoryChange, ...],
        cleanup: CreatedDirectories,
        absent_guards: tuple[VfsPath, ...],
    ) -> FsInventory:
        """Filter observed guards down to paths affecting this batch."""
        relevant = self._file_and_dir_guard_paths(overlay, files, directories)
        relevant.update(self._relocation_guard_paths(relocations))
        relevant.update(cleanup)
        relevant.update(vfs_to_path(p) for p in absent_guards)
        return {
            path: entry for path, entry in self.guards().items() if path in relevant
        }

    def compile(
        self,
        spec: BatchSpec,
        *,
        prior: PhysicalEvidence | None = None,
    ) -> FileBatch:
        """Compile storage-neutral BatchSpec into a guarded FileBatch."""
        prior_created = prior.created if prior is not None else _NO_CLEANUP
        restore_formats = self._restore_formats_from(spec, prior)
        overlay = PhysicalOverlay(self)
        relocations = tuple(
            FsMove(
                source=vfs_to_path(move.source),
                destination=vfs_to_path(move.destination),
                members=overlay.capture_relocation(move.source, move.destination),
            )
            for move in spec.relocations
        )
        _verify_inverse_relocations(relocations, prior)
        directories = (
            *(
                DirectoryChange(path=vfs_to_path(p), action=DirectoryAction.CREATE)
                for p in spec.created_directories
            ),
            *(
                DirectoryChange(path=vfs_to_path(p), action=DirectoryAction.REMOVE)
                for p in spec.removed_directories
            ),
        )
        files = self._compile_file_changes(overlay, spec, restore_formats)
        dependencies = tuple(
            unique_everseen(
                WriteDependency(
                    donor=vfs_to_path(dep.donor),
                    receiver=vfs_to_path(dep.receiver),
                )
                for dep in spec.write_dependencies
            )
        )
        cleanup = freeze(
            {
                path: prior_created[path]
                for vfs in spec.cleanup_dirs
                if (path := vfs_to_path(vfs)) in prior_created
            }
        )
        guards = self._relevant_guards(
            overlay,
            files,
            relocations,
            directories,
            cleanup,
            spec.absent_guards,
        )
        return FileBatch(
            files,
            relocations,
            dependencies,
            guards,
            directories=directories,
            cleanup=cleanup,
        )

    def publish(self, batch: FileBatch) -> PhysicalEvidence:
        """Verify live guards, publish batch atomically, and return finalized compact PhysicalEvidence."""
        return publish_batch(self._disk_root(), batch)

    def _check_relocation_symlinks(self, move: FsMove) -> None:
        """Reject symlinks or junctions added inside a relocated directory post-commit."""
        if not isinstance(self._source, Path):
            return
        for member in move.inverse().members:
            if not member.is_directory:
                continue
            for child in self._raw_direct_children(member.path):
                abs_child = self._source / child
                if abs_child.is_symlink() or abs_child.is_junction():
                    raise StorageError(
                        StorageErrorCode.SYMLINK_UNSUPPORTED,
                        f"'{child.as_posix()}' cannot be a symlink or junction.",
                    )

    def verify_evidence(self, evidence: PhysicalEvidence) -> None:
        """Validate absent paths, CreatedDirectories, and relocation inventories against live state."""
        strict = _relocation_paths(evidence.relocations, destination=True)
        verify_physical_guards(self, evidence.revisions, strict_paths=strict)
        for path, expected in evidence.created.items():
            entry = self.resolve_physical(path)
            if entry is not None and not matches_entry(
                FsEntry(path, expected, True), entry
            ):
                raise ConflictError(
                    Reason.MODIFIED, f"Created directory changed: {path}"
                )
        for move in evidence.relocations:
            self._check_relocation_symlinks(move)
            verify_fs_relocation(self, move)

    def capture_exact_files(
        self, paths: Iterable[VfsPath]
    ) -> frozendict[VfsPath, FileDigest]:
        """Capture exact byte digests for occurrence-indexed virtual files before apply."""
        captured: dict[VfsPath, FileDigest] = {}
        for vfs_path in paths:
            raw = self.observed_raw(vfs_to_path(vfs_path))
            if raw is not None:
                captured[vfs_path] = FileDigest.of(raw)
        return freeze(captured)

    def verify_exact_files(
        self,
        expected: Mapping[VfsPath, FileDigest],
        *,
        reason: Reason = Reason.MODIFIED,
    ) -> None:
        """Raise ConflictError(reason) naming the first missing or mismatched file digest."""
        for vfs_path, digest in expected.items():
            raw = self.observed_raw(vfs_to_path(vfs_path))
            if raw is None or FileDigest.of(raw) != digest:
                raise ConflictError(
                    reason, f"Exact file content changed or is missing: {vfs_path}"
                )

    def verify_evidence_postimages(
        self,
        evidence: PhysicalEvidence,
        paths: Iterable[VfsPath],
        *,
        reason: Reason = Reason.AMBIGUOUS,
        message: str = "Repeated heading cannot be identified after revision drift",
    ) -> None:
        """Reject drift on committed files via stored FileGuard digests."""
        revisions = evidence.revisions
        for vfs_path in paths:
            path = vfs_to_path(vfs_path)
            if path not in revisions:
                continue
            expected = revisions[path]
            if not isinstance(expected, FileGuard):
                continue
            raw = self.observed_raw(path)
            if raw is None or FileDigest.of(raw) != expected.digest:
                raise ConflictError(reason, message)

    def undo_scope(self, prior: PhysicalEvidence) -> UndoScope:
        """Derive pure virtual operands, created receivers, absent paths, and cleanup_dirs."""
        owned_dirs = self.owned_created_dirs(prior.created)
        unowned_dirs = prior.created.keys() - owned_dirs.keys()
        absent = (set(prior.absent_guards) | owned_dirs.keys()) - unowned_dirs
        return UndoScope(
            operands=tuple(path_to_vfs(item.path) for item in prior.files),
            created_receivers=frozenset(
                path_to_vfs(item.path)
                for item in prior.files
                if item.action is CommittedFileAction.CREATED
            ),
            absent_paths=tuple(path_to_vfs(path) for path in absent),
            cleanup_dirs=tuple(path_to_vfs(path) for path in owned_dirs),
        )

    # ------------------------------------------------------------------
    # Physical storage internals (workspace-relative Path)
    # ------------------------------------------------------------------

    def resolve_physical(self, path: Path) -> FsEntry | None:
        """Cache and guard a workspace-relative entry without letting case-alias misses overwrite it."""
        if path.anchor or ".." in path.parts:
            raise StorageError(
                StorageErrorCode.PATH_OUTSIDE_WORKSPACE,
                f"Unsafe workspace path: {path}",
            )
        if path.parts in self._entries:
            return self._entries[path.parts]
        entry = self._entry(path)
        self._entries[path.parts] = entry
        if entry is not None or path not in self._observed:
            self._observed.pop(path, None)
            self._observed[path] = entry
        return entry

    def _snapshot_entry(self, source: Snapshot, path: Path) -> FsEntry | None:
        """Look up one entry and byte size in an in-memory Snapshot."""
        directory = (
            not path.parts
            or any(under(p, path) for p in source.directories)
            or any(under(p, path) and p.parts != path.parts for p in source.files)
        )
        if directory:
            self._sizes[path.parts] = None
            return FsEntry(path, source.identities.get(path, UNTRACKED), True)
        for p, raw in source.files.items():
            if p.parts == path.parts:
                self._sizes[path.parts] = len(raw)
                return FsEntry(path, source.identities.get(path, UNTRACKED), False)
        return None

    def _entry(self, path: Path) -> FsEntry | None:
        """Stat one non-link entry from snapshot or disk, hiding Windows case-spelling mismatches."""
        source = self._source
        if isinstance(source, Snapshot):
            return self._snapshot_entry(source, path)
        absolute = resolve_rename_path(source, str(path)) if path.parts else source
        try:
            info = absolute.lstat()
        except FileNotFoundError, NotADirectoryError:
            return None
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                f"Unsupported physical entry: {path}",
            )
        if not matches_disk_casing(absolute, source / path):
            return None
        is_dir = stat.S_ISDIR(info.st_mode)
        self._sizes[path.parts] = None if is_dir else info.st_size
        return FsEntry(path, FileIdentity.from_stat(info), is_dir)

    def _child_paths(self, path: Path) -> list[Path]:
        """Collect sorted non-link direct child paths from snapshot or disk."""
        raw = self._raw_direct_children(path)
        source = self._source
        if isinstance(source, Snapshot):
            return raw
        return [
            child
            for child in raw
            if not (source / child).is_symlink() and not (source / child).is_junction()
        ]

    def list_physical_directory(self, path: Path) -> tuple[FsEntry, ...]:
        """Cache sorted non-link children, raising if non-directory or an entry vanishes mid-scan."""
        if path.parts not in self._listings:
            if (
                parent := self.resolve_physical(path)
            ) is None or not parent.is_directory:
                raise StorageError(
                    StorageErrorCode.INVALID_WORKSPACE, f"Not a directory: {path}"
                )
            entries: list[FsEntry] = []
            for child in self._child_paths(path):
                entry = self.resolve_physical(child)
                if entry is None:
                    raise StorageError(
                        StorageErrorCode.INVALID_WORKSPACE,
                        f"Listed entry disappeared: {child}",
                    )
                entries.append(entry)
            self._listings[path.parts] = tuple(entries)
        return self._listings[path.parts]

    def _read(self, path: Path) -> tuple[str, FileTextFormat]:
        """Cache decoded text and format after checking identity, recording the full revision guard."""
        if path.parts not in self._texts:
            entry = self.resolve_physical(path)
            if entry is None or entry.is_directory:
                raise StorageError(
                    StorageErrorCode.IO_ERROR, f"Not a text file: {path}"
                )
            revision = self._revision(path)
            if revision.identity != entry.identity:
                raise StorageError(
                    StorageErrorCode.INVALID_WORKSPACE,
                    f"Physical identity changed: {path}",
                )
            self._texts[path.parts] = FileTextFormat.decode(revision.raw)
            self._observed[path] = revision
        return self._texts[path.parts]

    def _revision(self, path: Path) -> FileRevision:
        """Load a disk revision or synthesize a mode-0644 snapshot revision."""
        source = self._source
        if isinstance(source, Path):
            return read_revision(resolve_rename_path(source, str(path)))
        return FileRevision(
            identity=source.identities.get(path, UNTRACKED),
            raw=source.files[path],
            mode=FilePermissions(0o644),
            mtime_ns=0,
            ctime_ns=0,
        )

    def read_physical_text(self, path: Path) -> str:
        """Return cached LF-normalized text for a regular file and guard its revision."""
        return self._read(path)[0]

    def read_physical_bytes(self, path: Path) -> bytes:
        """Return raw bytes for a regular file up to MAX_FILE_BYTES and guard its revision."""
        entry = self.resolve_physical(path)
        if entry is None or entry.is_directory:
            raise StorageError(StorageErrorCode.IO_ERROR, f"Not a regular file: {path}")
        observed = self._observed.get(path)
        if isinstance(observed, FileRevision) and observed.identity == entry.identity:
            return observed.raw
        revision = self._revision(path)
        if len(revision.raw) > MAX_FILE_BYTES:
            raise StorageError(StorageErrorCode.FILE_TOO_LARGE, MAX_FILE_SIZE_MESSAGE)
        if revision.identity != entry.identity:
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE, f"Physical identity changed: {path}"
            )
        self._observed[path] = revision
        return revision.raw

    def text_format(self, path: Path) -> FileTextFormat:
        """Return the cached BOM and newline policy captured while reading the file."""
        return self._read(path)[1]

    def guards(self) -> FsInventory:
        """Snapshot every physical entry and revision observed during this pass."""
        return freeze(self._observed.copy())

    def observed_raw(self, path: Path) -> bytes | None:
        """Read and cache raw bytes for a regular file; return None if absent, dir, or unreadable."""
        if (entry := self.resolve_physical(path)) is None or entry.is_directory:
            return None
        try:
            return self.read_physical_bytes(path)
        except StorageError:
            return None

    def owned_created_dirs(
        self, created_dirs: CreatedDirectories
    ) -> dict[Path, FileIdentity]:
        """Filter created directories down to those still existing with matching identity."""
        owned: dict[Path, FileIdentity] = {}
        for path, expected in created_dirs.items():
            entry = self.resolve_physical(path)
            if entry is not None and matches_entry(
                FsEntry(path, expected, True), entry
            ):
                owned[path] = expected
        return owned

    def is_physical_ignored(self, path: Path) -> bool:
        """Evaluate ancestor (disk-only) and workspace .gitignore rules, honoring opted-in roots."""
        entry = self.resolve_physical(path)
        is_dir = entry is not None and entry.is_directory
        opt_in = self._opt_in_root(path)
        if opt_in is not None:
            return self._ignore.is_ignored_from(path, root=opt_in, is_dir=is_dir)
        return self._ignore.is_ignored(path, is_dir=is_dir)


def session(source: Snapshot | StorageSession) -> StorageSession:
    """Adapt a Snapshot into a FileSystem or return an existing StorageSession unchanged."""
    return FileSystem(source) if isinstance(source, Snapshot) else source
