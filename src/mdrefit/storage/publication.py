"""Guarded forward physical batch publication delegating rollback to BatchCompensator."""

import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from more_itertools import partition

from ..errors import (
    Reason,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from .batch import (
    UNTRACKED,
    DirectoryAction,
    DirectoryChange,
    FileBatch,
    FileChange,
    FsEntry,
    FsMove,
    PhysicalEvidence,
    finalize_batch_evidence,
    verify_batch_result,
)
from .compensation import (
    BatchCompensator,
)
from .fs_staging import (
    cleanup_directories,
    create_directory,
    defer_sigint,
    order_unmoved_files,
    verify_guards,
    verify_publication,
)
from .locks import check_cancellation, is_compensable
from .publication_session import (
    CompletedDirCreate,
    CompletedDirRemove,
    PublicationSession,
)
from .workspace import (
    FileIdentity,
    FileRevision,
    read_current,
    resolve_rename_path,
)

__all__ = [
    "BatchPublisher",
    "publication_phases",
    "publish_batch",
]


@dataclass(frozen=True, slots=True, kw_only=True)
class PublicationPhases:
    """Ordered writes either side of the batch's disjoint physical renames."""

    early_files: tuple[FileChange, ...]
    late_files: tuple[FileChange, ...]
    early_dirs: tuple[DirectoryChange, ...]
    late_dirs: tuple[DirectoryChange, ...]


def publication_phases(batch: FileBatch) -> PublicationPhases:
    """Wait for incoming trees and vacated names before writing their descendants."""
    endpoints = {
        path.parts
        for move in batch.relocations
        for path in (move.source, move.destination)
    }

    def late(change: FileChange | DirectoryChange) -> bool:
        return change.path.parts in endpoints or any(
            parent.parts in endpoints for parent in change.path.parents
        )

    early, late_files = partition(late, batch.files)
    early_dirs, late_dirs = partition(late, batch.directories)
    return PublicationPhases(
        early_files=order_unmoved_files(tuple(early), batch.dependencies),
        late_files=order_unmoved_files(tuple(late_files), batch.dependencies),
        early_dirs=tuple(early_dirs),
        late_dirs=tuple(late_dirs),
    )


class BatchPublisher:
    """Execute one guarded FileBatch in safe order and compensate failures via BatchCompensator."""

    def __init__(self, root: Path, batch: FileBatch) -> None:
        """Prepare origin maps, dependency lookups, and mutable publication ledgers."""
        self.root = root
        self._batch = batch
        self._session = PublicationSession(root, batch.relocations)
        self._origin_map = {
            move.map_path(member.path).parts: member.path
            for move in batch.relocations
            for member in move.members
        }
        self._before_revisions: dict[tuple[str, ...], FileRevision | None] = {}
        self._published_files: dict[tuple[str, ...], FileRevision | None] = {}
        self._created_dirs: dict[tuple[str, ...], FileIdentity] = {}

    def _resolve_before_revision(self, change: FileChange) -> FileRevision | None:
        """Load and validate the guarded pre-write FileRevision for change at its origin."""
        origin = self._origin_map.get(change.path.parts, change.path)
        guard = self._batch.guards.get(origin)
        if change.before is None:
            return None
        if isinstance(guard, FileRevision):
            if guard.raw != change.before:
                raise TransactionError(
                    TransactionCode.FILE_CHANGED,
                    f"'{origin.as_posix()}' guard bytes differ from batch.",
                    reason=Reason.MODIFIED,
                )
            return guard
        abs_origin = resolve_rename_path(self.root, str(origin))
        actual = read_current(self.root, abs_origin)
        if actual.raw != change.before:
            raise TransactionError(
                TransactionCode.FILE_CHANGED,
                f"'{origin.as_posix()}' bytes changed before publication.",
                reason=Reason.MODIFIED,
            )
        if isinstance(guard, FsEntry) and (
            guard.is_directory
            or (guard.identity != UNTRACKED and actual.identity != guard.identity)
        ):
            raise TransactionError(
                TransactionCode.FILE_CHANGED,
                f"'{origin.as_posix()}' identity changed before publication.",
                reason=Reason.MODIFIED,
            )
        return actual

    def run(self) -> PhysicalEvidence:
        """Execute all batch phases under SIGINT deferral and compensate on failure."""
        with defer_sigint():
            for change in self._batch.files:
                self._before_revisions[change.path.parts] = (
                    self._resolve_before_revision(change)
                )
            phases = publication_phases(self._batch)
            try:
                self._create_directories(phases.early_dirs)
                for change in phases.early_files:
                    self._execute_file_change(change, moved=False)
                self._vacate_replacements()
                self._relocate_all()
                self._create_directories(phases.late_dirs)
                self._refresh_moved_revisions(phases.late_files)
                for change in phases.late_files:
                    self._execute_file_change(change, moved=True)
                self._remove_directories()
                revisions = self._assemble_revisions()
                verify_batch_result(self._batch, revisions)
            except BaseException as error:
                if not is_compensable(error):
                    raise
                BatchCompensator(self._session, self._batch).compensate(error)
            extra = cleanup_directories(self.root, self._batch.cleanup)
            warnings = tuple(self._session.cleanup_warnings) + extra
            return finalize_batch_evidence(
                self._batch,
                revisions,
                created=self._session.tracker.snapshot(),
                cleanup_warnings=warnings,
            )

    def _create_directories(self, directories: Iterable[DirectoryChange]) -> None:
        """Create explicit DirectoryChange additions shallowest-first."""
        creations = sorted(
            (d for d in directories if d.action is DirectoryAction.CREATE),
            key=lambda item: (len(item.path.parts), item.path.as_posix()),
        )
        for directory in creations:
            self._session.failed_path = directory.path
            target = resolve_rename_path(self.root, str(directory.path))
            if target.exists():
                raise TransactionError(
                    TransactionCode.FILE_CHANGED,
                    f"Directory '{directory.path.as_posix()}' already exists.",
                    reason=Reason.OCCUPIED,
                )
            self._session.tracker.ensure_parents(self.root, target)
            identity = create_directory(target, directory.path)
            self._session.completed.append(CompletedDirCreate(directory.path, identity))
            self._created_dirs[directory.path.parts] = identity

    def _execute_file_change(
        self,
        change: FileChange,
        *,
        moved: bool,
    ) -> None:
        """Run create, replace, or delete for one FileChange."""
        self._published_files[change.path.parts] = self._session.publish_file(
            change.path,
            before=self._before_revisions[change.path.parts],
            after_bytes=change.after,
            moved=moved,
        )

    def _vacate_replacements(self) -> None:
        """Undo only guarded replacement entries before restoring the archive."""
        for path in self._batch.vacate:
            guard = self._batch.guards[path]
            if isinstance(guard, FileRevision):
                self._session.publish_file(path, before=guard, after_bytes=None)
            else:
                self._remove_directory(path, guard)

    def _relocate_all(self) -> None:
        """Execute each physical FsMove after creating missing parents and verifying ownership."""
        for move in self._batch.relocations:
            if move.source.parts == move.destination.parts:
                continue
            self._session.failed_path = move.source
            dst_abs = resolve_rename_path(self.root, str(move.destination))
            self._session.tracker.ensure_parents(self.root, dst_abs)
            self._session.perform_rename(
                move,
                failure_message=f"Relocation did not complete: '{move.source.as_posix()}'.",
                track_attempt=True,
            )

    def _refresh_moved_revisions(self, moved: tuple[FileChange, ...]) -> None:
        """Re-read moved files after os.rename to refresh timestamps while verifying identity/bytes."""
        for change in moved:
            self._session.failed_path = change.path
            prior = self._before_revisions[change.path.parts]
            if prior is None:
                continue
            target = resolve_rename_path(self.root, str(change.path))
            self._before_revisions[change.path.parts] = verify_publication(
                self.root,
                target,
                prior,
                f"Moved file '{change.path.as_posix()}' changed during relocation.",
            )

    def _remove_directories(self) -> None:
        """Remove explicit DirectoryChange deletions deepest-first after verifying identity."""
        removals = sorted(
            (d for d in self._batch.directories if d.action is DirectoryAction.REMOVE),
            key=lambda item: (-len(item.path.parts), item.path.as_posix()),
        )
        for directory in removals:
            origin = self._origin_map.get(directory.path.parts, directory.path)
            self._remove_directory(directory.path, self._batch.guards.get(origin))

    def _remove_directory(
        self, path: Path, guard: FsEntry | FileRevision | None
    ) -> None:
        """Only remove an empty directory that still has its guarded identity."""
        self._session.failed_path = path
        target = resolve_rename_path(self.root, str(path))
        info = target.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                f"Not a directory: {path}",
            )
        identity = FileIdentity.from_stat(info)
        if (
            isinstance(guard, FsEntry)
            and guard.identity != UNTRACKED
            and identity != guard.identity
        ):
            raise TransactionError(
                TransactionCode.FILE_CHANGED,
                f"Directory '{path.as_posix()}' changed before removal.",
                reason=Reason.MODIFIED,
            )
        target.rmdir()
        self._session.completed.append(CompletedDirRemove(path))
        try:
            target.lstat()
        except FileNotFoundError:
            return
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            f"Removed directory persisted: {path}",
        )

    def _assemble_relocation_revisions(
        self,
        move: FsMove,
        written_parts: set[tuple[str, ...]],
        revisions: dict[Path, FsEntry | FileRevision | None],
    ) -> None:
        """Record verified source absence and member entries for one FsMove."""
        if not move.changes_case_only and move.source not in revisions:
            revisions[move.source] = None
        for member in move.members:
            dest = move.map_path(member.path)
            if dest.parts in written_parts:
                continue
            target = resolve_rename_path(self.root, str(dest))
            info = target.lstat()
            actual_id = FileIdentity.from_stat(info)
            is_dir = stat.S_ISDIR(info.st_mode)
            if is_dir != member.is_directory or (
                member.identity != UNTRACKED and actual_id != member.identity
            ):
                raise StorageError(
                    StorageErrorCode.INVALID_WORKSPACE,
                    f"Relocated entry changed: {dest}",
                )
            revisions[dest] = FsEntry(dest, actual_id, is_dir)

    def _assemble_revisions(self) -> dict[Path, FsEntry | FileRevision | None]:
        """Build the publication observations required by FileBatch.verify_result."""
        revisions: dict[Path, FsEntry | FileRevision | None] = {}
        written_parts = self._batch.written_parts()
        for change in self._batch.files:
            revisions[change.path] = self._published_files[change.path.parts]
        for directory in self._batch.directories:
            revisions[directory.path] = (
                FsEntry(directory.path, self._created_dirs[directory.path.parts], True)
                if directory.action is DirectoryAction.CREATE
                else None
            )
        for move in self._batch.relocations:
            self._assemble_relocation_revisions(move, written_parts, revisions)
        return revisions


def publish_batch(root: Path, batch: FileBatch) -> PhysicalEvidence:
    """Verify guards, publish a physical FileBatch atomically, and compensate failures."""
    verify_guards(root, batch)
    if batch.is_empty():
        return PhysicalEvidence()
    check_cancellation()
    return BatchPublisher(root, batch).run()
