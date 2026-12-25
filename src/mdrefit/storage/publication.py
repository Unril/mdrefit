"""Guarded forward physical batch publication delegating rollback to BatchCompensator."""

import os
import stat
from collections.abc import Mapping
from pathlib import Path

from more_itertools import partition

from ..domain.changes import FileDigest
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
    FileBatch,
    FileChange,
    FileGuard,
    FsEntry,
    FsMove,
    PhysicalEvidence,
    finalize_batch_evidence,
    verify_batch_result,
)
from .compensation import (
    BatchCompensator,
    CompletedDirCreate,
    CompletedDirRemove,
    CompletedFileWrite,
    CompletedRelocation,
    CompletedStep,
)
from .fs_staging import (
    DirectoryTracker,
    StagedFile,
    check_windows_writable,
    cleanup_directories,
    defer_sigint,
    link_or_exclusive_create,
    matches_current_revision,
    order_unmoved_files,
    raise_compensated_or_manual,
    remap_move_keys,
    scan_live_tree,
    stage_file,
    verify_guards,
    verify_publication,
)
from .locks import check_cancellation, is_compensable
from .workspace import (
    FileIdentity,
    FilePermissions,
    FileRevision,
    lstat_rename_endpoint,
    matches_disk_casing,
    read_current,
    read_optional_current,
    resolve_rename_path,
)

__all__ = [
    "BatchPublisher",
    "publish_batch",
]


class BatchPublisher:
    """Execute one guarded FileBatch in safe order and compensate failures via BatchCompensator."""

    def __init__(self, root: Path, batch: FileBatch) -> None:
        """Prepare origin maps, dependency lookups, and mutable publication ledgers."""
        self.root = root
        self._batch = batch
        self.tracker = DirectoryTracker()
        self.cleanup_warnings: list[str] = []
        self.completed: list[CompletedStep] = []
        self.failed_path: Path | None = None
        self.attempted_move: FsMove | None = None
        self._origin_map, self.move_identities = self._index_relocations()
        self._before_revisions: dict[tuple[str, ...], FileRevision | None] = {}
        self._published_files: dict[tuple[str, ...], FileRevision | None] = {}
        self.recovered_files: dict[tuple[str, ...], FileRevision | None] = {}
        self._created_dirs: dict[tuple[str, ...], FileIdentity] = {}

    def _index_relocations(
        self,
    ) -> tuple[
        dict[tuple[str, ...], Path], dict[tuple[str, ...], tuple[FileIdentity, bool]]
    ]:
        """Build origin lookup and expected live member identities in one pass."""
        origin_map: dict[tuple[str, ...], Path] = {}
        identities: dict[tuple[str, ...], tuple[FileIdentity, bool]] = {}
        for move in self._batch.relocations:
            for member in move.members:
                origin_map[move.map_path(member.path).parts] = member.path
                identities[member.path.parts] = (member.identity, member.is_directory)
        return origin_map, identities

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
        if isinstance(guard, FileGuard) and (
            (guard.identity != UNTRACKED and actual.identity != guard.identity)
            or FileDigest.of(actual.raw) != guard.digest
        ):
            raise TransactionError(
                TransactionCode.FILE_CHANGED,
                f"'{origin.as_posix()}' changed before publication.",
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
            unmoved_iter, moved_iter = partition(
                lambda change: change.path.parts in self._origin_map, self._batch.files
            )
            unmoved = order_unmoved_files(tuple(unmoved_iter), self._batch.dependencies)
            moved = tuple(moved_iter)
            try:
                self._create_directories()
                for change in unmoved:
                    self._execute_file_change(
                        change, self._before_revisions[change.path.parts], moved=False
                    )
                self._relocate_all()
                refreshed = self._refresh_moved_revisions(moved)
                self._write_moved(moved, refreshed)
                self._remove_directories()
                revisions = self._assemble_revisions()
                verify_batch_result(self._batch, revisions)
            except BaseException as error:
                if not is_compensable(error):
                    raise
                BatchCompensator(self).compensate(error)
            extra = cleanup_directories(self.root, self._batch.cleanup)
            warnings = tuple(self.cleanup_warnings) + extra
            return finalize_batch_evidence(
                self._batch,
                revisions,
                created=self.tracker.snapshot(),
                cleanup_warnings=warnings,
            )

    def _create_directories(self) -> None:
        """Create explicit DirectoryChange additions shallowest-first."""
        creations = sorted(
            (d for d in self._batch.directories if d.action is DirectoryAction.CREATE),
            key=lambda item: (len(item.path.parts), item.path.as_posix()),
        )
        for directory in creations:
            self.failed_path = directory.path
            target = resolve_rename_path(self.root, str(directory.path))
            if target.exists():
                raise TransactionError(
                    TransactionCode.FILE_CHANGED,
                    f"Directory '{directory.path.as_posix()}' already exists.",
                    reason=Reason.OCCUPIED,
                )
            self.tracker.ensure_parents(self.root, target)
            target.mkdir()
            identity = FileIdentity.from_stat(target.lstat())
            self._created_dirs[directory.path.parts] = identity
            self.completed.append(CompletedDirCreate(directory.path, identity))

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
                cleanup_warnings=self.cleanup_warnings,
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
        rel: Path,
        *,
        before: FileRevision,
        raw: bytes,
        recovered_out: dict[tuple[str, ...], FileRevision | None] | None = None,
    ) -> FileRevision:
        """Replace a verified revision atomically, attempting immediate single-file recovery on failure."""
        target = resolve_rename_path(self.root, str(rel))
        check_windows_writable(rel, before, recovered_out)
        try:
            with stage_file(
                target, raw, before.mode, cleanup_warnings=self.cleanup_warnings
            ) as staged:
                if read_current(self.root, target) != before or not staged.unchanged():
                    raise TransactionError(
                        TransactionCode.FILE_CHANGED,
                        f"'{rel.as_posix()}' changed before publication.",
                        reason=Reason.MODIFIED,
                    )
                return self._commit_staged_replace(
                    rel,
                    target,
                    staged,
                    before=before,
                    recovered_out=recovered_out,
                )
        except TransactionError, StorageError:
            raise
        except BaseException as error:
            recovered = is_compensable(error) and matches_current_revision(
                self.root, target, before
            )
            raise_compensated_or_manual(
                error,
                rel,
                recovered=recovered,
                recovered_out=recovered_out,
                recovered_revision=before,
                commit_message=f"Writing '{rel.as_posix()}' failed during staging; prior bytes verified.",
                manual_message=f"Staging or recovery is uncertain for '{rel.as_posix()}'.",
            )

    def _commit_staged_replace(
        self,
        rel: Path,
        target: Path,
        staged: StagedFile,
        *,
        before: FileRevision,
        recovered_out: dict[tuple[str, ...], FileRevision | None] | None = None,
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
            raise_compensated_or_manual(
                error,
                rel,
                recovered=restored is not None,
                recovered_out=recovered_out,
                recovered_revision=restored,
                commit_message=f"Writing '{rel.as_posix()}' failed; prior bytes verified.",
                manual_message=f"Publication or recovery is uncertain for '{rel.as_posix()}'.",
            )

    def _recover_creation(
        self,
        target: Path,
        expected: FileRevision | None,
        error: BaseException,
    ) -> bool:
        """Unlink an owned newly created file and return True only when absence is verified."""
        try:
            actual = read_optional_current(self.root, target)
            if isinstance(error, FileExistsError) and (
                actual is None
                or expected is None
                or actual.identity != expected.identity
            ):
                raise TransactionError(
                    TransactionCode.FILE_CHANGED,
                    "Destination changed before creation.",
                    reason=Reason.OCCUPIED,
                ) from error
            if (
                actual is not None
                and expected is not None
                and actual.same_publication(expected)
                and matches_disk_casing(target, target)
            ):
                if read_current(self.root, target) == actual:
                    target.unlink()
                actual = read_optional_current(self.root, target)
            return actual is None
        except TransactionError:
            raise
        except OSError, StorageError:
            return False

    def _create_file(
        self,
        rel: Path,
        *,
        raw: bytes,
        mode: FilePermissions | None,
        recovered_out: dict[tuple[str, ...], FileRevision | None] | None = None,
    ) -> FileRevision:
        """Create a new file without clobbering, recovering owned creation on failure."""
        target = resolve_rename_path(self.root, str(rel))
        expected: FileRevision | None = None
        try:
            with stage_file(
                target, raw, mode, cleanup_warnings=self.cleanup_warnings
            ) as staged:
                if read_optional_current(self.root, target) is not None:
                    raise TransactionError(
                        TransactionCode.FILE_CHANGED,
                        f"Destination '{rel.as_posix()}' changed before creation.",
                        reason=Reason.OCCUPIED,
                    )
                if not staged.unchanged():
                    raise StorageError(
                        StorageErrorCode.INVALID_WORKSPACE,
                        "Staged file changed before creation.",
                    )
                expected = staged.revision
                expected = link_or_exclusive_create(
                    self.root, target, staged, raw, mode
                )
                verify_publication(
                    self.root, target, expected, "Created file could not be verified."
                )
            return verify_publication(
                self.root,
                target,
                expected,
                "Created file changed during staging cleanup.",
            )
        except TransactionError:
            raise
        except BaseException as error:
            absent = (
                self._recover_creation(target, expected, error)
                if is_compensable(error)
                else False
            )
            raise_compensated_or_manual(
                error,
                rel,
                recovered=absent,
                recovered_out=recovered_out,
                recovered_revision=None,
                commit_message=f"Writing '{rel.as_posix()}' failed; destination is absent.",
                manual_message=f"Creation or recovery is uncertain for '{rel.as_posix()}'.",
            )

    def _unlink_file(
        self,
        rel: Path,
        *,
        before: FileRevision,
        recovered_out: dict[tuple[str, ...], FileRevision | None] | None = None,
    ) -> None:
        """Delete a verified regular file with exact casing."""
        target = resolve_rename_path(self.root, str(rel))
        check_windows_writable(rel, before, recovered_out)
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
            recovered = is_compensable(error) and matches_current_revision(
                self.root, target, before
            )
            raise_compensated_or_manual(
                error,
                rel,
                recovered=recovered,
                recovered_out=recovered_out,
                recovered_revision=before,
                commit_message=f"Removing '{rel.as_posix()}' failed; prior bytes verified.",
                manual_message=f"Removal or recovery is uncertain for '{rel.as_posix()}'.",
            )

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
        if before is None:
            assert after_bytes is not None
            target = resolve_rename_path(self.root, str(rel))
            self.tracker.ensure_parents(self.root, target)
            return self._create_file(
                rel,
                raw=after_bytes,
                mode=create_mode,
                recovered_out=recovered_out,
            )
        if after_bytes is not None:
            return self._replace_file(
                rel,
                before=before,
                raw=after_bytes,
                recovered_out=recovered_out,
            )
        self._unlink_file(
            rel,
            before=before,
            recovered_out=recovered_out,
        )
        return None

    def _execute_file_change(
        self,
        change: FileChange,
        before: FileRevision | None,
        *,
        moved: bool,
    ) -> FileRevision | None:
        """Run create, replace, or delete for one FileChange."""
        self.failed_path = change.path
        after_rev = self.apply_file_transition(
            change.path,
            before=before,
            after_bytes=change.after,
            create_mode=None,
            recovered_out=self.recovered_files,
        )
        self._published_files[change.path.parts] = after_rev
        self.completed.append(
            CompletedFileWrite(change.path, before, after_rev, moved=moved)
        )
        return after_rev

    def _expected_tree(
        self, root_rel: Path
    ) -> dict[tuple[str, ...], tuple[FileIdentity, bool]]:
        """Collect tracked member entries currently expected at or under root_rel."""
        prefix = root_rel.parts
        return {
            parts: entry
            for parts, entry in self.move_identities.items()
            if parts[: len(prefix)] == prefix
        }

    def verify_move_ready(self, move: FsMove) -> None:
        """Confirm source subtree membership and destination vacancy immediately before os.rename."""
        src_abs = resolve_rename_path(self.root, str(move.source))
        dst_abs = resolve_rename_path(self.root, str(move.destination))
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

    def move_completed(self, move: FsMove) -> bool:
        """Distinguish a completed rename from an unchanged source or lost ownership."""
        src_abs = resolve_rename_path(self.root, str(move.source))
        dst_abs = resolve_rename_path(self.root, str(move.destination))
        expected_id, _ = self.move_identities[move.source.parts]
        src_info = lstat_rename_endpoint(src_abs, dst_abs)
        dst_info = lstat_rename_endpoint(dst_abs, src_abs)
        src_id = FileIdentity.from_stat(src_info) if src_info else None
        dst_id = FileIdentity.from_stat(dst_info) if dst_info else None
        if src_id is None and dst_id == expected_id:
            expected_dst = {
                move.map_parts(parts): val
                for parts, val in self._expected_tree(move.source).items()
            }
            return scan_live_tree(self.root, move.destination) == expected_dst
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
        src_abs = resolve_rename_path(self.root, str(move.source))
        dst_abs = resolve_rename_path(self.root, str(move.destination))
        if track_attempt:
            self.attempted_move = move
        os.rename(src_abs, dst_abs)
        if not self.move_completed(move):
            raise StorageError(StorageErrorCode.INVALID_WORKSPACE, failure_message)
        self.move_identities = remap_move_keys(self.move_identities, move)
        if track_attempt:
            self.attempted_move = None

    def _relocate_all(self) -> None:
        """Execute each physical FsMove after creating missing parents and verifying ownership."""
        for move in self._batch.relocations:
            if move.source.parts == move.destination.parts:
                continue
            self.failed_path = move.source
            dst_abs = resolve_rename_path(self.root, str(move.destination))
            self.tracker.ensure_parents(self.root, dst_abs)
            self.verify_move_ready(move)
            self.perform_rename(
                move,
                failure_message=f"Relocation did not complete: '{move.source.as_posix()}'.",
                track_attempt=True,
            )
            self.completed.append(CompletedRelocation(move))

    def _refresh_moved_revisions(
        self, moved: tuple[FileChange, ...]
    ) -> dict[tuple[str, ...], FileRevision]:
        """Re-read moved files after os.rename to refresh timestamps while verifying identity/bytes."""
        refreshed: dict[tuple[str, ...], FileRevision] = {}
        for change in moved:
            self.failed_path = change.path
            prior = self._before_revisions[change.path.parts]
            assert prior is not None
            target = resolve_rename_path(self.root, str(change.path))
            current = verify_publication(
                self.root,
                target,
                prior,
                f"Moved file '{change.path.as_posix()}' changed during relocation.",
            )
            refreshed[change.path.parts] = current
        return refreshed

    def _write_moved(
        self,
        moved: tuple[FileChange, ...],
        refreshed: Mapping[tuple[str, ...], FileRevision],
    ) -> None:
        """Write moved-and-rewritten files at their final paths and refresh tracked identities."""
        for change in moved:
            after_rev = self._execute_file_change(
                change, refreshed[change.path.parts], moved=True
            )
            if after_rev is not None:
                self.move_identities[change.path.parts] = (after_rev.identity, False)

    def _remove_directories(self) -> None:
        """Remove explicit DirectoryChange deletions deepest-first after verifying identity."""
        removals = sorted(
            (d for d in self._batch.directories if d.action is DirectoryAction.REMOVE),
            key=lambda item: (-len(item.path.parts), item.path.as_posix()),
        )
        for directory in removals:
            self.failed_path = directory.path
            target = resolve_rename_path(self.root, str(directory.path))
            info = target.lstat()
            if not stat.S_ISDIR(info.st_mode):
                raise StorageError(
                    StorageErrorCode.INVALID_WORKSPACE,
                    f"Not a directory: {directory.path}",
                )
            identity = FileIdentity.from_stat(info)
            guard = self._batch.guards.get(directory.path)
            if (
                isinstance(guard, FsEntry)
                and guard.identity != UNTRACKED
                and identity != guard.identity
            ):
                raise TransactionError(
                    TransactionCode.FILE_CHANGED,
                    f"Directory '{directory.path.as_posix()}' changed before removal.",
                    reason=Reason.MODIFIED,
                )
            target.rmdir()
            if target.exists():
                raise StorageError(
                    StorageErrorCode.INVALID_WORKSPACE,
                    f"Removed directory persisted: {directory.path}",
                )
            self.completed.append(CompletedDirRemove(directory.path, identity))

    def _assemble_relocation_revisions(
        self,
        move: FsMove,
        written_parts: set[tuple[str, ...]],
        revisions: dict[Path, FsEntry | FileRevision | None],
    ) -> None:
        """Record verified source absence and member entries for one FsMove."""
        # Windows Path.__ne__ folds case, skipping the colliding None key on case-only renames.
        if move.source != move.destination:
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
        """Build PhysicalEvidence.revisions matching FileBatch.verify_result and Windows casing."""
        revisions: dict[Path, FsEntry | FileRevision | None] = {}
        written_parts: set[tuple[str, ...]] = set()
        for change in self._batch.files:
            revisions[change.path] = self._published_files[change.path.parts]
            written_parts.add(change.path.parts)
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
