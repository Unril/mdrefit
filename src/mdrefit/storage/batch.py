"""Storage-neutral BatchSpec IR, physical batch types, and opaque PhysicalEvidence records."""

from codecs import BOM_UTF8
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Literal

from .._compat import freeze
from ..domain.changes import (
    BatchPreview,
    FileChangeStats,
    FileDigest,
    FilePreview,
    Relocation,
    UndoScope,
)
from ..domain.paths import VfsPath
from ..domain.text import decode_utf8_text
from ..domain.workspace import VfsEntry, VfsEntryKind
from ..errors import (
    ConflictError,
    Reason,
    StorageError,
    StorageErrorCode,
)
from .workspace import (
    FileIdentity,
    FilePermissions,
    FileRevision,
    case_only_name_change,
    has_exact_prefix,
    path_to_vfs,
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
    "FileTextFormat",
    "FsEntry",
    "FsMove",
    "LiveInventory",
    "PhysicalEvidence",
    "StoredInventory",
    "WriteDependency",
    "WriteOrderSpec",
    "same_physical_entry",
]

UNTRACKED = FileIdentity(0, 0)


@dataclass(frozen=True, slots=True, kw_only=True)
class WriteOrderSpec:
    """Order unmoved receiver publication before donor removal."""

    donor: VfsPath
    receiver: VfsPath


@dataclass(frozen=True, slots=True, kw_only=True)
class BatchSpec:
    """Storage-neutral compilation IR decoupling storage/ from domain Change types."""

    writes: frozendict[VfsPath, str]
    format_sources: frozendict[VfsPath, VfsPath]
    removals: frozendict[VfsPath, FileDigest | None]
    restores: frozendict[VfsPath, bytes]
    relocations: tuple[Relocation, ...] = ()
    created_directories: tuple[VfsPath, ...] = ()
    removed_directories: tuple[VfsPath, ...] = ()
    cleanup_dirs: tuple[VfsPath, ...] = ()
    absent_guards: tuple[VfsPath, ...] = ()
    write_dependencies: tuple[WriteOrderSpec, ...] = ()


@dataclass(frozen=True, slots=True)
class FsEntry:
    """Observed regular file or directory record bound to its physical identity."""

    path: Path
    identity: FileIdentity
    is_directory: bool

    def matches_observed(
        self, revised: FsEntry | FileRevision | FileGuard | None
    ) -> bool:
        """Match kind and identity, treating UNTRACKED snapshot entries as identity wildcards."""
        if revised is None:
            return False
        directory = isinstance(revised, FsEntry) and revised.is_directory
        return directory == self.is_directory and (
            self.identity == UNTRACKED or self.identity == revised.identity
        )

    def as_vfs(self, path: VfsPath, *, size: int | None) -> VfsEntry:
        """Use the requested address for reads and the actual spelling for occupancy."""
        if self.is_directory:
            return VfsEntry(path, VfsEntryKind.DIRECTORY)
        return VfsEntry(path, VfsEntryKind.for_file(path), size=size)


@dataclass(frozen=True, slots=True)
class FileTextFormat:
    """UTF-8 BOM and uniform line-ending policy preserved across edits (LF default)."""

    bom: bool = False
    newline: Literal["\n", "\r\n"] = "\n"

    @classmethod
    def decode(cls, raw: bytes) -> tuple[str, FileTextFormat]:
        """Decode UTF-8 within MAX_FILE_BYTES with uniform LF/CRLF endings to LF text and its original format."""
        text, bom, newline = decode_utf8_text(raw)
        return text, cls(bom, newline)

    def encode(self, text: str) -> bytes:
        """Restore the captured UTF-8 BOM and line-ending style onto LF text."""
        return (BOM_UTF8 if self.bom else b"") + text.replace(
            "\n", self.newline
        ).encode()


@dataclass(frozen=True, slots=True, kw_only=True)
class FileGuard:
    """Compact physical identity, digest, and mode guard stored in persisted records."""

    identity: FileIdentity
    digest: FileDigest
    mode: FilePermissions

    @classmethod
    def from_revision(cls, revision: FileRevision) -> FileGuard:
        """Construct a compact FileGuard dropping raw bytes from a FileRevision."""
        return cls(
            identity=revision.identity,
            digest=FileDigest.of(revision.raw),
            mode=revision.mode,
        )


class CommittedFileAction(StrEnum):
    """Mutually exclusive per-file outcome recorded in CommittedFile."""

    CREATED = "created"
    MODIFIED = "modified"
    DELETED = "deleted"


@dataclass(frozen=True, slots=True, kw_only=True)
class CommittedFile:
    """Compact per-file commit summary stored in PhysicalEvidence."""

    path: Path
    action: CommittedFileAction
    format: FileTextFormat


type LiveInventory = Mapping[Path, FsEntry | FileRevision | None]
type StoredInventory = Mapping[Path, FsEntry | FileGuard | None]
type CreatedDirectories = Mapping[Path, FileIdentity]


class DirectoryAction(StrEnum):
    """Explicit directory creation or removal action."""

    CREATE = "create"
    REMOVE = "remove"


@dataclass(frozen=True, slots=True, kw_only=True)
class DirectoryChange:
    """Explicitly create or remove a workspace directory."""

    path: Path
    action: DirectoryAction

    def matches_observed(self, rev: FsEntry | FileRevision | FileGuard | None) -> bool:
        """Only an observed directory satisfies creation; removal requires absence."""
        if self.action is DirectoryAction.CREATE:
            return isinstance(rev, FsEntry) and rev.is_directory
        return rev is None


def same_physical_entry(first: FsEntry | None, second: FsEntry | None) -> bool:
    """Only tracked identities can establish that two names refer to the same entry."""
    return (
        first is not None
        and second is not None
        and first.identity != UNTRACKED
        and first.identity == second.identity
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class FsMove:
    """Planned relocation of a file or directory subtree with captured member identities."""

    source: Path
    destination: Path
    members: tuple[FsEntry, ...]

    @property
    def changes_case_only(self) -> bool:
        """The old name can still reach the destination on a case-insensitive volume."""
        return case_only_name_change(self.source, self.destination)

    def map_path(self, path: Path) -> Path:
        """Project a path under source to its destination position, raising if outside source."""
        return self.destination / path.relative_to(self.source)

    def map_parts(self, parts: tuple[str, ...]) -> tuple[str, ...]:
        """Rewrite a path-part tuple rooted at source onto destination."""
        return self.destination.parts + parts[len(self.source.parts) :]

    def original_path(self, path: Path) -> Path:
        """Recover the pre-move spelling of a path under the destination."""
        return self.source / path.relative_to(self.destination)

    def refresh_identities(
        self,
        written: set[tuple[str, ...]],
        observed: Mapping[tuple[str, ...], FsEntry | FileRevision | None],
    ) -> FsMove:
        """Project the verified net writes back to the source spelling for inverse guards."""
        members = {member.path.parts: member for member in self.members}
        for parts in written:
            path = Path(*parts)
            if not path.is_relative_to(self.destination):
                continue
            original = self.original_path(path)
            entry = observed[parts]
            if entry is None:
                members.pop(original.parts, None)
            else:
                members[original.parts] = FsEntry(
                    original,
                    entry.identity,
                    isinstance(entry, FsEntry) and entry.is_directory,
                )
        return replace(self, members=tuple(members.values()))

    def inverse(self) -> FsMove:
        """Build the reverse relocation with member paths rewritten to the destination."""
        return FsMove(
            source=self.destination,
            destination=self.source,
            members=tuple(
                FsEntry(self.map_path(e.path), e.identity, e.is_directory)
                for e in self.members
            ),
        )

    def destination_inventory(self) -> dict[tuple[str, bool], FileIdentity]:
        """Project identities onto exact destination spellings, including empty directories."""
        return {
            (self.map_path(e.path).as_posix(), e.is_directory): e.identity
            for e in self.members
        }

    def is_inverse_of(self, move: FsMove) -> bool:
        """Check reversed source/destination path parts and matching relocated member identities."""
        return (
            self.source.parts == move.destination.parts
            and self.destination.parts == move.source.parts
            and {(e.path.as_posix(), e.is_directory): e.identity for e in self.members}
            == move.destination_inventory()
        )

    def verify_result(
        self,
        observed: Mapping[tuple[str, ...], FsEntry | FileRevision | FileGuard | None],
        written: set[tuple[str, ...]],
    ) -> None:
        """Confirm source absence and unchanged member identities, skipping paths in written."""
        if (
            not self.changes_case_only
            and self.source.parts not in written
            and (
                self.source.parts not in observed
                or observed[self.source.parts] is not None
            )
        ):
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                f"Relocation source absence not verified: {self.source}",
            )
        for member in self.members:
            path = self.map_path(member.path)
            if path.parts in written:
                continue
            if not member.matches_observed(observed.get(path.parts)):
                raise StorageError(
                    StorageErrorCode.INVALID_WORKSPACE,
                    f"Relocated entry not verified: {path}",
                )


@dataclass(frozen=True, slots=True, kw_only=True)
class FileChange:
    """Expected raw byte transition for one file, using None for absence or deletion."""

    path: Path
    before: bytes | None
    after: bytes | None
    format: FileTextFormat = FileTextFormat()

    @property
    def action(self) -> CommittedFileAction:
        """Classify the byte transition before accounting for file moves."""
        if self.before is None:
            return CommittedFileAction.CREATED
        if self.after is None:
            return CommittedFileAction.DELETED
        return CommittedFileAction.MODIFIED

    def matches_observed(self, rev: FsEntry | FileRevision | FileGuard | None) -> bool:
        """Check whether an observed entry matches expected post-write bytes or absence."""
        if self.after is None:
            return rev is None
        if isinstance(rev, FileRevision):
            return rev.raw == self.after
        if isinstance(rev, FileGuard):
            return rev.digest == FileDigest.of(self.after)
        return False


@dataclass(frozen=True, slots=True, kw_only=True)
class WriteDependency:
    """Publish the receiver before changing its donor."""

    donor: Path
    receiver: Path


@dataclass(frozen=True, slots=True, kw_only=True)
class PhysicalEvidence:
    """Opaque post-publication physical evidence retained across apply, retry, and undo."""

    revisions: StoredInventory = field(default_factory=frozendict)
    created: CreatedDirectories = field(default_factory=frozendict)
    relocations: tuple[FsMove, ...] = ()
    cleanup_warnings: tuple[str, ...] = ()
    files: tuple[CommittedFile, ...] = ()
    absent_guards: tuple[Path, ...] = ()

    def __post_init__(self) -> None:
        """Freeze observed mappings so callers cannot mutate retained physical evidence."""
        object.__setattr__(self, "revisions", freeze(self.revisions))
        object.__setattr__(self, "created", freeze(self.created))

    def undo_scope(self, owned: list[Path]) -> UndoScope:
        """Keep verified directories eligible for cleanup and drop vanished parents."""
        absent = (set(self.absent_guards) - self.created.keys()).union(owned)
        return UndoScope(
            absent_paths=tuple(path_to_vfs(path) for path in absent),
            cleanup_dirs=tuple(path_to_vfs(path) for path in owned),
        )

    def replacements(self, move: FsMove) -> dict[Path, FsEntry | FileGuard]:
        """Only committed creations can occupy a vacated name before undo."""
        entries = {
            path: entry
            for path, entry in self.revisions.items()
            if entry is not None and has_exact_prefix(path, move.source)
        }
        entries.update(
            {
                path: FsEntry(path, identity, True)
                for path, identity in self.created.items()
                if has_exact_prefix(path, move.source)
            }
        )
        return entries

    def verify_inverse_relocations(self, relocations: tuple[FsMove, ...]) -> None:
        """Check that undo reverses the committed moves in reverse order."""
        if not self.relocations:
            return
        if len(relocations) != len(self.relocations) or not all(
            actual.is_inverse_of(previous)
            for previous, actual in zip(
                reversed(self.relocations), relocations, strict=True
            )
        ):
            raise ConflictError(
                Reason.MODIFIED, "Relocation inventory changed before undo"
            )


def _decode_preview_side(raw: bytes | None) -> tuple[str | None, int | None]:
    """Keep BOM and line endings intact for lossless patch export."""
    if raw is None:
        return None, None
    if b"\x00" in raw:
        return None, len(raw)
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, len(raw)


type _PreviewMoves = tuple[tuple[VfsPath, VfsPath], ...]


def _preview_relocations(
    moves: tuple[FsMove, ...],
    deleted: set[VfsPath],
    writes: tuple[FileChange, ...],
) -> tuple[_PreviewMoves, _PreviewMoves, dict[VfsPath, VfsPath]]:
    """Keep directory rows for leaves empty on either side of the edit."""
    files: list[tuple[VfsPath, VfsPath]] = []
    directories: list[tuple[VfsPath, VfsPath]] = []
    deleted_sources: dict[VfsPath, VfsPath] = {}
    before: set[VfsPath] = set()
    after = {
        path_to_vfs(change.path.parent) for change in writes if change.after is not None
    }
    for move in moves:
        for member in move.members:
            src = path_to_vfs(member.path)
            dst = path_to_vfs(move.map_path(member.path))
            before.add(src.parent)
            if dst in deleted:
                deleted_sources[dst] = src
                continue
            after.add(dst.parent)
            entries = directories if member.is_directory else files
            entries.append((src, dst))
    empty = tuple(
        (src, dst) for src, dst in directories if src not in before or dst not in after
    )
    return tuple(files), empty, deleted_sources


def _preview_files(
    changes: tuple[FileChange, ...], deleted_sources: Mapping[VfsPath, VfsPath]
) -> tuple[FilePreview, ...]:
    """Decode physical file changes into pure virtual FilePreview descriptors."""
    previews: list[FilePreview] = []
    for change in changes:
        path = path_to_vfs(change.path)
        before_text, before_bin = _decode_preview_side(change.before)
        after_text, after_bin = _decode_preview_side(change.after)
        previews.append(
            FilePreview(
                path=deleted_sources.get(path, path),
                before=before_text,
                after=after_text,
                before_binary_bytes=before_bin,
                after_binary_bytes=after_bin,
            )
        )
    return tuple(previews)


@dataclass(frozen=True, slots=True)
class FileBatch:
    """Guarded publication plan combining byte edits, relocations, directories, dependencies, and guards."""

    files: tuple[FileChange, ...] = ()
    relocations: tuple[FsMove, ...] = ()
    dependencies: tuple[WriteDependency, ...] = ()
    guards: LiveInventory = field(default_factory=frozendict)
    directories: tuple[DirectoryChange, ...] = ()
    cleanup: CreatedDirectories = field(default_factory=frozendict)
    vacate: tuple[Path, ...] = ()
    unchanged: Mapping[Path, FileGuard] = field(default_factory=frozendict)

    def __post_init__(self) -> None:
        """Freeze observed guard and cleanup mappings so later mutation cannot alter the batch."""
        object.__setattr__(self, "guards", freeze(self.guards))
        object.__setattr__(self, "cleanup", freeze(self.cleanup))
        object.__setattr__(self, "unchanged", freeze(self.unchanged))

    def is_empty(self) -> bool:
        """Return True only when the batch schedules no writes, moves, directory changes, or cleanup."""
        return not (self.files or self.relocations or self.directories or self.cleanup)

    def written_parts(self) -> set[tuple[str, ...]]:
        """Collect exact file and directory spellings that override relocated entries."""
        return {change.path.parts for change in self.files} | {
            directory.path.parts for directory in self.directories
        }

    def file_change_counts(self) -> FileChangeStats:
        """Count each relocated file once, even when its links also change."""
        moved_dests = {
            move.map_path(member.path).parts
            for move in self.relocations
            for member in move.members
            if not member.is_directory
        }
        modified = 0
        added = 0
        deleted = len(self.vacated_files())
        for change in self.files:
            action = change.action
            if action is CommittedFileAction.DELETED:
                moved_dests.discard(change.path.parts)
                deleted += 1
            elif change.path.parts in moved_dests:
                continue
            elif action is CommittedFileAction.CREATED:
                added += 1
            else:
                modified += 1
        return FileChangeStats(
            modified=modified, added=added, deleted=deleted, moved=len(moved_dests)
        )

    def vacated_files(self) -> tuple[FileChange, ...]:
        """Expose verified replacement deletions even when the rename immediately fills their paths."""
        return tuple(
            FileChange(path=path, before=entry.raw, after=None)
            for path in self.vacate
            if isinstance(entry := self.guards[path], FileRevision)
        )

    def _vacated_empty_directories(self) -> tuple[VfsPath, ...]:
        """Only empty leaves disappear without a corresponding file deletion."""
        parents = {path.parent for path in self.vacate}
        return tuple(
            path_to_vfs(path)
            for path in self.vacate
            if path not in parents and isinstance(self.guards[path], FsEntry)
        )

    def to_preview(self) -> BatchPreview:
        """Convert physical batch entries into pure virtual BatchPreview descriptors."""
        created_dirs = tuple(
            path_to_vfs(d.path)
            for d in self.directories
            if d.action is DirectoryAction.CREATE
        )
        removed_dirs = tuple(
            path_to_vfs(d.path)
            for d in self.directories
            if d.action is DirectoryAction.REMOVE
        )
        # A folder moves before its child writes. Present a removed member as a
        # deletion at its original path so patches apply to the unmodified tree.
        deleted = {path_to_vfs(c.path) for c in self.files if c.after is None}
        relocations, directory_relocations, deleted_sources = _preview_relocations(
            self.relocations, deleted | set(removed_dirs), self.files
        )
        return BatchPreview(
            files=_preview_files(self.vacated_files(), {})
            + _preview_files(self.files, deleted_sources),
            relocations=relocations,
            directory_relocations=directory_relocations,
            created_directories=created_dirs,
            removed_directories=self._vacated_empty_directories()
            + tuple(deleted_sources.get(path, path) for path in removed_dirs),
        )

    def verify_result(self, revisions: LiveInventory | StoredInventory) -> None:
        """Verify all planned file, directory and relocation outcomes by exact spelling."""
        observed = {path.parts: revision for path, revision in revisions.items()}
        for change in self.files:
            _verify_observed_entry(change, observed, "Publication")
        for directory in self.directories:
            _verify_observed_entry(directory, observed, "Directory")
        written = self.written_parts()
        for move in self.relocations:
            move.verify_result(observed, written)

    def _refresh_relocations(
        self, revisions: LiveInventory, created: CreatedDirectories
    ) -> tuple[FsMove, ...]:
        """Include explicit writes and newly owned parent directories inside relocated trees."""
        if not self.relocations:
            return ()
        written = self.written_parts()
        observed = {path.parts: entry for path, entry in revisions.items()}
        for path, identity in created.items():
            written.add(path.parts)
            observed[path.parts] = FsEntry(path, identity, True)
        return tuple(
            move.refresh_identities(written, observed) for move in self.relocations
        )

    def finalize_evidence(
        self,
        revisions: LiveInventory,
        *,
        created: CreatedDirectories,
        cleanup_warnings: tuple[str, ...],
    ) -> PhysicalEvidence:
        """Retain compact undo guards for the verified publication."""
        compact = {
            path: FileGuard.from_revision(rev) if isinstance(rev, FileRevision) else rev
            for path, rev in revisions.items()
            if path not in created
        }
        compact.update(self.unchanged)
        return PhysicalEvidence(
            revisions=compact,
            created=created,
            relocations=self._refresh_relocations(revisions, created),
            cleanup_warnings=cleanup_warnings,
            files=tuple(
                CommittedFile(
                    path=change.path, action=change.action, format=change.format
                )
                for change in self.files
            ),
            absent_guards=tuple(
                path for path, entry in self.guards.items() if entry is None
            ),
        )


def _verify_observed_entry(
    change: FileChange | DirectoryChange,
    observed: Mapping[tuple[str, ...], FsEntry | FileRevision | FileGuard | None],
    label: str,
) -> None:
    """Confirm one observed entry exists and satisfies its expected post-write predicate."""
    path = change.path
    if path.parts not in observed or not change.matches_observed(observed[path.parts]):
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE, f"{label} result differs: {path}"
        )
