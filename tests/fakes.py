"""In-memory collaborators for CLI and MCP integration tests."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import NamedTuple

from mdrefit.backend import (
    ApplyResult,
    ApplyStatus,
    EditResult,
    FileChangeStats,
    PreparedEdit,
    PreviewMode,
)
from mdrefit.common import EditId, EditRef
from mdrefit.domain.intents import Patch, Step, Update
from mdrefit.domain.paths import VfsPath
from mdrefit.errors import InputError, InputErrorCode, MdrefitError
from mdrefit.persistence.store import TransactionStatus, TransactionSummary
from mdrefit.query import QueryPage, QueryRoot, VfsQuery, query_vfs
from mdrefit.storage.filesystem import FileSystem, Snapshot, Workspace

_DIFF_HEADER = (
    "diff --git a/docs/guide.md b/docs/guide.md\n--- a/docs/guide.md\n+++ b/docs/guide.md\n"
    "@@ -1 +1 @@\n"
)
DEFAULT_DIFF = _DIFF_HEADER + "-old\n+new\n"
DEFAULT_UNDO_DIFF = _DIFF_HEADER + "-new\n+old\n"


def snapshot_workspace(docs: Mapping[str, str | bytes]) -> Workspace:
    """Read fixture files through the same workspace implementation as disk queries."""
    files = {
        PurePosixPath(name): content.encode() if isinstance(content, str) else content
        for name, content in docs.items()
    }
    return FileSystem(Snapshot(files)).workspace


def _review_page(
    query: VfsQuery, diff: str, warnings: tuple[str, ...]
) -> tuple[QueryPage[object], tuple[str, ...]]:
    item: dict[str, object] = {
        "path": "docs/guide.md",
        "action": "modify",
        "added": 1,
        "removed": 1,
        "derived": False,
    }
    if query.selection is not None:
        page = query.paginate(
            query.selection.run(
                {
                    "changes": [{**item, "diff": diff, "trimmed": diff}],
                    "diff": diff,
                    "trimmed": diff,
                }
            )
        )
        return page, (*warnings, "Applying this edit changes 1 file.")
    if query.patch:
        item["diff"] = diff
    return query.paginate(iter((item,))), warnings


class PrepareCall(NamedTuple):
    """Recorded arguments for one `FakeBackend.prepare` invocation."""

    steps: tuple[Step, ...]
    select: str | None = None
    patch: bool = False
    max_lines: int | None = None
    limit: int | None = None
    max_page_bytes: int | None = None
    max_noop_examples: int | None = None


class FakeBackend:
    """In-memory EditBackend double recording calls and returning stubbed results."""

    def __init__(
        self,
        *,
        label: str | None,
        calls: list[tuple[str, str | None, object]],
        error: MdrefitError | None = None,
        edit_id: str = "0123abcd",
        preview_warnings: tuple[str, ...] = ("heads-up",),
        undo_warnings: tuple[str, ...] = ("undo-warn",),
        summaries: tuple[TransactionSummary, ...] | None = None,
    ) -> None:
        self._label = label
        self._calls = calls
        self._error = error
        self._edit_id = EditId(edit_id)
        self._preview_warnings = preview_warnings
        self._undo_warnings = undo_warnings
        self._summaries = summaries
        self._applied = False

    def _record(self, action: str, payload: object) -> None:
        self._calls.append((action, self._label, payload))
        if self._error is not None:
            raise self._error

    def list_records(
        self, *, all_workspaces: bool = False
    ) -> tuple[TransactionSummary, ...]:
        self._record("status", all_workspaces)
        if self._summaries is not None:
            return self._summaries
        now = datetime(2026, 12, 25, 4, 0, tzinfo=UTC)
        return (
            TransactionSummary(
                edit_id=self._edit_id,
                workspace_root="/ws",
                status=TransactionStatus.PENDING,
                busy=False,
                created_at=now,
                updated_at=now,
                uncertain_paths=(),
                diff_stats="+1 -1",
            ),
        )

    def sweep_expired(
        self,
        *,
        older_than: timedelta | None = None,
        all_workspaces: bool = False,
        compact: bool = False,
    ) -> int:
        self._record("gc", (older_than, all_workspaces, compact))
        return 3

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
    ) -> PreparedEdit:
        self._record(
            "prepare",
            PrepareCall(
                steps=steps,
                select=select,
                patch=patch,
                max_lines=max_lines,
                limit=limit,
                max_page_bytes=max_page_bytes,
                max_noop_examples=max_noop_examples,
            ),
        )
        query = VfsQuery(
            select=select,
            patch=patch,
            max_lines=max_lines,
            limit=limit,
            max_page_bytes=max_page_bytes,
        )
        page, warnings = _review_page(query, DEFAULT_DIFF, self._preview_warnings)
        return PreparedEdit(
            edit_id=self._edit_id,
            mode=PreviewMode.PREVIEW,
            items=page.items,
            truncated=page.truncated,
            next_skip=page.next_skip,
            warnings=warnings,
            stats=FileChangeStats(modified=1),
            replacements=sum(
                isinstance(step.operation, (Patch, Update)) for step in steps
            )
            or None,
            diff_stats="+1 -1",
        )

    def query(
        self,
        ref: EditRef,
        *,
        path: VfsPath | None = None,
        query: VfsQuery,
    ) -> EditResult:
        self._record("query", (QueryRoot(ref=ref, path=path), query))
        if path is not None:
            if query.patch:
                raise InputError(
                    InputErrorCode.INVALID_QUERY,
                    "Patch export requires a bare edit ID.",
                )
            page = query_vfs(
                snapshot_workspace({path.as_posix(): "new\n"}), query, root=path
            )
            return EditResult.from_page(
                page, self._edit_id, PreviewMode.PREVIEW, self._preview_warnings
            )
        undo = self._applied
        page, warnings = _review_page(
            query,
            DEFAULT_UNDO_DIFF if undo else DEFAULT_DIFF,
            self._undo_warnings if undo else self._preview_warnings,
        )
        return EditResult.from_page(
            page,
            self._edit_id,
            PreviewMode.UNDO_PREVIEW if undo else PreviewMode.PREVIEW,
            warnings,
        )

    def apply(self, ref: EditRef) -> ApplyResult:
        self._record("apply", ref)
        if self._applied:
            return ApplyResult(edit_id=self._edit_id, status=ApplyStatus.VERIFIED)
        self._applied = True
        return ApplyResult(
            edit_id=self._edit_id,
            status=ApplyStatus.APPLIED,
            stats=FileChangeStats(modified=1),
            replacements=1,
            warnings=(),
        )

    def undo(self, ref: EditRef) -> ApplyResult:
        self._record("undo", ref)
        self._applied = False
        return ApplyResult(
            edit_id=self._edit_id,
            status=ApplyStatus.UNDONE,
            stats=FileChangeStats(modified=1),
            warnings=self._undo_warnings,
        )
