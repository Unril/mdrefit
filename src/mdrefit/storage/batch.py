"""Storage-neutral BatchSpec IR, physical batch types, and opaque PhysicalEvidence records."""

from codecs import BOM_UTF8
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from operator import methodcaller
from pathlib import Path
from typing import Literal

from .._compat import freeze
from ..common import MAX_FILE_BYTES, MAX_FILE_SIZE_MESSAGE
from ..domain.changes import (
    BatchPreview,
    FileDigest,
    FilePreview,
    Relocation,
    RemovedFile,
)
from ..domain.paths import VfsPath
from ..errors import (
    StorageError,
    StorageErrorCode,
)
from .workspace import (
    FileIdentity,
    FilePermissions,
    FileRevision,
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
    "FileRemoveSpec",
    "FileTextFormat",
    "FileWriteSpec",
    "FsEntry",
    "FsInventory",
    "FsMove",
    "PhysicalEvidence",
    "WriteDependency",
    "WriteOrderSpec",
    "finalize_batch_evidence",
    "matches_entry",
    "refresh_batch_relocations",
    "verify_batch_result",
]

UNTRACKED = FileIdentity(0, 0)


def decode_utf8_text(raw: bytes) -> tuple[str, bool, Literal["\n", "\r\n"]]:
    """Decode UTF-8 within MAX_FILE_BYTES with uniform LF/CRLF endings, returning LF text, BOM flag, and EOL."""
    if len(raw) > MAX_FILE_BYTES:
        raise StorageError(StorageErrorCode.FILE_TOO_LARGE, MAX_FILE_SIZE_MESSAGE)
    crlf_count = raw.count(b"\r\n")
    if raw.count(b"\r") > crlf_count:
        raise StorageError(
            StorageErrorCode.UNSUPPORTED_LINE_ENDINGS, "bare CR line ending"
        )
    if crlf_count and raw.count(b"\n") > crlf_count:
        raise StorageError(
            StorageErrorCode.UNSUPPORTED_LINE_ENDINGS,
            "mixed LF and CRLF line endings",
        )
    try:
        text = raw.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeDecodeError as error:
        raise StorageError(
            StorageErrorCode.DECODE_ERROR,
            f"UTF-8 decode error at byte {error.start}: {error.reason}.",
        ) from error
    return text, raw.startswith(BOM_UTF8), "\r\n" if crlf_count else "\n"


@dataclass(frozen=True, slots=True, kw_only=True)
class FileWriteSpec:
    """Create or rewrite a UTF-8 Markdown document."""

    path: VfsPath
    content: str
    format_source: VfsPath | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class FileRemoveSpec:
    """Remove an existing file (capturing exact deletion guard digest when provided)."""

    path: VfsPath
    expected_digest: FileDigest | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class WriteOrderSpec:
    """Order unmoved receiver publication before donor removal."""

    donor: VfsPath
    receiver: VfsPath


@dataclass(frozen=True, slots=True, kw_only=True)
class BatchSpec:
    """Storage-neutral compilation IR decoupling storage/ from domain Change types."""

    writes: tuple[FileWriteSpec, ...] = ()
    removals: tuple[FileRemoveSpec, ...] = ()
    restores: tuple[RemovedFile, ...] = ()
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


type FsInventory = Mapping[Path, FsEntry | FileRevision | FileGuard | None]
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


def matches_entry(entry: FsEntry, revised: FsEntry | FileRevision | FileGuard) -> bool:
    """Match kind and identity, treating UNTRACKED snapshot entries as identity wildcards."""
    directory = isinstance(revised, FsEntry) and revised.is_directory
    return directory == entry.is_directory and (
        entry.identity == UNTRACKED or entry.identity == revised.identity
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class FsMove:
    """Planned relocation of a file or directory subtree with captured member identities."""

    source: Path
    destination: Path
    members: tuple[FsEntry, ...]

    def map_path(self, path: Path) -> Path:
        """Project a path under source to its destination position, raising if outside source."""
        return self.destination / path.relative_to(self.source)

    def map_parts(self, parts: tuple[str, ...]) -> tuple[str, ...]:
        """Rewrite a path-part tuple rooted at source onto destination."""
        return (self.destination / Path(*parts[len(self.source.parts) :])).parts

    def refresh_identities(
        self,
        written: set[tuple[str, ...]],
        observed: Mapping[tuple[str, ...], FsEntry | FileRevision | FileGuard | None],
    ) -> FsMove:
        """Refresh identities of relocated regular files rewritten during publication."""
        members: list[FsEntry] = []
        changed = False
        for member in self.members:
            dest = self.map_path(member.path).parts
            revised = (
                observed.get(dest)
                if not member.is_directory and dest in written
                else None
            )
            if (
                isinstance(revised, (FsEntry, FileRevision, FileGuard))
                and revised.identity != member.identity
            ):
                members.append(FsEntry(member.path, revised.identity, False))
                changed = True
            else:
                members.append(member)
        return replace(self, members=tuple(members)) if changed else self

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

    def inventory(self) -> dict[tuple[str, bool], FileIdentity]:
        """Key member identities by POSIX path and directory flag for move comparison."""
        return {(e.path.as_posix(), e.is_directory): e.identity for e in self.members}

    def is_inverse_of(self, move: FsMove) -> bool:
        """Check reversed source/destination path parts and matching relocated member identities."""
        return (
            self.source.parts == move.destination.parts
            and self.destination.parts == move.source.parts
            and self.inventory() == move.inverse().inventory()
        )

    def verify_result(
        self,
        observed: Mapping[tuple[str, ...], FsEntry | FileRevision | FileGuard | None],
        written: set[tuple[str, ...]],
    ) -> None:
        """Confirm source absence and unchanged member identities, skipping paths in written."""
        if self.source != self.destination and (
            self.source.parts not in observed or observed[self.source.parts] is not None
        ):
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                f"Relocation source absence not verified: {self.source}",
            )
        for member in self.members:
            path = self.map_path(member.path)
            if path.parts in written:
                continue
            revised = observed.get(path.parts)
            if revised is None or not matches_entry(member, revised):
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

    revisions: Mapping[Path, FsEntry | FileGuard | None] = field(
        default_factory=lambda: freeze({})
    )
    created: CreatedDirectories = field(default_factory=lambda: freeze({}))
    restore_formats: Mapping[Path, FileTextFormat] = field(
        default_factory=lambda: freeze({})
    )
    relocations: tuple[FsMove, ...] = ()
    cleanup_warnings: tuple[str, ...] = ()
    files: tuple[CommittedFile, ...] = ()
    absent_guards: tuple[Path, ...] = ()

    def __post_init__(self) -> None:
        """Freeze observed mappings so callers cannot mutate retained physical evidence."""
        object.__setattr__(self, "revisions", freeze(dict(self.revisions)))
        object.__setattr__(self, "created", freeze(dict(self.created)))
        object.__setattr__(self, "restore_formats", freeze(dict(self.restore_formats)))


def _decode_preview_side(raw: bytes | None) -> tuple[str | None, int | None]:
    """Decode optional UTF-8 bytes to LF text for diff preview, or return raw byte length."""
    if raw is None:
        return None, None
    if b"\x00" in raw:
        return None, len(raw)
    try:
        return raw.decode("utf-8-sig").replace("\r\n", "\n"), None
    except UnicodeDecodeError:
        return None, len(raw)


type _PreviewMoves = tuple[tuple[VfsPath, VfsPath], ...]


def _preview_relocations(
    moves: tuple[FsMove, ...],
) -> tuple[_PreviewMoves, _PreviewMoves]:
    """Files imply their parent directories. Only empty leaves need separate rows."""
    files: list[tuple[VfsPath, VfsPath]] = []
    directories: list[tuple[VfsPath, VfsPath]] = []
    for move in moves:
        parents = {member.path.parent for member in move.members}
        for member in move.members:
            if member.is_directory and member.path in parents:
                continue
            pairs = directories if member.is_directory else files
            pairs.append(
                (path_to_vfs(member.path), path_to_vfs(move.map_path(member.path)))
            )
    return tuple(files), tuple(directories)


def _preview_files(changes: tuple[FileChange, ...]) -> tuple[FilePreview, ...]:
    """Decode physical file changes into pure virtual FilePreview descriptors."""
    previews: list[FilePreview] = []
    for change in changes:
        before_text, before_bin = _decode_preview_side(change.before)
        after_text, after_bin = _decode_preview_side(change.after)
        previews.append(
            FilePreview(
                path=path_to_vfs(change.path),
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
    guards: FsInventory = field(default_factory=lambda: freeze({}))
    directories: tuple[DirectoryChange, ...] = ()
    cleanup: CreatedDirectories = field(default_factory=lambda: freeze({}))

    def __post_init__(self) -> None:
        """Freeze observed guard and cleanup mappings so later mutation cannot alter the batch."""
        object.__setattr__(self, "guards", freeze(dict(self.guards)))
        object.__setattr__(self, "cleanup", freeze(dict(self.cleanup)))

    def is_empty(self) -> bool:
        """Return True only when the batch schedules no writes, moves, directory changes, or cleanup."""
        return not (self.files or self.relocations or self.directories or self.cleanup)

    def file_change_counts(self) -> tuple[int, int, int, int]:
        """Return `(modified, added, deleted, moved)` files-only counts; moved overrides modified."""
        moved_dests = {
            move.map_path(member.path).parts
            for move in self.relocations
            for member in move.members
            if not member.is_directory
        }
        modified = 0
        added = 0
        deleted = 0
        for change in self.files:
            if change.path.parts in moved_dests:
                continue
            action = _file_action(change)
            if action is CommittedFileAction.CREATED:
                added += 1
            elif action is CommittedFileAction.DELETED:
                deleted += 1
            else:
                modified += 1
        return modified, added, deleted, len(moved_dests)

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
        cleanup_dirs = tuple(
            path_to_vfs(path)
            for path in sorted(self.cleanup, key=methodcaller("as_posix"))
        )
        relocations, directory_relocations = _preview_relocations(self.relocations)
        return BatchPreview(
            files=_preview_files(self.files),
            relocations=relocations,
            directory_relocations=directory_relocations,
            created_directories=created_dirs,
            removed_directories=removed_dirs,
            cleanup_directories=cleanup_dirs,
        )


def _verify_observed_entry(
    path: Path,
    observed: Mapping[tuple[str, ...], FsEntry | FileRevision | FileGuard | None],
    matches: Callable[[FsEntry | FileRevision | FileGuard | None], bool],
    label: str,
) -> None:
    """Confirm one observed entry exists and satisfies its expected post-write predicate."""
    if path.parts not in observed or not matches(observed[path.parts]):
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE, f"{label} result differs: {path}"
        )


def verify_batch_result(batch: FileBatch, revisions: FsInventory) -> None:
    """Assert observed revisions match every planned byte transition, directory change, and relocation."""
    observed = {path.parts: revision for path, revision in revisions.items()}
    written = {change.path.parts for change in batch.files}
    for change in batch.files:
        _verify_observed_entry(
            change.path, observed, change.matches_observed, "Publication"
        )
    for directory in batch.directories:
        _verify_observed_entry(
            directory.path,
            observed,
            lambda rev, want=directory.action is DirectoryAction.CREATE: (
                isinstance(rev, FsEntry) and rev.is_directory if want else rev is None
            ),
            "Directory",
        )
    for move in batch.relocations:
        move.verify_result(observed, written)


def refresh_batch_relocations(
    batch: FileBatch, revisions: FsInventory
) -> tuple[FsMove, ...]:
    """Return batch relocations with rewritten moved-file identities refreshed."""
    if not batch.relocations:
        return ()
    written = {c.path.parts for c in batch.files if c.after is not None}
    if not written:
        return batch.relocations
    observed = {path.parts: entry for path, entry in revisions.items()}
    return tuple(
        move.refresh_identities(written, observed) for move in batch.relocations
    )


def _file_action(change: FileChange) -> CommittedFileAction:
    """Classify a FileChange as created, deleted, or modified."""
    if change.before is None:
        return CommittedFileAction.CREATED
    if change.after is None:
        return CommittedFileAction.DELETED
    return CommittedFileAction.MODIFIED


def finalize_batch_evidence(
    batch: FileBatch,
    revisions: FsInventory,
    *,
    created: CreatedDirectories,
    cleanup_warnings: tuple[str, ...],
) -> PhysicalEvidence:
    """Compact publication observations into immutable PhysicalEvidence."""
    compact = {
        path: FileGuard.from_revision(rev) if isinstance(rev, FileRevision) else rev
        for path, rev in revisions.items()
    }
    relocations = refresh_batch_relocations(batch, revisions)
    restore_formats = {c.path: c.format for c in batch.files if c.after is None}
    files = tuple(
        CommittedFile(
            path=change.path, action=_file_action(change), format=change.format
        )
        for change in batch.files
    )
    absent_guards = tuple(path for path, entry in batch.guards.items() if entry is None)
    return PhysicalEvidence(
        revisions=compact,
        created=created,
        restore_formats=restore_formats,
        relocations=relocations,
        cleanup_warnings=cleanup_warnings,
        files=files,
        absent_guards=absent_guards,
    )
