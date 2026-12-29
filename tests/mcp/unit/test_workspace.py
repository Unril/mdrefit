"""MCP unit tests for workspace."""

import os
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from fastmcp import Context

from mdrefit.errors import StorageErrorCode
from mdrefit.mcp.workspace import (
    McpDependencies,
    McpWorkspace,
    WorkspaceState,
    discover_client_roots,
)
from tests.assertions import raises_storage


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
    assert str(inspected["error"]).startswith("INVALID_WORKSPACE:")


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


def test_workspace_selection_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit MCP selections win over environment and client hints."""
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MCP_WORKSPACE_ROOT", str(tmp_path))
    info = McpWorkspace(
        argument=str(ws), override="invalid", client_roots=("bad",)
    ).resolve()
    assert info.root == ws.resolve()
    assert info.source == "argument"
    with raises_storage(StorageErrorCode.INVALID_WORKSPACE):
        McpWorkspace(argument="ws", server=str(tmp_path)).resolve()
    assert McpWorkspace(server="ws").resolve().root == ws.resolve()
    assert (
        McpWorkspace(server="ws", client_roots=(tmp_path.resolve().as_uri(),))
        .resolve()
        .source
        == "server"
    )
    assert McpWorkspace(client_roots=("bad",)).resolve().source == "env"

    monkeypatch.delenv("MCP_WORKSPACE_ROOT")
    uri = ws.resolve().as_uri()
    if os.name == "nt":
        uri = uri[:9] + uri[9:].replace(":", "%3A", 1)
    client_info = McpWorkspace(client_roots=(uri,)).resolve()
    assert client_info.root == ws.resolve()
    assert client_info.source == "client"


def test_workspace_accepts_uppercase_file_scheme(tmp_path: Path) -> None:
    uri = tmp_path.resolve().as_uri()
    upper = "FILE://" + uri[len("file://") :]
    info = McpWorkspace(client_roots=(upper,)).resolve()
    assert info.root == tmp_path.resolve()
    assert info.source == "client"


@pytest.mark.parametrize(
    ("argument", "client_roots"),
    [
        ("ANCHOR", ()),
        ("bad\x00path", ()),
        ("", ()),
        (None, ("bad\x00path",)),
        (None, ("relative/path",)),
    ],
    ids=["fs-root", "argument-nul", "blank", "client-nul", "relative-client-root"],
)
def test_workspace_root_rejects_invalid_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    argument: str | None,
    client_roots: tuple[str, ...],
) -> None:
    monkeypatch.delenv("MCP_WORKSPACE_ROOT", raising=False)
    path = tmp_path.anchor if argument == "ANCHOR" else argument
    with raises_storage(StorageErrorCode.INVALID_WORKSPACE):
        McpWorkspace(argument=path, client_roots=client_roots).resolve()


def test_multiple_client_roots_require_a_cwd_match(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MCP_WORKSPACE_ROOT", raising=False)
    ws = tmp_path / "client_ws"
    ws.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    request = McpWorkspace(client_roots=(other.as_uri(), str(ws)))
    monkeypatch.chdir(tmp_path)
    with raises_storage(StorageErrorCode.INVALID_WORKSPACE):
        request.resolve()
    monkeypatch.chdir(ws)
    info = request.resolve()
    assert info.root == ws.resolve()
    from mdrefit.backend import WorkspaceSource

    assert info.source is WorkspaceSource.CLIENT_CWD
    assert info.source == "client_cwd"
