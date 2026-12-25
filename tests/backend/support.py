"""Shared in-memory fixtures and publication helpers for rewrite tests."""

from pathlib import Path

from mdrefit.domain.intents import Move, Update, UpdateContext, UpdateScope
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.engine import CommitCandidate, CommittedTransaction, PendingTransaction
from mdrefit.storage.batch import (
    UNTRACKED,
    DirectoryAction,
    FileGuard,
    FsEntry,
    PhysicalEvidence,
    finalize_batch_evidence,
)
from mdrefit.storage.filesystem import Snapshot, path_to_vfs
from mdrefit.storage.workspace import FileIdentity, FilePermissions, FileRevision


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


def snapshot_evidence(base: Snapshot, candidate: CommitCandidate) -> PhysicalEvidence:
    """Build finalized PhysicalEvidence for an in-memory Snapshot publication."""
    revisions: dict[Path, FsEntry | FileRevision | FileGuard | None] = {}
    for change in candidate.batch.files:
        if change.after is None:
            revisions[change.path] = None
        else:
            identity = base.identities.get(change.path, UNTRACKED)
            revisions[change.path] = FileRevision(
                identity=identity,
                raw=change.after,
                mode=FilePermissions(0o644),
                mtime_ns=0,
                ctime_ns=0,
            )
    created: dict[Path, FileIdentity] = {}
    for directory in candidate.batch.directories:
        if directory.action is DirectoryAction.CREATE:
            identity = base.identities.get(directory.path, UNTRACKED)
            revisions[directory.path] = FsEntry(
                path=directory.path, identity=identity, is_directory=True
            )
            created[directory.path] = identity
        else:
            revisions[directory.path] = None
    for move in candidate.batch.relocations:
        if move.source != move.destination:
            revisions[move.source] = None
        for member in move.members:
            dest = move.map_path(member.path)
            if dest not in revisions:
                revisions[dest] = FsEntry(
                    path=dest,
                    identity=member.identity,
                    is_directory=member.is_directory,
                )
    return finalize_batch_evidence(
        candidate.batch,
        revisions,
        created=created,
        cleanup_warnings=(),
    )


def commit(
    base: Snapshot, tx: PendingTransaction
) -> tuple[CommittedTransaction, Snapshot]:
    """Revalidate, commit, and publish a pending transaction on a Snapshot."""
    validated = tx.revalidate(base)
    evidence = snapshot_evidence(base, validated.candidate)
    return validated.commit(evidence), publish(base, validated.candidate)


def move_file(source: Path, destination: Path) -> Move:
    return Move(
        source=path_to_vfs(source),
        destination=VfsDestination(path_to_vfs(destination)),
    )


def _apply_relocations(
    files: dict[Path, bytes],
    directories: set[Path],
    changes: CommitCandidate,
) -> None:
    for move in changes.batch.relocations:
        for member in move.members:
            if not member.is_directory:
                new = move.map_path(member.path)
                if member.path in files:
                    files[new] = files.pop(member.path)
        for member in move.members:
            if member.is_directory:
                new = move.map_path(member.path)
                if member.path in directories:
                    directories.remove(member.path)
                    directories.add(new)


def _apply_directory_cleanup(
    files: dict[Path, bytes],
    directories: set[Path],
    changes: CommitCandidate,
) -> None:
    for directory in changes.batch.directories:
        if directory.action is DirectoryAction.REMOVE:
            directories.discard(directory.path)
    for path in sorted(changes.batch.cleanup, key=lambda p: -len(p.parts)):
        if not any(f.is_relative_to(path) for f in files) and not any(
            d.is_relative_to(path) and d != path for d in directories
        ):
            directories.discard(path)


def publish(base: Snapshot, changes: CommitCandidate) -> Snapshot:
    files = dict(base.files)
    directories = set(base.directories)
    for directory in changes.batch.directories:
        if directory.action is DirectoryAction.CREATE:
            directories.add(directory.path)
    _apply_relocations(files, directories, changes)
    for change in changes.batch.files:
        assert files.get(change.path) == change.before
        if change.after is None:
            files.pop(change.path)
        else:
            files[change.path] = change.after
    _apply_directory_cleanup(files, directories, changes)
    return Snapshot(files, frozenset(directories))
