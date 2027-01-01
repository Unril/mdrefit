"""Choose the MCP workspace from client metadata, overrides and local defaults."""

import os
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport
from inline_snapshot import Is, snapshot

from mdrefit.mcp import McpDependencies, create_server
from mdrefit.storage.roots import WORKSPACE_ROOT_ENV
from tests.mcp.helpers import call_error_payload, call_ok


@pytest.fixture
def cwd_and_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    """Start in one directory with a second workspace available for overrides."""
    cwd = tmp_path / "ws_a"
    project = tmp_path / "ws_b"
    cwd.mkdir()
    project.mkdir()
    monkeypatch.delenv(WORKSPACE_ROOT_ENV, raising=False)
    monkeypatch.chdir(cwd)
    return cwd, project


async def test_codex_paths_and_file_uris_select_only_the_current_request(
    mcp_client: Client[FastMCPTransport], cwd_and_project: tuple[Path, Path]
) -> None:
    cwd, project = cwd_and_project
    (cwd / "only_a.md").write_text("# A\n", encoding="utf-8")
    (project / "only_b.md").write_text("# B\n", encoding="utf-8")
    paths: dict[str, object] = {"select": ".children[].path"}

    for root in (str(project), project.resolve().as_uri()):
        meta: dict[str, object] = {"x-codex-turn-metadata": {"workspaces": {root: {}}}}
        page = await call_ok(mcp_client, "query", paths, meta=meta)
        assert page["items"] == ["only_b.md"], root

    fallback = await call_ok(
        mcp_client, "query", paths, meta={"x-codex-turn-metadata": "malformed"}
    )
    assert fallback["items"] == ["only_a.md"]


async def test_server_pin_beats_client_metadata_until_overridden(
    scoped_client: Client[FastMCPTransport],
    cwd_and_project: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    pinned, project = cwd_and_project
    override = tmp_path / "override"
    override.mkdir()
    meta: dict[str, object] = {
        "x-codex-turn-metadata": {"workspaces": {str(project): {}}}
    }
    fallback = await call_ok(scoped_client, "workspace", meta=meta)
    assert fallback["source"] == "client"
    assert fallback["workspace"] == str(project.resolve())

    server = create_server(
        McpDependencies(default_workspace=str(pinned)), workspace_tool=True
    )
    async with Client(server) as client:
        info = await call_ok(client, "workspace", meta=meta)
        assert info == snapshot(
            {
                "workspace": Is(str(pinned.resolve())),
                "source": "server",
                "override_active": False,
                "scope": "default",
                "error": None,
            }
        )
        selected = await call_ok(
            client, "workspace", {"path": str(override)}, meta=meta
        )
        assert selected == snapshot(
            {
                "workspace": Is(str(override.resolve())),
                "source": "override",
                "override_active": True,
                "scope": "default",
                "error": None,
            }
        )
        assert await call_ok(client, "workspace", meta=meta) == selected


async def test_environment_resolves_ambiguous_codex_workspaces(
    scoped_client: Client[FastMCPTransport],
    cwd_and_project: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = cwd_and_project
    outside = tmp_path / "other"
    outside.mkdir()
    monkeypatch.chdir(outside)
    roots: dict[str, object] = {str(first): {}, str(second): {}}
    meta = {"x-codex-turn-metadata": {"workspaces": roots}}

    storage_err = await call_error_payload(scoped_client, "query", {}, meta=meta)
    assert storage_err["error"] == "StorageError"
    assert storage_err["code"] == "INVALID_WORKSPACE"

    unresolved = await call_ok(scoped_client, "workspace", meta=meta)
    assert unresolved["workspace"] is None
    assert unresolved["source"] == "unresolved"
    assert unresolved["error"] is not None

    monkeypatch.setenv(WORKSPACE_ROOT_ENV, str(second))
    env_wins = await call_ok(scoped_client, "workspace", meta=meta)
    assert env_wins["workspace"] == str(second.resolve())
    assert env_wins["source"] == "env"


async def test_read_only_queries_leave_workspace_and_global_state_absent(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    (workspace / "guide.md").write_text("# Guide\n\n[ok](guide.md)\n", encoding="utf-8")
    state_dir = workspace / ".mdrefit"
    global_db = Path(os.environ["MDREFIT_STATE_DIR"]) / "state.db"

    await call_ok(mcp_client, "query", {})
    await call_ok(mcp_client, "query", {"select": ".audit.broken[]"})
    await call_ok(mcp_client, "query", {"select": "traverse | .links[]?"})
    assert not state_dir.exists()
    assert not global_db.exists()


async def test_workspace_override_is_private_to_a_conversation_until_reset(
    scoped_client: Client[FastMCPTransport],
    cwd_and_project: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    cwd, project = cwd_and_project
    (cwd / "alpha.md").write_text("# Alpha\n\nBody A.\n", encoding="utf-8")
    beta = project / "beta.md"
    beta.write_text("# Beta\n\nBody B.\n", encoding="utf-8")

    meta_a = {"antigravity.google/conversation_id": "it-a"}
    meta_b = {"antigravity.google/conversation_id": "it-b"}

    # A rejected override must leave this conversation able to choose a valid root.
    for bad in ("", "   ", "relative/dir", str(tmp_path / "missing")):
        err = await call_error_payload(
            scoped_client, "workspace", {"path": bad}, meta=meta_b
        )
        assert err["error"] == "StorageError", bad
        assert err["code"] == "INVALID_WORKSPACE", bad

    selected = await call_ok(
        scoped_client, "workspace", {"path": str(project)}, meta=meta_b
    )
    assert selected == snapshot(
        {
            "workspace": Is(str(project.resolve())),
            "source": "override",
            "scope": "it-b",
            "override_active": True,
            "error": None,
        }
    )

    paths: dict[str, object] = {"select": ".children[].path"}
    from_project = await call_ok(scoped_client, "query", paths, meta=meta_b)
    from_cwd = await call_ok(scoped_client, "query", paths, meta=meta_a)
    assert from_project["items"] == ["beta.md"]
    assert from_cwd["items"] == ["alpha.md"]

    update = {
        "op": "update",
        "paths": ["beta.md/# Beta"],
        "scope": "body",
        "old": "Body B.",
        "new": "Updated B.",
    }
    preview = await call_ok(
        scoped_client, "prepare_edit", {"operations": [update]}, meta=meta_b
    )
    assert preview["mode"] == "preview"
    ref = {"edit_id": preview["edit_id"]}
    applied = await call_ok(scoped_client, "apply_edit", ref, meta=meta_b)
    assert applied["status"] == "applied"
    assert beta.read_text(encoding="utf-8") == "# Beta\n\nUpdated B.\n"

    one_call = await call_ok(
        scoped_client, "query", {**paths, "workspace": str(cwd)}, meta=meta_b
    )
    assert one_call["items"] == ["alpha.md"]
    retained = await call_ok(scoped_client, "workspace", meta=meta_b)
    assert retained["workspace"] == str(project.resolve())

    undone = await call_ok(scoped_client, "undo_edit", ref, meta=meta_b)
    assert undone["status"] == "undone"
    assert beta.read_text(encoding="utf-8") == "# Beta\n\nBody B.\n"

    reset_b = await call_ok(scoped_client, "workspace", {"reset": True}, meta=meta_b)
    assert reset_b == snapshot(
        {
            "workspace": Is(str(cwd.resolve())),
            "source": "cwd",
            "scope": "it-b",
            "override_active": False,
            "error": None,
        }
    )
