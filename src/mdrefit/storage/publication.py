"""Guarded forward physical batch publication delegating rollback to BatchCompensator."""

import stat
from pathlib import Path, PurePosixPath

from ..errors import (
    Reason,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from .batch import (
    DirectoryAction,
    DirectoryChange,
    FileBatch,
    FileChange,
    FsEntry,
    FsMove,
    PhysicalEvidence,
)
from .compensation import BatchCompensator
from .fs_staging import (
    cleanup_directories,
    verify_guards,
    verify_publication,
)
from .publication_session import PublicationSession
from .signals import check_cancellation, defer_sigint, is_compensable
from .workspace import (
    FileIdentity,
    FileRevision,
    read_current,
    resolve_rename_path,
)

__all__ = [
    "BatchPublisher",
    "publish_batch",
]


class BatchPublisher:
    """Execute one guarded FileBatch in safe order and compensate failures via BatchCompensator."""

    def __init__(self, root: Path, batch: FileBatch) -> None:
        """Keep original addresses for verifying writes inside relocated trees."""
        self.root = root
        self._batch = batch
        self._session = PublicationSession(root, batch.relocations)
        self._origin_map = {
            move.map_path(member.path): member.path
            for move in batch.relocations
            for member in move.members
        }
        self._before_revisions: dict[PurePosixPath, FileRevision | None] = {}
        self._published: dict[PurePosixPath, FsEntry | FileRevision | None] = {}

    def _resolve_before_revision(self, change: FileChange) -> FileRevision | None:
        """Load and validate the guarded pre-write FileRevision for change at its origin."""
        origin = self._origin_map.get(change.path, change.path)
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
        abs_origin = resolve_rename_path(self.root, origin)
        actual = read_current(self.root, abs_origin)
        if actual.raw != change.before:
            raise TransactionError(
                TransactionCode.FILE_CHANGED,
                f"'{origin.as_posix()}' bytes changed before publication.",
                reason=Reason.MODIFIED,
            )
        if isinstance(guard, FsEntry) and not guard.matches_observed(actual):
            raise TransactionError(
                TransactionCode.FILE_CHANGED,
                f"'{origin.as_posix()}' identity changed before publication.",
                reason=Reason.MODIFIED,
            )
        return actual

    def _execute(self) -> None:
        """Publish the same order that was validated during compilation."""
        self._vacate_replacements()
        for action in self._batch.order:
            match action:
                case FsMove():
                    self._relocate(action)
                case DirectoryChange(path=path, action=DirectoryAction.CREATE):
                    identity = self._session.create_directory(path)
                    self._published[path] = FsEntry(path, identity, True)
                case DirectoryChange(path=path):
                    origin = self._origin_map.get(path, path)
                    self._session.remove_directory(path, self._batch.guards.get(origin))
                    self._published[path] = None
                case FileChange():
                    self._publish_file(action)

    def run(self) -> PhysicalEvidence:
        """Execute the batch under SIGINT deferral and compensate on failure."""
        with defer_sigint():
            try:
                for change in self._batch.files:
                    self._before_revisions[change.path] = self._resolve_before_revision(
                        change
                    )
            except OSError as error:
                raise StorageError(
                    StorageErrorCode.IO_ERROR,
                    f"Cannot read publication inputs: {error}",
                ) from error
            try:
                self._execute()
                revisions = self._assemble_revisions()
                self._batch.verify_result(revisions)
            except BaseException as error:
                if not is_compensable(error):
                    raise
                BatchCompensator(self._session, self._batch.guards).compensate(error)
            extra = cleanup_directories(self.root, self._batch.cleanup)
            warnings = self._session.cleanup_warnings + extra
            return self._batch.finalize_evidence(
                revisions,
                created=self._session.snapshot_created_dirs(),
                cleanup_warnings=warnings,
            )

    def _publish_file(self, change: FileChange) -> None:
        path = change.path
        self._published[path] = self._session.publish_file(
            path,
            before=self._before_revisions[path],
            after_bytes=change.after,
            moved=any(
                path.is_relative_to(move.destination)
                for move in self._batch.relocations
            ),
        )

    def _vacate_replacements(self) -> None:
        """Undo only guarded replacement entries before restoring the archive."""
        for path in self._batch.vacate:
            guard = self._batch.guards[path]
            if isinstance(guard, FileRevision):
                self._session.publish_file(path, before=guard, after_bytes=None)
            else:
                self._session.remove_directory(path, guard)

    def _relocate(self, move: FsMove) -> None:
        self._session.set_failed_path(move.source)
        self._session.ensure_parents(resolve_rename_path(self.root, move.destination))
        self._session.perform_rename(
            move,
            failure_message=f"Relocation did not complete: '{move.source.as_posix()}'.",
            track_attempt=True,
        )

        # A writer may have changed a member during rename. Check every preimage
        # before the first rewrite in this tree, without reading untouched members.
        for member in move.members:
            path = move.map_path(member.path)
            before = self._before_revisions.get(path)
            if before is None:
                continue
            self._session.set_failed_path(path)
            self._before_revisions[path] = verify_publication(
                self.root,
                resolve_rename_path(self.root, path),
                before,
                f"Moved file '{path.as_posix()}' changed during relocation.",
            )

    def _assemble_revisions(self) -> dict[PurePosixPath, FsEntry | FileRevision | None]:
        """Complete the write ledger with verified entries carried by each rename."""
        for move in self._batch.relocations:
            if not move.changes_case_only:
                self._published.setdefault(move.source, None)
            for member in move.members:
                dest = move.map_path(member.path)
                if dest in self._published:
                    continue
                info = resolve_rename_path(self.root, dest).lstat()
                actual = FsEntry(
                    dest, FileIdentity.from_stat(info), stat.S_ISDIR(info.st_mode)
                )
                if not member.matches_observed(actual):
                    raise StorageError(
                        StorageErrorCode.INVALID_WORKSPACE,
                        f"Relocated entry changed: {dest}",
                    )
                self._published[dest] = actual
        return self._published


def publish_batch(root: Path, batch: FileBatch) -> PhysicalEvidence:
    """Verify guards, publish a physical FileBatch atomically, and compensate failures."""
    try:
        verify_guards(root, batch)
    except OSError as error:
        raise StorageError(
            StorageErrorCode.IO_ERROR, f"Cannot verify publication guards: {error}"
        ) from error
    if batch.is_empty():
        return PhysicalEvidence()
    check_cancellation()
    return BatchPublisher(root, batch).run()
