"""Read-only physical filesystem observations and guarded disk publication."""

__lazy_modules__ = ["mdrefit.storage.publication"]

import os
import stat
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from functools import cached_property
from itertools import chain
from pathlib import Path, PurePosixPath

from .._compat import freeze
from ..common import check_file_size
from ..domain.changes import FileDigest, UndoScope
from ..domain.paths import VfsPath, VfsPathPart, has_drive_prefix
from ..domain.text import FileTextFormat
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
    FileBatch,
    FileGuard,
    FsEntry,
    FsMove,
    LiveInventory,
    PhysicalEvidence,
    StoredInventory,
    physical_origin,
    same_physical_entry,
)
from .ignores import IgnoreCache
from .publication import publish_batch
from .workspace import (
    FileIdentity,
    FilePermissions,
    FileRevision,
    directory_names,
    disk_spelling,
    filename_key,
    is_symlink_or_junction,
    matches_read_spelling,
    path_to_vfs,
    read_revision,
    reject_symlink,
    resolve_rename_path,
    vfs_to_path,
)

__all__ = [
    "FileSystem",
    "Snapshot",
    "Workspace",
    "path_to_vfs",
    "session",
    "vfs_to_path",
]


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Immutable in-memory workspace snapshot of raw file bytes, directories, and identities."""

    files: Mapping[PurePosixPath, bytes]
    directories: frozenset[PurePosixPath] = frozenset()
    identities: Mapping[PurePosixPath, FileIdentity] = field(default_factory=frozendict)
    case_insensitive: bool = field(default_factory=lambda: os.name == "nt")

    def __post_init__(self) -> None:
        """Freeze snapshot mappings and directory set against caller mutation."""
        object.__setattr__(self, "files", freeze(self.files))
        object.__setattr__(self, "directories", frozenset(self.directories))
        object.__setattr__(self, "identities", freeze(self.identities))


def _same_lstat(first: Path, second: Path) -> bool:
    """Return True when both paths lstat to the same underlying filesystem entry."""
    try:
        return os.path.samestat(first.lstat(), second.lstat())
    except OSError:
        return False


def _is_git_dir(path: PurePosixPath) -> bool:
    """Return True when path is or sits inside any `.git` directory segment."""
    return any(os.path.normcase(part) == ".git" for part in path.parts)


def _swap_ascii_case(name: str) -> str | None:
    """Flip ASCII letters only so 1-to-many Unicode case mappings like ß -> SS do not skew probes."""
    swapped = "".join(
        ch.swapcase() if ch.isascii() and ch.isalpha() else ch for ch in name
    )
    return swapped if swapped != name else None


def _child_sort_key(path: PurePosixPath) -> tuple[str, str]:
    """Match Workspace listing order while breaking case-folded ties deterministically."""
    return (path.name.lower(), path.name) if os.name == "nt" else (path.name, path.name)


class FileSystem:
    """Own physical observations and guarded publication for one pass."""

    def __init__(self, source: Path | Snapshot) -> None:
        """Initialize per-pass caches over a resolved disk root or fixture snapshot."""
        self.source = source.resolve() if isinstance(source, Path) else source
        self._entries: dict[PurePosixPath, FsEntry | None] = {}
        self.inputs: dict[PurePosixPath, FsEntry] = {}
        self._external_bytes: dict[PurePosixPath, bytes] = {}
        self._names: dict[tuple[str, ...], set[str]] = {}
        self.sizes: dict[PurePosixPath, int | None] = {}
        self._guards: dict[PurePosixPath, FsEntry | FileRevision | None] = {}
        self._listings: dict[PurePosixPath, tuple[FsEntry, ...]] = {}
        self._texts: dict[PurePosixPath, tuple[str, FileTextFormat]] = {}
        self._folds_case: dict[PurePosixPath, bool] = {}
        self.workspace = Workspace(self)

    @cached_property
    def _snapshot_paths(self) -> dict[PurePosixPath, PurePosixPath]:
        """Index stored spellings once, including implicit parent directories."""
        source = self.source
        assert isinstance(source, Snapshot)
        paths = {PurePosixPath(): PurePosixPath()}
        for path in chain(source.files, source.directories):
            paths[path] = path
            for parent in path.parents:
                if parent in paths:
                    break
                paths[parent] = parent
        return paths

    @cached_property
    def _snapshot_folded(self) -> dict[PurePosixPath, PurePosixPath]:
        """Index stored spellings by case-folded parts for case-insensitive Snapshot lookups."""
        return {self.path_key(path): path for path in self._snapshot_paths}

    def read_entry(self, path: PurePosixPath) -> FsEntry | None:
        """Reuse workspace guards for ordinary files. Keep read-only targets separate."""
        if path in self.inputs:
            return self.inputs[path]
        try:
            return self.resolve_physical(path)
        except StorageError as exc:
            # A known name may be readable even if we cannot list its parent.
            if exc.code not in (
                StorageErrorCode.SYMLINK_UNSUPPORTED,
                StorageErrorCode.PATH_OUTSIDE_WORKSPACE,
            ) and not isinstance(exc.__cause__, PermissionError):
                raise
        if isinstance(self.source, Snapshot):
            return None
        try:
            return self._resolve_input(self.source, path)
        except OSError as exc:
            raise StorageError(
                StorageErrorCode.IO_ERROR, f"Cannot read '{path}': {exc}"
            ) from exc

    def _resolve_input(self, root: Path, path: PurePosixPath) -> FsEntry | None:
        """Follow readable links, stopping a directory alias that revisits its own branch."""
        named = root / path
        try:
            named.lstat()
        except FileNotFoundError, NotADirectoryError:
            return None
        if not matches_read_spelling(root, Path(path.as_posix()), self._names):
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
        self.sizes[path] = None if directory else info.st_size
        entry = FsEntry(
            PurePosixPath(target.as_posix()), FileIdentity.from_stat(info), directory
        )
        self.inputs[path] = entry
        return entry

    def is_dir_no_follow(self, path: PurePosixPath) -> bool:
        """Return True if path is a real directory without following symlinks."""
        source = self.source
        if isinstance(source, Snapshot):
            return path in self._snapshot_paths and path not in source.files
        try:
            info = (source / path).lstat()
        except OSError:
            return False
        return stat.S_ISDIR(info.st_mode)

    def raw_direct_children(self, path: PurePosixPath) -> list[PurePosixPath]:
        """Collect sorted direct child relative paths matching Workspace listing order."""
        source = self.source
        if isinstance(source, Snapshot):
            return sorted(
                (p for p in self._snapshot_paths if p.parts and p.parent == path),
                key=_child_sort_key,
            )
        abs_dir = source / path
        try:
            names = directory_names(abs_dir, self._names)
        except OSError as error:
            raise StorageError(
                StorageErrorCode.IO_ERROR, f"Cannot list '{path}': {error}"
            ) from error
        return sorted((path / name for name in names), key=_child_sort_key)

    def donor_text_format(self, donor: VfsPath | None) -> FileTextFormat:
        """Inherit a single donor's BOM/newline format for newly created files, else LF."""
        if donor is None:
            return FileTextFormat()
        try:
            return self.text_format(PurePosixPath(*donor.physical_parts()))
        except StorageError:
            return FileTextFormat()

    def verify_evidence(self, evidence: PhysicalEvidence) -> UndoScope:
        """Verify the published tree and keep only directories still owned by this edit."""
        owned: list[PurePosixPath] = []
        for path, expected in evidence.created.items():
            entry = self.resolve_physical(path)
            if entry is None:
                continue
            if not FsEntry(path, expected, True).matches_observed(entry):
                raise ConflictError(
                    Reason.MODIFIED, f"Created directory changed: {path}"
                )
            owned.append(path)
        committed_aliases: dict[PurePosixPath, FsEntry | FileGuard] = {
            path: entry
            for path, entry in evidence.revisions.items()
            if entry is not None
        }
        committed_aliases.update(
            {path: FsEntry(path, evidence.created[path], True) for path in owned}
        )
        self.verify_physical_guards(
            evidence.revisions,
            committed_aliases=committed_aliases,
        )
        replacements = evidence.replacements(path_key=self.path_key)
        for move in evidence.relocations:
            self.verify_fs_relocation(
                move,
                replacements=replacements.get(move.source, {}),
                committed_aliases=committed_aliases,
            )
        return evidence.undo_scope(owned)

    def _verify_guard(
        self,
        path: PurePosixPath,
        expected: FsEntry | FileRevision | FileGuard | None,
        *,
        committed_aliases: LiveInventory | StoredInventory = frozendict(),
    ) -> None:
        """Assert a tracked path keeps its identity and kind, or an absent path stays unoccupied."""
        if expected is None:
            occupant = self.occupied_path(path)
            if occupant is not None:
                if (
                    occupant.path != path
                    and committed_aliases.get(occupant.path) is not None
                ):
                    return
                raise ConflictError(
                    Reason.OCCUPIED, f"Physical destination occupied: {path}"
                )
            return
        if expected.identity == UNTRACKED:
            return
        actual = self.resolve_physical(path)
        if actual is None or actual.identity != expected.identity:
            raise ConflictError(Reason.MODIFIED, f"Physical identity changed: {path}")
        if actual.is_directory != (
            isinstance(expected, FsEntry) and expected.is_directory
        ):
            raise ConflictError(Reason.MODIFIED, f"Physical entry kind changed: {path}")

    def verify_physical_guards(
        self,
        guards: LiveInventory | StoredInventory,
        *,
        all_strict: bool = False,
        committed_aliases: LiveInventory | StoredInventory | None = None,
    ) -> None:
        """Check vacancy on replay. Publication also requires the current identities."""
        aliases = guards if committed_aliases is None else committed_aliases
        for path, expected in guards.items():
            if all_strict or expected is None:
                self._verify_guard(path, expected, committed_aliases=aliases)

    def _verify_inventory(
        self,
        root: PurePosixPath,
        expected: Mapping[tuple[str, bool], FileIdentity],
    ) -> None:
        """Verify exact membership and identities of one published tree."""
        actual: dict[tuple[str, bool], FileIdentity] = {}
        for entry in self.walk_entries(root):
            if entry.is_directory and isinstance(self.source, Path):
                for child in self.raw_direct_children(entry.path):
                    reject_symlink(self.source / child, child.as_posix())
            actual[entry.path.as_posix(), entry.is_directory] = entry.identity
        if actual.keys() != expected.keys() or any(
            identity != UNTRACKED and actual[key] != identity
            for key, identity in expected.items()
        ):
            raise ConflictError(Reason.MODIFIED, "Relocation inventory changed")

    def _verify_replacements_at(
        self,
        root: PurePosixPath,
        replacements: Mapping[PurePosixPath, FsEntry | FileGuard],
    ) -> None:
        """Verify committed replacement inventory and file digests at root."""
        self._verify_inventory(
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
            if (
                isinstance(entry, FileGuard)
                and self.observed_digest(path) != entry.digest
            ):
                raise ConflictError(
                    Reason.MODIFIED,
                    f"Exact file content changed or is missing: {path_to_vfs(path)}",
                )

    def _verify_moved_file(self, path: PurePosixPath) -> None:
        """Require the exact destination but allow an editor to replace its file."""
        entry = self.resolve_physical(path)
        if entry is None:
            raise ConflictError(Reason.MISSING, f"Moved file missing: {path}")
        if entry.is_directory:
            raise ConflictError(
                Reason.MODIFIED, f"Expected a file at {path}, found a directory"
            )

    def verify_fs_relocation(
        self,
        move: FsMove,
        *,
        replacements: Mapping[PurePosixPath, FsEntry | FileGuard] | None = None,
        committed_aliases: Mapping[PurePosixPath, FsEntry | FileGuard] | None = None,
    ) -> None:
        """Follow a regular file by path. Keep directory and archive inventories strict."""
        if move.is_single_file and not replacements:
            self._verify_moved_file(move.destination)
        else:
            self._verify_inventory(move.destination, move.destination_inventory())
        occupant = self.occupied_path(move.source)
        if replacements:
            root = (
                occupant.path
                if occupant is not None and occupant.path != move.destination
                else move.source
            )
            self._verify_replacements_at(root, replacements)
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
                self._verify_replacements_at(occupant.path, alias_entries)
                return
            raise ConflictError(
                Reason.OCCUPIED, "Original relocation source reoccupied"
            )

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

    def verify_created_files(
        self,
        evidence: PhysicalEvidence,
        paths: Iterable[VfsPath],
    ) -> None:
        """Verify surviving physical-restore files still match their committed digests."""
        for vfs_path in paths:
            path = vfs_to_path(vfs_path)
            expected = evidence.revisions.get(path)
            if (
                not isinstance(expected, FileGuard)
                or self.observed_digest(path) != expected.digest
            ):
                raise ConflictError(
                    Reason.MODIFIED, "Created file changed or is missing"
                )

    def verify_evidence_postimages(
        self,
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
                and self.observed_digest(path) != expected.digest
            ):
                raise ConflictError(reason, message)

    # ------------------------------------------------------------------
    # Physical storage internals (workspace-relative PurePosixPath)
    # ------------------------------------------------------------------

    def path_key(self, path: PurePosixPath) -> PurePosixPath:
        """Compare planned names per parent, keeping exact spellings for actual I/O."""
        return PurePosixPath(
            *(
                filename_key(name) if self.folds_case_at(parent) else name
                for name, parent in zip(path.parts, reversed(path.parents), strict=True)
            )
        )

    def folds_case_at(self, directory: PurePosixPath) -> bool:
        """Probe read-only whether the filesystem at directory folds case."""
        if isinstance(self.source, Snapshot):
            return self.source.case_insensitive
        if directory in self._folds_case:
            return self._folds_case[directory]
        result = self._probe_case_folding(self.source, directory)
        self._folds_case[directory] = result
        return result

    def _probe_names_fold(self, parent: Path, name: str) -> bool | None:
        """Test case folding for one ASCII-caseable child name inside parent, or None if unavailable."""
        swapped = _swap_ascii_case(name)
        if swapped is None:
            return None
        try:
            if swapped in directory_names(parent, self._names):
                return False
        except OSError:
            pass
        return _same_lstat(parent / name, parent / swapped)

    def _probe_case_folding(self, root: Path, directory: PurePosixPath) -> bool:
        """Check samestat on an ASCII-caseable child or ancestor without creating temp files."""
        current = root / directory if directory.parts else root
        while current != root and not current.exists():
            current = current.parent
        # Check a direct child inside current first so per-directory NTFS flags are respected.
        try:
            for name in sorted(directory_names(current, self._names)):
                result = self._probe_names_fold(current, name)
                if result is not None:
                    return result
        except OSError:
            pass
        # Fall back to the nearest existing ancestor with an ASCII-caseable name.
        for anc in (current, *current.parents):
            if anc.parent == anc:
                break
            result = self._probe_names_fold(anc.parent, anc.name)
            if result is not None:
                return result
        return os.name == "nt"

    def resolve_physical(self, path: PurePosixPath) -> FsEntry | None:
        """Only exact names identify logical sources, even when the OS accepts an alias."""
        entry = self.occupied_path(path)
        return entry if entry is not None and entry.path == path else None

    def occupied_path(self, path: PurePosixPath) -> FsEntry | None:
        """Observe the occupant once and guard it under its actual spelling."""
        if path.anchor or ".." in path.parts or has_drive_prefix(path.as_posix()):
            raise StorageError(
                StorageErrorCode.PATH_OUTSIDE_WORKSPACE,
                f"Unsafe workspace path: {path}",
            )
        if path in self._entries:
            return self._entries[path]
        try:
            entry = self._entry(path)
        except OSError as error:
            raise StorageError(
                StorageErrorCode.IO_ERROR, f"Cannot inspect '{path}': {error}"
            ) from error
        self._entries[path] = entry
        if entry is not None and entry.path != path:
            path = entry.path
            self._entries[path] = entry
        self._guards.setdefault(path, entry)
        return entry

    def _entry(self, path: PurePosixPath) -> FsEntry | None:
        """Stat one non-link entry before consulting directory names for its spelling."""
        source = self.source
        if isinstance(source, Snapshot):
            actual = self._snapshot_paths.get(path)
            if actual is None and source.case_insensitive:
                actual = self._snapshot_folded.get(self.path_key(path))
            if actual is None:
                return None
            raw = source.files.get(actual)
            if raw is not None:
                self.sizes[actual] = len(raw)
            return FsEntry(
                actual, source.identities.get(actual, UNTRACKED), raw is None
            )
        absolute = resolve_rename_path(source, path) if path.parts else source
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
        self.sizes[path] = None if is_dir else info.st_size
        return FsEntry(path, FileIdentity.from_stat(info), is_dir)

    def _child_paths(self, path: PurePosixPath) -> list[PurePosixPath]:
        """Collect sorted non-link direct child paths from snapshot or disk."""
        raw = self.raw_direct_children(path)
        source = self.source
        if isinstance(source, Snapshot):
            return raw
        return [child for child in raw if not is_symlink_or_junction(source / child)]

    def walk_entries(self, root: PurePosixPath) -> Iterator[FsEntry]:
        """Include ignored members and empty directories in physical move inventories."""
        return walk_tree(
            self.resolve_physical(root),
            lambda entry: (
                self.list_physical_directory(entry.path) if entry.is_directory else ()
            ),
        )

    def list_physical_directory(self, path: PurePosixPath) -> tuple[FsEntry, ...]:
        """Cache sorted non-link children, raising if non-directory or an entry vanishes mid-scan."""
        if path not in self._listings:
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
            self._listings[path] = tuple(entries)
        return self._listings[path]

    def _read(self, path: PurePosixPath) -> tuple[str, FileTextFormat]:
        """Decode the session's guarded bytes only when text or formatting is requested."""
        if path not in self._texts:
            self._texts[path] = FileTextFormat.decode(self.read_physical_bytes(path))
        return self._texts[path]

    def _revision(self, path: PurePosixPath) -> FileRevision:
        """Load a disk revision or synthesize a mode-0644 snapshot revision."""
        source = self.source
        if isinstance(source, Path):
            return read_revision(resolve_rename_path(source, path))
        return FileRevision(
            identity=source.identities.get(path, UNTRACKED),
            raw=source.files[path],
            mode=FilePermissions(0o644),
            mtime_ns=0,
            ctime_ns=0,
        )

    def read_physical_text(self, path: PurePosixPath) -> str:
        """Return cached LF-normalized text for a regular file and guard its revision."""
        return self._read(path)[0]

    def guard_file(self, path: PurePosixPath) -> None:
        """Record a regular file's revision guard without exposing its bytes."""
        self.read_physical_bytes(path)

    def read_physical_bytes(self, path: PurePosixPath) -> bytes:
        """Return raw bytes for a regular file up to MAX_FILE_BYTES and guard its revision."""
        if (source := self.inputs.get(path)) is not None:
            if path in self._external_bytes:
                return self._external_bytes[path]
            revision = read_revision(Path(str(source.path)))
            if revision.identity != source.identity:
                raise StorageError(
                    StorageErrorCode.INVALID_WORKSPACE, f"Input changed: {path}"
                )
            self._external_bytes[path] = revision.raw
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

    def text_format(self, path: PurePosixPath) -> FileTextFormat:
        """Return the cached BOM and newline policy captured while reading the file."""
        return self._read(path)[1]

    def guards(self, paths: set[PurePosixPath] | None = None) -> LiveInventory:
        """Snapshot observations in session order, optionally limited to batch paths."""
        if paths is None:
            return freeze(self._guards)
        return freeze(
            {path: entry for path, entry in self._guards.items() if path in paths}
        )

    def observed_digest(self, path: PurePosixPath) -> FileDigest | None:
        """Hash guarded bytes when a regular file is present and readable."""
        if (entry := self.resolve_physical(path)) is None or entry.is_directory:
            return None
        try:
            return FileDigest.of(self.read_physical_bytes(path))
        except StorageError:
            return None

    def guard_unchanged(
        self,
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
            if not isinstance(self._guards.get(source), FileRevision):
                self.guard_file(source)
            revision = self._guards[source]
            assert isinstance(revision, FileRevision)
            guards[source] = revision
            unchanged[dest] = FileGuard.from_revision(revision)
        return replace(
            batch, guards=guards, unchanged=unchanged, path_key=self.path_key
        )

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

    def path_key(self, path: VfsPath) -> tuple[str, ...]:
        """Share storage's prospective name comparison with the draft."""
        return self._fs.path_key(vfs_to_path(path)).parts

    def relative_input(self, path: VfsPath) -> VfsPath | None:
        """Keep the supplied spelling through symlinks. Never use this for writes."""
        if not path.is_external or isinstance(self._source, Snapshot):
            return path
        try:
            relative = os.path.relpath(self._source / path.as_posix(), self._source)
        except ValueError:  # Different Windows drives.
            return None
        return VfsPath(tuple(VfsPathPart(part) for part in Path(relative).parts))

    def resolve(
        self,
        path: VfsPath,
        *,
        on_skipped: Callable[[VfsPath, str], None] | None = None,
    ) -> VfsEntry | None:
        """Resolve a readable entry without giving its target a writable address."""
        if not path.has_physical_spelling:
            return None
        rel = PurePosixPath(*path.physical_parts())
        try:
            entry = self._fs.read_entry(rel)
        except StorageError as exc:
            if on_skipped is not None and exc.code == StorageErrorCode.IO_ERROR:
                on_skipped(path, str(exc))
                return None
            raise
        if entry is None:
            return None
        return entry.as_vfs(path, size=self._fs.sizes.get(rel))

    def is_read_only_input(self, path: VfsPath) -> bool:
        """Absolute addresses stay read-only regardless of native drive separators."""
        return path.is_external or (
            bool(self._fs.inputs)
            and PurePosixPath(*path.physical_parts()) in self._fs.inputs
        )

    def _check_child_entry(
        self, parent: VfsPath, child: PurePosixPath, options: ListingOptions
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
        if not path.has_physical_spelling:
            return ()
        rel = PurePosixPath(*path.physical_parts())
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
        if not path.has_physical_spelling:
            return False
        child = PurePosixPath(*path.physical_parts())
        root = (
            PurePosixPath(*opt_in.physical_parts())
            if opt_in is not None and opt_in.has_physical_spelling
            else None
        )
        if is_dir is None:
            entry = self._fs.read_entry(child)
            is_dir = entry is not None and entry.is_directory
        if path.is_external and isinstance(self._source, Path):
            cache, child, root = self._external_scope(child, root)
        else:
            cache = self._ignore
        return cache.is_ignored(child, is_dir=is_dir, opt_in=root)

    def _external_scope(
        self, child: PurePosixPath, root: PurePosixPath | None
    ) -> tuple[IgnoreCache, PurePosixPath, PurePosixPath | None]:
        """Address the input and any same-volume selection from the filesystem anchor."""
        assert isinstance(self._source, Path)
        absolute = Path(os.path.abspath(self._source / child))
        anchor = absolute.anchor
        if anchor not in self._external_ignores:
            self._external_ignores[anchor] = IgnoreCache(Path(anchor))
        relative = PurePosixPath(*absolute.relative_to(anchor).parts)
        selected_root = None
        if root is not None:
            selected = Path(os.path.abspath(self._source / root))
            if selected.is_relative_to(anchor):
                selected_root = PurePosixPath(*selected.relative_to(anchor).parts)
        return self._external_ignores[anchor], relative, selected_root

    def _require_file_path(self, path: VfsPath, kind: str) -> PurePosixPath:
        """Resolve path and confirm it is an existing regular file for read_text/read_bytes."""
        rel = PurePosixPath(*path.physical_parts())
        entry = self._fs.read_entry(rel)
        if entry is None:
            raise StorageError(
                StorageErrorCode.IO_ERROR, f"Path '{rel.as_posix()}' does not exist."
            )
        if entry.is_directory:
            raise StorageError(
                StorageErrorCode.IO_ERROR,
                f"Cannot read directory as {kind}: {rel.as_posix()}",
            )
        return rel

    def read_text(self, path: VfsPath) -> str:
        """Return cached LF-normalized text; raise IO_ERROR on directory, missing, or unreadable path."""
        return self._fs.read_physical_text(self._require_file_path(path, "text"))

    def read_bytes(self, path: VfsPath) -> bytes:
        """Return raw bytes up to MAX_FILE_BYTES; raise IO_ERROR on directory, missing, or unreadable path."""
        return self._fs.read_physical_bytes(self._require_file_path(path, "bytes"))

    def is_same_entry(self, first: VfsPath, second: VfsPath) -> bool:
        """Report whether two existing physical paths share the same tracked identity."""
        return same_physical_entry(
            self._fs.read_entry(PurePosixPath(*first.physical_parts())),
            self._fs.read_entry(PurePosixPath(*second.physical_parts())),
        )

    def occupied_entry(self, path: VfsPath) -> VfsEntry | None:
        """Return any physical entry occupying path, including case aliases on case-insensitive hosts."""
        entry = self._fs.occupied_path(vfs_to_path(path))
        if entry is None:
            return None
        return entry.as_vfs(
            path_to_vfs(entry.path), size=self._fs.sizes.get(entry.path)
        )

    def encode_text(self, text: str, *, format_source: VfsPath | None) -> bytes:
        """Encode a staged document exactly as a new write from this donor."""
        return self._fs.donor_text_format(format_source).encode(text)


def session(source: Snapshot | FileSystem) -> FileSystem:
    """Adapt a Snapshot into a FileSystem or return an existing FileSystem unchanged."""
    return FileSystem(source) if isinstance(source, Snapshot) else source
