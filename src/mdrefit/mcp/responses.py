"""MCP wire schemas, bounded diagnostics and FastMCP error translation."""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Literal, NotRequired, TypedDict

from fastmcp.exceptions import ToolError
from fastmcp.exceptions import ValidationError as ToolValidationError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult
from mcp.types import CallToolRequestParams
from pydantic import ValidationError

from ..errors import InputError, InputErrorCode, MdrefitError

__all__ = [
    "MAX_EXAMPLES",
    "ApplyResponse",
    "ArgumentErrors",
    "FileChangeStatsDict",
    "PreviewResponse",
    "QueryMetaResult",
    "QueryResponse",
    "WorkspaceResponse",
    "sample_audit",
    "tool_errors",
]

MAX_EXAMPLES = 5


class WorkspaceResponse(TypedDict):
    """Response for inspecting, setting, or resetting the scoped workspace."""

    workspace: str | None
    source: str
    override_active: bool
    scope: str
    error: str | None


class QueryMetaResult(TypedDict):
    """Audit totals with samples of skipped and excluded paths."""

    scanned: int
    excluded: list[str]
    excluded_count: NotRequired[int]
    skipped: list[str]
    skipped_count: NotRequired[int]
    total: int


class _QueryPage(TypedDict):
    """Selected items and the continuation offset, if more results exist."""

    items: list[object]
    truncated: bool
    next_skip: int | None
    meta: QueryMetaResult | None


class FileChangeStatsDict(TypedDict):
    """Disjoint file counts for the complete edit."""

    modified: int
    added: int
    deleted: int
    moved: int


class _Review(TypedDict, total=False):
    edit_id: str
    mode: Literal["preview", "undo_preview"]
    warnings: list[str]


class QueryResponse(_QueryPage, _Review):
    """Live page or saved edit page with direction and warnings."""


class PreviewResponse(TypedDict, total=False):
    """Review page, or only status=noop and warnings."""

    status: Literal["noop"]
    warnings: list[str]
    items: list[object]
    truncated: bool
    next_skip: int | None
    meta: QueryMetaResult | None
    edit_id: str
    mode: Literal["preview", "undo_preview"]
    stats: FileChangeStatsDict
    replacements: int | None
    diff_stats: str


class ApplyResponse(TypedDict):
    """Compact execution response for apply_edit and undo_edit."""

    edit_id: str
    status: Literal["applied", "verified", "undone", "noop"]
    stats: FileChangeStatsDict
    replacements: int | None
    warnings: list[str]


def sample_audit(meta: QueryMetaResult | None) -> None:
    """Shorten only the wire copy, independently of the broken-link record page."""
    if meta is None:
        return
    if len(meta["excluded"]) > MAX_EXAMPLES:
        meta["excluded_count"] = len(meta["excluded"])
        del meta["excluded"][MAX_EXAMPLES:]
    if len(meta["skipped"]) > MAX_EXAMPLES:
        meta["skipped_count"] = len(meta["skipped"])
        del meta["skipped"][MAX_EXAMPLES:]


def _validation_summary(error: ValidationError) -> str:
    """Group failures across array indexes and keep the first field path per cause."""
    groups: dict[tuple[str, str], tuple[str, int]] = {}
    for issue in error.errors(include_input=False, include_url=False):
        loc = issue["loc"]
        path = ".".join(map(str, loc)) or "arguments"
        message = issue["msg"][:200]
        if issue["type"] == "union_tag_not_found":
            message = (
                "Missing required field 'op'. Set it to an operation such as 'move'."
            )
        elif issue["type"] == "union_tag_invalid":
            choices = issue.get("ctx", {}).get("expected_tags", "")
            message = f"Expected op from {choices}"
        key = ".".join(part for part in loc if isinstance(part, str)), message
        first, count = groups.get(key, (path, 0))
        groups[key] = first, count + 1

    total = error.error_count()
    summary = f"{total} validation {'error' if total == 1 else 'errors'}."
    if len(groups) > MAX_EXAMPLES:
        summary += f" Showing {MAX_EXAMPLES} of {len(groups)} causes."
    examples: list[str] = []
    for (_, message), (path, count) in list(groups.items())[:MAX_EXAMPLES]:
        repeat = f" ({count} occurrences)" if count > 1 else ""
        examples.append(f"{path[:160]}{repeat}: {message}")
    return summary + " " + "; ".join(examples)


class ArgumentErrors(Middleware):
    """Format argument failures that FastMCP raises before entering a tool."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        try:
            return await call_next(context)
        except ToolValidationError as error:
            cause = error.__cause__
            if not isinstance(cause, ValidationError):
                raise
            code = (
                InputErrorCode.INVALID_QUERY
                if context.message.name == "query"
                else InputErrorCode.INVALID_OPERATION
            )
            raise ToolError(
                InputError(code, _validation_summary(cause)).to_json()
            ) from error


@contextmanager
def tool_errors() -> Generator[None]:
    """Give request validation and backend failures the same wire format."""
    try:
        yield
    except MdrefitError as err:
        raise ToolError(err.to_json()) from err
