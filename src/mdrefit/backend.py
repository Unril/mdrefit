"""Coordinate locked preview, apply, retry, and undo flows behind EditId handles."""

__lazy_modules__ = [
    "mdrefit.engine",
    "mdrefit.jq.edits",
    "mdrefit.persistence.store",
    "mdrefit.storage.compensation",
    "mdrefit.storage.fs_staging",
    "mdrefit.storage.locks",
    "mdrefit.storage.projection",
]

from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, field, replace
from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from .common import EditId, EditRef
from .domain.changes import FileChangeStats
from .domain.intents import Step
from .domain.paths import VfsPath
from .domain.preview import Review
from .domain.workspace import VirtualWorkspace
from .engine import (
    CommittedTransaction,
    NoopResult,
    PendingTransaction,
    ReviewedStep,
    ValidatedUndo,
    plan,
)
from .errors import (
    ConflictError,
    InputError,
    InputErrorCode,
    StorageError,
    TransactionCode,
    TransactionError,
)
from .jq.edits import edit_object, summaries
from .persistence import DEFAULT_TRANSACTION_TTL
from .persistence.store import (
    PublicationGuard,
    SqliteTransactionStore,
    TransactionStatus,
    TransactionStore,
    TransactionSummary,
)
from .query import (
    QueryPage,
    QueryRoot,
    VfsQuery,
    query_vfs,
)
from .storage.compensation import RestoredPublicationError
from .storage.filesystem import FileSystem
from .storage.fs_staging import defer_sigint
from .storage.locks import WorkspaceLock, check_cancellation, try_workspace_lock
from .storage.projection import ProjectedWorkspace
from .storage.workspace import (
    WorkspaceInfo,
    discover_workspace,
    explicit_workspace,
    resolve_cli_workspace,
)

__all__ = [
    "ApplyResult",
    "ApplyStatus",
    "Backend",
    "EditBackend",
    "EditId",
    "EditResult",
    "FileChangeStats",
    "NoopResult",
    "PreparedEdit",
    "PreviewMode",
    "TransactionStatus",
    "TransactionStore",
    "TransactionSummary",
    "WorkspaceInfo",
    "discover_workspace",
    "dispatch_query",
    "explicit_workspace",
    "open_live_workspace",
    "resolve_cli_workspace",
]


def open_live_workspace(info: WorkspaceInfo) -> VirtualWorkspace:
    """Read the selected directory without opening history or creating state."""
    return FileSystem(info.root).workspace


class PreviewMode(StrEnum):
    """Result mode returned by prepare and edit queries."""

    PREVIEW = "preview"
    UNDO_PREVIEW = "undo_preview"


class ApplyStatus(StrEnum):
    """Short execution status returned by apply and undo."""

    APPLIED = "applied"
    VERIFIED = "verified"
    UNDONE = "undone"
    NOOP = "noop"


@dataclass(frozen=True, slots=True, kw_only=True)
class EditResult(QueryPage[object]):
    """A query page with edit identity, direction and review diagnostics."""

    edit_id: EditId
    mode: PreviewMode = PreviewMode.PREVIEW
    patch_error: str | None = None
    warnings: tuple[str, ...]

    @staticmethod
    def from_page(
        page: QueryPage[object],
        edit_id: EditId,
        mode: PreviewMode,
        warnings: tuple[str, ...],
        *,
        patch_error: str | None = None,
    ) -> EditResult:
        """Attach the verified edit identity to a selected or projected page."""
        return EditResult(
            edit_id=edit_id,
            mode=mode,
            warnings=warnings,
            items=page.items,
            truncated=page.truncated,
            next_skip=page.next_skip,
            meta=page.meta,
            patch_error=patch_error,
        )

    def to_dict(self) -> dict[str, object]:
        """Return the public wire dictionary shared by CLI JSON and MCP responses."""
        return {
            "edit_id": str(self.edit_id),
            "mode": self.mode.value,
            **QueryPage[object].to_dict(self),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class PreparedEdit(EditResult):
    """Preparation adds whole-edit totals even on a partial first page."""

    stats: FileChangeStats
    replacements: int | None
    diff_stats: str

    def to_dict(self) -> dict[str, object]:
        """Include totals for the whole edit even when the item page is limited."""
        return {
            **EditResult.to_dict(self),
            "stats": self.stats.to_dict(),
            "replacements": self.replacements,
            "diff_stats": self.diff_stats,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class ApplyResult:
    """Compact execution response for apply and undo without diff bodies or verbose file lists."""

    edit_id: EditId
    status: ApplyStatus
    stats: FileChangeStats = field(default_factory=FileChangeStats)
    replacements: int | None = None
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """Return the compact public wire dictionary shared by CLI JSON and MCP responses."""
        return {
            "edit_id": str(self.edit_id),
            "status": self.status.value,
            "stats": self.stats.to_dict(),
            "replacements": self.replacements,
            "warnings": list(self.warnings),
        }


class EditBackend(Protocol):
    """Edit and history operations shared by the CLI and MCP adapters."""

    def list_records(
        self, *, all_workspaces: bool = False
    ) -> tuple[TransactionSummary, ...]:
        """List retained edits in reverse creation order with status diagnostics."""
        ...

    def sweep_expired(
        self,
        *,
        older_than: timedelta | None = None,
        all_workspaces: bool = False,
        compact: bool = False,
    ) -> int:
        """Delete expired transaction records and optionally compact the database."""
        ...

    def prepare(
        self,
        steps: tuple[Step, ...],
        *,
        select: str | None = None,
        patch: bool = False,
        max_lines: int | None = None,
        limit: int | None = None,
        max_page_bytes: int | None = None,
        max_noop_examples: int | None = None,
    ) -> PreparedEdit | NoopResult:
        """Review steps in order. Only a nonempty result enters history."""
        ...

    def query(
        self, ref: EditRef, *, path: VfsPath | None = None, query: VfsQuery
    ) -> EditResult:
        """Inspect the retained edit, optionally restricted to a path in its workspace."""
        ...

    def apply(self, edit_id: EditRef) -> ApplyResult:
        """Publish a pending edit or idempotently verify a committed one."""
        ...

    def undo(self, edit_id: EditRef) -> ApplyResult:
        """Mark pending edits undone or reverse committed effects under the original ID."""
        ...


def dispatch_query[Root](
    address: QueryRoot,
    query: VfsQuery,
    *,
    workspace: Root,
    open_workspace: Callable[[Root], VirtualWorkspace],
    open_backend: Callable[[Root], EditBackend],
) -> QueryPage[object]:
    """Open history only when the address names a saved edit."""
    if query.patch and address.ref is None:
        raise InputError(
            InputErrorCode.INVALID_QUERY, "Patch export requires a bare edit ID."
        )
    if address.ref is None:
        return query_vfs(
            open_workspace(workspace), query, root=address.path or VfsPath()
        )
    return open_backend(workspace).query(address.ref, path=address.path, query=query)


def _validate[T](
    action: Callable[[FileSystem], T],
    session: FileSystem,
    code: TransactionCode = TransactionCode.FILE_CHANGED,
) -> T:
    """Translate a stale review at the backend boundary, preserving reason and cause."""
    try:
        return action(session)
    except ConflictError as err:
        raise TransactionError(code, str(err), reason=err.reason) from err


def _publish_inverse(
    session: FileSystem, validated: ValidatedUndo, guard: PublicationGuard
) -> tuple[str, ...]:
    """Record the inverse or refresh the committed identities after verified recovery."""
    tx, inverse = validated.committed, validated.inverse
    try:
        warnings = (
            session.publish(inverse.batch).cleanup_warnings
            if inverse.has_writes
            else ()
        )
    except RestoredPublicationError as error:
        guard.mark_published()
        guard.complete_commit(replace(tx, evidence=error.refresh_evidence(tx.evidence)))
        raise
    except TransactionError as err:
        if err.code is not TransactionCode.FILE_CHANGED:
            raise
        raise TransactionError(
            TransactionCode.UNDO_FILE_CHANGED,
            err.detail,
            reason=err.reason,
            uncertain_paths=err.uncertain_paths,
        ) from err
    guard.mark_published()
    guard.complete_undo(tx.as_pending())
    return warnings


def _noop_warnings(skipped: tuple[str, ...], limit: int | None) -> tuple[str, ...]:
    """Sample skipped steps before merging them with safety and review warnings."""
    if limit is None or len(skipped) <= limit:
        return skipped
    return (*skipped[:limit], f"Showing {limit} of {len(skipped)} no-op steps.")


def _review_page(
    review: Review,
    query: VfsQuery,
    *,
    edit_id: EditId,
    mode: PreviewMode,
    status: str,
    steps: tuple[ReviewedStep, ...],
    stats: FileChangeStats,
    warnings: tuple[str, ...],
) -> tuple[QueryPage[object], tuple[str, ...]]:
    if query.select is None:
        page = query.paginate(summaries(review, patch=query.patch))
        shown = len(page.items)
    else:
        record = edit_object(
            review,
            edit_id=str(edit_id),
            mode=mode.value,
            status=status,
            warnings=warnings,
            steps=((item.step, item.fingerprint.source) for item in steps),
            stats=stats.to_dict(),
            max_lines=query.max_lines,
        )
        page = query.project(record)
        shown = None
    total = review.total
    if shown == total:
        return page, warnings
    action = "Applying" if mode == PreviewMode.PREVIEW else "Undoing"
    if shown is None:
        warning = f"{action} this edit changes {total} {review.unit}."
    else:
        warning = f"Showing {shown} of {total} {review.unit}. {action} this edit changes all {total}."
    return page, (*warnings, warning)


class Backend:
    """Implement EditBackend with WorkspaceLock coordination, error translation, and guarded publication."""

    def __init__(
        self,
        open_session: Callable[[], FileSystem],
        store: TransactionStore,
        workspace_lock: AbstractContextManager[object],
    ) -> None:
        """Bind storage session opener, transaction store, and cooperative workspace lock."""
        self._open_session = open_session
        self._store = store
        self._workspace_lock = workspace_lock

    @classmethod
    def for_workspace(
        cls, root: Path, *, ttl: timedelta | None = DEFAULT_TRANSACTION_TTL
    ) -> Backend:
        """Construct a unified Backend backed by SqliteTransactionStore and WorkspaceLock."""
        canonical = root.resolve()
        lock = WorkspaceLock(canonical)
        return cls(
            lambda: FileSystem(canonical),
            SqliteTransactionStore(canonical, ttl=ttl, held_lock=lock),
            lock,
        )

    def _resolve_edit_ref(self, ref: EditRef) -> EditId:
        """Resolve under the workspace lock without listing history for full IDs."""
        if isinstance(ref, EditId):
            return ref
        parsed = EditRef.parse(ref)
        if isinstance(parsed, EditId):
            return parsed
        return parsed.resolve(tuple(row.edit_id for row in self._workspace_records()))

    def _workspace_records(self) -> tuple[TransactionSummary, ...]:
        return self._store.list_records(workspace_root=self._store.workspace_root)

    def list_records(
        self, *, all_workspaces: bool = False
    ) -> tuple[TransactionSummary, ...]:
        """Distinguish interrupted publications from active writers for status only."""
        rows = (
            self._store.list_records() if all_workspaces else self._workspace_records()
        )
        incomplete = self._incomplete_edits(
            {row.workspace_root for row in rows if row.busy}
        )
        if not incomplete:
            return rows
        return tuple(
            replace(row, incomplete=True)
            if row.busy and row.edit_id in incomplete
            else row
            for row in rows
        )

    def _incomplete_edits(self, flagged: set[str]) -> set[EditId]:
        """Recheck flags under each available lock after the initial status snapshot."""
        incomplete: set[EditId] = set()
        for root in flagged:
            with try_workspace_lock(Path(root)) as acquired:
                if acquired:
                    current = self._store.list_records(workspace_root=root)
                    incomplete.update(row.edit_id for row in current if row.busy)
        return incomplete

    def sweep_expired(
        self,
        *,
        older_than: timedelta | None = None,
        all_workspaces: bool = False,
        compact: bool = False,
    ) -> int:
        """Collect eligible history without changing workspace files."""
        if older_than is not None and older_than < timedelta(0):
            raise InputError(
                InputErrorCode.INVALID_OPERATION, "older_than cannot be negative."
            )
        return self._store.sweep_expired(
            workspace_root=None if all_workspaces else self._store.workspace_root,
            older_than=older_than,
            compact=compact,
        )

    def prepare(
        self,
        steps: tuple[Step, ...],
        *,
        select: str | None = None,
        patch: bool = False,
        max_lines: int | None = None,
        limit: int | None = None,
        max_page_bytes: int | None = None,
        max_noop_examples: int | None = None,
    ) -> PreparedEdit | NoopResult:
        """Review one ordered request before registering it under a single ID."""
        query = VfsQuery(
            select=select,
            patch=patch,
            max_lines=max_lines,
            limit=limit,
            max_page_bytes=max_page_bytes,
        )
        with self._workspace_lock:
            check_cancellation()
            session = self._open_session()
            planned = plan(session, steps)
            if isinstance(planned, NoopResult):
                return NoopResult(
                    warnings=_noop_warnings(planned.warnings, max_noop_examples)
                )
            pending, candidate, skipped = planned
            review = candidate.review(session.workspace)
            lines = review.line_totals()
            edit_id, collection = self._store.register(pending, diff_stats=lines)
            warnings = (
                candidate.effects.warnings
                + _noop_warnings(skipped, max_noop_examples)
                + collection
            )
            stats = candidate.batch.file_change_counts()
            try:
                page, warnings = _review_page(
                    review,
                    query,
                    edit_id=edit_id,
                    mode=PreviewMode.PREVIEW,
                    status=TransactionStatus.PENDING.value,
                    steps=pending.steps,
                    stats=stats,
                    warnings=warnings,
                )
            except (InputError, StorageError) as error:
                message = f"Prepared edit {edit_id}. Inspect it with query {edit_id}. {error.detail}"
                if isinstance(error, StorageError):
                    raise StorageError(error.code, message) from error
                raise InputError(error.code, message) from error
            return PreparedEdit(
                edit_id=edit_id,
                warnings=warnings,
                stats=stats,
                replacements=candidate.effects.replacements,
                diff_stats=lines,
                items=page.items,
                truncated=page.truncated,
                next_skip=page.next_skip,
                patch_error=review.patch_error if patch else None,
            )

    def query(
        self, ref: EditRef, *, path: VfsPath | None = None, query: VfsQuery
    ) -> EditResult:
        """Review the edit itself or read one node in its projected workspace."""
        if path is not None and query.patch:
            raise InputError(
                InputErrorCode.INVALID_QUERY, "Patch export requires a bare edit ID."
            )
        with self._workspace_lock:
            check_cancellation()
            edit_id = self._resolve_edit_ref(ref)
            status, tx = self._store.require(edit_id)
            session = self._open_session()
            mode = PreviewMode.PREVIEW
            if isinstance(tx, PendingTransaction):
                candidate = _validate(tx.replay, session)
                if path is not None:
                    workspace = ProjectedWorkspace(session.workspace, candidate.batch)
                    page = query_vfs(workspace, query, root=path)
                    return EditResult.from_page(
                        page, edit_id, mode, candidate.effects.warnings
                    )
            elif path is not None:
                _validate(tx.verify_applied, session)
                page = query_vfs(session.workspace, query, root=path)
                return EditResult.from_page(page, edit_id, mode, tx.summary.warnings)
            else:
                candidate = _validate(
                    tx.prepare_undo, session, TransactionCode.UNDO_FILE_CHANGED
                ).inverse
                mode = PreviewMode.UNDO_PREVIEW

            review = candidate.review(session.workspace)
            page, warnings = _review_page(
                review,
                query,
                edit_id=edit_id,
                mode=mode,
                status=status.value,
                steps=tx.steps,
                stats=candidate.batch.file_change_counts(),
                warnings=candidate.effects.warnings,
            )
            return EditResult.from_page(
                page,
                edit_id,
                mode,
                warnings,
                patch_error=review.patch_error if query.patch else None,
            )

    def apply(self, edit_id: EditRef) -> ApplyResult:
        """Revalidate and publish a pending edit, or verify an already-committed edit without writing."""
        with self._workspace_lock:
            check_cancellation()
            edit_id = self._resolve_edit_ref(edit_id)
            _, tx = self._store.require(edit_id)
            session = self._open_session()
            if isinstance(tx, CommittedTransaction):
                _validate(tx.verify_applied, session)
                effects = tx.summary
                return ApplyResult(
                    edit_id=edit_id,
                    status=ApplyStatus.VERIFIED,
                    replacements=effects.replacements,
                    warnings=effects.warnings,
                )
            validated = _validate(tx.revalidate, session)
            check_cancellation()
            with self._store.publication(edit_id) as guard, defer_sigint():
                evidence = session.publish(validated.candidate.batch)
                guard.mark_published()
                committed = validated.commit(evidence)
                guard.complete_commit(committed)
            effects = validated.candidate.effects
            return ApplyResult(
                edit_id=edit_id,
                status=ApplyStatus.APPLIED,
                stats=committed.stats,
                replacements=effects.replacements,
                warnings=(*effects.warnings, *committed.evidence.cleanup_warnings),
            )

    def undo(self, edit_id: EditRef) -> ApplyResult:
        """Retain the review under its original ID, even after repeated undo."""
        with self._workspace_lock:
            check_cancellation()
            edit_id = self._resolve_edit_ref(edit_id)
            prior = self._store.begin_undo(edit_id)
            if prior is not TransactionStatus.COMMITTED:
                return ApplyResult(
                    edit_id=edit_id,
                    status=ApplyStatus.UNDONE
                    if prior is TransactionStatus.PENDING
                    else ApplyStatus.NOOP,
                )
            tx = self._store.get_if_present(edit_id)
            if tx is None:
                return ApplyResult(edit_id=edit_id, status=ApplyStatus.NOOP)
            assert isinstance(tx, CommittedTransaction)
            session = self._open_session()
            validated = _validate(
                tx.prepare_undo, session, TransactionCode.UNDO_FILE_CHANGED
            )
            check_cancellation()
            with ExitStack() as stack:
                try:
                    guard = stack.enter_context(self._store.publication(edit_id))
                except TransactionError as err:
                    # GC can collect the row between inverse validation and guard entry.
                    if (
                        err.code is not TransactionCode.EDIT_EXPIRED
                        or self._store.get_if_present(edit_id) is not None
                    ):
                        raise
                    return ApplyResult(edit_id=edit_id, status=ApplyStatus.NOOP)
                stack.enter_context(defer_sigint())
                cleanup_warnings = _publish_inverse(session, validated, guard)
            inverse = validated.inverse
            return ApplyResult(
                edit_id=edit_id,
                status=ApplyStatus.UNDONE,
                stats=inverse.batch.file_change_counts(),
                replacements=inverse.effects.replacements,
                warnings=(*inverse.effects.warnings, *cleanup_warnings),
            )
