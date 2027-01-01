"""Reverse-order publication compensation, rollback verification, and EDIT_INCOMPLETE reporting."""

import logging
import stat
from pathlib import Path, PurePosixPath
from typing import Never

from ..errors import (
    CommitError,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
    storage_warning,
)
from .batch import FsEntry, FsMove, LiveInventory, RestoredPublicationError
from .fs_staging import remap_move_keys
from .publication_session import (
    CompletedDirCreate,
    CompletedDirRemove,
    CompletedFileWrite,
    CompletedStep,
    PublicationSession,
    RecoveryLog,
)
from .workspace import (
    FileIdentity,
    disk_spelling,
    lstat_rename_endpoint,
    matches_disk_casing,
    read_optional_current,
    resolve_rename_path,
)

__all__ = ["BatchCompensator"]

logger = logging.getLogger(__name__)


class BatchCompensator:
    """Reverse completed publication steps and report EDIT_INCOMPLETE on uncertainty."""

    def __init__(self, session: PublicationSession, guards: LiveInventory) -> None:
        """Use the same session that recorded the forward operations."""
        self._session = session
        self._guards = guards

    def _rollback_file(
        self,
        step: CompletedFileWrite,
        restored: RecoveryLog,
    ) -> None:
        """Reverse one completed file write, verifying file identity and updating move identity."""
        restored_rev = self._session.apply_file_transition(
            step.path,
            before=step.after,
            after_bytes=step.before.raw if step.before is not None else None,
            create_mode=step.before.mode if step.before is not None else None,
        )
        restored[step.path] = restored_rev
        if restored_rev is not None:
            self._session.refresh_restored_member(step.path, restored_rev.identity)

    def _rollback_relocation(
        self,
        step: FsMove,
        restored: RecoveryLog,
    ) -> None:
        """Reverse one completed os.rename after verifying current tree ownership."""
        inverse = step.inverse()
        self._session.cleanup_below(inverse.source)
        self._session.cleanup_below(inverse.destination)
        self._session.perform_rename(
            inverse,
            failure_message=f"Reverse relocation did not complete: '{inverse.source.as_posix()}'.",
        )
        # A rolled-back replacement is now covered by the original tree.
        remapped = remap_move_keys(
            {
                path: rev
                for path, rev in restored.items()
                if not path.is_relative_to(inverse.destination)
            },
            inverse,
        )
        restored.clear()
        restored.update(remapped)

    def _rollback_dir_create(self, step: CompletedDirCreate) -> None:
        """Remove an owned directory created during forward publication."""
        target = resolve_rename_path(self._session.root, step.path)
        info = target.lstat()
        if FileIdentity.from_stat(info) != step.identity:
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                f"Created directory '{step.path.as_posix()}' identity changed.",
            )
        self._session.cleanup_below(step.path)
        target.rmdir()

    def _rollback_dir_remove(self, step: CompletedDirRemove) -> FsEntry:
        """Recreate a directory removed during forward publication and refresh move identity."""
        target = resolve_rename_path(self._session.root, step.path)
        if target.exists():
            self._session.cleanup_below(disk_spelling(self._session.root, step.path))
        target.mkdir()
        identity = FileIdentity.from_stat(target.lstat())
        self._session.refresh_restored_member(step.path, identity)
        return FsEntry(step.path, identity, True)

    def _rollback_step(
        self,
        step: CompletedStep,
        restored: RecoveryLog,
    ) -> None:
        """Dispatch reverse compensation for one completed publication step."""
        match step:
            case CompletedFileWrite():
                self._rollback_file(step, restored)
            case FsMove():
                self._rollback_relocation(step, restored)
            case CompletedDirCreate():
                self._rollback_dir_create(step)
            case CompletedDirRemove():
                restored[step.path] = self._rollback_dir_remove(step)

    def _record_rollback_error(
        self,
        step: CompletedStep,
        error: Exception,
        uncertain: list[str],
        problems: list[str],
    ) -> bool:
        """Record uncertain POSIX paths and diagnostics from a failed compensation step."""
        added = (
            error.uncertain_paths
            if isinstance(error, TransactionError) and error.uncertain_paths
            else (
                (
                    step.destination.as_posix()
                    if isinstance(step, FsMove)
                    else step.path.as_posix()
                ),
            )
        )
        uncertain.extend(added)
        problems.append(str(error))
        return isinstance(step, CompletedFileWrite) and step.moved

    def _rollback_completed(
        self,
        restored: RecoveryLog,
        uncertain: list[str],
    ) -> list[str]:
        """Reverse all completed steps in exact reverse order, halting moves if moved writes fail."""
        problems: list[str] = []
        moved_failed = False
        for step in reversed(self._session.completed):
            if isinstance(step, FsMove) and moved_failed:
                uncertain.append(step.destination.as_posix())
                problems.append(
                    f"Blocked reverse move of '{step.destination.as_posix()}' after moved-file failure."
                )
                continue
            try:
                self._rollback_step(step, restored)
            except (OSError, StorageError, TransactionError) as error:
                if self._record_rollback_error(step, error, uncertain, problems):
                    moved_failed = True
        return problems

    def _replacement_gone(
        self, rel: PurePosixPath, target: Path, restored: RecoveryLog
    ) -> bool:
        """Only the verified original may be visible through a removed alias."""
        info = lstat_rename_endpoint(target)
        if info is None:
            return True
        actual = disk_spelling(self._session.root, rel)
        original = restored.get(actual, self._guards.get(actual))
        return (
            actual != rel
            and original is not None
            and FileIdentity.from_stat(info) == original.identity
        )

    def _verify_one_restored(
        self, rel: PurePosixPath, restored: RecoveryLog
    ) -> str | None:
        """Verify one rolled-back path against its expected revision or return a diagnostic."""
        expected = restored[rel]
        try:
            target = resolve_rename_path(self._session.root, rel)
            if expected is None:
                if self._replacement_gone(rel, target, restored):
                    return None
                return f"Recovery state changed at '{rel.as_posix()}'."
            if isinstance(expected, FsEntry):
                info = target.lstat()
                if (
                    stat.S_ISDIR(info.st_mode) != expected.is_directory
                    or FileIdentity.from_stat(info) != expected.identity
                    or not matches_disk_casing(self._session.root, target)
                ):
                    return f"Restored directory changed at '{rel.as_posix()}'."
                return None
            revision = read_optional_current(
                self._session.root, target, check_casing=True
            )
        except (OSError, StorageError) as error:
            return f"Could not verify recovery state at '{rel.as_posix()}': {error}"
        matched = revision is not None and revision.same_publication(expected)
        return None if matched else f"Recovery state changed at '{rel.as_posix()}'."

    def _verify_restored_entries(
        self,
        restored: RecoveryLog,
        uncertain: list[str],
    ) -> list[str]:
        """Check rolled-back entries against identities captured during restoration."""
        problems: list[str] = []
        for rel in restored:
            issue = self._verify_one_restored(rel, restored)
            if issue is not None:
                uncertain.append(rel.as_posix())
                problems.append(issue)
        return problems

    def _collect_initial_uncertainty(
        self,
        error: BaseException,
        failed: PurePosixPath | None,
        uncertain: list[str],
        problems: list[str],
    ) -> None:
        """Record EDIT_INCOMPLETE uncertainty from the triggering error without skipping safe rollbacks."""
        if (
            not isinstance(error, TransactionError)
            or error.code is not TransactionCode.EDIT_INCOMPLETE
        ):
            return
        initial = error.uncertain_paths or (
            (failed.as_posix(),) if failed is not None else ()
        )
        uncertain.extend(initial)
        problems.append(str(error))

    def _resolve_attempted_move_safely(
        self,
        failed: PurePosixPath | None,
        uncertain: list[str],
        problems: list[str],
    ) -> None:
        """Resolve any attempted move, recording rollback errors without skipping earlier rollbacks."""
        try:
            self._session.resolve_attempted_move()
        except (OSError, StorageError, TransactionError) as rollback_error:
            if failed is not None:
                uncertain.append(failed.as_posix())
            problems.append(str(rollback_error))

    def compensate(self, error: BaseException) -> Never:
        """Compensate completed steps in reverse order and raise CommitError or EDIT_INCOMPLETE."""
        failed = self._session.failed_path
        root_cause = (
            error.__cause__
            if isinstance(error, CommitError) and error.__cause__ is not None
            else error
        )
        uncertain: list[str] = []
        problems: list[str] = []
        self._collect_initial_uncertainty(error, failed, uncertain, problems)
        self._resolve_attempted_move_safely(failed, uncertain, problems)
        if (
            not problems
            and not self._session.completed
            and isinstance(error, TransactionError)
            and error.code is TransactionCode.FILE_CHANGED
        ):
            for warning in self._session.cleanup_tracked_dirs():
                storage_warning(
                    logger, f"Cleanup warning after aborted publication: {warning}"
                )
            raise error
        restored = self._session.begin_rollback()
        problems.extend(self._rollback_completed(restored, uncertain))
        problems.extend(self._verify_restored_entries(restored, uncertain))
        if problems:
            self._raise_edit_incomplete(uncertain, problems, root_cause)
        dir_warnings = self._session.cleanup_tracked_dirs()
        all_warnings = self._session.cleanup_warnings + dir_warnings
        failed_posix = failed.as_posix() if failed is not None else None
        label = failed_posix if failed_posix is not None else "batch"
        message = f"Writing '{label}' failed; verified rollback."
        entries = {
            path: FsEntry(path, entry.identity, isinstance(entry, FsEntry))
            for path, entry in restored.items()
            if entry is not None
            and (before := self._guards.get(path)) is not None
            and entry.identity != before.identity
        }
        if entries:
            raise RestoredPublicationError(
                message,
                path=failed_posix,
                cleanup_warnings=all_warnings,
                entries=entries,
            ) from root_cause
        raise CommitError(
            message,
            path=failed_posix,
            cleanup_warnings=all_warnings,
        ) from root_cause

    def _raise_edit_incomplete(
        self,
        uncertain: list[str],
        problems: list[str],
        cause: BaseException,
    ) -> Never:
        """Raise EDIT_INCOMPLETE naming every unique uncertain workspace-relative POSIX path."""
        unique = tuple(dict.fromkeys(uncertain))
        detail = "; ".join(problems)
        raise TransactionError.incomplete(
            f"Publication or recovery could not be verified. {detail}",
            uncertain_paths=unique,
        ) from cause
