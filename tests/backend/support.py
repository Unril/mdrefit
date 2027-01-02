"""Shared in-memory fixtures and publication helpers for rewrite tests.

`publish()` simulates batch effects over an in-memory `Snapshot` for fast rewrite tests;
disk-level invariants (atomic staging, TOCTOU guards, symlinks, casing, and rollback)
are verified separately against real temporary workspaces in `test_publication.py` and
`test_compensation.py`.
"""

from collections.abc import Iterator, Sequence
from pathlib import Path, PurePosixPath

from mdrefit import engine
from mdrefit.backend import Backend, EditResult, PreparedEdit
from mdrefit.common import EditRef
from mdrefit.domain.intents import (
    Move,
    Operation,
    Step,
    Update,
    UpdateContext,
    UpdateScope,
)
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.engine import (
    AppliedEdit,
    CommitCandidate,
    CommittedTransaction,
    PendingTransaction,
    ValidatedCommit,
    ValidatedUndo,
)
from mdrefit.query import VfsQuery
from mdrefit.storage.batch import (
    UNTRACKED,
    DirectoryAction,
    DirectoryChange,
    FileChange,
    FsMove,
    LiveInventory,
)
from mdrefit.storage.evidence import verify_physical_guards
from mdrefit.storage.filesystem import FileSystem, Snapshot
from mdrefit.storage.roots import canonical_workspace_key, lock_path_for_key
from mdrefit.storage.workspace import FileIdentity, path_to_vfs


def lock_file_path(root: Path) -> Path:
    """Return the global 0-byte OS lock anchor path for a workspace root."""
    return lock_path_for_key(canonical_workspace_key(root))


def _steps(
    operations: tuple[Operation, ...],
    repair_links: bool,
    include_ignored_glob: str | None,
) -> tuple[Step, ...]:
    return tuple(
        Step(
            operation=op,
            repair_links=repair_links,
            include_ignored_glob=include_ignored_glob,
        )
        for op in operations
    )


def prepare(
    backend: Backend,
    *operations: Operation,
    select: str | None = None,
    patch: bool = False,
    max_lines: int | None = None,
    repair_links: bool = True,
    include_ignored_glob: str | None = None,
) -> PreparedEdit:
    """Prepare a fixture expected to make at least one change."""
    result = backend.prepare(
        _steps(operations, repair_links, include_ignored_glob),
        query=VfsQuery(select=select, patch=patch, max_lines=max_lines),
    )
    assert isinstance(result, PreparedEdit), result
    return result


def inspect_edit(
    backend: Backend, ref: EditRef, *, select: str | None = None, patch: bool = False
) -> EditResult:
    return backend.query(ref, query=VfsQuery(select=select, patch=patch))


def plan(
    base: Snapshot | FileSystem,
    operations: tuple[Operation, ...],
    *,
    repair_links: bool = True,
    include_ignored_glob: str | None = None,
) -> tuple[PendingTransaction, CommitCandidate]:
    """Plan a changing transaction for replay and publication tests."""
    planned = engine.plan(base, _steps(operations, repair_links, include_ignored_glob))
    assert not isinstance(planned, engine.NoopResult), planned
    pending, candidate, _ = planned
    return pending, candidate


class CountingReader(FileSystem):
    """Track directory listings and byte requests, including those for decoded text."""

    def __init__(self, base: Snapshot) -> None:
        super().__init__(base)
        self.listed: list[PurePosixPath] = []
        self.read: list[PurePosixPath] = []
        self.text_reads: list[PurePosixPath] = []

    def raw_direct_children(self, path: PurePosixPath) -> list[PurePosixPath]:
        self.listed.append(path)
        return super().raw_direct_children(path)

    def read_physical_bytes(self, path: PurePosixPath) -> bytes:
        self.read.append(path)
        return super().read_physical_bytes(path)

    def read_physical_text(self, path: PurePosixPath) -> str:
        self.text_reads.append(path)
        return super().read_physical_text(path)


def guide_snapshot(text: str) -> Snapshot:
    """Create a fresh, UTF-8 guide.md workspace for update scenarios."""
    return Snapshot({PurePosixPath("guide.md"): text.encode()})


def section_update(
    old: str,
    new: str,
    *,
    path: str = "guide.md",
    title: str = "Installation",
    level: int = 2,
    context: UpdateContext | None = None,
    scope: UpdateScope | None = None,
) -> Update:
    """Build a section-targeted Update (BODY by default) for backend tests."""
    return Update(
        target=VfsPath.parse(path).child(VfsPathPart.heading(title, level)),
        scope=scope or UpdateScope.BODY,
        old=old,
        new=new,
        context=context,
    )


def commit_published(
    validated: ValidatedCommit, published: Snapshot
) -> CommittedTransaction:
    """Observe the result of a simulated publication, including any replacement identities."""
    reader = FileSystem(published)
    batch = validated.candidate.batch
    for change in batch.files:
        if change.after is None:
            reader.resolve_physical(change.path)
        else:
            reader.read_physical_bytes(change.path)
    created: dict[PurePosixPath, FileIdentity] = {}
    for directory in batch.directories:
        entry = reader.resolve_physical(directory.path)
        if directory.action is DirectoryAction.CREATE:
            assert entry is not None
            assert entry.is_directory
            created[directory.path] = entry.identity
    for move in batch.relocations:
        if not move.changes_case_only:
            replacement = reader.resolve_physical(move.source)
            if replacement is not None and replacement.is_directory:
                created[move.source] = replacement.identity
        for member in move.members:
            reader.resolve_physical(move.map_path(member.path))
    revisions = reader.guards()
    created.update(_new_parents_in_moved_trees(validated.candidate, revisions))
    return validated.commit(
        batch.finalize_evidence(revisions, created=created, cleanup_warnings=())
    )


def _new_parents_in_moved_trees(
    candidate: CommitCandidate,
    revisions: LiveInventory,
) -> dict[PurePosixPath, FileIdentity]:
    """Include implicit directories in relocation evidence just as disk publication does."""
    return {
        parent: UNTRACKED
        for move in candidate.batch.relocations
        for change in candidate.batch.files
        if change.before is None
        for parent in change.path.parents
        if (
            parent.is_relative_to(move.destination)
            or parent.is_relative_to(move.source)
        )
        and revisions.get(parent) is None
    }


def commit(
    base: Snapshot, tx: PendingTransaction
) -> tuple[CommittedTransaction, Snapshot]:
    """Revalidate, commit, and publish a pending transaction on a Snapshot."""
    __tracebackhide__ = True
    return commit_validated(base, tx.revalidate(base))


def commit_validated(
    base: Snapshot, validated: ValidatedCommit
) -> tuple[CommittedTransaction, Snapshot]:
    """Publish the exact candidate already checked by a test or a counting reader."""
    __tracebackhide__ = True
    published = publish(base, validated.candidate)
    return commit_published(validated, published), published


def prepare_undo(
    tx: CommittedTransaction,
    live: Snapshot | FileSystem,
    *,
    later: Sequence[AppliedEdit] | None = (),
) -> ValidatedUndo:
    """Prepare an isolated undo with explicit later committed history (default empty)."""
    __tracebackhide__ = True
    return tx.prepare_undo(live, later_committed=later)


def move_file(source: PurePosixPath, destination: PurePosixPath) -> Move:
    return Move(
        source=path_to_vfs(source),
        destination=VfsDestination(path_to_vfs(destination)),
    )


def _apply_move(
    files: dict[PurePosixPath, bytes],
    directories: set[PurePosixPath],
    identities: dict[PurePosixPath, FileIdentity],
    move: FsMove,
) -> None:
    for member in move.members:
        old = member.path
        new = move.map_path(old)
        if old in identities:
            identities[new] = identities.pop(old)
        if not member.is_directory:
            files[new] = files.pop(old)
        elif old in directories:
            directories.remove(old)
            directories.add(new)


def _apply_file_change(
    files: dict[PurePosixPath, bytes],
    identities: dict[PurePosixPath, FileIdentity],
    change: FileChange,
    inodes: Iterator[int] | None,
) -> None:
    path = change.path
    assert files.get(path) == change.before
    if change.after is None:
        files.pop(path)
        identities.pop(path, None)
        return
    files[path] = change.after
    if inodes is not None:
        identities[path] = FileIdentity(device=1, inode=next(inodes))


def publish(
    base: Snapshot, changes: CommitCandidate, *, inodes: Iterator[int] | None = None
) -> Snapshot:
    """Simulate publication. Supply fresh inode numbers for atomic writes across edits."""
    __tracebackhide__ = True
    verify_physical_guards(FileSystem(base), changes.batch.guards, all_strict=True)
    files = dict(base.files)
    directories = set(base.directories)
    identities = dict(base.identities)
    for path in changes.batch.vacate:
        files.pop(path, None)
        directories.discard(path)
        identities.pop(path, None)
    for action in changes.batch.order:
        match action:
            case FsMove():
                _apply_move(files, directories, identities, action)
            case DirectoryChange(path=path, action=DirectoryAction.CREATE):
                directories.add(path)
            case DirectoryChange(path=path):
                directories.discard(path)
                identities.pop(path, None)
            case FileChange():
                _apply_file_change(files, identities, action, inodes)
    for path in sorted(changes.batch.cleanup, key=lambda p: -len(p.parts)):
        if not any(f.is_relative_to(path) for f in files) and not any(
            d.is_relative_to(path) and d != path for d in directories
        ):
            directories.discard(path)
            identities.pop(path, None)
    return Snapshot(
        files,
        frozenset(directories),
        identities,
        case_insensitive=base.case_insensitive,
    )
