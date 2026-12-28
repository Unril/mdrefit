"""Coordinate locked preview, apply, retry, and undo flows behind EditId handles."""

__lazy_modules__ = [
    "mdrefit.engine",
    "mdrefit.jq.records",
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
from functools import partial
from pathlib import Path
from typing import Protocol, TypedDict

from .common import ChangeView, ContentView, EditId, EditRef, View
from .domain.changes import FileChangeStats
from .domain.intents import Step
from .domain.paths import VfsPath
from .domain.preview import Review, diff_stats
from .domain.workspace import VirtualWorkspace
from .engine import (
    CommitCandidate,
    CommittedTransaction,
    NoopResult,
    PendingTransaction,
    ValidatedUndo,
    plan,
)
from .errors import (
    ConflictError,
    InputError,
    InputErrorCode,
    Reason,
    TransactionCode,
    TransactionError,
)
from .jq.records import LazyRecord
from .persistence import DEFAULT_TRANSACTION_TTL
from .persistence.store import (
    PublicationGuard,
    SqliteTransactionStore,
    TransactionStatus,
    TransactionStore,
    TransactionSummary,
)
from .query import QueryMeta, QueryPage, QueryRoot, VfsQuery, query_vfs
from .storage.compensation import RestoredPublicationError
from .storage.filesystem import FileSystem
from .storage.fs_staging import defer_sigint
from .storage.locks import WorkspaceLock, check_cancellation, try_workspace_lock
from .storage.projection import ProjectedWorkspace, affected_files
from .storage.workspace import McpWorkspace, WorkspaceInfo, resolve_cli_workspace

__all__ = [
    "ApplyResult",
    "ApplyStatus",
    "Backend",
    "EditBackend",
    "EditId",
    "EditResult",
    "FileChangeStats",
    "McpWorkspace",
    "NoopResult",
    "PreparedEdit",
    "PreviewMode",
    "TransactionStatus",
    "TransactionStore",
    "TransactionSummary",
    "WorkspaceInfo",
    "dispatch_query",
    "open_live_workspace",
    "resolve_cli_workspace",
    "resolve_edit_ref",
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
        view: View = ChangeView.FILES,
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
    if address.ref is None:
        return query_vfs(
            open_workspace(workspace), query, roots=(address.path or VfsPath(),)
        )
    return open_backend(workspace).query(address.ref, path=address.path, query=query)


def resolve_edit_ref(
    ref: EditRef, list_records: Callable[[], tuple[TransactionSummary, ...]]
) -> EditId:
    """Resolve under the workspace lock, including references from direct callers."""
    if not isinstance(ref, EditId):
        ref = EditRef.parse(ref)
    if isinstance(ref, EditId):
        return ref
    summaries = list_records()
    if ref.startswith("-"):
        count = len(summaries)
        digits = ref[1:]
        if len(digits) <= len(str(count)) and 1 <= (position := int(digits)) <= count:
            return summaries[position - 1].edit_id
        raise TransactionError(
            TransactionCode.EDIT_EXPIRED,
            f"No transaction at index {ref} (workspace has {count} transaction(s)).",
        )
    matches = [row.edit_id for row in summaries if row.edit_id.startswith(ref)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise TransactionError(
            TransactionCode.EDIT_EXPIRED,
            f"No retained edit matching prefix '{ref}'.",
        )
    preview = ", ".join(matches[:5])
    suffix = f" (+{len(matches) - 5} more)" if len(matches) > 5 else ""
    raise ConflictError(
        Reason.AMBIGUOUS,
        f"Ambiguous edit ID prefix '{ref}' matches {preview}{suffix}. Pass more characters.",
    )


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


def _content_page(
    workspace: VirtualWorkspace,
    query: VfsQuery,
    path: VfsPath | None,
    affected: Callable[[], tuple[VfsPath, ...]],
) -> QueryPage[object]:
    roots: tuple[VfsPath, ...]
    if path is not None:
        roots = (path,)
    elif query.view == ContentView.BROKEN_LINKS:
        roots = (VfsPath(),)
    else:
        roots = affected()
    return query_vfs(workspace, query, roots=roots)


def _noop_warnings(skipped: tuple[str, ...], limit: int | None) -> tuple[str, ...]:
    """Sample skipped steps before merging them with safety and review warnings."""
    if limit is None or len(skipped) <= limit:
        return skipped
    return (*skipped[:limit], f"Showing {limit} of {len(skipped)} no-op steps.")


def _review_page(
    session: FileSystem,
    candidate: CommitCandidate,
    query: VfsQuery,
    path: VfsPath | None,
    mode: PreviewMode,
) -> tuple[QueryPage[object], tuple[str, ...], Review | None]:
    warnings = candidate.effects.warnings
    if isinstance(query.view, ContentView):
        workspace = ProjectedWorkspace(session.workspace, candidate.batch)
        return (
            _content_page(workspace, query, path, workspace.affected_files),
            warnings,
            None,
        )
    review = Review.select(
        candidate.batch_preview(), candidate.effects, session.workspace, path
    )
    records = partial(
        review.records,
        view=query.view,
        max_lines=query.max_lines,
        defer=LazyRecord if query.select is not None else None,
    )
    page = query_vfs(session.workspace, query, changes=records)
    if query.select is not None or query.slurp:
        shown = None
    elif query.view == ChangeView.STATS and page.items:
        shown = review.selected_count
    else:
        shown = len(page.items)
    total = review.total
    if shown == total:
        return page, warnings, review
    action = "Applying" if mode == PreviewMode.PREVIEW else "Undoing"
    if shown is None:
        warning = f"{action} this edit changes {total} {review.unit}."
    else:
        warning = f"Showing {shown} of {total} {review.unit}. {action} this edit changes all {total}."
    return page, (*warnings, warning), review


class _PageFields(TypedDict):
    items: tuple[object, ...]
    truncated: bool
    next_skip: int | None
    meta: QueryMeta | None
    patch_error: str | None


def _page_fields(page: QueryPage[object], review: Review | None) -> _PageFields:
    return _PageFields(
        items=page.items,
        truncated=page.truncated,
        next_skip=page.next_skip,
        meta=page.meta,
        patch_error=review.patch_error if review else None,
    )


def _result(
    page: QueryPage[object],
    edit_id: EditId,
    mode: PreviewMode,
    warnings: tuple[str, ...],
    review: Review | None = None,
) -> EditResult:
    return EditResult(
        edit_id=edit_id,
        mode=mode,
        warnings=warnings,
        **_page_fields(page, review),
    )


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

    def open_workspace(self) -> VirtualWorkspace:
        """Open a fresh read-only VirtualWorkspace view without exposing storage types."""
        return self._open_session().workspace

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
        view: View = ChangeView.FILES,
        max_lines: int | None = None,
        limit: int | None = None,
        max_page_bytes: int | None = None,
        max_noop_examples: int | None = None,
    ) -> PreparedEdit | NoopResult:
        """Review one ordered request before registering it under a single ID."""
        query = VfsQuery(
            view=view, max_lines=max_lines, limit=limit, max_page_bytes=max_page_bytes
        )
        query.validate()
        with self._workspace_lock:
            check_cancellation()
            session = self._open_session()
            planned = plan(session, steps)
            if isinstance(planned, NoopResult):
                return NoopResult(
                    warnings=_noop_warnings(planned.warnings, max_noop_examples)
                )
            pending, candidate, skipped = planned
            page, warnings, review = _review_page(
                session, candidate, query, None, PreviewMode.PREVIEW
            )
            lines = (
                review.line_totals()
                if review
                else diff_stats(candidate.batch_preview())
            )
            edit_id, collection = self._store.register(pending, diff_stats=lines)
            return PreparedEdit(
                edit_id=edit_id,
                warnings=warnings
                + _noop_warnings(skipped, max_noop_examples)
                + collection,
                stats=candidate.batch.file_change_counts(),
                replacements=candidate.effects.replacements,
                diff_stats=lines,
                **_page_fields(page, review),
            )

    def query(
        self, ref: EditRef, *, path: VfsPath | None = None, query: VfsQuery
    ) -> EditResult:
        """Inspect a retained edit without refreshing history.

        For a committed edit, change views preview undo and content views
        verify the applied workspace before reading it.
        """
        with self._workspace_lock:
            check_cancellation()
            edit_id = resolve_edit_ref(ref, self._workspace_records)
            tx = self._store.require(edit_id)
            session = self._open_session()
            mode = PreviewMode.PREVIEW
            if isinstance(tx, PendingTransaction):
                candidate = _validate(tx.replay, session)
            elif isinstance(query.view, ChangeView):
                candidate = _validate(
                    tx.prepare_undo, session, TransactionCode.UNDO_FILE_CHANGED
                ).inverse
                mode = PreviewMode.UNDO_PREVIEW
            else:
                _validate(tx.verify_applied, session)
                page = _content_page(
                    session.workspace, query, path, partial(affected_files, tx.evidence)
                )
                return _result(page, edit_id, mode, tx.summary.warnings)
            page, warnings, review = _review_page(session, candidate, query, path, mode)
            return _result(page, edit_id, mode, warnings, review)

    def apply(self, edit_id: EditRef) -> ApplyResult:
        """Revalidate and publish a pending edit, or verify an already-committed edit without writing."""
        with self._workspace_lock:
            check_cancellation()
            edit_id = resolve_edit_ref(edit_id, self._workspace_records)
            tx = self._store.require(edit_id)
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
            edit_id = resolve_edit_ref(edit_id, self._workspace_records)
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
