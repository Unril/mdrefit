"""Verify FastMCP tool discovery, annotations, schemas, error payloads, and root selection."""

import json
import os
from importlib.metadata import version
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport
from fastmcp.exceptions import ToolError

from mdrefit.storage.workspace import WORKSPACE_ROOT_ENV

from .helpers import call_error_payload, call_ok

EXPECTED_TOOLS = {
    "workspace",
    "query",
    "prepare_edit",
    "apply_edit",
    "undo_edit",
}


async def test_mcp_server_metadata_and_schema_size_ceilings(
    mcp_client: Client[FastMCPTransport],
) -> None:
    """Server exposes exact 5 lean tools with $defs/$ref and schema size ceilings."""
    raw_tools = await mcp_client.list_tools()
    tools = {tool.name: tool for tool in raw_tools}
    assert set(tools) == EXPECTED_TOOLS
    assert mcp_client.server_info is not None
    assert mcp_client.server_info.name == "mdrefit"
    assert mcp_client.server_info.version == version("mdrefit")
    assert mcp_client.instructions

    edit_schema = tools["prepare_edit"].input_schema
    assert "$defs" in edit_schema
    assert len(json.dumps(edit_schema)) < 6000
    total_list_json = json.dumps(
        [tool.model_dump(mode="json", exclude_none=True) for tool in raw_tools]
    )
    assert len(total_list_json) < 15000


async def test_mcp_tool_annotations_and_common_schema_invariants(
    mcp_client: Client[FastMCPTransport],
) -> None:
    """All 5 tools hide ctx, set open_world_hint=False, and expose accurate annotations."""
    tools = {tool.name: tool for tool in await mcp_client.list_tools()}
    for tool in tools.values():
        assert "ctx" not in tool.input_schema.get("properties", {})
        assert tool.input_schema.get("additionalProperties") is not True
        assert tool.output_schema is not None
        assert tool.annotations is not None
        assert tool.annotations.open_world_hint is False

    assert tools["apply_edit"].input_schema.get("required") == ["edit_id"]
    assert tools["undo_edit"].input_schema.get("required") == ["edit_id"]
    assert {"path", "reset"} <= set(tools["workspace"].input_schema["properties"])
    for name in EXPECTED_TOOLS - {"workspace"}:
        assert "workspace" in tools[name].input_schema["properties"]

    ws_ann = tools["workspace"].annotations
    assert ws_ann is not None
    assert (ws_ann.read_only_hint, ws_ann.destructive_hint, ws_ann.idempotent_hint) == (
        False,
        False,
        True,
    )
    query_ann = tools["query"].annotations
    assert query_ann is not None
    assert (
        query_ann.read_only_hint,
        query_ann.destructive_hint,
        query_ann.idempotent_hint,
    ) == (True, False, True)
    prepare_ann = tools["prepare_edit"].annotations
    assert prepare_ann is not None
    assert (
        prepare_ann.read_only_hint,
        prepare_ann.destructive_hint,
        prepare_ann.idempotent_hint,
    ) == (False, False, False)
    for name in ("apply_edit", "undo_edit"):
        ann = tools[name].annotations
        assert ann is not None
        assert (ann.read_only_hint, ann.destructive_hint, ann.idempotent_hint) == (
            False,
            True,
            False,
        )


async def test_mcp_query_and_prepare_edit_parameter_and_op_variant_schemas(
    mcp_client: Client[FastMCPTransport],
) -> None:
    """query stays at 8 params and prepare_edit exposes exactly the 5 lean edit ops."""
    tools = {tool.name: tool for tool in await mcp_client.list_tools()}
    q_props = tools["query"].input_schema["properties"]
    assert set(q_props) == {
        "root",
        "max_depth",
        "heading_depth",
        "template",
        "select",
        "skip",
        "limit",
        "workspace",
    }
    assert q_props["limit"]["minimum"] == 1
    assert q_props["limit"]["maximum"] == 1000
    assert q_props["skip"]["minimum"] == 0
    for depth_key in ("max_depth", "heading_depth"):
        branch = [
            item
            for item in q_props[depth_key]["anyOf"]
            if item.get("type") == "integer"
        ]
        assert branch[0]["minimum"] == 0

    edit_schema = tools["prepare_edit"].input_schema
    assert set(edit_schema["properties"]) == {
        "operation",
        "edit_id",
        "diff",
        "files",
        "workspace",
    }
    defs = edit_schema["$defs"]
    op_prop = edit_schema["properties"]["operation"]
    op_branch = next(item for item in op_prop["anyOf"] if "$ref" in item)
    op_ref = op_branch["$ref"].removeprefix("#/$defs/")
    op_variants = [
        defs[item["$ref"].removeprefix("#/$defs/")] for item in defs[op_ref]["oneOf"]
    ]
    by_op = {variant["properties"]["op"]["const"]: variant for variant in op_variants}
    assert set(by_op) == {"move", "copy", "insert", "remove", "update"}
    for op_name, schema in by_op.items():
        assert schema.get("additionalProperties") is False, op_name
        assert "include_ignored_glob" not in schema["properties"]
    assert "items" not in by_op["copy"]["properties"]
    for forbidden in ("context", "before_context", "after_context", "unique"):
        assert forbidden not in by_op["update"]["properties"]


async def test_mcp_validation_and_structured_error_payloads(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """extra='forbid' rejects unknown/CLI-only fields and MdrefitErrors serialize cleanly."""
    (workspace / "guide.md").write_text("# Guide\n\nBody.\n", encoding="utf-8")

    with pytest.raises(ToolError, match=r"patch"):
        await mcp_client.call_tool(
            "prepare_edit",
            {"operation": {"op": "patch", "target": "guide.md", "patch": ""}},
        )

    both_err = await call_error_payload(
        mcp_client,
        "prepare_edit",
        {
            "operation": {"op": "remove", "target": "guide.md"},
            "edit_id": "deadbeef",
        },
    )
    assert both_err["error"] == "InputError"
    assert both_err["code"] == "INVALID_OPERATION"

    neither_err = await call_error_payload(mcp_client, "prepare_edit", {})
    assert neither_err["error"] == "InputError"
    assert neither_err["code"] == "INVALID_OPERATION"

    empty_files = await call_error_payload(
        mcp_client,
        "prepare_edit",
        {"operation": {"op": "remove", "target": "guide.md"}, "files": []},
    )
    assert empty_files["code"] == "INVALID_OPERATION"

    stats_files = await call_error_payload(
        mcp_client,
        "prepare_edit",
        {
            "operation": {"op": "remove", "target": "guide.md"},
            "diff": "stats",
            "files": ["guide.md"],
        },
    )
    assert stats_files["code"] == "INVALID_OPERATION"

    input_err = await call_error_payload(
        mcp_client, "query", {"select": "select(broken"}
    )
    assert input_err["error"] == "InputError"
    assert input_err["code"] == "INVALID_QUERY"

    conflict_err = await call_error_payload(
        mcp_client,
        "prepare_edit",
        {"operation": {"op": "remove", "target": "guide.md/# Guide/## Missing"}},
    )
    assert conflict_err["error"] == "ConflictError"
    assert conflict_err["code"] == "missing"

    tx_err = await call_error_payload(mcp_client, "apply_edit", {"edit_id": "deadbeef"})
    assert tx_err["error"] == "TransactionError"
    assert tx_err["code"] == "EDIT_EXPIRED"

    bad_id = await call_error_payload(mcp_client, "apply_edit", {"edit_id": "not-hex"})
    assert bad_id["error"] == "InputError"
    assert bad_id["code"] == "INVALID_OPERATION"


@pytest.mark.parametrize(
    "bad_op",
    [
        {"op": "update", "target": "guide.md", "scope": "prose", "new": "x"},
        {"op": "update", "target": "guide.md", "scope": "body", "old": "", "new": "x"},
        {"op": "update", "target": "guide.md", "scope": "body", "old": "a", "new": "a"},
        {
            "op": "update",
            "target": "guide.md",
            "scope": "body",
            "old": "a",
            "new": "b",
            "repair_links": False,
        },
        {"op": "remove", "target": []},
    ],
    ids=[
        "missing-old-prose",
        "empty-old-body",
        "noop-replacement",
        "repair-links-on-update",
        "empty-remove-list",
    ],
)
async def test_mcp_prepare_edit_rejects_invalid_operations(
    mcp_client: Client[FastMCPTransport],
    workspace: Path,
    bad_op: dict[str, object],
) -> None:
    """prepare_edit rejects invalid update/remove combinations with INVALID_OPERATION."""
    (workspace / "guide.md").write_text("# Guide\n\nBody.\n", encoding="utf-8")
    err = await call_error_payload(mcp_client, "prepare_edit", {"operation": bad_op})
    assert err["error"] == "InputError"
    assert err["code"] == "INVALID_OPERATION"


async def test_mcp_codex_metadata_root_selection(
    mcp_client: Client[FastMCPTransport],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex turn metadata selects a single workspace (including file:// URIs) and rejects ambiguity."""
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    (ws_a / "only_a.md").write_text("# A\n", encoding="utf-8")
    (ws_b / "only_b.md").write_text("# B\n", encoding="utf-8")
    monkeypatch.delenv(WORKSPACE_ROOT_ENV, raising=False)
    monkeypatch.chdir(ws_a)

    page = await call_ok(
        mcp_client,
        "query",
        {"heading_depth": 0, "select": ".path"},
        meta={"x-codex-turn-metadata": {"workspaces": {str(ws_b): {}}}},
    )
    assert page["items"] == ["only_b.md"]

    uri_page = await call_ok(
        mcp_client,
        "query",
        {"heading_depth": 0, "select": ".path"},
        meta={"x-codex-turn-metadata": {"workspaces": {ws_b.resolve().as_uri(): {}}}},
    )
    assert uri_page["items"] == ["only_b.md"]

    fallback = await call_ok(
        mcp_client,
        "query",
        {"heading_depth": 0, "select": ".path"},
        meta={"x-codex-turn-metadata": "malformed"},
    )
    assert fallback["items"] == ["only_a.md"]

    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.chdir(other)
    storage_err = await call_error_payload(
        mcp_client,
        "query",
        {"heading_depth": 0},
        meta={"x-codex-turn-metadata": {"workspaces": {str(ws_a): {}, str(ws_b): {}}}},
    )
    assert storage_err["error"] == "StorageError"
    assert storage_err["code"] == "INVALID_WORKSPACE"

    unresolved = await call_ok(
        mcp_client,
        "workspace",
        {},
        meta={"x-codex-turn-metadata": {"workspaces": {str(ws_a): {}, str(ws_b): {}}}},
    )
    assert unresolved["workspace"] is None
    assert unresolved["source"] == "unresolved"
    assert unresolved["error"] is not None

    monkeypatch.setenv(WORKSPACE_ROOT_ENV, str(ws_b))
    env_wins = await call_ok(
        mcp_client,
        "workspace",
        {},
        meta={"x-codex-turn-metadata": {"workspaces": {str(ws_a): {}, str(ws_b): {}}}},
    )
    assert env_wins["workspace"] == str(ws_b.resolve())
    assert env_wins["source"] == "env"
    monkeypatch.delenv(WORKSPACE_ROOT_ENV, raising=False)


async def test_mcp_read_only_tools_do_not_create_state_dir(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """Read-only MCP query never creates `.mdrefit/` in a workspace or global state DB."""
    (workspace / "guide.md").write_text("# Guide\n\n[ok](guide.md)\n", encoding="utf-8")
    state_dir = workspace / ".mdrefit"
    global_db = Path(os.environ["MDREFIT_STATE_DIR"]) / "state.db"

    await call_ok(mcp_client, "query", {"heading_depth": 0})
    await call_ok(mcp_client, "query", {"template": "broken_links"})
    await call_ok(mcp_client, "query", {"template": "links"})
    assert not state_dir.exists()
    assert not global_db.exists()


async def test_mcp_workspace_tool_and_per_call_override_real_disk(
    mcp_client: Client[FastMCPTransport],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real-disk integration: workspace tool, per-call override, conversation isolation, and reset."""
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    (ws_a / "alpha.md").write_text("# Alpha\n\nBody A.\n", encoding="utf-8")
    (ws_b / "beta.md").write_text("# Beta\n\nBody B.\n", encoding="utf-8")
    monkeypatch.delenv(WORKSPACE_ROOT_ENV, raising=False)
    monkeypatch.chdir(ws_a)

    meta_a = {"antigravity.google/conversation_id": "it-a"}
    meta_b = {"antigravity.google/conversation_id": "it-b"}

    for bad in ("", "   ", "relative/dir", str(tmp_path / "missing")):
        err = await call_error_payload(
            mcp_client, "workspace", {"path": bad}, meta=meta_b
        )
        assert err["error"] == "StorageError"
        assert err["code"] == "INVALID_WORKSPACE"

    set_b = await call_ok(mcp_client, "workspace", {"path": str(ws_b)}, meta=meta_b)
    assert set_b["workspace"] == str(ws_b.resolve())
    assert set_b["source"] == "override"
    assert set_b["scope"] == "it-b"

    assert (
        await call_ok(
            mcp_client,
            "query",
            {"heading_depth": 0, "select": ".path"},
            meta=meta_b,
        )
    )["items"] == ["beta.md"]
    assert (
        await call_ok(
            mcp_client,
            "query",
            {"heading_depth": 0, "select": ".path"},
            meta=meta_a,
        )
    )["items"] == ["alpha.md"]

    preview = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "update",
                "target": "beta.md/# Beta",
                "scope": "body",
                "old": "Body B.",
                "new": "Updated B.",
            }
        },
        meta=meta_b,
    )
    assert preview["mode"] == "preview"
    applied = await call_ok(
        mcp_client, "apply_edit", {"edit_id": preview["edit_id"]}, meta=meta_b
    )
    assert applied["status"] == "applied"
    assert "Updated B." in (ws_b / "beta.md").read_text(encoding="utf-8")

    assert (
        await call_ok(
            mcp_client,
            "query",
            {"heading_depth": 0, "select": ".path", "workspace": str(ws_a)},
            meta=meta_b,
        )
    )["items"] == ["alpha.md"]
    assert (await call_ok(mcp_client, "workspace", meta=meta_b))["workspace"] == str(
        ws_b.resolve()
    )

    undone = await call_ok(
        mcp_client, "undo_edit", {"edit_id": preview["edit_id"]}, meta=meta_b
    )
    assert undone["status"] == "undone"
    assert "Body B." in (ws_b / "beta.md").read_text(encoding="utf-8")

    reset_b = await call_ok(mcp_client, "workspace", {"reset": True}, meta=meta_b)
    assert reset_b["workspace"] == str(ws_a.resolve())
    assert reset_b["source"] == "cwd"
    assert reset_b["override_active"] is False
