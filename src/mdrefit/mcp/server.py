"""Register mdrefit's five FastMCP tools and serve them over stdio."""

from collections.abc import AsyncIterator, Callable
from importlib.metadata import version
from typing import Annotated, Literal, cast

import anyio
from fastmcp import Context, FastMCP, Skill
from fastmcp.server.lifespan import lifespan
from fastmcp.skills.provider import SkillCatalogProvider
from mcp.types import ToolAnnotations
from pydantic import Field

from ..backend import dispatch_query
from ..common import EditRef
from ..errors import InputError, InputErrorCode
from ..operations import expand_steps
from ..query import QueryRoot, VfsQuery
from .operations import McpEditOperation
from .responses import (
    MAX_EXAMPLES,
    ApplyResponse,
    ArgumentErrors,
    PreviewResponse,
    QueryResponse,
    WorkspaceResponse,
    sample_audit,
    tool_errors,
)
from .workspace import McpDependencies, McpWorkspace, WorkspaceState, workspace_scope

__all__ = [
    "create_server",
    "run_server",
]

_PAGE_BYTES = 32 * 1024
_DEFAULT_LIMIT = 100
_SERVER_INSTRUCTIONS = (
    'List with query(select=".children[].path") or read a section with query(root="a.md/# A"). '
    'Use "traverse_fs | files | .path" or "traverse | sections | .path". '
    "Review .changes[].trimmed before apply_edit. Retry by full ID. A noop has no ID."
)
_SKILL_INSTRUCTIONS = (
    " Read MCP resource skill://mdrefit/SKILL.md for guidance."
    " For links or assets, read skill://mdrefit/references/links.md before writing jq."
    " For other selectors, see skill://mdrefit/references/mdrefit-jq.md."
)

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
_WorkspaceArg = Annotated[str | None, Field(description="Workspace override")]


async def _run_tool[ResultT](
    ctx: Context,
    deps: McpDependencies,
    call_workspace: str | None,
    fallback_state: WorkspaceState,
    action: Callable[[McpWorkspace], ResultT],
) -> ResultT:
    """Capture request metadata on the event loop. Resolve paths in the worker."""
    with tool_errors():
        state = WorkspaceState.for_context(ctx, fallback_state)
        inputs = state.workspace_inputs(ctx, deps, call_workspace)
        return await anyio.to_thread.run_sync(action, inputs)


def _register_workspace_tool(
    server: FastMCP, deps: McpDependencies, fallback_state: WorkspaceState
) -> None:
    """Register the scoped `workspace` inspection/override/reset tool."""

    @server.tool(annotations=_WORKSPACE_ANNOTATIONS)
    async def workspace(
        ctx: Context,
        path: Annotated[
            str | None, Field(description="Absolute workspace path or ~/dir")
        ] = None,
        reset: Annotated[bool, Field(description="Clear override")] = False,
    ) -> WorkspaceResponse:
        """For sessions without an associated workspace, set an absolute path, inspect the root or reset the override."""
        scope = workspace_scope(ctx)
        with tool_errors():
            if path is not None and reset:
                raise InputError(
                    InputErrorCode.INVALID_OPERATION,
                    "Cannot combine 'path' and 'reset=True'.",
                )
            state = WorkspaceState.for_context(ctx, fallback_state)
            if path is not None:
                return await state.set_override(deps, scope, path)
            if reset:
                state.clear_override(scope)
            return await state.inspect(ctx, deps, scope)


def _register_query_tool(
    server: FastMCP, deps: McpDependencies, fallback_state: WorkspaceState
) -> None:
    """Register the read-only `query` tool."""

    @server.tool(annotations=_READ_ANNOTATIONS)
    async def query(
        ctx: Context,
        root: Annotated[
            str, Field(description="Path or ID[/path], ./ forces live")
        ] = "",
        select: Annotated[
            str | None,
            Field(
                description="jq on one node or edit. Use keys for field names or describe for a summary and field types."
            ),
        ] = None,
        skip: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=1000)] = _DEFAULT_LIMIT,
        workspace: _WorkspaceArg = None,
    ) -> QueryResponse:
        """Read children, text or reviews. Set root to ID/. for the draft workspace.

        Read frontmatter across Markdown files in one query with `traverse_fs | documents | select(.frontmatter != null) | {path, frontmatter}`.

        Use `traverse | sections | {path, slug}` for repeated headings. Reuse .path verbatim for edits. .backlinks[] targets one node. `traverse | .backlinks[]` includes descendants. Audit with .audit.broken[] and check meta.skipped.

        For links and images under a directory or document, use `traverse | .resolved_links[]?`. A `.status` of `ok` or `broken_fragment` means the local target exists at `.resolved`.

        Pages hold up to 32 KiB of records. Continue with `skip=next_skip` and the same selection.
        """
        with tool_errors():
            address = QueryRoot.parse(root)

        def _exec(inputs: McpWorkspace) -> QueryResponse:
            request = VfsQuery(
                select=select,
                skip=skip,
                limit=limit,
                max_page_bytes=_PAGE_BYTES,
            )

            result = dispatch_query(
                address,
                request,
                workspace=deps.resolve_workspace(inputs),
                open_workspace=deps.open_workspace,
                open_backend=deps.open_backend,
            )
            payload = cast(QueryResponse, result.to_dict())
            sample_audit(payload["meta"])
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
        select: Annotated[
            str | None, Field(description="jq filter on the edit")
        ] = None,
        workspace: _WorkspaceArg = None,
    ) -> PreviewResponse:
        """Plan ordered operations. Select .changes[].diff for diffs or .changes[].trimmed for excerpts."""
        with tool_errors():
            steps = expand_steps(operations)

        def _exec(inputs: McpWorkspace) -> PreviewResponse:
            backend = deps.open_backend(deps.resolve_workspace(inputs))
            result = backend.prepare(
                steps,
                select=select,
                limit=_DEFAULT_LIMIT,
                max_page_bytes=_PAGE_BYTES,
                max_noop_examples=MAX_EXAMPLES,
            )
            return cast(PreviewResponse, result.to_dict())

        return await _run_tool(ctx, deps, workspace, fallback_state, _exec)

    async def _mutate(
        ctx: Context,
        workspace: str | None,
        edit_id: str,
        action: Literal["apply", "undo"],
    ) -> ApplyResponse:
        with tool_errors():
            ref = EditRef.parse(edit_id)

        def _exec(inputs: McpWorkspace) -> ApplyResponse:
            backend = deps.open_backend(deps.resolve_workspace(inputs))
            result = backend.apply(ref) if action == "apply" else backend.undo(ref)
            return cast(ApplyResponse, result.to_dict())

        return await _run_tool(ctx, deps, workspace, fallback_state, _exec)

    @server.tool(annotations=_MUTATION_ANNOTATIONS)
    async def apply_edit(
        ctx: Context,
        edit_id: _EditRefArg,
        workspace: _WorkspaceArg = None,
    ) -> ApplyResponse:
        """Apply a pending or undone edit, or verify a committed one. Retry by full ID."""
        return await _mutate(ctx, workspace, edit_id, "apply")

    @server.tool(annotations=_MUTATION_ANNOTATIONS)
    async def undo_edit(
        ctx: Context,
        edit_id: _EditRefArg,
        workspace: _WorkspaceArg = None,
    ) -> ApplyResponse:
        """Reverse a committed edit or mark a pending edit undone. Keep the ID for retries and reapplication."""
        return await _mutate(ctx, workspace, edit_id, "undo")


@lifespan
async def _server_lifespan(_server: FastMCP) -> AsyncIterator[dict[str, object]]:
    """Initialize an isolated WorkspaceState container per running server instance."""
    yield {"workspace_state": WorkspaceState()}


def create_server(
    deps: McpDependencies | None = None,
    *,
    workspace_tool: bool = False,
    skill: bool = False,
) -> FastMCP:
    """Build a FastMCP server bound to default or injected workspace/backend factories."""
    resolved_deps = McpDependencies() if deps is None else deps
    fallback_state = WorkspaceState()
    server = FastMCP(
        "mdrefit",
        instructions=_SERVER_INSTRUCTIONS + (_SKILL_INSTRUCTIONS if skill else ""),
        version=version("mdrefit"),
        website_url="https://unril.github.io/mdrefit/",
        mask_error_details=True,
        middleware=[ArgumentErrors()],
        dereference_schemas=False,
        lifespan=_server_lifespan,
    )
    if skill:
        server.add_provider(
            SkillCatalogProvider([Skill.from_package("mdrefit", "skills/mdrefit")])
        )
    if workspace_tool:
        _register_workspace_tool(server, resolved_deps, fallback_state)
    _register_query_tool(server, resolved_deps, fallback_state)
    _register_edit_tools(server, resolved_deps, fallback_state)
    return server


def run_server(
    *, workspace: str | None = None, workspace_tool: bool = False, skill: bool = False
) -> None:
    """Start an isolated stdio server with an optional default workspace."""
    deps = McpDependencies(default_workspace=workspace)
    create_server(deps, workspace_tool=workspace_tool, skill=skill).run(
        show_banner=False
    )
