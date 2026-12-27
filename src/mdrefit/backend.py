"""Coordinate locked preview, apply, retry, and undo flows behind EditId handles."""

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from .common import EditId, EditRef, parse_edit_ref
from .domain.intents import Operation
from .domain.paths import VirtualWorkspace
from .domain.preview import Diff, DiffMode, PreviewOptions
from .engine import (
    CommitCandidate,
    CommittedTransaction,
    PendingTransaction,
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
from .persistence.store import (
    DEFAULT_TRANSACTION_TTL,
    SqliteTransactionStore,
    TransactionStatus,
    TransactionStore,
    TransactionSummary,
)
from .storage.batch import FileBatch
from .storage.filesystem import FileSystem, StorageSession
from .storage.fs_staging import defer_sigint
from .storage.locks import WorkspaceLock, check_cancellation
from .storage.workspace import resolve_workspace_detail

__all__ = [
    "ApplyResult",
    "ApplyStatus",
    "Backend",
    "DiffMode",
    "EditBackend",
    "EditId",
    "EditResult",
    "FileChangeStats",
    "PreviewMode",
    "PreviewOptions",
    "TransactionStatus",
    "TransactionStore",
    "TransactionSummary",
    "WorkspaceInfo",
    "WorkspaceRoots",
    "resolve_edit_ref",
]


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkspaceRoots:
    """Candidate workspace roots passed to Backend resolution factories."""

    explicit: str | None = None
    explicit_source: str = "argument"
    client: str | Sequence[str] | None = None
    client_source: str = "client"
    cwd: str | Path | None = None
    require_absolute: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkspaceInfo:
    """Resolved canonical workspace root path paired with its selection source."""

    root: str
    source: str


class PreviewMode(StrEnum):
    """Result mode returned by prepare and preview_transaction."""

    PREVIEW = "preview"
    UNDO_PREVIEW = "undo_preview"


class ApplyStatus(StrEnum):
    """Short execution status returned by apply and undo."""

    APPLIED = "applied"
    VERIFIED = "verified"
    UNDONE = "undone"
    DISCARDED = "discarded"
    NOOP = "noop"


@dataclass(frozen=True, slots=True, kw_only=True)
class FileChangeStats:
    """Files-only counts (single bucket per file; moved overrides modified)."""

    modified: int = 0
    added: int = 0
    deleted: int = 0
    moved: int = 0

    @classmethod
    def from_batch(cls, batch: FileBatch) -> FileChangeStats:
        """Compute single-bucket files-only stats from a compiled FileBatch."""
        modified, added, deleted, moved = batch.file_change_counts()
        return cls(modified=modified, added=added, deleted=deleted, moved=moved)

    def to_dict(self) -> dict[str, int]:
        """Return the wire dictionary representation of file change counts."""
        return {
            "modified": self.modified,
            "added": self.added,
            "deleted": self.deleted,
            "moved": self.moved,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class EditResult:
    """Public preview response exposing summary, diff, warnings, stats, and counts."""

    edit_id: EditId
    mode: PreviewMode = PreviewMode.PREVIEW
    summary: str
    diff: str = ""
    warnings: tuple[str, ...]
    stats: FileChangeStats = field(default_factory=FileChangeStats)
    replacements: int | None = None
    diff_stats: str = ""

    def to_dict(self) -> dict[str, object]:
        """Return the public wire dictionary shared by CLI JSON and MCP responses."""
        return {
            "edit_id": str(self.edit_id),
            "mode": self.mode.value,
            "summary": self.summary,
            "diff": self.diff,
            "warnings": list(self.warnings),
            "stats": self.stats.to_dict(),
            "replacements": self.replacements,
            "diff_stats": self.diff_stats,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class ApplyResult:
    """Compact execution response for apply and undo without diff bodies or verbose file lists."""

    edit_id: EditId
    status: ApplyStatus
    stats: FileChangeStats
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


_DEFAULT_ROOTS = WorkspaceRoots()
_DEFAULT_PREVIEW = PreviewOptions()


class EditBackend(Protocol):
    """Edit and history operations shared by the CLI and MCP adapters."""

    def list_records(
        self, *, all_workspaces: bool = False
    ) -> tuple[TransactionSummary, ...]:
        """Return non-expired (plus busy=1) transaction summaries ordered newest-first (`updated_at DESC, rowid DESC`)."""
        ...

    def sweep_expired(
        self,
        *,
        older_than: timedelta | None = None,
        include_busy: bool = False,
        all_workspaces: bool = False,
        compact: bool = False,
    ) -> int:
        """Delete expired transaction records and optionally compact the database."""
        ...

    def prepare(
        self,
        *operations: Operation,
        include_ignored_glob: str | None = None,
        repair_links: bool = True,
        preview: PreviewOptions = _DEFAULT_PREVIEW,
    ) -> EditResult:
        """Plan operations without writing, register a pending EditId, and return preview details."""
        ...

    def preview_transaction(
        self,
        edit_id: EditRef,
        *,
        preview: PreviewOptions = _DEFAULT_PREVIEW,
    ) -> EditResult:
        """Re-preview a pending edit or preview a committed edit's reversed undo diff without updating TTL."""
        ...

    def apply(self, edit_id: EditRef) -> ApplyResult:
        """Publish a pending edit or idempotently verify a committed one."""
        ...

    def undo(self, edit_id: EditRef) -> ApplyResult:
        """Reverse a committed edit, discard a pending one, or return NOOP for an absent valid 8-hex ID."""
        ...


def resolve_edit_ref(backend: EditBackend, ref: EditRef) -> EditId:
    """Resolve under the workspace lock, including references from direct callers."""
    if not isinstance(ref, EditId):
        ref = parse_edit_ref(ref)
    if isinstance(ref, EditId):
        return ref
    summaries = backend.list_records()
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
            f"No active transaction matching prefix '{ref}'.",
        )
    preview = ", ".join(matches[:5])
    suffix = f" (+{len(matches) - 5} more)" if len(matches) > 5 else ""
    raise ConflictError(
        Reason.AMBIGUOUS,
        f"Ambiguous edit ID prefix '{ref}' matches {preview}{suffix}. Pass more characters.",
    )


def _translate_conflict[T](code: TransactionCode, action: Callable[[], T]) -> T:
    """Run action and translate ConflictError to TransactionError preserving reason and cause."""
    try:
        return action()
    except ConflictError as err:
        raise TransactionError(code, str(err), reason=err.reason) from err


def _resolve_detail(roots: WorkspaceRoots) -> tuple[Path, str]:
    """Resolve a WorkspaceRoots specification into `(canonical_path, source_label)`."""
    return resolve_workspace_detail(
        explicit=roots.explicit,
        explicit_source=roots.explicit_source,
        client=roots.client,
        client_source=roots.client_source,
        cwd=roots.cwd,
        require_absolute=roots.require_absolute,
    )


def _resolve_root(roots: WorkspaceRoots) -> Path:
    """Resolve a WorkspaceRoots specification into a canonical Path."""
    return _resolve_detail(roots)[0]


def _edit_result(
    edit_id: EditId, mode: PreviewMode, candidate: CommitCandidate, rendered: Diff
) -> EditResult:
    """Construct a public EditResult from a planned/revalidated CommitCandidate and rendered Diff."""
    stats = FileChangeStats.from_batch(candidate.batch)
    warnings = candidate.effects.warnings
    if rendered.filtered_counts is not None:
        shown, total = rendered.filtered_counts
        unit = "files" if total == sum(stats.to_dict().values()) else "entries"
        action = "Applying" if mode is PreviewMode.PREVIEW else "Undoing"
        warnings = (
            *warnings,
            f"Showing {shown} of {total} {unit}. {action} this edit changes all {total}.",
        )
    return EditResult(
        edit_id=edit_id,
        mode=mode,
        summary=rendered.summary,
        diff=rendered.diff,
        warnings=warnings,
        stats=stats,
        replacements=candidate.effects.replacements,
        diff_stats=rendered.diff_stats,
    )


class Backend:
    """Implement EditBackend with WorkspaceLock coordination, error translation, and guarded publication."""

    def __init__(
        self,
        open_session: Callable[[], StorageSession],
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
        return cls(
            lambda: FileSystem(canonical),
            SqliteTransactionStore(canonical, ttl=ttl),
            WorkspaceLock(canonical),
        )

    @classmethod
    def for_roots(
        cls,
        roots: WorkspaceRoots = _DEFAULT_ROOTS,
        *,
        ttl: timedelta | None = DEFAULT_TRANSACTION_TTL,
    ) -> Backend:
        """Resolve a workspace root by precedence and wire Backend with global SQLite state."""
        return cls.for_workspace(_resolve_root(roots), ttl=ttl)

    @classmethod
    def open_workspace_for_roots(
        cls,
        roots: WorkspaceRoots = _DEFAULT_ROOTS,
    ) -> VirtualWorkspace:
        """Open a read-only VirtualWorkspace without instantiating SqliteTransactionStore."""
        return FileSystem(_resolve_root(roots))

    @classmethod
    def resolve_workspace_info(
        cls,
        roots: WorkspaceRoots = _DEFAULT_ROOTS,
    ) -> WorkspaceInfo:
        """Resolve a workspace root and return WorkspaceInfo without creating state."""
        resolved, source = _resolve_detail(roots)
        return WorkspaceInfo(root=str(resolved), source=source)

    def open_workspace(self) -> VirtualWorkspace:
        """Open a fresh read-only VirtualWorkspace view without exposing storage types."""
        return self._open_session()

    def list_records(
        self, *, all_workspaces: bool = False
    ) -> tuple[TransactionSummary, ...]:
        """Return non-expired (plus busy=1) summaries ordered newest-first (`updated_at DESC, rowid DESC`)."""
        scope = None if all_workspaces else self._store.workspace_root
        return self._store.list_records(workspace_root=scope)

    def sweep_expired(
        self,
        *,
        older_than: timedelta | None = None,
        include_busy: bool = False,
        all_workspaces: bool = False,
        compact: bool = False,
    ) -> int:
        """Sweep expired transaction records, locking strictly for single-workspace busy cleanup."""
        if older_than is not None and older_than < timedelta(0):
            raise InputError(
                InputErrorCode.INVALID_OPERATION, "older_than cannot be negative."
            )
        if include_busy and all_workspaces:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "Cannot combine include_busy=True with all_workspaces=True; target one workspace with -W PATH.",
            )
        ws_root = None if all_workspaces else self._store.workspace_root
        guard: AbstractContextManager[object] = (
            self._workspace_lock if include_busy else nullcontext()
        )
        with guard:
            if include_busy:
                check_cancellation()
            return self._store.sweep_expired(
                workspace_root=ws_root,
                older_than=older_than,
                include_busy=include_busy,
                compact=compact,
            )

    def prepare(
        self,
        *operations: Operation,
        include_ignored_glob: str | None = None,
        repair_links: bool = True,
        preview: PreviewOptions = _DEFAULT_PREVIEW,
    ) -> EditResult:
        """Plan operations once under the workspace lock, validate preview options, and register a pending EditId."""
        preview.validate()
        with self._workspace_lock:
            check_cancellation()
            session = self._open_session()
            pending, candidate = plan(
                session,
                operations,
                repair_links=repair_links,
                include_ignored_glob=include_ignored_glob,
            )
            rendered = candidate.render_preview(preview)
            edit_id = self._store.register(pending, diff_stats=rendered.compact_stats)
            return _edit_result(edit_id, PreviewMode.PREVIEW, candidate, rendered)

    def preview_transaction(
        self,
        edit_id: EditRef,
        *,
        preview: PreviewOptions = _DEFAULT_PREVIEW,
    ) -> EditResult:
        """Re-preview a pending edit or preview a committed edit's undo diff without resetting updated_at."""
        preview.validate()
        with self._workspace_lock:
            check_cancellation()
            edit_id = resolve_edit_ref(self, edit_id)
            tx = self._store.require(edit_id)
            session = self._open_session()
            if isinstance(tx, PendingTransaction):
                validated = _translate_conflict(
                    TransactionCode.FILE_CHANGED, lambda: tx.revalidate(session)
                )
                candidate = validated.candidate
                mode = PreviewMode.PREVIEW
            else:
                validated_undo = _translate_conflict(
                    TransactionCode.UNDO_FILE_CHANGED,
                    lambda: tx.prepare_undo(session),
                )
                candidate = validated_undo.inverse
                mode = PreviewMode.UNDO_PREVIEW
            rendered = candidate.render_preview(preview)
            return _edit_result(edit_id, mode, candidate, rendered)

    def _verify_committed(
        self, edit_id: EditId, tx: CommittedTransaction, session: StorageSession
    ) -> ApplyResult:
        """Verify an already-committed edit without publishing, returning zeroed stats."""
        _translate_conflict(
            TransactionCode.FILE_CHANGED, lambda: tx.verify_applied(session)
        )
        effects = tx.effects
        return ApplyResult(
            edit_id=edit_id,
            status=ApplyStatus.VERIFIED,
            stats=FileChangeStats(),
            replacements=effects.replacements,
            warnings=effects.warnings,
        )

    def apply(self, edit_id: EditRef) -> ApplyResult:
        """Revalidate and publish a pending edit, or verify an already-committed edit without writing."""
        with self._workspace_lock:
            check_cancellation()
            edit_id = resolve_edit_ref(self, edit_id)
            tx = self._store.require(edit_id)
            session = self._open_session()
            if isinstance(tx, CommittedTransaction):
                return self._verify_committed(edit_id, tx, session)
            validated = _translate_conflict(
                TransactionCode.FILE_CHANGED, lambda: tx.revalidate(session)
            )
            check_cancellation()
            with self._store.publication(edit_id) as guard, defer_sigint():
                evidence = session.publish(validated.candidate.batch)
                guard.mark_published()
                committed = validated.commit(evidence)
                guard.complete_commit(committed)
            effects = committed.effects
            return ApplyResult(
                edit_id=edit_id,
                status=ApplyStatus.APPLIED,
                stats=FileChangeStats.from_batch(validated.candidate.batch),
                replacements=effects.replacements,
                warnings=(*effects.warnings, *committed.evidence.cleanup_warnings),
            )

    def undo(self, edit_id: EditRef) -> ApplyResult:
        """Reverse a committed edit, discard a pending one, or return NOOP for an absent valid 8-hex ID."""
        with self._workspace_lock:
            check_cancellation()
            edit_id = resolve_edit_ref(self, edit_id)
            tx = self._store.get_if_present(edit_id)
            if tx is None:
                return ApplyResult(
                    edit_id=edit_id,
                    status=ApplyStatus.NOOP,
                    stats=FileChangeStats(),
                    warnings=(),
                )
            if isinstance(tx, PendingTransaction):
                self._store.discard(edit_id)
                return ApplyResult(
                    edit_id=edit_id,
                    status=ApplyStatus.DISCARDED,
                    stats=FileChangeStats(),
                    warnings=(),
                )
            session = self._open_session()
            validated_undo = _translate_conflict(
                TransactionCode.UNDO_FILE_CHANGED, lambda: tx.prepare_undo(session)
            )
            check_cancellation()
            with self._store.publication(edit_id) as guard, defer_sigint():
                try:
                    evidence = (
                        session.publish(validated_undo.inverse.batch)
                        if validated_undo.inverse.has_writes
                        else None
                    )
                except TransactionError as err:
                    if err.code is TransactionCode.FILE_CHANGED:
                        raise TransactionError(
                            TransactionCode.UNDO_FILE_CHANGED,
                            str(err).removeprefix("FILE_CHANGED: "),
                            reason=err.reason,
                            uncertain_paths=err.uncertain_paths,
                        ) from err
                    raise
                guard.mark_published()
                guard.complete_undo()
            effects = validated_undo.inverse.effects
            cleanup_warnings = evidence.cleanup_warnings if evidence is not None else ()
            return ApplyResult(
                edit_id=edit_id,
                status=ApplyStatus.UNDONE,
                stats=FileChangeStats.from_batch(validated_undo.inverse.batch),
                replacements=effects.replacements,
                warnings=(*effects.warnings, *cleanup_warnings),
            )
