"""Reverse-order publication compensation, rollback verification, and MANUAL_RECOVERY reporting."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Never, Protocol

from more_itertools import unique_everseen

from ..errors import (
    CommitError,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from .batch import FsMove
from .fs_staging import DirectoryTracker, cleanup_directories, remap_move_keys
from .workspace import (
    FileIdentity,
    FilePermissions,
    FileRevision,
    read_optional_current,
    resolve_rename_path,
)

__all__ = [
    "BatchCompensator",
    "CompensationHost",
    "CompletedDirCreate",
    "CompletedDirRemove",
    "CompletedFileWrite",
    "CompletedRelocation",
    "CompletedStep",
]


@dataclass(frozen=True, slots=True)
class CompletedFileWrite:
    """Record a completed file mutation for reverse-order compensation."""

    path: Path
    before: FileRevision | None
    after: FileRevision | None
    moved: bool = False


@dataclass(frozen=True, slots=True)
class CompletedRelocation:
    """Record a completed physical rename for reverse-order compensation."""

    move: FsMove


@dataclass(frozen=True, slots=True)
class CompletedDirCreate:
    """Record an explicitly created directory for reverse-order compensation."""

    path: Path
    identity: FileIdentity


@dataclass(frozen=True, slots=True)
class CompletedDirRemove:
    """Record an explicitly removed directory for reverse-order compensation."""

    path: Path
    identity: FileIdentity


type CompletedStep = (
    CompletedFileWrite | CompletedRelocation | CompletedDirCreate | CompletedDirRemove
)


class CompensationHost(Protocol):
    """Contract exposing BatchPublisher state and file primitives to BatchCompensator."""

    root: Path
    completed: list[CompletedStep]
    failed_path: Path | None
    attempted_move: FsMove | None
    move_identities: dict[tuple[str, ...], tuple[FileIdentity, bool]]
    recovered_files: dict[tuple[str, ...], FileRevision | None]
    cleanup_warnings: list[str]
    tracker: DirectoryTracker

    def apply_file_transition(
        self,
        rel: Path,
        *,
        before: FileRevision | None,
        after_bytes: bytes | None,
        create_mode: FilePermissions | None,
        recovered_out: dict[tuple[str, ...], FileRevision | None] | None = None,
    ) -> FileRevision | None:
        """Run create, replace, or unlink for one file transition."""
        ...

    def verify_move_ready(self, move: FsMove) -> None:
        """Confirm source subtree membership and destination vacancy before os.rename."""
        ...

    def move_completed(self, move: FsMove) -> bool:
        """Distinguish a completed rename from an unchanged source or lost ownership."""
        ...

    def perform_rename(
        self,
        move: FsMove,
        *,
        failure_message: str,
        track_attempt: bool = False,
    ) -> None:
        """Execute a verified os.rename and remap tracked move identities."""
        ...


class BatchCompensator:
    """Reverse completed publication steps and report MANUAL_RECOVERY on uncertainty."""

    def __init__(self, host: CompensationHost) -> None:
        """Bind the compensator to its owning publisher host."""
        self._host = host

    def _resolve_attempted_move(self) -> None:
        """Detect if an interrupted os.rename completed on disk before failing."""
        move = self._host.attempted_move
        self._host.attempted_move = None
        if move is None:
            return
        if move.source.parts not in self._host.move_identities:
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                f"Missing expected identity for attempted relocation: '{move.source.as_posix()}'.",
            )
        if self._host.move_completed(move):
            self._host.move_identities = remap_move_keys(
                self._host.move_identities, move
            )
            self._host.completed.append(CompletedRelocation(move))

    def _rollback_file(
        self,
        step: CompletedFileWrite,
        restored: dict[tuple[str, ...], FileRevision | None],
    ) -> None:
        """Reverse one completed file write, verifying file identity and updating move identity."""
        restored_rev = self._host.apply_file_transition(
            step.path,
            before=step.after,
            after_bytes=step.before.raw if step.before is not None else None,
            create_mode=step.before.mode if step.before is not None else None,
        )
        restored[step.path.parts] = restored_rev
        if step.moved and restored_rev is not None:
            self._host.move_identities[step.path.parts] = (restored_rev.identity, False)

    def _rollback_relocation(
        self,
        step: CompletedRelocation,
        restored: dict[tuple[str, ...], FileRevision | None],
    ) -> None:
        """Reverse one completed os.rename after verifying current tree ownership."""
        inverse = step.move.inverse()
        self._host.verify_move_ready(inverse)
        self._host.perform_rename(
            inverse,
            failure_message=f"Reverse relocation did not complete: '{inverse.source.as_posix()}'.",
        )
        remapped = remap_move_keys(restored, inverse)
        restored.clear()
        restored.update(remapped)

    def _rollback_step(
        self,
        step: CompletedStep,
        restored: dict[tuple[str, ...], FileRevision | None],
    ) -> None:
        """Dispatch reverse compensation for one completed publication step."""
        match step:
            case CompletedFileWrite():
                self._rollback_file(step, restored)
            case CompletedRelocation():
                self._rollback_relocation(step, restored)
            case CompletedDirCreate():
                target = resolve_rename_path(self._host.root, str(step.path))
                info = target.lstat()
                if FileIdentity.from_stat(info) != step.identity:
                    raise StorageError(
                        StorageErrorCode.INVALID_WORKSPACE,
                        f"Created directory '{step.path.as_posix()}' identity changed.",
                    )
                target.rmdir()
            case CompletedDirRemove():
                target = resolve_rename_path(self._host.root, str(step.path))
                target.mkdir()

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
                    step.move.destination.as_posix()
                    if isinstance(step, CompletedRelocation)
                    else step.path.as_posix()
                ),
            )
        )
        uncertain.extend(added)
        problems.append(str(error))
        return isinstance(step, CompletedFileWrite) and step.moved

    def _rollback_completed(
        self,
        restored: dict[tuple[str, ...], FileRevision | None],
        uncertain: list[str],
    ) -> list[str]:
        """Reverse all completed steps in exact reverse order, halting moves if moved writes fail."""
        problems: list[str] = []
        moved_failed = False
        for step in reversed(self._host.completed):
            if isinstance(step, CompletedRelocation) and moved_failed:
                uncertain.append(step.move.destination.as_posix())
                problems.append(
                    f"Blocked reverse move of '{step.move.destination.as_posix()}' after moved-file failure."
                )
                continue
            try:
                self._rollback_step(step, restored)
            except (OSError, StorageError, TransactionError) as error:
                if self._record_rollback_error(step, error, uncertain, problems):
                    moved_failed = True
        return problems

    def _verify_one_restored(
        self, rel: Path, expected: FileRevision | None
    ) -> str | None:
        """Verify one rolled-back path against its expected revision or return a diagnostic."""
        try:
            target = resolve_rename_path(self._host.root, str(rel))
            actual = read_optional_current(
                self._host.root, target, check_casing=expected is not None
            )
        except (OSError, StorageError) as error:
            return f"Could not verify recovery state at '{rel.as_posix()}': {error}"
        matched = (
            actual is None
            if expected is None
            else actual is not None and actual.same_publication(expected)
        )
        return None if matched else f"Recovery state changed at '{rel.as_posix()}'."

    def _verify_restored_files(
        self,
        restored: Mapping[tuple[str, ...], FileRevision | None],
        uncertain: list[str],
    ) -> list[str]:
        """Confirm every rolled-back file still matches its verified post-rollback revision."""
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
        """Record MANUAL_RECOVERY uncertainty from the triggering error without skipping safe rollbacks."""
        if (
            not isinstance(error, TransactionError)
            or error.code is not TransactionCode.MANUAL_RECOVERY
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
            self._resolve_attempted_move()
        except (OSError, StorageError, TransactionError) as rollback_error:
            if failed is not None:
                uncertain.append(failed.as_posix())
            problems.append(str(rollback_error))

    def _sync_recovered_files(self) -> dict[tuple[str, ...], FileRevision | None]:
        """Copy recovered revisions and sync move_identities before reverse rollback."""
        restored = dict(self._host.recovered_files)
        for parts, rev in self._host.recovered_files.items():
            if parts in self._host.move_identities and rev is not None:
                self._host.move_identities[parts] = (rev.identity, False)
        return restored

    def compensate(self, error: BaseException) -> Never:
        """Compensate completed steps in reverse order and raise CommitError or MANUAL_RECOVERY."""
        failed = self._host.failed_path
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
            and not self._host.completed
            and isinstance(error, TransactionError)
            and error.code is TransactionCode.FILE_CHANGED
        ):
            cleanup_directories(self._host.root, self._host.tracker.snapshot())
            raise error
        restored = self._sync_recovered_files()
        problems.extend(self._rollback_completed(restored, uncertain))
        problems.extend(self._verify_restored_files(restored, uncertain))
        if problems:
            self._raise_manual_recovery(uncertain, problems, root_cause)
        dir_warnings = cleanup_directories(
            self._host.root, self._host.tracker.snapshot()
        )
        all_warnings = tuple(self._host.cleanup_warnings) + dir_warnings
        failed_posix = failed.as_posix() if failed is not None else None
        label = failed_posix if failed_posix is not None else "batch"
        raise CommitError(
            f"Writing '{label}' failed; verified rollback.",
            path=failed_posix,
            cleanup_warnings=all_warnings,
        ) from root_cause

    def _raise_manual_recovery(
        self,
        uncertain: list[str],
        problems: list[str],
        cause: BaseException,
    ) -> Never:
        """Raise MANUAL_RECOVERY naming every unique uncertain workspace-relative POSIX path."""
        unique = tuple(unique_everseen(uncertain))
        names = ", ".join(f"'{p}'" for p in unique)
        detail = "; ".join(problems)
        prefix = (
            f"Inspect {names} manually; " if names else "Inspect workspace manually; "
        )
        raise TransactionError(
            TransactionCode.MANUAL_RECOVERY,
            f"{prefix}publication or recovery could not be verified. {detail}",
            uncertain_paths=unique,
        ) from cause
