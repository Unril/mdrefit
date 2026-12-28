"""Shared in-memory fixtures and publication helpers for rewrite tests."""

from pathlib import Path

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
    is_hunk_group,
)
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.engine import (
    CommitCandidate,
    CommittedTransaction,
    PendingTransaction,
    ValidatedCommit,
)
from mdrefit.query import VfsQuery
from mdrefit.storage.batch import (
    UNTRACKED,
    DirectoryAction,
    DirectoryChange,
    FileChange,
    LiveInventory,
)
from mdrefit.storage.filesystem import (
    FileSystem,
    Snapshot,
    path_to_vfs,
    verify_physical_guards,
)
from mdrefit.storage.publication import publication_phases
from mdrefit.storage.workspace import FileIdentity


def _steps(
    operations: tuple[Operation, ...],
    repair_links: bool,
    include_ignored_glob: str | None,
) -> tuple[Step, ...]:
    grouped = (operations,) if is_hunk_group(operations) else operations
    return tuple(
        Step(
            operation=op,
            repair_links=repair_links,
            include_ignored_glob=include_ignored_glob,
        )
        for op in grouped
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
        select=select,
        patch=patch,
        max_lines=max_lines,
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
    """In-memory FileSystem spy counting directory listings and text reads."""

    def __init__(self, base: Snapshot) -> None:
        super().__init__(base)
        self.listed: list[Path] = []
        self.read: list[Path] = []

    def raw_direct_children(self, path: Path) -> list[Path]:
        self.listed.append(path)
        return super().raw_direct_children(path)

    def read_physical_text(self, path: Path) -> str:
        self.read.append(path)
        return super().read_physical_text(path)


def guide_snapshot(text: str) -> Snapshot:
    """Create a fresh, UTF-8 guide.md workspace for update scenarios."""
    return Snapshot({Path("guide.md"): text.encode()})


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
    created: dict[Path, FileIdentity] = {}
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
) -> dict[Path, FileIdentity]:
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


def move_file(source: Path, destination: Path) -> Move:
    return Move(
        source=path_to_vfs(source),
        destination=VfsDestination(path_to_vfs(destination)),
    )


def _apply_relocations(
    files: dict[Path, bytes],
    directories: set[Path],
    identities: dict[Path, FileIdentity],
    changes: CommitCandidate,
) -> None:
    for move in changes.batch.relocations:
        moved_files: dict[Path, bytes] = {}
        moved_dirs: set[Path] = set()
        moved_ids: dict[Path, FileIdentity] = {}
        for member in move.members:
            old = member.path
            new = move.map_path(old)
            if old in identities:
                moved_ids[new] = identities.pop(old)
            if member.is_directory:
                if old in directories:
                    directories.remove(old)
                    moved_dirs.add(new)
            elif old in files:
                moved_files[new] = files.pop(old)
        files.update(moved_files)
        directories.update(moved_dirs)
        identities.update(moved_ids)


def _apply_directory_cleanup(
    files: dict[Path, bytes],
    directories: set[Path],
    identities: dict[Path, FileIdentity],
    changes: CommitCandidate,
) -> None:
    for directory in changes.batch.directories:
        if directory.action is DirectoryAction.REMOVE:
            directories.discard(directory.path)
            identities.pop(directory.path, None)
    for path in sorted(changes.batch.cleanup, key=lambda p: -len(p.parts)):
        if not any(f.is_relative_to(path) for f in files) and not any(
            d.is_relative_to(path) and d != path for d in directories
        ):
            directories.discard(path)
            identities.pop(path, None)


def _apply_writes(
    files: dict[Path, bytes],
    directories: set[Path],
    identities: dict[Path, FileIdentity],
    directory_changes: tuple[DirectoryChange, ...],
    file_changes: tuple[FileChange, ...],
) -> None:
    for directory in directory_changes:
        if directory.action is DirectoryAction.CREATE:
            directories.add(directory.path)
    for change in file_changes:
        assert files.get(change.path) == change.before
        if change.after is None:
            files.pop(change.path)
            identities.pop(change.path, None)
        else:
            files[change.path] = change.after


def publish(base: Snapshot, changes: CommitCandidate) -> Snapshot:
    __tracebackhide__ = True
    verify_physical_guards(FileSystem(base), changes.batch.guards, all_strict=True)
    files = dict(base.files)
    directories = set(base.directories)
    identities = dict(base.identities)
    phases = publication_phases(changes.batch)
    _apply_writes(files, directories, identities, phases.early_dirs, phases.early_files)
    for path in changes.batch.vacate:
        files.pop(path, None)
        directories.discard(path)
        identities.pop(path, None)
    _apply_relocations(files, directories, identities, changes)
    _apply_writes(files, directories, identities, phases.late_dirs, phases.late_files)
    _apply_directory_cleanup(files, directories, identities, changes)
    return Snapshot(files, frozenset(directories), identities)
