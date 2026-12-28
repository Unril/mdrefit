"""MCP unit tests for workspace."""

from pathlib import Path
from types import SimpleNamespace
from typing import cast

from fastmcp import Context

from mdrefit.mcp import (
    McpDependencies,
    WorkspaceState,
    discover_client_roots,
)


async def test_workspace_override_survives_unentered_lifespan(tmp_path: Path) -> None:
    """The per-server fallback retains overrides across fresh lifespan contexts."""
    deps = McpDependencies()
    workspace = str(tmp_path.resolve())
    fallback = WorkspaceState()
    fake_ctx = cast(Context, SimpleNamespace(request_context=None, lifespan_context={}))
    state = WorkspaceState.for_context(fake_ctx, fallback)
    updated = await state.set_override(deps, "default", workspace)
    assert updated["workspace"] == workspace
    assert updated["override_active"] is True

    fake_ctx_fresh = cast(
        Context, SimpleNamespace(request_context=None, lifespan_context={})
    )
    state_fresh = WorkspaceState.for_context(fake_ctx_fresh, fallback)
    inspected = await state_fresh.inspect(fake_ctx_fresh, deps, "default")
    assert inspected["workspace"] == workspace
    assert inspected["source"] == "override"
    assert inspected["override_active"] is True


async def test_missing_workspace_keeps_override_active(tmp_path: Path) -> None:
    state = WorkspaceState(overrides={"default": str(tmp_path / "missing")})
    ctx = cast(Context, SimpleNamespace(request_context=None))
    inspected = await state.inspect(ctx, McpDependencies(), "default")
    assert inspected["workspace"] is None
    assert inspected["source"] == "unresolved"
    assert inspected["override_active"] is True
    assert inspected["error"]


def test_discover_client_roots() -> None:
    empty_ctx = cast(Context, SimpleNamespace(request_context=None))
    assert discover_client_roots(empty_ctx) == ()

    codex_ctx = cast(
        Context,
        SimpleNamespace(
            request_context=SimpleNamespace(
                meta={"x-codex-turn-metadata": {"workspaces": {"/ws/codex": {}}}},
            )
        ),
    )
    assert discover_client_roots(codex_ctx) == ("/ws/codex",)

    uri_ctx = cast(
        Context,
        SimpleNamespace(
            request_context=SimpleNamespace(
                meta={
                    "x-codex-turn-metadata": {
                        "workspaces": {
                            "file://server/share/repo": {},
                            "FILE:///ws/codex": {},
                            "file://localhost/ws/local": {},
                        }
                    }
                }
            )
        ),
    )
    assert discover_client_roots(uri_ctx) == (
        "file://server/share/repo",
        "FILE:///ws/codex",
        "file://localhost/ws/local",
    )
