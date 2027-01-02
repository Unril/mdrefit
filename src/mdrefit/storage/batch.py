"""Storage-neutral BatchSpec IR, physical batch types, and opaque PhysicalEvidence records."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import InitVar, dataclass, field, replace
from enum import StrEnum
from graphlib import CycleError, TopologicalSorter
from itertools import pairwise
from pathlib import PurePosixPath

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
from ..domain.text import FileTextFormat
from ..domain.workspace import VfsEntry, VfsEntryKind
from ..errors import (
    CommitError,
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
    "FsEntry",
    "FsMove",
    "LiveInventory",
    "PathKey",
    "PhysicalEvidence",
    "RestoredPublicationError",
    "StoredInventory",
    "WriteDependency",
    "WriteOrderSpec",
    "index_path_changes",
    "physical_origin",
    "same_physical_entry",
]


def physical_origin(
    path: PurePosixPath, relocations: tuple[FsMove, ...]
) -> PurePosixPath | None:
    """Return None for a vacated name. Check the exact destination first for case-only renames."""
    for move in relocations:
        if path.is_relative_to(move.destination):
            return move.original_path(path)
        if path.is_relative_to(move.source):
            return None
    return path


UNTRACKED = FileIdentity(device=0, inode=0)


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
    created_files: frozenset[VfsPath] = frozenset()
    relocations: tuple[Relocation, ...] = ()
    created_directories: tuple[VfsPath, ...] = ()
    removed_directories: tuple[VfsPath, ...] = ()
    cleanup_dirs: tuple[VfsPath, ...] = ()
    absent_guards: tuple[VfsPath, ...] = ()
    write_dependencies: tuple[WriteOrderSpec, ...] = ()


@dataclass(frozen=True, slots=True)
class FsEntry:
    """Observed regular file or directory record bound to its physical identity."""

    path: PurePosixPath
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

    path: PurePosixPath
    action: CommittedFileAction
    format: FileTextFormat


type PathKey = Callable[[PurePosixPath], PurePosixPath]
type LiveInventory = Mapping[PurePosixPath, FsEntry | FileRevision | None]
type StoredInventory = Mapping[PurePosixPath, FsEntry | FileGuard | None]
type CreatedDirectories = Mapping[PurePosixPath, FileIdentity]


class DirectoryAction(StrEnum):
    """Explicit directory creation or removal action."""

    CREATE = "create"
    REMOVE = "remove"


@dataclass(frozen=True, slots=True, kw_only=True)
class DirectoryChange:
    """Explicitly create or remove a workspace directory."""

    path: PurePosixPath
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

    source: PurePosixPath
    destination: PurePosixPath
    members: tuple[FsEntry, ...]

    @property
    def is_single_file(self) -> bool:
        """A file can survive an atomic save. A directory owns its whole inventory."""
        return (
            len(self.members) == 1
            and self.members[0].path == self.source
            and not self.members[0].is_directory
        )

    @property
    def changes_case_only(self) -> bool:
        """The old name can still reach the destination on a case-insensitive volume."""
        return case_only_name_change(self.source, self.destination)

    def map_path(self, path: PurePosixPath) -> PurePosixPath:
        """Project a path under source to its destination position, raising if outside source."""
        return self.destination / path.relative_to(self.source)

    def original_path(self, path: PurePosixPath) -> PurePosixPath:
        """Recover the pre-move spelling of a path under the destination."""
        return self.source / path.relative_to(self.destination)

    def refresh_identities(
        self,
        written: set[PurePosixPath],
        observed: LiveInventory,
    ) -> FsMove:
        """Project the verified net writes back to the source spelling for inverse guards."""
        members = {member.path: member for member in self.members}
        for path in written:
            if not path.is_relative_to(self.destination):
                continue
            original = self.original_path(path)
            entry = observed[path]
            if entry is None:
                members.pop(original, None)
            else:
                members[original] = FsEntry(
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
        """Match reversed endpoints and require the same members for a directory."""
        if self.source != move.destination or self.destination != move.source:
            return False
        if move.is_single_file:
            return self.is_single_file
        return {
            (e.path.as_posix(), e.is_directory): e.identity for e in self.members
        } == move.destination_inventory()

    def verify_result(
        self,
        observed: LiveInventory | StoredInventory,
        written: set[PurePosixPath],
    ) -> None:
        """Confirm source absence and unchanged member identities, skipping paths in written."""
        if (
            not self.changes_case_only
            and self.source not in written
            and (self.source not in observed or observed[self.source] is not None)
        ):
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                f"Relocation source absence not verified: {self.source}",
            )
        for member in self.members:
            path = self.map_path(member.path)
            if path in written:
                continue
            if not member.matches_observed(observed.get(path)):
                raise StorageError(
                    StorageErrorCode.INVALID_WORKSPACE,
                    f"Relocated entry not verified: {path}",
                )


@dataclass(frozen=True, slots=True, kw_only=True)
class FileChange:
    """Expected raw byte transition for one file, using None for absence or deletion."""

    path: PurePosixPath
    before: bytes | None
    after: bytes | None
    format: FileTextFormat = field(default_factory=FileTextFormat)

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

    donor: PurePosixPath
    receiver: PurePosixPath


@dataclass(frozen=True, slots=True, kw_only=True)
class PhysicalEvidence:
    """Opaque post-publication physical evidence retained across apply, retry, and undo."""

    revisions: StoredInventory = field(default_factory=frozendict)
    created: CreatedDirectories = field(default_factory=frozendict)
    relocations: tuple[FsMove, ...] = ()
    cleanup_warnings: tuple[str, ...] = ()
    files: tuple[CommittedFile, ...] = ()
    absent_guards: tuple[PurePosixPath, ...] = ()

    def __post_init__(self) -> None:
        """Freeze observed mappings so callers cannot mutate retained physical evidence."""
        object.__setattr__(self, "revisions", freeze(self.revisions))
        object.__setattr__(self, "created", freeze(self.created))

    def undo_scope(self, owned: Iterable[PurePosixPath]) -> UndoScope:
        """Keep verified directories eligible for cleanup and drop vanished parents."""
        absent = (set(self.absent_guards) - self.created.keys()).union(owned)
        return UndoScope(
            absent_paths=tuple(path_to_vfs(path) for path in absent),
            cleanup_dirs=tuple(path_to_vfs(path) for path in owned),
        )

    def replacements(
        self, *, path_key: PathKey
    ) -> dict[PurePosixPath, dict[PurePosixPath, FsEntry | FileGuard]]:
        """Group committed replacements by vacated source, respecting case-only moves."""
        sources = {path_key(move.source): move for move in self.relocations}
        result: dict[PurePosixPath, dict[PurePosixPath, FsEntry | FileGuard]] = {}
        if not sources:
            return result
        for path in self.revisions.keys() | self.created.keys():
            entry = self.revisions.get(path)
            if path in self.created:
                entry = FsEntry(path, self.created[path], True)
            if entry is None:
                continue
            key = path_key(path)
            for prefix in (key, *key.parents):
                move = sources.get(prefix)
                if move is not None and not path.is_relative_to(move.destination):
                    result.setdefault(move.source, {})[path] = entry
        return result

    def verify_inverse_relocations(self, relocations: tuple[FsMove, ...]) -> None:
        """Match inverse moves to committed endpoints in any order."""
        if not self.relocations:
            return
        # Interleaved chains can finish in a different order on inverse replay.
        remaining = {move.destination: move for move in self.relocations}
        for actual in relocations:
            previous = remaining.pop(actual.source, None)
            if previous is None or not actual.is_inverse_of(previous):
                raise ConflictError(
                    Reason.MODIFIED, "Relocation inventory changed before undo"
                )
        if remaining:
            raise ConflictError(
                Reason.MODIFIED, "Relocation inventory changed before undo"
            )


class RestoredPublicationError(CommitError):
    """Verified rollback recreated guarded entries with fresh physical identities."""

    def __init__(
        self,
        message: str,
        *,
        path: str | None,
        cleanup_warnings: tuple[str, ...],
        entries: Mapping[PurePosixPath, FsEntry],
    ) -> None:
        super().__init__(message, path=path, cleanup_warnings=cleanup_warnings)
        self._entries = entries

    def refresh_evidence(self, evidence: PhysicalEvidence) -> PhysicalEvidence:
        """Retain the committed digests, permissions and ownership boundaries for retry."""
        revisions = dict(evidence.revisions)
        created = dict(evidence.created)
        for restored in self._entries.values():
            path = restored.path
            if (entry := revisions.get(path)) is not None:
                revisions[path] = replace(entry, identity=restored.identity)
            if path in created:
                created[path] = restored.identity
        written = set(self._entries)
        relocations = tuple(
            move.refresh_identities(written, self._entries)
            for move in evidence.relocations
        )
        return replace(
            evidence, revisions=revisions, created=created, relocations=relocations
        )


type _PreviewMoves = tuple[Relocation, ...]


def _preview_relocations(
    moves: tuple[FsMove, ...],
    deleted: set[VfsPath],
    writes: tuple[FileChange, ...],
) -> tuple[_PreviewMoves, _PreviewMoves, dict[VfsPath, VfsPath]]:
    """Keep directory rows for leaves empty on either side of the edit."""
    files: list[Relocation] = []
    directories: list[Relocation] = []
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
            entries.append(Relocation(source=src, destination=dst))
    empty = tuple(
        move
        for move in directories
        if move.source not in before or move.destination not in after
    )
    return tuple(files), empty, deleted_sources


def _preview_files(
    changes: tuple[FileChange, ...], deleted_sources: Mapping[VfsPath, VfsPath]
) -> tuple[FilePreview, ...]:
    """Decode physical file changes into pure virtual FilePreview descriptors."""
    previews: list[FilePreview] = []
    for change in changes:
        path = path_to_vfs(change.path)
        before_text, before_bin = FilePreview.decode_side(change.before)
        after_text, after_bin = FilePreview.decode_side(change.after)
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


type _Action = FileChange | DirectoryChange | FsMove


def index_path_changes(
    actions: Iterable[_Action],
) -> tuple[dict[PurePosixPath, int], dict[PurePosixPath, int]]:
    """Index the actions that introduce and vacate names. A rename does both."""
    creates: dict[PurePosixPath, int] = {}
    removes: dict[PurePosixPath, int] = {}
    for i, action in enumerate(actions):
        match action:
            case FsMove(source=source, destination=target):
                removes[source] = creates[target] = i
            case DirectoryChange():
                if action.action is DirectoryAction.CREATE:
                    creates[action.path] = i
                else:
                    removes[action.path] = i
            case FileChange():
                if action.before is None:
                    creates[action.path] = i
                elif action.after is None:
                    removes[action.path] = i
    return creates, removes


def _order_entry_changes(
    order: TopologicalSorter[int],
    actions: tuple[_Action, ...],
    creates: dict[PurePosixPath, int],
    removes: dict[PurePosixPath, int],
    writes: dict[PurePosixPath, int],
) -> None:
    """Create parents before children, remove them last and rename before rewriting."""
    for path, i in removes.items():
        parent = next((p for p in path.parents if p in removes), None)
        if parent is not None:
            order.add(removes[parent], i)
    for i, action in enumerate(actions):
        path = action.destination if isinstance(action, FsMove) else action.path
        order.add(i, *(creates[p] for p in path.parents if p in creates))
        if isinstance(action, FsMove) and path in writes:
            order.add(writes[path], i)


def _order_name_reuse(
    order: TopologicalSorter[int],
    path_key: PathKey,
    creates: dict[PurePosixPath, int],
    removes: dict[PurePosixPath, int],
) -> None:
    """Wait for a name and all its parents to become available, including aliases."""
    if not removes:
        return
    vacancies = {path_key(path): i for path, i in removes.items()}
    for path, i in creates.items():
        key = path_key(path)
        for prefix in (key, *key.parents):
            blocker = vacancies.get(prefix)
            if blocker is not None and blocker != i:
                order.add(i, blocker)


def _relax_receiver_priority(
    error: CycleError,
    actions: tuple[_Action, ...],
    dependencies: dict[tuple[int, int], None],
) -> None:
    """Only staged in-place writes can trade receiver priority for compensation."""
    cycle: list[int] = error.args[1]
    in_place = {
        i
        for i in cycle
        if isinstance(action := actions[i], FileChange)
        and action.action is CommittedFileAction.MODIFIED
    }
    for receiver, donor in pairwise(cycle):
        if (
            donor in in_place
            and receiver in in_place
            and (donor, receiver) in dependencies
        ):
            del dependencies[donor, receiver]
            return
    raise ConflictError(
        Reason.CONSTRAINT,
        "Circular file write and case-alias dependency. Use separate edits.",
    ) from error


def _publication_order(batch: FileBatch, path_key: PathKey) -> tuple[_Action, ...]:
    """Sort actual actions once, preserving receiver priority among independent files."""
    receivers = {dep.receiver for dep in batch.dependencies}
    files = (
        sorted(batch.files, key=lambda f: f.path not in receivers)
        if receivers
        else batch.files
    )
    actions: tuple[_Action, ...] = (*batch.directories, *files, *batch.relocations)
    if len(actions) < 2:
        return actions

    # Indices avoid hashing file bytes and entire move inventories.
    writes = {f.path: i for i, f in enumerate(files, start=len(batch.directories))}
    creates, removes = index_path_changes(actions)
    dependencies = dict.fromkeys(
        (writes[dep.donor], writes[dep.receiver]) for dep in batch.dependencies
    )
    while True:
        order: TopologicalSorter[int] = TopologicalSorter()
        _order_entry_changes(order, actions, creates, removes, writes)
        for donor, receiver in dependencies:
            order.add(donor, receiver)
        _order_name_reuse(order, path_key, creates, removes)
        try:
            return tuple(actions[i] for i in order.static_order())
        except CycleError as error:
            _relax_receiver_priority(error, actions, dependencies)


@dataclass(frozen=True, slots=True)
class FileBatch:
    """Guarded publication plan combining byte edits, relocations, directories, dependencies, and guards."""

    files: tuple[FileChange, ...] = ()
    relocations: tuple[FsMove, ...] = ()
    dependencies: tuple[WriteDependency, ...] = ()
    guards: LiveInventory = field(default_factory=frozendict)
    directories: tuple[DirectoryChange, ...] = ()
    cleanup: CreatedDirectories = field(default_factory=frozendict)
    vacate: tuple[PurePosixPath, ...] = ()
    unchanged: Mapping[PurePosixPath, FileGuard] = field(default_factory=frozendict)
    normalized: frozendict[VfsPath, bytes] = field(default_factory=frozendict)
    path_key: InitVar[PathKey] = PurePosixPath
    order: tuple[_Action, ...] = field(init=False, repr=False)

    def __post_init__(self, path_key: PathKey) -> None:
        """Resolve the order before registration and retain no live filesystem session."""
        object.__setattr__(self, "order", _publication_order(self, path_key))
        object.__setattr__(self, "guards", freeze(self.guards))
        object.__setattr__(self, "cleanup", freeze(self.cleanup))
        object.__setattr__(self, "unchanged", freeze(self.unchanged))

    def is_empty(self) -> bool:
        """Return True only when the batch schedules no writes, moves, directory changes, or cleanup."""
        return not (self.files or self.relocations or self.directories or self.cleanup)

    def written_paths(self) -> set[PurePosixPath]:
        """Collect exact file and directory spellings that override relocated entries."""
        return {change.path for change in self.files} | {
            directory.path for directory in self.directories
        }

    def file_change_counts(self) -> FileChangeStats:
        """Count each relocated file once, even when its links also change."""
        moved_dests = {
            move.map_path(member.path)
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
                moved_dests.discard(change.path)
                deleted += 1
            elif change.path in moved_dests:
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
        for change in self.files:
            _verify_observed_entry(change, revisions, "Publication")
        for directory in self.directories:
            _verify_observed_entry(directory, revisions, "Directory")
        written = self.written_paths()
        for move in self.relocations:
            move.verify_result(revisions, written)

    def _refresh_relocations(
        self, revisions: LiveInventory, created: CreatedDirectories
    ) -> tuple[FsMove, ...]:
        """Include explicit writes and newly owned parent directories inside relocated trees."""
        if not self.relocations:
            return ()
        written = self.written_paths()
        observed: dict[PurePosixPath, FsEntry | FileRevision | None] = dict(revisions)
        for path, identity in created.items():
            written.add(path)
            observed[path] = FsEntry(path, identity, True)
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
    observed: LiveInventory | StoredInventory,
    label: str,
) -> None:
    """Confirm one observed entry exists and satisfies its expected post-write predicate."""
    path = change.path
    if path not in observed or not change.matches_observed(observed[path]):
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE, f"{label} result differs: {path}"
        )
