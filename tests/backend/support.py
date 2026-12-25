"""Shared in-memory fixtures and publication helpers for rewrite tests."""

from collections.abc import Callable
from pathlib import Path

from mdrefit.domain.intents import Move, Update, UpdateContext, UpdateScope
from mdrefit.domain.paths import VfsDestination, VfsEntry, VfsPath, VfsPathPart
from mdrefit.engine import CommitCandidate, CommittedTransaction, PendingTransaction
from mdrefit.storage.batch import (
    UNTRACKED,
    DirectoryAction,
    FileGuard,
    FsEntry,
    PhysicalEvidence,
    finalize_batch_evidence,
)
from mdrefit.storage.filesystem import FileSystem, Snapshot, path_to_vfs, vfs_to_path
from mdrefit.storage.workspace import FileIdentity, FilePermissions, FileRevision


class CountingReader(FileSystem):
    """In-memory FileSystem spy counting directory listings and text reads."""

    def __init__(self, base: Snapshot) -> None:
        super().__init__(base)
        self.listed: list[Path] = []
        self.read: list[Path] = []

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
        self.listed.append(vfs_to_path(path))
        return super().list_children(
            path,
            include_ignored=include_ignored,
            include_ignored_glob=include_ignored_glob,
            exclude_globs=exclude_globs,
            on_skipped=on_skipped,
            on_excluded=on_excluded,
        )

    def list_physical_directory(self, path: Path) -> tuple[FsEntry, ...]:
        self.listed.append(path)
        return super().list_physical_directory(path)

    def read_physical_text(self, path: Path) -> str:
        self.read.append(path)
        return super().read_physical_text(path)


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
    __tracebackhide__ = True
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
    identities: dict[Path, FileIdentity],
    changes: CommitCandidate,
) -> None:
    for move in changes.batch.relocations:
        moved_files: dict[Path, bytes] = {}
        moved_file_ids: dict[Path, FileIdentity] = {}
        for member in move.members:
            if not member.is_directory:
                new = move.map_path(member.path)
                if member.path in files:
                    moved_files[new] = files.pop(member.path)
                if member.path in identities:
                    moved_file_ids[new] = identities.pop(member.path)
        files.update(moved_files)
        identities.update(moved_file_ids)
        moved_dirs: set[Path] = set()
        moved_dir_ids: dict[Path, FileIdentity] = {}
        for member in move.members:
            if member.is_directory:
                new = move.map_path(member.path)
                if member.path in directories:
                    directories.remove(member.path)
                    moved_dirs.add(new)
                if member.path in identities:
                    moved_dir_ids[new] = identities.pop(member.path)
        directories.update(moved_dirs)
        identities.update(moved_dir_ids)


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


def publish(base: Snapshot, changes: CommitCandidate) -> Snapshot:
    __tracebackhide__ = True
    files = dict(base.files)
    directories = set(base.directories)
    identities = dict(base.identities)
    for directory in changes.batch.directories:
        if directory.action is DirectoryAction.CREATE:
            directories.add(directory.path)
    _apply_relocations(files, directories, identities, changes)
    for change in changes.batch.files:
        assert files.get(change.path) == change.before
        if change.after is None:
            files.pop(change.path)
            identities.pop(change.path, None)
        else:
            files[change.path] = change.after
    _apply_directory_cleanup(files, directories, identities, changes)
    return Snapshot(files, frozenset(directories), identities)
