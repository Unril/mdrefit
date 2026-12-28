"""Expose the lean 5-tool FastMCP server with scoped workspace state and DI support."""

from collections.abc import AsyncIterator, Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cache
from importlib.metadata import version
from typing import TYPE_CHECKING, Annotated, Literal, NotRequired, TypedDict, cast

import anyio
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.exceptions import ValidationError as ToolValidationError
from fastmcp.server.lifespan import lifespan
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult
from mcp.types import CallToolRequestParams, ToolAnnotations
from pydantic import Field, ValidationError

from .backend import (
    Backend,
    EditBackend,
    McpWorkspace,
    WorkspaceInfo,
    dispatch_query,
    open_live_workspace,
)
from .common import ChangeView, ContentView, EditRef
from .domain.workspace import VirtualWorkspace
from .errors import (
    InputError,
    InputErrorCode,
    MdrefitError,
)
from .operations import McpEditOperation, expand_steps
from .query import QueryRoot, VfsQuery
from .responses import format_error_json

__all__ = [
    "ApplyResponse",
    "FileChangeStatsDict",
    "McpDependencies",
    "PreviewResponse",
    "QueryMetaResult",
    "QueryPage",
    "QueryResponse",
    "WorkspaceResponse",
    "WorkspaceState",
    "create_server",
    "discover_client_roots",
    "main",
    "mcp",
    "run_server",
]

_CONVERSATION_META_KEY = "antigravity.google/conversation_id"
_PAGE_BYTES = 32 * 1024
_EXAMPLES = 5
_SERVER_INSTRUCTIONS = (
    'Start with an outline. List paths with query(heading_depth=0, select=".path"). '
    'Read individual sections with view="raw". Pass ordered operations to prepare_edit. '
    "Review files or stats first, trimmed for intent and diff for full changes. "
    "Review before apply_edit. Use the full ID for retries. A noop creates no ID."
)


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


class QueryPage(TypedDict):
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


class QueryResponse(QueryPage, _Review):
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


@dataclass(frozen=True, slots=True, kw_only=True)
class McpDependencies:
    """Resolve a tool request once, then open a live reader or a history backend.

    The default workspace comes from server startup, below a scoped override
    and above environment or client discovery.
    """

    open_workspace: Callable[[WorkspaceInfo], VirtualWorkspace] = open_live_workspace
    open_backend: Callable[[WorkspaceInfo], EditBackend] = lambda info: (
        Backend.for_workspace(info.root)
    )
    resolve_workspace: Callable[[McpWorkspace], WorkspaceInfo] = McpWorkspace.resolve
    default_workspace: str | None = None


@dataclass(slots=True)
class WorkspaceState:
    """Hold per-scope runtime workspace overrides inside FastMCP lifespan_context."""

    overrides: dict[str, str] = field(default_factory=dict)

    @staticmethod
    def for_context(ctx: Context, fallback_state: WorkspaceState) -> WorkspaceState:
        """Retrieve the server's lifespan-scoped WorkspaceState, or a per-server fallback."""
        existing = ctx.lifespan_context.get("workspace_state")
        if isinstance(existing, WorkspaceState):
            return existing
        return fallback_state

    def workspace_inputs(
        self, ctx: Context, deps: McpDependencies, argument: str | None
    ) -> McpWorkspace:
        """Capture request metadata on the event loop before worker-thread resolution."""
        return McpWorkspace(
            argument=argument,
            override=self.overrides.get(_workspace_scope(ctx)),
            server=deps.default_workspace,
            client_roots=discover_client_roots(ctx),
        )

    async def inspect(
        self, ctx: Context, deps: McpDependencies, scope: str
    ) -> WorkspaceResponse:
        """Resolve and report the active workspace without raising on missing/invalid root."""
        override_active = scope in self.overrides
        try:
            inputs = self.workspace_inputs(ctx, deps, None)
            info = await anyio.to_thread.run_sync(deps.resolve_workspace, inputs)
        except MdrefitError as err:
            return {
                "workspace": None,
                "source": "unresolved",
                "override_active": override_active,
                "scope": scope,
                "error": str(err),
            }
        return {
            "workspace": str(info.root),
            "source": info.source,
            "override_active": override_active,
            "scope": scope,
            "error": None,
        }

    async def set_override(
        self, deps: McpDependencies, scope: str, path: str
    ) -> WorkspaceResponse:
        """Validate and persist a scoped workspace override without mutating state on error."""
        info = await anyio.to_thread.run_sync(
            deps.resolve_workspace,
            McpWorkspace(override=path),
        )
        self.overrides[scope] = str(info.root)
        return {
            "workspace": str(info.root),
            "source": info.source,
            "override_active": True,
            "scope": scope,
            "error": None,
        }

    def clear_override(self, scope: str) -> None:
        """Remove any active runtime workspace override for scope."""
        self.overrides.pop(scope, None)


_WORKSPACE_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
_READ_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
_PREPARE_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)
_MUTATION_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False,
)
_EDIT_REF_HELP = (
    "8-hex ID, unique 3-7 hex prefix or position (-1 newest by creation time)"
)
_EditRefArg = Annotated[str, Field(description=_EDIT_REF_HELP)]


def _request_meta(ctx: Context) -> dict[str, object]:
    """Return request metadata mapping when available."""
    request = ctx.request_context
    if request is not None and request.meta is not None:
        return dict(request.meta)
    return {}


def _workspace_scope(ctx: Context) -> str:
    """Key runtime workspace overrides by Antigravity conversation ID when present."""
    conv_id = _request_meta(ctx).get(_CONVERSATION_META_KEY)
    if isinstance(conv_id, str) and conv_id.strip():
        return conv_id.strip()
    return "default"


def discover_client_roots(ctx: Context) -> tuple[str, ...]:
    """Extract client-reported workspace roots from Codex turn metadata."""
    turn = _request_meta(ctx).get("x-codex-turn-metadata")
    if isinstance(turn, dict):
        workspaces = cast(dict[str, object], turn).get("workspaces")
        if isinstance(workspaces, dict):
            return tuple(map(str, cast(dict[str, object], workspaces)))
    return ()


def _sample_audit(meta: QueryMetaResult | None) -> None:
    """Shorten only the wire copy, independently of the broken-link record page."""
    if meta is None:
        return
    if len(meta["excluded"]) > _EXAMPLES:
        meta["excluded_count"] = len(meta["excluded"])
        del meta["excluded"][_EXAMPLES:]
    if len(meta["skipped"]) > _EXAMPLES:
        meta["skipped_count"] = len(meta["skipped"])
        del meta["skipped"][_EXAMPLES:]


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
    if len(groups) > _EXAMPLES:
        summary += f" Showing {_EXAMPLES} of {len(groups)} causes."
    examples: list[str] = []
    for (_, message), (path, count) in list(groups.items())[:_EXAMPLES]:
        repeat = f" ({count} occurrences)" if count > 1 else ""
        examples.append(f"{path[:160]}{repeat}: {message}")
    return summary + " " + "; ".join(examples)


class _ArgumentErrors(Middleware):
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
                format_error_json(InputError(code, _validation_summary(cause)))
            ) from error


@contextmanager
def _tool_errors() -> Generator[None]:
    """Give request validation and backend failures the same wire format."""
    try:
        yield
    except MdrefitError as err:
        raise ToolError(format_error_json(err)) from err


async def _run_tool[ResultT](
    ctx: Context,
    deps: McpDependencies,
    call_workspace: str | None,
    fallback_state: WorkspaceState,
    action: Callable[[WorkspaceInfo], ResultT],
) -> ResultT:
    """Resolve workspace inputs on the event loop and run blocking work in a thread."""
    with _tool_errors():
        state = WorkspaceState.for_context(ctx, fallback_state)
        inputs = state.workspace_inputs(ctx, deps, call_workspace)
        return await anyio.to_thread.run_sync(
            lambda: action(deps.resolve_workspace(inputs))
        )


def _register_workspace_tool(
    server: FastMCP, deps: McpDependencies, fallback_state: WorkspaceState
) -> None:
    """Register the scoped `workspace` inspection/override/reset tool."""

    @server.tool(annotations=_WORKSPACE_ANNOTATIONS)
    async def workspace(
        ctx: Context,
        path: Annotated[
            str | None, Field(description="Absolute workspace path")
        ] = None,
        reset: Annotated[bool, Field(description="Clear override")] = False,
    ) -> WorkspaceResponse:
        """Inspect, set, or reset the active workspace root."""
        scope = _workspace_scope(ctx)
        with _tool_errors():
            if path is not None and reset:
                raise InputError(
                    InputErrorCode.INVALID_OPERATION,
                    "Cannot combine 'path' and 'reset=True'.",
                )
            state = WorkspaceState.for_context(ctx, fallback_state)
            if reset:
                state.clear_override(scope)
                return await state.inspect(ctx, deps, scope)
            if path is not None:
                return await state.set_override(deps, scope, path)
            return await state.inspect(ctx, deps, scope)


def _register_query_tool(
    server: FastMCP, deps: McpDependencies, fallback_state: WorkspaceState
) -> None:
    """Register the lean 8-parameter read-only `query` tool."""

    @server.tool(annotations=_READ_ANNOTATIONS)
    async def query(
        ctx: Context,
        root: Annotated[
            str, Field(description="Path or ID[/path], ./ forces live")
        ] = "",
        view: Annotated[
            ContentView | ChangeView | None,
            Field(description="Bare edits default to files, paths to outline"),
        ] = None,
        select: Annotated[str | None, Field(description="jq filter")] = None,
        max_depth: Annotated[int | None, Field(ge=0)] = None,
        heading_depth: Annotated[int | None, Field(ge=0)] = None,
        skip: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=1000)] = 100,
        workspace: str | None = None,
    ) -> QueryResponse:
        """Read a path or edit. Select only needed fields, e.g. `view="links", select=".target"`.

        Pages hold up to 32 KiB of records. Continue with `skip=next_skip` and the same selection.
        """
        with _tool_errors():
            address = QueryRoot.parse(root)
        request = VfsQuery(
            view=view or address.default_view,
            select=select,
            max_depth=max_depth,
            heading_depth=heading_depth,
            skip=skip,
            limit=limit,
            max_page_bytes=_PAGE_BYTES,
        )

        def _exec(info: WorkspaceInfo) -> QueryResponse:
            result = dispatch_query(
                address,
                request,
                workspace=info,
                open_workspace=deps.open_workspace,
                open_backend=deps.open_backend,
            )
            payload = cast(QueryResponse, result.to_dict())
            _sample_audit(payload["meta"])
            return payload

        return await _run_tool(ctx, deps, workspace, fallback_state, _exec)


def _register_edit_tools(
    server: FastMCP, deps: McpDependencies, fallback_state: WorkspaceState
) -> None:
    """Register `prepare_edit`, `apply_edit`, and `undo_edit` lifecycle tools."""

    @server.tool(annotations=_PREPARE_ANNOTATIONS)
    async def prepare_edit(
        ctx: Context,
        operations: Annotated[list[McpEditOperation], Field(min_length=1)],
        view: ContentView | ChangeView = ChangeView.FILES,
        workspace: str | None = None,
    ) -> PreviewResponse:
        """Plan ordered operations. Inspect more with query(root=`edit_id`)."""
        with _tool_errors():
            steps = expand_steps(operations)

        def _exec(info: WorkspaceInfo) -> PreviewResponse:
            result = deps.open_backend(info).prepare(
                steps,
                view=view,
                limit=100,
                max_page_bytes=_PAGE_BYTES,
                max_noop_examples=_EXAMPLES,
            )
            payload = cast(PreviewResponse, result.to_dict())
            _sample_audit(payload.get("meta"))
            return payload

        return await _run_tool(ctx, deps, workspace, fallback_state, _exec)

    async def _mutate(
        ctx: Context,
        workspace: str | None,
        edit_id: str,
        action: Literal["apply", "undo"],
    ) -> ApplyResponse:
        with _tool_errors():
            ref = EditRef.parse(edit_id)

        def _exec(info: WorkspaceInfo) -> ApplyResponse:
            backend = deps.open_backend(info)
            result = backend.apply(ref) if action == "apply" else backend.undo(ref)
            return cast(ApplyResponse, result.to_dict())

        return await _run_tool(ctx, deps, workspace, fallback_state, _exec)

    @server.tool(annotations=_MUTATION_ANNOTATIONS)
    async def apply_edit(
        ctx: Context,
        edit_id: _EditRefArg,
        workspace: Annotated[
            str | None, Field(description="Workspace override")
        ] = None,
    ) -> ApplyResponse:
        """Apply a pending or undone edit, or verify a committed one. Retry by full ID."""
        return await _mutate(ctx, workspace, edit_id, "apply")

    @server.tool(annotations=_MUTATION_ANNOTATIONS)
    async def undo_edit(
        ctx: Context,
        edit_id: _EditRefArg,
        workspace: Annotated[
            str | None, Field(description="Workspace override")
        ] = None,
    ) -> ApplyResponse:
        """Reverse a committed edit or mark a pending edit undone. Keep the ID for retries and reapplication."""
        return await _mutate(ctx, workspace, edit_id, "undo")


@lifespan
async def _server_lifespan(_server: FastMCP) -> AsyncIterator[dict[str, object]]:
    """Initialize an isolated WorkspaceState container per running server instance."""
    yield {"workspace_state": WorkspaceState()}


def create_server(deps: McpDependencies | None = None) -> FastMCP:
    """Build a FastMCP server bound to default or injected workspace/backend factories."""
    resolved_deps = McpDependencies() if deps is None else deps
    fallback_state = WorkspaceState()
    server = FastMCP(
        "mdrefit",
        instructions=_SERVER_INSTRUCTIONS,
        version=version("mdrefit"),
        website_url="https://unril.github.io/mdrefit/",
        mask_error_details=True,
        middleware=[_ArgumentErrors()],
        dereference_schemas=False,
        lifespan=_server_lifespan,
    )
    _register_workspace_tool(server, resolved_deps, fallback_state)
    _register_query_tool(server, resolved_deps, fallback_state)
    _register_edit_tools(server, resolved_deps, fallback_state)
    return server


if TYPE_CHECKING:
    mcp: FastMCP


@cache
def _get_default_server() -> FastMCP:
    """Lazily construct and cache the default FastMCP server instance."""
    return create_server()


def __getattr__(name: str) -> object:
    if name == "mcp":
        return _get_default_server()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def run_server(*, workspace: str | None = None) -> None:
    """Start the FastMCP stdio server with optional default workspace pin."""
    server = (
        _get_default_server()
        if workspace is None
        else create_server(McpDependencies(default_workspace=workspace))
    )
    server.run(show_banner=False)


def main() -> None:
    """Start the FastMCP stdio server."""
    run_server()
