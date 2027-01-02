"""Contract for retained reviews, publication and history."""

from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from ..common import EditId
from ..errors import StorageError, StorageErrorCode

if TYPE_CHECKING:
    from ..engine import (
        AppliedEdit,
        CommittedTransaction,
        PendingTransaction,
        TransactionRecord,
    )

__all__ = [
    "DEFAULT_TRANSACTION_TTL",
    "PublicationGuard",
    "TransactionStatus",
    "TransactionStore",
    "TransactionSummary",
    "normalize_utc",
]

DEFAULT_TRANSACTION_TTL = timedelta(days=1)


def normalize_utc(value: datetime) -> datetime:
    """Convert naive or offset-aware timestamps to UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class TransactionStatus(StrEnum):
    """Persisted transaction lifecycle status."""

    PENDING = "pending"
    COMMITTED = "committed"
    UNDONE = "undone"

    @classmethod
    def parse(cls, raw: str) -> TransactionStatus:
        """Report unknown persisted states as store corruption."""
        if raw not in cls:
            raise StorageError(
                StorageErrorCode.STORE_ERROR,
                f"Corrupt edit status in state.db: {raw!r}",
            )
        return cls(raw)


@dataclass(frozen=True, slots=True, kw_only=True)
class TransactionSummary:
    """Public metadata projection for CLI status without exposing internal batches or guards.

    `incomplete` defaults to `False` from the store; `Backend.list_records` sets it to
    `True` after confirming via `try_workspace_lock` that a `busy=True` edit is abandoned.
    """

    edit_id: EditId
    workspace_root: str
    status: TransactionStatus
    busy: bool
    incomplete: bool = False
    created_at: datetime
    updated_at: datetime
    uncertain_paths: tuple[str, ...] = ()
    diff_stats: str = ""

    def to_dict(self, *, ref: str | None = None) -> dict[str, object]:
        """Return the structured JSON wire dictionary for status listings."""
        return {
            "ref": ref,
            "edit_id": self.edit_id,
            "workspace_root": self.workspace_root,
            "status": self.status.value,
            "busy": self.busy,
            "incomplete": self.incomplete,
            "diff_stats": self.diff_stats,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "uncertain_paths": list(self.uncertain_paths),
        }


class PublicationGuard(Protocol):
    """Scoped store guard managing busy state and post-publication completion."""

    def mark_published(self) -> None:
        """Record that workspace writes succeeded so subsequent cancellation never clears busy=0."""
        ...

    def complete_commit(self, committed: CommittedTransaction) -> None:
        """Atomically persist CommittedTransaction and clear busy=0."""
        ...

    def complete_undo(self, pending: PendingTransaction) -> None:
        """Atomically retain the forward review as undone and clear busy."""
        ...


class TransactionStore(Protocol):
    """Persistence port for retained reviews, publication and garbage collection."""

    @property
    def workspace_root(self) -> str:
        """Canonical workspace root key scoped by this store instance."""
        ...

    def register(
        self, tx: PendingTransaction, *, diff_stats: str
    ) -> tuple[EditId, tuple[str, ...]]:
        """Return the full ID and any warnings about recently collected history."""
        ...

    def require(self, edit_id: EditId) -> tuple[TransactionStatus, TransactionRecord]:
        """Read status and record from one snapshot without refreshing retention."""
        ...

    def require_for_query(
        self, edit_id: EditId, *, need_undo_history: bool
    ) -> tuple[TransactionStatus, TransactionRecord, tuple[AppliedEdit, ...]]:
        """Read status, record, and any later committed edits from one snapshot."""
        ...

    def load_for_undo(
        self, edit_id: EditId
    ) -> tuple[CommittedTransaction, tuple[AppliedEdit, ...]] | None:
        """Read a committed edit and its later committed edits from one snapshot, or None if absent."""
        ...

    def get_if_present(self, edit_id: EditId) -> TransactionRecord | None:
        """Pure read: return None if globally absent, raise EDIT_EXPIRED on wrong workspace."""
        ...

    def begin_undo(self, edit_id: EditId) -> TransactionStatus | None:
        """Return the prior state and mark a pending review undone without loading it."""
        ...

    def publication(self, edit_id: EditId) -> AbstractContextManager[PublicationGuard]:
        """Scope busy=1 state and atomic commit or undo for one publication."""
        ...

    def list_records(
        self, *, workspace_root: str | None = None
    ) -> tuple[TransactionSummary, ...]:
        """Return retained transaction summaries ordered by created_at DESC, rowid DESC."""
        ...

    def busy_edit_ids(self, workspace_root: str) -> frozenset[EditId]:
        """Return edit IDs currently marked busy=1 for one canonical workspace root."""
        ...

    def sweep_expired(
        self,
        *,
        workspace_root: str | None = None,
        older_than: timedelta | None = None,
        compact: bool = False,
    ) -> int:
        """Delete eligible rows under the publication lock rules and optionally VACUUM."""
        ...
