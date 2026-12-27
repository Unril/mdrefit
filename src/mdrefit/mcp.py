"""Expose the lean 5-tool FastMCP server with scoped workspace state and DI support."""

import os
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from functools import cache
from importlib.metadata import version
from typing import TYPE_CHECKING, Annotated, Literal, TypedDict, cast
from urllib.parse import unquote, urlparse

import anyio
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.lifespan import lifespan
from mcp.types import ToolAnnotations
from pydantic import Field

from .backend import (
    ApplyResult,
    Backend,
    EditBackend,
    EditResult,
    WorkspaceInfo,
    WorkspaceRoots,
)
from .common import EditRef, parse_edit_ref
from .domain.paths import VfsPath, VirtualWorkspace
from .domain.preview import DiffMode, PreviewOptions
from .errors import (
    InputError,
    InputErrorCode,
    MdrefitError,
)
from .operations import McpEditOperation, format_error_json, prepare_operation
from .query import QueryMeta, QueryTemplate, VfsQuery
from .query import query_vfs as run_query_vfs

__all__ = [
    "ApplyResponse",
    "FileChangeStatsDict",
    "McpDependencies",
    "PreviewResponse",
    "QueryMetaResult",
    "QueryPage",
    "WorkspaceResponse",
    "WorkspaceState",
    "create_server",
    "discover_client_roots",
    "format_mcp_error",
    "main",
    "mcp",
    "run_server",
]

_CONVERSATION_META_KEY = "antigravity.google/conversation_id"
_SERVER_INSTRUCTIONS = (
    "Inspect and refactor Markdown workspaces safely. "
    "Use query for read-only discovery, frontmatter, links, and backlinks. "
    "Edits are two-step: call prepare_edit for an 8-hex edit_id preview, then apply_edit or undo_edit."
)


class WorkspaceResponse(TypedDict):
    """Response for inspecting, setting, or resetting the scoped workspace."""

    workspace: str | None
    source: str
    override_active: bool
    scope: str
    error: str | None


class QueryMetaResult(TypedDict):
    """Execution completeness metadata (populated automatically by template='broken_links')."""

    scanned: int
    excluded: list[str]
    skipped: list[str]
    total: int


class QueryPage(TypedDict):
    """Paginated query wire response with optional execution metadata."""

    items: list[object]
    truncated: bool
    next_skip: int | None
    meta: QueryMetaResult | None


class FileChangeStatsDict(TypedDict):
    """Typed single-bucket file change counts for MCP responses."""

    modified: int
    added: int
    deleted: int
    moved: int


class PreviewResponse(TypedDict):
    """Public response for prepare_edit."""

    edit_id: str
    mode: Literal["preview", "undo_preview"]
    summary: str
    diff: str
    warnings: list[str]
    stats: FileChangeStatsDict
    replacements: int | None
    diff_stats: str


class ApplyResponse(TypedDict):
    """Compact execution response for apply_edit and undo_edit."""

    edit_id: str
    status: Literal["applied", "verified", "undone", "discarded", "noop"]
    stats: FileChangeStatsDict
    replacements: int | None
    warnings: list[str]


def _default_open_workspace(roots: WorkspaceRoots) -> VirtualWorkspace:
    """Open a read-only VirtualWorkspace via Backend.open_workspace_for_roots."""
    return Backend.open_workspace_for_roots(roots)


def _default_open_backend(roots: WorkspaceRoots) -> EditBackend:
    """Open a locked EditBackend via Backend.for_roots."""
    return Backend.for_roots(roots)


def _default_resolve_workspace(roots: WorkspaceRoots) -> WorkspaceInfo:
    """Resolve canonical workspace path and source tag via Backend.resolve_workspace_info."""
    return Backend.resolve_workspace_info(roots)


@dataclass(frozen=True, slots=True, kw_only=True)
class McpDependencies:
    """Injectable workspace/backend factories enabling disk-free MCP unit tests."""

    open_workspace: Callable[[WorkspaceRoots], VirtualWorkspace] = (
        _default_open_workspace
    )
    open_backend: Callable[[WorkspaceRoots], EditBackend] = _default_open_backend
    resolve_workspace: Callable[[WorkspaceRoots], WorkspaceInfo] = (
        _default_resolve_workspace
    )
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

    def resolve_roots(
        self,
        ctx: Context,
        deps: McpDependencies,
        call_workspace: str | None,
    ) -> tuple[WorkspaceRoots, str | None]:
        """Compute `(WorkspaceRoots, source_tag)` according to workspace precedence."""
        if call_workspace is not None:
            return WorkspaceRoots(
                explicit=call_workspace, require_absolute=True
            ), "argument"
        override = self.overrides.get(_workspace_scope(ctx))
        if override is not None:
            return WorkspaceRoots(explicit=override, require_absolute=True), "override"
        if deps.default_workspace is not None:
            return WorkspaceRoots(explicit=deps.default_workspace), "server"
        client_roots = discover_client_roots(ctx)
        return WorkspaceRoots(client=client_roots or None), None

    async def inspect(
        self, ctx: Context, deps: McpDependencies, scope: str
    ) -> WorkspaceResponse:
        """Resolve and report the active workspace without raising on missing/invalid root."""
        source_tag: str | None = None
        try:
            roots, source_tag = self.resolve_roots(ctx, deps, None)
            info = await anyio.to_thread.run_sync(deps.resolve_workspace, roots)
        except MdrefitError as err:
            return {
                "workspace": None,
                "source": "unresolved",
                "override_active": source_tag == "override",
                "scope": scope,
                "error": str(err),
            }
        return {
            "workspace": info.root,
            "source": source_tag or info.source,
            "override_active": source_tag == "override",
            "scope": scope,
            "error": None,
        }

    async def set_override(
        self, deps: McpDependencies, scope: str, path: str
    ) -> WorkspaceResponse:
        """Validate and persist a scoped workspace override without mutating state on error."""
        info = await anyio.to_thread.run_sync(
            deps.resolve_workspace,
            WorkspaceRoots(explicit=path, require_absolute=True),
        )
        self.overrides[scope] = info.root
        return {
            "workspace": info.root,
            "source": "override",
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
    "8-hex ID, unique 3-7 hex prefix or position (-1 most recently updated)"
)
_EditRefArg = Annotated[str, Field(description=_EDIT_REF_HELP)]


def format_mcp_error(error: MdrefitError) -> str:
    """Serialize any MdrefitError into a structured JSON payload for ToolError."""
    return format_error_json(error)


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


def _decode_root_uri(value: str) -> str:
    """Decode a `file://` URI into a local filesystem path when applicable."""
    if value[:7].lower() != "file://":
        return value
    parsed = urlparse(value)
    path = unquote(parsed.path)
    netloc = unquote(parsed.netloc)
    if netloc and netloc.lower() != "localhost":
        if os.name == "nt":
            return f"//{netloc}{path}"
        return value
    if len(path) >= 3 and path[0] == "/" and path[2] == ":":
        path = path[1:]
    return path


def discover_client_roots(ctx: Context) -> tuple[str, ...]:
    """Extract client-reported workspace roots from Codex turn metadata."""
    turn = _request_meta(ctx).get("x-codex-turn-metadata")
    if isinstance(turn, dict):
        workspaces = cast(dict[str, object], turn).get("workspaces")
        if isinstance(workspaces, dict):
            return tuple(
                _decode_root_uri(str(root))
                for root in cast(dict[str, object], workspaces)
            )
    return ()


def _meta_result(meta: QueryMeta | None) -> QueryMetaResult | None:
    """Convert QueryMeta to its wire TypedDict when populated."""
    if meta is None:
        return None
    return {
        "scanned": meta.scanned,
        "excluded": [str(path) for path in meta.excluded],
        "skipped": list(meta.skipped),
        "total": meta.total,
    }


def _preview_response(result: EditResult) -> PreviewResponse:
    """Convert EditResult into the PreviewResponse wire dict."""
    return cast(PreviewResponse, result.to_dict())


def _apply_response(result: ApplyResult) -> ApplyResponse:
    """Convert ApplyResult into the compact ApplyResponse wire dict."""
    return cast(ApplyResponse, result.to_dict())


def _preview_options(diff: DiffMode, files: list[str] | None) -> PreviewOptions:
    """Validate MCP preview options and construct PreviewOptions."""
    if files is not None:
        if not files:
            raise InputError(
                InputErrorCode.INVALID_OPERATION, "files must not be empty."
            )
        file_paths = tuple(VfsPath.parse(item) for item in files)
    else:
        file_paths = ()
    return PreviewOptions(diff=diff, files=file_paths)


def _parse_mcp_ref(text: str) -> EditRef:
    """Report malformed references before workspace discovery."""
    try:
        return parse_edit_ref(text)
    except InputError as err:
        raise ToolError(format_mcp_error(err)) from err


async def _run_tool[ResourceT, ResultT](
    ctx: Context,
    deps: McpDependencies,
    call_workspace: str | None,
    fallback_state: WorkspaceState,
    open_resource: Callable[[WorkspaceRoots], ResourceT],
    action: Callable[[ResourceT], ResultT],
) -> ResultT:
    """Resolve workspace inputs on the event loop and run blocking work in a thread."""
    try:
        state = WorkspaceState.for_context(ctx, fallback_state)
        roots, _ = state.resolve_roots(ctx, deps, call_workspace)

        def _exec() -> ResultT:
            return action(open_resource(roots))

        return await anyio.to_thread.run_sync(_exec)
    except MdrefitError as err:
        raise ToolError(format_mcp_error(err)) from err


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
        try:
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
        except MdrefitError as err:
            raise ToolError(format_mcp_error(err)) from err


def _register_query_tool(
    server: FastMCP, deps: McpDependencies, fallback_state: WorkspaceState
) -> None:
    """Register the lean 8-parameter read-only `query` tool."""

    @server.tool(annotations=_READ_ANNOTATIONS)
    async def query(
        ctx: Context,
        root: Annotated[str, Field(description="Root path")] = "",
        max_depth: Annotated[
            int | None, Field(description="Max dir depth", ge=0)
        ] = None,
        heading_depth: Annotated[
            int | None, Field(description="Max heading depth", ge=0)
        ] = None,
        template: Annotated[
            QueryTemplate | None, Field(description="Preset query")
        ] = None,
        select: Annotated[str | None, Field(description="jq filter")] = None,
        skip: Annotated[int, Field(description="Offset", ge=0)] = 0,
        limit: Annotated[int, Field(description="Page size", ge=1, le=1000)] = 100,
        workspace: Annotated[
            str | None, Field(description="Workspace override")
        ] = None,
    ) -> QueryPage:
        """Query workspace files, headings, frontmatter, links, or backlinks."""

        def _exec(ws: VirtualWorkspace) -> QueryPage:
            res = run_query_vfs(
                ws,
                VfsQuery(
                    root=VfsPath.parse(root),
                    max_depth=max_depth,
                    heading_depth=heading_depth,
                    template=template,
                    select=select,
                    skip=skip,
                    limit=limit,
                ),
            )
            return {
                "items": list(res.items),
                "truncated": res.truncated,
                "next_skip": res.next_skip,
                "meta": _meta_result(res.meta),
            }

        return await _run_tool(
            ctx, deps, workspace, fallback_state, deps.open_workspace, _exec
        )


def _register_edit_tools(
    server: FastMCP, deps: McpDependencies, fallback_state: WorkspaceState
) -> None:
    """Register `prepare_edit`, `apply_edit`, and `undo_edit` lifecycle tools."""

    @server.tool(annotations=_PREPARE_ANNOTATIONS)
    async def prepare_edit(
        ctx: Context,
        operation: Annotated[
            McpEditOperation | None, Field(description="Edit to plan")
        ] = None,
        edit_id: Annotated[str | None, Field(description=_EDIT_REF_HELP)] = None,
        diff: Annotated[DiffMode, Field(description="Preview detail")] = DiffMode.FILES,
        files: Annotated[
            list[str] | None,
            Field(
                description="Filter preview paths only. Apply covers the whole edit."
            ),
        ] = None,
        workspace: Annotated[
            str | None, Field(description="Workspace override")
        ] = None,
    ) -> PreviewResponse:
        """Preview an edit. Pass exactly one of `operation` (new edit) or `edit_id` (existing edit)."""
        ref = _parse_mcp_ref(edit_id) if edit_id is not None else None

        def _exec(backend: EditBackend) -> PreviewResponse:
            if (operation is None) == (ref is None):
                raise InputError(
                    InputErrorCode.INVALID_OPERATION,
                    "Specify exactly one of operation or edit_id.",
                )
            preview = _preview_options(diff, files)
            if operation is not None:
                return _preview_response(
                    prepare_operation(backend, operation, preview=preview)
                )
            assert ref is not None
            return _preview_response(backend.preview_transaction(ref, preview=preview))

        return await _run_tool(
            ctx, deps, workspace, fallback_state, deps.open_backend, _exec
        )

    @server.tool(annotations=_MUTATION_ANNOTATIONS)
    async def apply_edit(
        ctx: Context,
        edit_id: _EditRefArg,
        workspace: Annotated[
            str | None, Field(description="Workspace override")
        ] = None,
    ) -> ApplyResponse:
        """Apply a pending edit or verify a committed one. Retry by full ID."""
        ref = _parse_mcp_ref(edit_id)
        return await _run_tool(
            ctx,
            deps,
            workspace,
            fallback_state,
            deps.open_backend,
            lambda backend: _apply_response(backend.apply(ref)),
        )

    @server.tool(annotations=_MUTATION_ANNOTATIONS)
    async def undo_edit(
        ctx: Context,
        edit_id: _EditRefArg,
        workspace: Annotated[
            str | None, Field(description="Workspace override")
        ] = None,
    ) -> ApplyResponse:
        """Undo a committed edit or discard a pending one. Retry by full ID."""
        ref = _parse_mcp_ref(edit_id)
        return await _run_tool(
            ctx,
            deps,
            workspace,
            fallback_state,
            deps.open_backend,
            lambda backend: _apply_response(backend.undo(ref)),
        )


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
