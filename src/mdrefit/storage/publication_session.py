"""Verified disk operations and recovery evidence for one publication attempt."""

import os
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Never

from ..errors import (
    CommitError,
    Reason,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from .batch import UNTRACKED, CreatedDirectories, FsEntry, FsMove
from .fs_staging import (
    DirectoryTracker,
    StagedFile,
    cleanup_directories,
    create_directory,
    matches_current_revision,
    remap_move_keys,
    scan_live_tree,
    stage_file,
    verify_publication,
)
from .signals import is_compensable
from .workspace import (
    FileIdentity,
    FilePermissions,
    FileRevision,
    is_symlink_or_junction,
    lstat_rename_endpoint,
    matches_disk_casing,
    read_current,
    read_optional_current,
    require_unchanged_root,
    resolve_rename_path,
)

__all__ = [
    "CompletedDirCreate",
    "CompletedDirRemove",
    "CompletedFileWrite",
    "CompletedStep",
    "PublicationSession",
    "RecoveryLog",
]


@dataclass(frozen=True, slots=True, kw_only=True)
class CompletedFileWrite:
    """Record a completed file mutation for reverse-order compensation."""

    path: PurePosixPath
    before: FileRevision | None
    after: FileRevision | None
    moved: bool = False


@dataclass(frozen=True, slots=True)
class CompletedDirCreate:
    """Record an explicitly created directory for reverse-order compensation."""

    path: PurePosixPath
    identity: FileIdentity


@dataclass(frozen=True, slots=True)
class CompletedDirRemove:
    """Record an explicitly removed directory for reverse-order compensation."""

    path: PurePosixPath


type CompletedStep = (
    CompletedFileWrite | FsMove | CompletedDirCreate | CompletedDirRemove
)

type RecoveryLog = dict[PurePosixPath, FsEntry | FileRevision | None]


class PublicationSession:
    """Share verified physical operations and their evidence across both directions."""

    def __init__(self, root: Path, relocations: tuple[FsMove, ...]) -> None:
        """Track live identities by exact spelling, including case-only renames."""
        self.root = root
        self._tracker = DirectoryTracker()
        self._cleanup_warnings: list[str] = []
        self._completed: list[CompletedStep] = []
        self._failed_path: PurePosixPath | None = None
        self._attempted_move: FsMove | None = None
        self._move_identities = {
            member.path: (member.identity, member.is_directory)
            for move in relocations
            for member in move.members
        }
        self._recovered_files: dict[PurePosixPath, FileRevision | None] | None = {}

    @property
    def completed(self) -> tuple[CompletedStep, ...]:
        """Return a snapshot of completed steps in execution order."""
        return tuple(self._completed)

    @property
    def failed_path(self) -> PurePosixPath | None:
        """Return the last path attempted by forward publication."""
        return self._failed_path

    @property
    def cleanup_warnings(self) -> tuple[str, ...]:
        """Return non-fatal cleanup warnings collected during this session."""
        return tuple(self._cleanup_warnings)

    def set_failed_path(self, path: PurePosixPath) -> None:
        """Record the path currently entering a forward publication step."""
        self._failed_path = path

    def ensure_parents(self, absolute: Path) -> None:
        """Create missing workspace parents for absolute and track their identities."""
        self._tracker.ensure_parents(self.root, absolute)

    def cleanup_below(self, parent: PurePosixPath) -> None:
        """Retire tracked implicit directories under parent and record cleanup warnings."""
        self._cleanup_warnings.extend(self._tracker.cleanup_below(self.root, parent))

    def cleanup_tracked_dirs(self) -> tuple[str, ...]:
        """Remove still-owned implicit parent directories deepest-first."""
        return cleanup_directories(self.root, self._tracker.snapshot())

    def snapshot_created_dirs(self) -> CreatedDirectories:
        """Freeze the recorded implicit parent identities."""
        return self._tracker.snapshot()

    def _check_windows_writable(self, rel: PurePosixPath, before: FileRevision) -> None:
        """Reject read-only targets on Windows before mutating and record prior revision."""
        if os.name == "nt" and not before.mode & stat.S_IWRITE:
            if self._recovered_files is not None:
                self._recovered_files[rel] = before
            raise CommitError(
                f"'{rel.as_posix()}' is read-only.",
                path=rel.as_posix(),
            )

    def _raise_compensated_or_manual(
        self,
        error: BaseException,
        rel: PurePosixPath,
        *,
        recovered: bool,
        recovered_revision: FileRevision | None,
        commit_message: str,
        manual_message: str,
    ) -> Never:
        """Re-raise non-compensable errors, else raise CommitError when recovered or EDIT_INCOMPLETE."""
        if not is_compensable(error):
            raise error
        posix = rel.as_posix()
        if recovered:
            if self._recovered_files is not None:
                self._recovered_files[rel] = recovered_revision
            raise CommitError(commit_message, path=posix) from error
        raise TransactionError(
            TransactionCode.EDIT_INCOMPLETE,
            manual_message,
            uncertain_paths=(posix,),
        ) from error

    def refresh_restored_member(
        self, path: PurePosixPath, identity: FileIdentity
    ) -> None:
        """Keep original move membership and entry kinds when rollback recreates entries."""
        member = self._move_identities.get(path)
        if member is not None:
            self._move_identities[path] = (identity, member[1])

    def create_directory(self, path: PurePosixPath) -> FileIdentity:
        """Create a real directory, ensure missing parents, and record compensation state."""
        self._failed_path = path
        target = resolve_rename_path(self.root, path)
        if target.exists():
            raise TransactionError(
                TransactionCode.FILE_CHANGED,
                f"Directory '{path.as_posix()}' already exists.",
                reason=Reason.OCCUPIED,
            )
        self._tracker.ensure_parents(self.root, target)
        identity = create_directory(target, path)
        self._completed.append(CompletedDirCreate(path, identity))
        return identity

    def remove_directory(
        self, path: PurePosixPath, guard: FsEntry | FileRevision | None
    ) -> None:
        """Remove an empty directory only when it still matches its guarded identity."""
        self._failed_path = path
        target = resolve_rename_path(self.root, path)
        info = target.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                f"Not a directory: {path}",
            )
        if not matches_disk_casing(self.root, target):
            raise TransactionError(
                TransactionCode.FILE_CHANGED,
                f"Directory '{path.as_posix()}' casing changed before removal.",
                reason=Reason.MODIFIED,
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
        self._completed.append(CompletedDirRemove(path))
        try:
            target.lstat()
        except FileNotFoundError:
            return
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            f"Removed directory persisted: {path}",
        )

    def _recover_replace(
        self,
        target: Path,
        *,
        before: FileRevision,
        staged: FileRevision,
    ) -> FileRevision | None:
        """Reverse an observed owned replacement once, returning the verified revision or None."""
        try:
            actual = read_current(self.root, target)
            if actual == before:
                return actual
            if not actual.same_publication(staged):
                return None
            with stage_file(
                target,
                before.raw,
                before.mode,
                cleanup_warnings=self._cleanup_warnings,
            ) as restored:
                if (
                    read_current(self.root, target) != actual
                    or not restored.unchanged()
                ):
                    return None
                return restored.replace_and_verify(self.root, target)
        except OSError, StorageError:
            return None

    def _replace_file(
        self,
        rel: PurePosixPath,
        *,
        before: FileRevision,
        raw: bytes,
    ) -> FileRevision:
        """Replace a verified revision atomically, attempting immediate single-file recovery on failure."""
        target = resolve_rename_path(self.root, rel)
        self._check_windows_writable(rel, before)
        try:
            with stage_file(
                target, raw, before.mode, cleanup_warnings=self._cleanup_warnings
            ) as staged:
                if read_current(self.root, target) != before or not staged.unchanged():
                    raise TransactionError(
                        TransactionCode.FILE_CHANGED,
                        f"'{rel.as_posix()}' changed before publication.",
                        reason=Reason.MODIFIED,
                    )
                return self._commit_staged_replace(rel, target, staged, before=before)
        except TransactionError, StorageError:
            raise
        except BaseException as error:
            self._raise_prior_failure(
                error,
                rel,
                target,
                before,
                commit_message=f"Writing '{rel.as_posix()}' failed during staging; prior bytes verified.",
                manual_message=f"Staging or recovery is uncertain for '{rel.as_posix()}'.",
            )

    def _raise_prior_failure(
        self,
        error: BaseException,
        rel: PurePosixPath,
        target: Path,
        before: FileRevision,
        *,
        commit_message: str,
        manual_message: str,
    ) -> Never:
        """Only report rollback success when the guarded revision is still in place."""
        recovered = is_compensable(error) and matches_current_revision(
            self.root, target, before
        )
        self._raise_compensated_or_manual(
            error,
            rel,
            recovered=recovered,
            recovered_revision=before,
            commit_message=commit_message,
            manual_message=manual_message,
        )

    def _commit_staged_replace(
        self,
        rel: PurePosixPath,
        target: Path,
        staged: StagedFile,
        *,
        before: FileRevision,
    ) -> FileRevision:
        """Execute os.replace on a verified stage and run immediate recovery on failure."""
        try:
            return staged.replace_and_verify(self.root, target)
        except BaseException as error:
            restored = (
                self._recover_replace(
                    target,
                    before=before,
                    staged=staged.revision,
                )
                if is_compensable(error)
                else None
            )
            self._raise_compensated_or_manual(
                error,
                rel,
                recovered=restored is not None,
                recovered_revision=restored,
                commit_message=f"Writing '{rel.as_posix()}' failed; prior bytes verified.",
                manual_message=f"Publication or recovery is uncertain for '{rel.as_posix()}'.",
            )

    def _verify_parent_dir(self, target: Path) -> None:
        """Re-check workspace root and destination parent containment, kind, and casing."""
        require_unchanged_root(self.root)
        if target.parent == self.root:
            return
        parent_resolved = resolve_rename_path(self.root, target.parent)
        try:
            parent_is_dir = stat.S_ISDIR(parent_resolved.lstat().st_mode)
        except FileNotFoundError, NotADirectoryError:
            parent_is_dir = False
        if (
            not parent_is_dir
            or parent_resolved.parts != target.parent.parts
            or not matches_disk_casing(self.root, target.parent)
        ):
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                "Destination directory changed.",
            )

    def _check_foreign_creation_collision(
        self,
        target: Path,
        expected: FileRevision | None,
        error: BaseException,
    ) -> None:
        """Raise FILE_CHANGED(OCCUPIED) when a pre-creation error collided with a foreign entry."""
        if not isinstance(error, (FileExistsError, PermissionError, IsADirectoryError)):
            return
        self._verify_parent_dir(target)
        try:
            info = target.lstat()
        except FileNotFoundError, NotADirectoryError:
            if isinstance(error, FileExistsError):
                raise TransactionError(
                    TransactionCode.FILE_CHANGED,
                    "Destination changed before creation.",
                    reason=Reason.OCCUPIED,
                ) from error
            return
        non_regular = not stat.S_ISREG(info.st_mode) or is_symlink_or_junction(target)
        foreign_file = isinstance(error, (FileExistsError, PermissionError)) and (
            expected is None or FileIdentity.from_stat(info) != expected.identity
        )
        if non_regular or foreign_file:
            raise TransactionError(
                TransactionCode.FILE_CHANGED,
                "Destination changed before creation.",
                reason=Reason.OCCUPIED,
            ) from error

    def _recover_creation(
        self,
        target: Path,
        expected: FileRevision | None,
        error: BaseException,
        *,
        created: bool,
    ) -> bool:
        """Classify pre-creation foreign collisions, leave unverified creations untouched, or unlink an owned creation."""
        try:
            if not created:
                self._check_foreign_creation_collision(target, expected, error)
            elif expected is None:
                return False
            actual = read_optional_current(self.root, target)
            if (
                actual is not None
                and expected is not None
                and actual.same_publication(expected)
            ):
                if read_current(self.root, target) == actual:
                    target.unlink()
                actual = read_optional_current(self.root, target)
            return actual is None
        except TransactionError:
            raise
        except OSError, StorageError:
            return False

    def _verify_create_target(self, rel: PurePosixPath, target: Path) -> None:
        """Re-check root, parent containment/casing, and leaf vacancy immediately before create."""
        self._verify_parent_dir(target)
        if lstat_rename_endpoint(target) is not None:
            raise TransactionError(
                TransactionCode.FILE_CHANGED,
                f"Destination '{rel.as_posix()}' changed before creation.",
                reason=Reason.OCCUPIED,
            )

    def _create_file(
        self,
        rel: PurePosixPath,
        *,
        raw: bytes,
        mode: FilePermissions | None,
    ) -> FileRevision:
        """Create a new file without clobbering, recovering owned creation on failure."""
        target = resolve_rename_path(self.root, rel)
        staged: StagedFile | None = None
        try:
            with stage_file(
                target, raw, mode, cleanup_warnings=self._cleanup_warnings
            ) as staged:
                self._verify_create_target(rel, target)
                if not staged.unchanged():
                    raise StorageError(
                        StorageErrorCode.INVALID_WORKSPACE,
                        "Staged file changed before creation.",
                    )
                expected = staged.create(target, mode)
            return verify_publication(
                self.root,
                target,
                expected,
                "Created file could not be verified.",
            )
        except TransactionError:
            raise
        except BaseException as error:
            created = staged is not None and staged.created
            if isinstance(error, StorageError) and not created:
                raise
            expected = staged.created_revision if staged is not None else None
            absent = (
                self._recover_creation(target, expected, error, created=created)
                if is_compensable(error)
                else False
            )
            self._raise_compensated_or_manual(
                error,
                rel,
                recovered=absent,
                recovered_revision=None,
                commit_message=f"Writing '{rel.as_posix()}' failed; destination is absent.",
                manual_message=f"Creation or recovery is uncertain for '{rel.as_posix()}'.",
            )

    def _unlink_file(
        self,
        rel: PurePosixPath,
        *,
        before: FileRevision,
    ) -> None:
        """Delete a verified regular file with exact casing."""
        target = resolve_rename_path(self.root, rel)
        self._check_windows_writable(rel, before)
        if not matches_current_revision(self.root, target, before):
            raise TransactionError(
                TransactionCode.FILE_CHANGED,
                f"'{rel.as_posix()}' changed before removal.",
                reason=Reason.MODIFIED,
            )
        try:
            target.unlink()
            if read_optional_current(self.root, target) is not None:
                raise StorageError(
                    StorageErrorCode.INVALID_WORKSPACE, "Removed file was replaced."
                )
        except BaseException as error:
            self._raise_prior_failure(
                error,
                rel,
                target,
                before,
                commit_message=f"Removing '{rel.as_posix()}' failed; prior bytes verified.",
                manual_message=f"Removal or recovery is uncertain for '{rel.as_posix()}'.",
            )

    def publish_file(
        self,
        path: PurePosixPath,
        *,
        before: FileRevision | None,
        after_bytes: bytes | None,
        moved: bool = False,
    ) -> FileRevision | None:
        """Log each successful forward write before another transition can fail."""
        self._failed_path = path
        after = self.apply_file_transition(
            path, before=before, after_bytes=after_bytes, create_mode=None
        )
        self._completed.append(
            CompletedFileWrite(path=path, before=before, after=after, moved=moved)
        )
        return after

    def apply_file_transition(
        self,
        rel: PurePosixPath,
        *,
        before: FileRevision | None,
        after_bytes: bytes | None,
        create_mode: FilePermissions | None,
    ) -> FileRevision | None:
        """Run create, replace, or unlink for one file transition."""
        if before is None:
            if after_bytes is None:
                raise ValueError(
                    "File transition requires either a prior revision or new bytes."
                )
            target = resolve_rename_path(self.root, rel)
            self._tracker.ensure_parents(self.root, target)
            return self._create_file(rel, raw=after_bytes, mode=create_mode)
        if after_bytes is not None:
            return self._replace_file(rel, before=before, raw=after_bytes)
        self._unlink_file(rel, before=before)
        return None

    def _expected_tree(
        self, root_rel: PurePosixPath
    ) -> dict[PurePosixPath, tuple[FileIdentity, bool]]:
        """Collect tracked member entries currently expected at or under root_rel."""
        return {
            path: entry
            for path, entry in self._move_identities.items()
            if path.is_relative_to(root_rel)
        }

    def _verify_move_ready(self, move: FsMove) -> tuple[Path, Path]:
        """Confirm source subtree membership and destination vacancy immediately before os.rename."""
        src_abs = resolve_rename_path(self.root, move.source)
        dst_abs = resolve_rename_path(self.root, move.destination)
        if lstat_rename_endpoint(dst_abs, src_abs) is not None:
            raise TransactionError(
                TransactionCode.FILE_CHANGED,
                f"Relocation destination '{move.destination.as_posix()}' is occupied.",
                reason=Reason.OCCUPIED,
            )
        expected = self._expected_tree(move.source)
        if lstat_rename_endpoint(src_abs, dst_abs) is None:
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                f"Relocation source disappeared: {move.source}",
            )
        live = scan_live_tree(self.root, move.source)
        if live != expected:
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                f"Relocation source tree changed: '{move.source.as_posix()}'.",
            )
        return src_abs, dst_abs

    def _move_completed(self, move: FsMove) -> bool:
        """Distinguish a completed rename from an unchanged source or lost ownership."""
        src_abs = resolve_rename_path(self.root, move.source)
        dst_abs = resolve_rename_path(self.root, move.destination)
        expected_id, _ = self._move_identities[move.source]
        src_info = lstat_rename_endpoint(src_abs, dst_abs)
        dst_info = lstat_rename_endpoint(dst_abs, src_abs)
        src_id = FileIdentity.from_stat(src_info) if src_info else None
        dst_id = FileIdentity.from_stat(dst_info) if dst_info else None
        if src_id is None and dst_id == expected_id:
            expected_dst = {
                move.map_path(path): val
                for path, val in self._expected_tree(move.source).items()
            }
            if scan_live_tree(self.root, move.destination) != expected_dst:
                raise StorageError(
                    StorageErrorCode.INVALID_WORKSPACE,
                    f"Relocation destination tree changed: '{move.destination.as_posix()}'.",
                )
            return True
        if src_id == expected_id and dst_id != expected_id:
            return False
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            f"Relocation endpoints lost expected ownership: '{move.source.as_posix()}'.",
        )

    def perform_rename(
        self,
        move: FsMove,
        *,
        failure_message: str,
        track_attempt: bool = False,
    ) -> None:
        """Execute a verified os.rename and remap tracked move identities."""
        src_abs, dst_abs = self._verify_move_ready(move)
        if track_attempt:
            self._attempted_move = move
        os.rename(src_abs, dst_abs)
        if not self._acknowledge_move(move, forward=track_attempt):
            raise StorageError(StorageErrorCode.INVALID_WORKSPACE, failure_message)

    def _acknowledge_move(self, move: FsMove, *, forward: bool) -> bool:
        """Only verified forward moves enter the reverse-order log."""
        if not self._move_completed(move):
            return False
        self._move_identities = remap_move_keys(self._move_identities, move)
        if forward:
            self._attempted_move = None
            self._completed.append(move)
        return True

    def resolve_attempted_move(self) -> None:
        """Detect if an interrupted os.rename completed on disk before failing."""
        move = self._attempted_move
        self._attempted_move = None
        if move is None:
            return
        if move.source not in self._move_identities:
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                f"Missing expected identity for attempted relocation: '{move.source.as_posix()}'.",
            )
        self._acknowledge_move(move, forward=True)

    def begin_rollback(self) -> RecoveryLog:
        """Hand forward recovery evidence to rollback before it attempts any new writes."""
        recovered, self._recovered_files = self._recovered_files, None
        assert recovered is not None
        for path, rev in recovered.items():
            if rev is not None:
                self.refresh_restored_member(path, rev.identity)
        return dict(recovered)
