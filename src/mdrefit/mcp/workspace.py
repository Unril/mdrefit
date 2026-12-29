"""Resolve request metadata and retain overrides for the active MCP session."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import cast

import anyio
from fastmcp import Context

from ..backend import (
    Backend,
    EditBackend,
    WorkspaceInfo,
    WorkspaceSource,
    discover_workspace,
    explicit_workspace,
    open_live_workspace,
)
from ..domain.workspace import VirtualWorkspace
from ..errors import MdrefitError
from .responses import WorkspaceResponse

__all__ = [
    "McpDependencies",
    "McpWorkspace",
    "WorkspaceState",
    "discover_client_roots",
    "workspace_scope",
]

_CONVERSATION_META_KEY = "antigravity.google/conversation_id"


@dataclass(frozen=True, slots=True, kw_only=True)
class McpWorkspace:
    """Unvalidated workspace choices for one tool call, in priority order.

    The tool argument and scoped override must be absolute after expanding ~.
    The server startup option may be relative. Client roots are paths or file
    URIs from request metadata, used only when the environment has no override.
    """

    argument: str | None = None
    override: str | None = None
    server: str | None = None
    client_roots: tuple[str, ...] = ()

    def resolve(self) -> WorkspaceInfo:
        """Validate only the winning candidate. An invalid choice never falls through."""
        if self.argument is not None:
            return explicit_workspace(
                self.argument,
                source=WorkspaceSource.ARGUMENT,
                require_absolute=True,
                label="workspace",
            )
        if self.override is not None:
            return explicit_workspace(
                self.override,
                source=WorkspaceSource.OVERRIDE,
                require_absolute=True,
                label="workspace",
            )
        if self.server is not None:
            return explicit_workspace(
                self.server, source=WorkspaceSource.SERVER, label="workspace"
            )
        return discover_workspace(self.client_roots)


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
            override=self.overrides.get(workspace_scope(ctx)),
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
            "source": info.source.value,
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
            "source": info.source.value,
            "override_active": True,
            "scope": scope,
            "error": None,
        }

    def clear_override(self, scope: str) -> None:
        """Remove any active runtime workspace override for scope."""
        self.overrides.pop(scope, None)


def _request_meta(ctx: Context) -> dict[str, object]:
    """Return request metadata mapping when available."""
    request = ctx.request_context
    if request is not None and request.meta is not None:
        return dict(request.meta)
    return {}


def workspace_scope(ctx: Context) -> str:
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
