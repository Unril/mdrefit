"""Reverse-order publication compensation, rollback verification, and EDIT_INCOMPLETE reporting."""

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Never

from more_itertools import unique_everseen

from ..errors import (
    CommitError,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from .batch import FileBatch, FsEntry, FsMove, PhysicalEvidence
from .fs_staging import cleanup_directories, remap_move_keys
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
    FileRevision,
    read_optional_current,
    resolve_rename_path,
)


class RestoredPublicationError(CommitError):
    """Verified rollback recreated guarded entries with fresh physical identities."""

    def __init__(
        self,
        message: str,
        *,
        path: str | None,
        cleanup_warnings: tuple[str, ...],
        entries: Mapping[tuple[str, ...], FsEntry],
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


class BatchCompensator:
    """Reverse completed publication steps and report EDIT_INCOMPLETE on uncertainty."""

    def __init__(self, session: PublicationSession, batch: FileBatch) -> None:
        """Use the same session that recorded the forward operations."""
        self._session = session
        self._batch = batch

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
        restored[step.path.parts] = restored_rev
        if restored_rev is not None:
            self._session.refresh_restored_member(
                step.path.parts, restored_rev.identity
            )

    def _cleanup_below(self, parent: Path) -> None:
        session = self._session
        session.cleanup_warnings.extend(
            session.tracker.cleanup_below(session.root, parent)
        )

    def _rollback_relocation(
        self,
        step: FsMove,
        restored: RecoveryLog,
    ) -> None:
        """Reverse one completed os.rename after verifying current tree ownership."""
        inverse = step.inverse()
        self._cleanup_below(inverse.source)
        self._cleanup_below(inverse.destination)
        self._session.perform_rename(
            inverse,
            failure_message=f"Reverse relocation did not complete: '{inverse.source.as_posix()}'.",
        )
        # A rolled-back replacement is now covered by the original tree.
        remapped = remap_move_keys(
            {
                parts: rev
                for parts, rev in restored.items()
                if parts[: len(inverse.destination.parts)] != inverse.destination.parts
            },
            inverse,
        )
        restored.clear()
        restored.update(remapped)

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
                target = resolve_rename_path(self._session.root, str(step.path))
                info = target.lstat()
                if FileIdentity.from_stat(info) != step.identity:
                    raise StorageError(
                        StorageErrorCode.INVALID_WORKSPACE,
                        f"Created directory '{step.path.as_posix()}' identity changed.",
                    )
                self._cleanup_below(step.path)
                target.rmdir()
            case CompletedDirRemove():
                target = resolve_rename_path(self._session.root, str(step.path))
                target.mkdir()
                identity = FileIdentity.from_stat(target.lstat())
                self._session.refresh_restored_member(step.path.parts, identity)
                restored[step.path.parts] = FsEntry(step.path, identity, True)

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

    def _verify_one_restored(
        self, rel: Path, expected: FileRevision | FsEntry | None
    ) -> str | None:
        """Verify one rolled-back path against its expected revision or return a diagnostic."""
        try:
            target = resolve_rename_path(self._session.root, str(rel))
            if isinstance(expected, FsEntry):
                if FileIdentity.from_stat(target.lstat()) != expected.identity:
                    return f"Restored directory changed at '{rel.as_posix()}'."
                return None
            actual = read_optional_current(
                self._session.root, target, check_casing=expected is not None
            )
        except (OSError, StorageError) as error:
            return f"Could not verify recovery state at '{rel.as_posix()}': {error}"
        matched = (
            actual is None
            if expected is None
            else actual is not None and actual.same_publication(expected)
        )
        return None if matched else f"Recovery state changed at '{rel.as_posix()}'."

    def _verify_restored_entries(
        self,
        restored: RecoveryLog,
        uncertain: list[str],
    ) -> list[str]:
        """Check rolled-back entries against identities captured during restoration."""
        problems: list[str] = []
        for parts, expected in restored.items():
            rel = Path(*parts)
            issue = self._verify_one_restored(rel, expected)
            if issue is not None:
                uncertain.append(rel.as_posix())
                problems.append(issue)
        return problems

    def _collect_initial_uncertainty(
        self,
        error: BaseException,
        failed: Path | None,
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
        failed: Path | None,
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
            cleanup_directories(self._session.root, self._session.tracker.snapshot())
            raise error
        restored = self._session.begin_rollback()
        problems.extend(self._rollback_completed(restored, uncertain))
        problems.extend(self._verify_restored_entries(restored, uncertain))
        if problems:
            self._raise_edit_incomplete(uncertain, problems, root_cause)
        dir_warnings = cleanup_directories(
            self._session.root, self._session.tracker.snapshot()
        )
        all_warnings = tuple(self._session.cleanup_warnings) + dir_warnings
        failed_posix = failed.as_posix() if failed is not None else None
        label = failed_posix if failed_posix is not None else "batch"
        message = f"Writing '{label}' failed; verified rollback."
        entries = {
            parts: FsEntry(Path(*parts), entry.identity, isinstance(entry, FsEntry))
            for parts, entry in restored.items()
            if entry is not None
            and (before := self._batch.guards.get(Path(*parts))) is not None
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
        unique = tuple(unique_everseen(uncertain))
        detail = "; ".join(problems)
        raise TransactionError.incomplete(
            f"publication or recovery could not be verified. {detail}",
            uncertain_paths=unique,
        ) from cause
