"""Read-only physical filesystem observations, BatchSpec compilation, and guarded disk publication."""

__lazy_modules__ = ["mdrefit.storage.compilation", "mdrefit.storage.publication"]

import os
import stat
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from functools import cached_property
from itertools import chain
from pathlib import Path

from .._compat import freeze
from ..common import check_file_size
from ..domain.changes import FileDigest, UndoScope
from ..domain.paths import VfsPath
from ..domain.workspace import (
    DEFAULT_LISTING,
    ListingOptions,
    VfsEntry,
    VirtualWorkspace,
    walk_tree,
)
from ..errors import (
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
    FileTextFormat,
    FsEntry,
    FsMove,
    LiveInventory,
    PhysicalEvidence,
    StoredInventory,
    WriteDependency,
    matches_entry,
    same_physical_entry,
)
from .compilation import compile_batch
from .publication import publish_batch
from .workspace import (
    FileIdentity,
    FilePermissions,
    FileRevision,
    IgnoreCache,
    directory_names,
    disk_spelling,
    is_symlink_or_junction,
    matches_read_spelling,
    path_to_vfs,
    read_revision,
    reject_symlink,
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
    "FileSystem",
    "FileTextFormat",
    "FsEntry",
    "FsMove",
    "LiveInventory",
    "PhysicalEvidence",
    "Snapshot",
    "StoredInventory",
    "Workspace",
    "WriteDependency",
    "matches_entry",
    "path_to_vfs",
    "verify_fs_relocation",
    "verify_physical_guards",
    "vfs_to_path",
]


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Immutable in-memory workspace snapshot of raw file bytes, directories, and identities."""

    files: Mapping[Path, bytes]
    directories: frozenset[Path] = frozenset()
    identities: Mapping[Path, FileIdentity] = field(default_factory=frozendict)

    def __post_init__(self) -> None:
        """Freeze snapshot mappings and directory set against caller mutation."""
        object.__setattr__(self, "files", freeze(self.files))
        object.__setattr__(self, "directories", frozenset(self.directories))
        object.__setattr__(self, "identities", freeze(self.identities))


def _is_git_dir(path: Path) -> bool:
    """Return True when path is or sits inside any `.git` directory segment."""
    return any(os.path.normcase(part) == ".git" for part in path.parts)


def verify_guard(
    fs: FileSystem, path: Path, expected: FsEntry | FileRevision | FileGuard | None
) -> None:
    """Assert a tracked path keeps its identity and kind, or an absent path stays unoccupied."""
    if expected is None:
        if fs.occupied_path(path) is not None:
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
    fs: FileSystem,
    guards: LiveInventory | StoredInventory,
    *,
    strict_paths: frozenset[tuple[str, ...]] = frozenset(),
    all_strict: bool = False,
) -> None:
    """Check absent paths and strict relocation entries while letting surviving text validate logically."""
    for path, expected in guards.items():
        if all_strict or expected is None or path.parts in strict_paths:
            verify_guard(fs, path, expected)


def _verify_inventory(
    fs: FileSystem, root: Path, expected: Mapping[tuple[str, bool], FileIdentity]
) -> None:
    """Verify exact membership and identities of one published tree."""
    actual = {
        (entry.path.as_posix(), entry.is_directory): entry.identity
        for entry in fs.walk_entries(root)
    }
    if actual.keys() != expected.keys() or any(
        identity != UNTRACKED and actual[key] != identity
        for key, identity in expected.items()
    ):
        raise ConflictError(Reason.MODIFIED, "Relocation inventory changed")


def verify_fs_relocation(
    fs: FileSystem,
    move: FsMove,
    *,
    replacements: Mapping[Path, FsEntry | FileGuard] | None = None,
) -> None:
    """Allow only the committed replacement at an otherwise vacant source."""
    _verify_inventory(fs, move.destination, move.destination_inventory())
    if replacements:
        _verify_inventory(
            fs,
            move.source,
            {
                (
                    path.as_posix(),
                    isinstance(entry, FsEntry) and entry.is_directory,
                ): entry.identity
                for path, entry in replacements.items()
            },
        )
        for path, entry in replacements.items():
            if (
                isinstance(entry, FileGuard)
                and fs.observed_digest(path) != entry.digest
            ):
                raise ConflictError(
                    Reason.MODIFIED,
                    f"Exact file content changed or is missing: {path_to_vfs(path)}",
                )
    elif (
        occupant := fs.occupied_path(move.source)
    ) is not None and occupant.path.parts != move.destination.parts:
        raise ConflictError(Reason.OCCUPIED, "Original relocation source reoccupied")


class FileSystem:
    """Own physical observations, guarded compilation and publication for one pass."""

    def __init__(self, source: Path | Snapshot) -> None:
        """Initialize per-pass caches over a resolved disk root or fixture snapshot."""
        self.source = source.resolve() if isinstance(source, Path) else source
        self._entries: dict[tuple[str, ...], FsEntry | None] = {}
        self.inputs: dict[tuple[str, ...], FsEntry] = {}
        self._names: dict[tuple[str, ...], set[str]] = {}
        self.sizes: dict[tuple[str, ...], int | None] = {}
        self._guards: dict[Path, FsEntry | FileRevision | None] = {}
        self._listings: dict[tuple[str, ...], tuple[FsEntry, ...]] = {}
        self._texts: dict[tuple[str, ...], tuple[str, FileTextFormat]] = {}
        self.workspace = Workspace(self)

    @cached_property
    def _snapshot_paths(self) -> dict[Path, Path]:
        """Index stored spellings once, including implicit parent directories."""
        source = self.source
        assert isinstance(source, Snapshot)
        paths = {Path(): Path()}
        for path in chain(source.files, source.directories):
            paths[path] = path
            for parent in path.parents:
                if parent in paths:
                    break
                paths[parent] = parent
        return paths

    def read_entry(self, path: Path) -> FsEntry | None:
        """Reuse workspace guards for ordinary files. Keep read-only targets separate."""
        if path.parts in self.inputs:
            return self.inputs[path.parts]
        try:
            return self.resolve_physical(path)
        except PermissionError:
            # A known name may be readable even if we cannot list its parent.
            pass
        except StorageError as exc:
            if exc.code not in (
                StorageErrorCode.SYMLINK_UNSUPPORTED,
                StorageErrorCode.PATH_OUTSIDE_WORKSPACE,
            ):
                raise
        if isinstance(self.source, Snapshot):
            return None
        try:
            return self._resolve_input(self.source, path)
        except OSError as exc:
            raise StorageError(
                StorageErrorCode.IO_ERROR, f"Cannot read '{path}': {exc}"
            ) from exc

    def _resolve_input(self, root: Path, path: Path) -> FsEntry | None:
        """Follow readable links, stopping a directory alias that revisits its own branch."""
        named = root / path
        try:
            named.lstat()
        except FileNotFoundError, NotADirectoryError:
            return None
        if not matches_read_spelling(root, path, self._names):
            return None
        target = named.resolve(strict=True)
        info = target.stat()
        directory = stat.S_ISDIR(info.st_mode)
        if (
            directory
            and is_symlink_or_junction(named)
            and any((root / ancestor).resolve() == target for ancestor in path.parents)
        ):
            raise StorageError(
                StorageErrorCode.IO_ERROR, f"Directory cycle at '{path}'"
            )
        if not directory and not stat.S_ISREG(info.st_mode):
            raise StorageError(StorageErrorCode.IO_ERROR, f"Unsupported input: {path}")
        self.sizes[path.parts] = None if directory else info.st_size
        entry = FsEntry(target, FileIdentity.from_stat(info), directory)
        self.inputs[path.parts] = entry
        return entry

    def is_dir_no_follow(self, path: Path) -> bool:
        """Return True if path is a real directory without following symlinks."""
        source = self.source
        if isinstance(source, Snapshot):
            return path in self._snapshot_paths and path not in source.files
        try:
            info = (source / path).lstat()
        except OSError:
            return False
        return stat.S_ISDIR(info.st_mode)

    def raw_direct_children(self, path: Path) -> list[Path]:
        """Collect sorted direct child relative paths without filtering symlinks up front."""
        source = self.source
        if isinstance(source, Snapshot):
            return sorted(
                p for p in self._snapshot_paths if p.parts and p.parent == path
            )
        abs_dir = source / path
        return sorted(path / name for name in directory_names(abs_dir, self._names))

    def donor_text_format(self, donor: VfsPath | None) -> FileTextFormat:
        """Inherit a single donor's BOM/newline format for newly created files, else LF."""
        if donor is None:
            return FileTextFormat()
        try:
            return self.text_format(Path(*donor.physical_parts()))
        except StorageError:
            return FileTextFormat()

    def _check_relocation_symlinks(self, move: FsMove) -> None:
        """Reject symlinks or junctions added inside a relocated directory post-commit."""
        if not isinstance(self.source, Path):
            return
        for member in move.members:
            if not member.is_directory:
                continue
            for child in self.raw_direct_children(move.map_path(member.path)):
                reject_symlink(self.source / child, child.as_posix())

    def verify_evidence(self, evidence: PhysicalEvidence) -> UndoScope:
        """Verify the published tree and keep only directories still owned by this edit."""
        strict = frozenset(
            move.map_path(member.path).parts
            for move in evidence.relocations
            for member in move.members
        )
        verify_physical_guards(self, evidence.revisions, strict_paths=strict)
        owned: list[Path] = []
        for path, expected in evidence.created.items():
            entry = self.resolve_physical(path)
            if entry is None:
                continue
            if not matches_entry(FsEntry(path, expected, True), entry):
                raise ConflictError(
                    Reason.MODIFIED, f"Created directory changed: {path}"
                )
            owned.append(path)
        for move in evidence.relocations:
            self._check_relocation_symlinks(move)
            verify_fs_relocation(self, move, replacements=evidence.replacements(move))
        return evidence.undo_scope(owned)

    def capture_exact_files(
        self, paths: Iterable[VfsPath]
    ) -> frozendict[VfsPath, FileDigest]:
        """Capture exact byte digests for occurrence-indexed virtual files before apply."""
        captured: dict[VfsPath, FileDigest] = {}
        for vfs_path in paths:
            digest = self.observed_digest(vfs_to_path(vfs_path))
            if digest is not None:
                captured[vfs_path] = digest
        return freeze(captured)

    def verify_evidence_postimages(
        self,
        evidence: PhysicalEvidence,
        paths: Iterable[VfsPath],
        *,
        reason: Reason = Reason.AMBIGUOUS,
        message: str = "Repeated heading cannot be identified after revision drift",
    ) -> None:
        """Reject drift on committed files via stored FileGuard digests."""
        for vfs_path in paths:
            path = vfs_to_path(vfs_path)
            expected = evidence.revisions.get(path)
            if (
                isinstance(expected, FileGuard)
                and self.observed_digest(path) != expected.digest
            ):
                raise ConflictError(reason, message)

    # ------------------------------------------------------------------
    # Physical storage internals (workspace-relative Path)
    # ------------------------------------------------------------------

    def resolve_physical(self, path: Path) -> FsEntry | None:
        """Only exact names identify logical sources, even when the OS accepts an alias."""
        entry = self.occupied_path(path)
        return entry if entry is not None and entry.path.parts == path.parts else None

    def occupied_path(self, path: Path) -> FsEntry | None:
        """Observe the occupant once and guard it under its actual spelling."""
        if path.anchor or ".." in path.parts:
            raise StorageError(
                StorageErrorCode.PATH_OUTSIDE_WORKSPACE,
                f"Unsafe workspace path: {path}",
            )
        if path.parts in self._entries:
            return self._entries[path.parts]
        entry = self._entry(path)
        self._entries[path.parts] = entry
        if entry is not None and entry.path.parts != path.parts:
            path = entry.path
            self._entries[path.parts] = entry
        self._guards.setdefault(path, entry)
        return entry

    def _entry(self, path: Path) -> FsEntry | None:
        """Stat one non-link entry before consulting directory names for its spelling."""
        source = self.source
        if isinstance(source, Snapshot):
            actual = self._snapshot_paths.get(path)
            if actual is None:
                return None
            raw = source.files.get(actual)
            if raw is not None:
                self.sizes[actual.parts] = len(raw)
            return FsEntry(
                actual, source.identities.get(actual, UNTRACKED), raw is None
            )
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
        path = disk_spelling(source, path, self._names)
        is_dir = stat.S_ISDIR(info.st_mode)
        self.sizes[path.parts] = None if is_dir else info.st_size
        return FsEntry(path, FileIdentity.from_stat(info), is_dir)

    def _child_paths(self, path: Path) -> list[Path]:
        """Collect sorted non-link direct child paths from snapshot or disk."""
        raw = self.raw_direct_children(path)
        source = self.source
        if isinstance(source, Snapshot):
            return raw
        return [child for child in raw if not is_symlink_or_junction(source / child)]

    def walk_entries(self, root: Path) -> Iterator[FsEntry]:
        """Include ignored members and empty directories in physical move inventories."""
        return walk_tree(
            self.resolve_physical(root),
            lambda entry: (
                self.list_physical_directory(entry.path) if entry.is_directory else ()
            ),
        )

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
        """Decode the session's guarded bytes only when text or formatting is requested."""
        if path.parts not in self._texts:
            self._texts[path.parts] = FileTextFormat.decode(
                self.read_physical_bytes(path)
            )
        return self._texts[path.parts]

    def _revision(self, path: Path) -> FileRevision:
        """Load a disk revision or synthesize a mode-0644 snapshot revision."""
        source = self.source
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
        if (source := self.inputs.get(path.parts)) is not None:
            revision = read_revision(source.path)
            if revision.identity != source.identity:
                raise StorageError(
                    StorageErrorCode.INVALID_WORKSPACE, f"Input changed: {path}"
                )
            return revision.raw
        entry = self.resolve_physical(path)
        if entry is None or entry.is_directory:
            raise StorageError(StorageErrorCode.IO_ERROR, f"Not a regular file: {path}")
        observed = self._guards.get(path)
        if isinstance(observed, FileRevision) and observed.identity == entry.identity:
            return observed.raw
        revision = self._revision(path)
        check_file_size(len(revision.raw))
        if revision.identity != entry.identity:
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE, f"Physical identity changed: {path}"
            )
        self._guards[path] = revision
        return revision.raw

    def text_format(self, path: Path) -> FileTextFormat:
        """Return the cached BOM and newline policy captured while reading the file."""
        return self._read(path)[1]

    def guards(self, paths: set[Path] | None = None) -> LiveInventory:
        """Snapshot observations in session order, optionally limited to batch paths."""
        if paths is None:
            return freeze(self._guards)
        return freeze(
            {path: entry for path, entry in self._guards.items() if path in paths}
        )

    def observed_digest(self, path: Path) -> FileDigest | None:
        """Hash guarded bytes when a regular file is present and readable."""
        if (entry := self.resolve_physical(path)) is None or entry.is_directory:
            return None
        try:
            return FileDigest.of(self.read_physical_bytes(path))
        except StorageError:
            return None

    def compile(
        self,
        spec: BatchSpec,
        *,
        prior: PhysicalEvidence | None = None,
    ) -> FileBatch:
        """Compile storage-neutral BatchSpec into a guarded FileBatch."""
        return compile_batch(self, spec, prior=prior)

    def guard_unchanged(
        self, batch: FileBatch, originals: Mapping[VfsPath, VfsPath]
    ) -> FileBatch:
        """Keep indexed postimages when edits cancel without scheduling a rewrite."""
        guards = dict(batch.guards)
        unchanged: dict[Path, FileGuard] = {}
        for path, origin in originals.items():
            source = vfs_to_path(origin)
            revision = self._guards[source]
            assert isinstance(revision, FileRevision)
            guards[source] = revision
            unchanged[vfs_to_path(path)] = FileGuard.from_revision(revision)
        return replace(batch, guards=guards, unchanged=unchanged)

    def publish(self, batch: FileBatch) -> PhysicalEvidence:
        """Verify live guards before publication on disk."""
        if isinstance(self.source, Snapshot):
            raise RuntimeError(  # noqa: TRY004 - contract mandates RuntimeError for snapshot publish
                "Cannot publish a FileBatch against an in-memory Snapshot."
            )
        return publish_batch(self.source, batch)


class Workspace:
    """Read shared physical observations using ignore rules from one namespace."""

    def __init__(self, fs: FileSystem, *, view: VirtualWorkspace | None = None) -> None:
        self._fs = fs
        self._source = fs.source
        self._external_ignores: dict[str, IgnoreCache] = {}
        self._ignore = IgnoreCache(
            self._source if isinstance(self._source, Path) else self._source.files,
            view=view,
        )

    # ------------------------------------------------------------------
    # VirtualWorkspace & EditWorkspace (pure VfsPath surface)
    # ------------------------------------------------------------------

    @property
    def case_insensitive(self) -> bool:
        """Use the host glob convention independently of exact name lookup."""
        return os.name == "nt"

    def resolve(
        self,
        path: VfsPath,
        *,
        on_skipped: Callable[[VfsPath, str], None] | None = None,
    ) -> VfsEntry | None:
        """Resolve a readable entry without giving its target a writable address."""
        rel = Path(*path.physical_parts())
        try:
            entry = self._fs.read_entry(rel)
        except StorageError as exc:
            if on_skipped is not None and exc.code == StorageErrorCode.IO_ERROR:
                on_skipped(path, str(exc))
                return None
            raise
        if entry is None:
            return None
        return entry.as_vfs(path, size=self._fs.sizes.get(rel.parts))

    def is_read_only_input(self, path: VfsPath) -> bool:
        """Absolute addresses stay read-only regardless of native drive separators."""
        return path.is_external or (
            bool(self._fs.inputs) and path.physical_parts() in self._fs.inputs
        )

    def _check_child_entry(
        self, parent: VfsPath, child: Path, options: ListingOptions
    ) -> VfsEntry | None:
        """Evaluate .git/excludes/.gitignore BEFORE symlink probing for one direct child."""
        if _is_git_dir(child):
            return None
        vfs_child = parent.child(child.name)
        if not options.includes(
            self, vfs_child, is_dir=lambda: self._fs.is_dir_no_follow(child)
        ):
            return None
        if options.links != "read" and isinstance(self._source, Path):
            absolute = self._source / child
            if options.links == "reject":
                reject_symlink(absolute, child.as_posix())
            elif is_symlink_or_junction(absolute):
                return None
        return self.resolve(vfs_child, on_skipped=options.on_skipped)

    def list_children(
        self, path: VfsPath, options: ListingOptions = DEFAULT_LISTING
    ) -> tuple[VfsEntry, ...]:
        """List direct physical children evaluating ignore/exclude globs before symlink probing."""
        rel = Path(*path.physical_parts())
        parent = self._fs.read_entry(rel)
        if parent is None or not parent.is_directory:
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE, f"Not a directory: {rel}"
            )
        return tuple(
            item
            for child in self._fs.raw_direct_children(rel)
            if (item := self._check_child_entry(path, child, options)) is not None
        )

    def for_projection(self, view: VirtualWorkspace) -> Workspace:
        """Share physical observations while isolating the view's discovery rules."""
        return Workspace(self._fs, view=view)

    def is_ignored(
        self,
        path: VfsPath,
        *,
        is_dir: bool | None = None,
        opt_in: VfsPath | None = None,
    ) -> bool:
        child = Path(*path.physical_parts())
        root = Path(*opt_in.physical_parts()) if opt_in is not None else None
        if is_dir is None:
            entry = self._fs.read_entry(child)
            is_dir = entry is not None and entry.is_directory
        if path.is_external and isinstance(self._source, Path):
            absolute = Path(os.path.abspath(self._source / child))
            anchor = absolute.anchor
            if anchor not in self._external_ignores:
                self._external_ignores[anchor] = IgnoreCache(Path(anchor))
            return self._external_ignores[anchor].is_ignored(
                absolute.relative_to(anchor),
                is_dir=is_dir,
                opt_in=Path(os.path.abspath(self._source / root)).relative_to(anchor)
                if root
                else None,
            )
        return self._ignore.is_ignored(child, is_dir=is_dir, opt_in=root)

    def _require_file_path(self, path: VfsPath, kind: str) -> Path:
        """Resolve path and confirm it is an existing regular file for read_text/read_bytes."""
        rel = Path(*path.physical_parts())
        entry = self._fs.read_entry(rel)
        if entry is None:
            raise StorageError(
                StorageErrorCode.IO_ERROR, f"path '{rel.as_posix()}' does not exist."
            )
        if entry.is_directory:
            raise ValueError(f"Cannot read directory as {kind}: {rel.as_posix()}")
        return rel

    def read_text(self, path: VfsPath) -> str:
        """Return cached LF-normalized text; raise ValueError on dir, IO_ERROR on missing/unreadable."""
        return self._fs.read_physical_text(self._require_file_path(path, "text"))

    def read_bytes(self, path: VfsPath) -> bytes:
        """Return raw bytes up to MAX_FILE_BYTES; raise ValueError on dir, IO_ERROR on missing/unreadable."""
        return self._fs.read_physical_bytes(self._require_file_path(path, "bytes"))

    def is_same_entry(self, first: VfsPath, second: VfsPath) -> bool:
        """Report whether two existing physical paths share the same tracked identity."""
        return same_physical_entry(
            self._fs.read_entry(Path(*first.physical_parts())),
            self._fs.read_entry(Path(*second.physical_parts())),
        )

    def occupied_entry(self, path: VfsPath) -> VfsEntry | None:
        """Return any physical entry occupying path, including case aliases on case-insensitive hosts."""
        entry = self._fs.occupied_path(vfs_to_path(path))
        if entry is None:
            return None
        return entry.as_vfs(
            path_to_vfs(entry.path), size=self._fs.sizes.get(entry.path.parts)
        )

    def encode_text(self, text: str, *, format_source: VfsPath | None) -> bytes:
        """Encode a staged document exactly as a new write from this donor."""
        return self._fs.donor_text_format(format_source).encode(text)


def session(source: Snapshot | FileSystem) -> FileSystem:
    """Adapt a Snapshot into a FileSystem or return an existing FileSystem unchanged."""
    return FileSystem(source) if isinstance(source, Snapshot) else source
