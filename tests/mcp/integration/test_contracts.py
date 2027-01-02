"""Validate tool schemas, request errors and public MCP responses."""

import json
import logging
import sqlite3
from contextlib import closing
from importlib.metadata import version
from importlib.resources import files
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport
from fastmcp.skills import SkillsClientExtension
from inline_snapshot import snapshot
from jsonschema import Draft202012Validator, ValidationError, validate

from mdrefit.backend import EditBackend, WorkspaceInfo
from mdrefit.errors import (
    STORAGE_WARNINGS,
    CommitError,
    ConflictError,
    MdrefitError,
    Reason,
    TransactionCode,
    TransactionError,
)
from mdrefit.mcp import McpDependencies, create_server
from mdrefit.mcp.workspace import McpWorkspace
from mdrefit.persistence.store import SCHEMA_VERSION, SqliteTransactionStore
from tests.fakes import FakeBackend
from tests.mcp.helpers import call_error_payload
from tests.mcp.integration.dependencies import make_deps


@pytest.mark.parametrize("count", [1, 40])
async def test_validation_groups_bad_tags_without_echoing_arguments(
    mcp_client: Client[FastMCPTransport], count: int
) -> None:
    error = await call_error_payload(
        mcp_client, "prepare_edit", {"operations": [{"op": "private-tag"}] * count}
    )
    assert error["code"] == "INVALID_OPERATION"
    message = error["message"]
    assert "operations.0" in message
    assert "move" in message
    assert "patch" in message
    assert "private-tag" not in message
    assert "pydantic" not in message
    assert f"{count} validation" in message
    assert len(message) < 400


async def test_validation_identifies_missing_operation_tag(
    mcp_client: Client[FastMCPTransport],
) -> None:
    error = await call_error_payload(mcp_client, "prepare_edit", {"operations": [{}]})
    assert error["code"] == "INVALID_OPERATION"
    assert "operations.0" in error["message"]
    assert "Missing required field 'op'" in error["message"]


async def test_validation_counts_each_repeated_cause(
    mcp_client: Client[FastMCPTransport],
) -> None:
    error = await call_error_payload(
        mcp_client,
        "prepare_edit",
        {"operations": [{"op": "move"}] * 3 + [{"op": "bad"}]},
    )
    message = error["message"]
    assert "7 validation errors" in message
    assert "operations.0.move.paths (3 occurrences)" in message
    assert "operations.0.move.destination (3 occurrences)" in message
    assert "operations.3" in message


async def test_validation_reports_omitted_causes(
    mcp_client: Client[FastMCPTransport],
) -> None:
    error = await call_error_payload(
        mcp_client,
        "prepare_edit",
        {"operations": [{"op": "move"}, {"op": "copy"}, {"op": "patch"}]},
    )
    assert error["code"] == "INVALID_OPERATION"
    assert "6 validation errors" in error["message"]
    assert "Showing 5 of 6 causes" in error["message"]


async def test_mcp_server_metadata_and_schema_size_ceilings(
    mcp_client: Client[FastMCPTransport],
) -> None:
    """Check default discovery, schema references and size ceilings."""
    raw_tools = await mcp_client.list_tools()
    tools = {tool.name: tool for tool in raw_tools}
    assert set(tools) == {"query", "prepare_edit", "apply_edit", "undo_edit"}
    assert mcp_client.server_info is not None
    assert mcp_client.server_info.name == "mdrefit"
    assert mcp_client.server_info.version == version("mdrefit")
    assert mcp_client.instructions
    assert ".children[].path" in mcp_client.instructions
    assert "trimmed" in mcp_client.instructions
    assert "skill://" not in mcp_client.instructions
    assert await mcp_client.list_resources() == []

    query_help = tools["query"].description or ""
    assert "traverse | .resolved_links[]?" in query_help
    assert "broken_fragment" in query_help

    edit_schema = tools["prepare_edit"].input_schema
    assert "$defs" in edit_schema
    assert len(json.dumps(edit_schema)) < 6000
    total_list_json = json.dumps(
        [tool.model_dump(mode="json", exclude_none=True) for tool in raw_tools]
    )
    assert len(total_list_json) < 15000


async def test_skill_discovery_includes_the_portable_cli_and_mcp_guides() -> None:
    async with Client(
        create_server(skill=True), extensions=[SkillsClientExtension()]
    ) as client:
        direct = await client.get_skill("skill://mdrefit/SKILL.md")
        assert "skill://mdrefit/references/links.md" in (client.instructions or "")
        (entry,) = await client.list_skills()
        assert direct == entry
        assert str(entry.uri) == "skill://mdrefit/SKILL.md"
        assert entry.frontmatter.description.startswith("Use when ")
        assert len(entry.frontmatter.description) <= 150
        assert entry.frontmatter.root["license"] == "MIT"
        assert entry.frontmatter.root["metadata"] == {
            "author": "Nikolai Fedorov <3948696+Unril@users.noreply.github.com>",
            "tags": "markdown",
        }
        skill = await client.read_skill(str(entry.uri))

    assert skill.name == "mdrefit"
    references = {
        "references/mdrefit-cli.md",
        "references/mdrefit-jq.md",
        "references/frontmatter.md",
        "references/links.md",
        "references/editing.md",
        "references/generation.md",
    }
    assert set(skill.files) == {"SKILL.md", *references}
    folder = files("mdrefit") / "skills" / "mdrefit"
    for path, content in skill.files.items():
        assert content == folder.joinpath(*path.split("/")).read_bytes()
    for path in references:
        assert path.encode() in skill.files["SKILL.md"]


async def test_mcp_tool_annotations_and_common_schema_invariants() -> None:
    """All 5 tools hide ctx, set open_world_hint=False, and expose accurate annotations."""
    async with Client(create_server(workspace_tool=True)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        unknown_arg_error = await call_error_payload(
            client, "workspace", {"unknown": True}
        )
    hints = {}
    for tool in tools.values():
        assert "ctx" not in tool.input_schema.get("properties", {})
        assert tool.input_schema["additionalProperties"] is False
        assert tool.output_schema is not None
        Draft202012Validator.check_schema(tool.input_schema)
        Draft202012Validator.check_schema(tool.output_schema)
        assert tool.annotations is not None
        hints[tool.name] = tool.annotations.model_dump(by_alias=True, exclude_none=True)
    assert hints == snapshot(
        {
            "workspace": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "query": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "prepare_edit": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": False,
                "openWorldHint": False,
            },
            "apply_edit": {
                "readOnlyHint": False,
                "destructiveHint": True,
                "idempotentHint": False,
                "openWorldHint": False,
            },
            "undo_edit": {
                "readOnlyHint": False,
                "destructiveHint": True,
                "idempotentHint": False,
                "openWorldHint": False,
            },
        }
    )

    assert tools["apply_edit"].input_schema.get("required") == ["edit_id"]
    assert tools["undo_edit"].input_schema.get("required") == ["edit_id"]
    workspace_schema = tools["workspace"].input_schema
    assert {"path", "reset"} <= set(workspace_schema["properties"])
    validate({"path": "/ws", "reset": False}, workspace_schema)
    with pytest.raises(ValidationError):
        validate({"path": 123}, workspace_schema)
    with pytest.raises(ValidationError):
        validate({"unknown": True}, workspace_schema)
    assert unknown_arg_error["code"] == "INVALID_OPERATION"
    assert "unknown" in unknown_arg_error["message"]
    for name in tools.keys() - {"workspace"}:
        assert "workspace" in tools[name].input_schema["properties"]


async def test_mcp_query_and_prepare_edit_parameter_and_op_variant_schemas(
    mcp_client: Client[FastMCPTransport],
) -> None:
    """Check the five query parameters and six edit operations."""
    tools = {tool.name: tool for tool in await mcp_client.list_tools()}
    q_props = tools["query"].input_schema["properties"]
    assert set(q_props) == {
        "root",
        "select",
        "skip",
        "limit",
        "workspace",
    }
    assert q_props["limit"]["minimum"] == 1
    assert q_props["limit"]["maximum"] == 1000
    assert q_props["skip"]["minimum"] == 0
    edit_schema = tools["prepare_edit"].input_schema
    assert set(edit_schema["properties"]) == {"operations", "select", "workspace"}
    assert edit_schema["required"] == ["operations"]
    defs = edit_schema["$defs"]
    operations = edit_schema["properties"]["operations"]
    op_ref = operations["items"]["$ref"].removeprefix("#/$defs/")
    op_variants = [
        defs[item["$ref"].removeprefix("#/$defs/")] for item in defs[op_ref]["oneOf"]
    ]
    by_op = {variant["properties"]["op"]["const"]: variant for variant in op_variants}
    assert set(by_op) == {"move", "copy", "insert", "remove", "update", "patch"}
    assert set(by_op["patch"]["properties"]) == {"op", "path", "patch"}
    assert set(by_op["patch"]["required"]) == {"op", "path", "patch"}
    assert by_op["patch"]["properties"]["path"]["type"] == "string"
    for name in ("move", "copy", "remove", "update"):
        assert by_op[name]["properties"]["paths"]["type"] == "array"
        assert "paths" in by_op[name]["required"]
    for op_name, schema in by_op.items():
        assert schema.get("additionalProperties") is False, op_name
        assert "include_ignored_glob" not in schema["properties"]
    assert "items" not in by_op["copy"]["properties"]
    update = by_op["update"]["properties"]
    assert "workspace-relative" in update["old"]["description"]
    assert "heading" in update["repair_links"]["description"]
    for forbidden in ("context", "before_context", "after_context", "unique"):
        assert forbidden not in update


async def test_prepare_rejects_heading_scope_on_document_after_schema_validation() -> (
    None
):
    operation = {
        "op": "update",
        "paths": ["guide.md"],
        "scope": "heading",
        "old": "a",
        "new": "b",
    }
    payload: dict[str, object] = {"operations": [operation]}
    deps, calls = make_deps({"/ws/a": {}}, fallback_workspace="/ws/a")
    async with Client(create_server(deps)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        validate(payload, tools["prepare_edit"].input_schema)
        error = await call_error_payload(client, "prepare_edit", payload)
    assert error["code"] == "INVALID_OPERATION"
    assert "heading update requires a section" in error["message"]
    assert "guide.md" in error["message"]
    assert calls == []


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        (
            {"operations": [{"op": "patch", "target": "guide.md", "patch": ""}]},
            "operations.0.patch.target",
        ),
        ({"operations": []}, "operations:"),
        (
            {"operations": [{"op": "remove", "paths": "a.md"}]},
            "operations.0.remove.paths",
        ),
        (
            {"operations": [{"op": "remove", "paths": list[str]()}]},
            "operations.0.remove.paths",
        ),
        (
            {
                "operations": [
                    {
                        "op": "remove",
                        "paths": ["guide.md"],
                        "include_ignored_glob": "*.md",
                    }
                ]
            },
            "operations.0.remove.include_ignored_glob",
        ),
        (
            {
                "operations": [
                    {"op": "copy", "source": "guide.md", "destination": "c.md"}
                ]
            },
            "operations.0.copy.source",
        ),
        (
            {
                "operations": [
                    {
                        "op": "move",
                        "items": [{"source": "guide.md", "destination": "c.md"}],
                    }
                ]
            },
            "operations.0.move.items",
        ),
        ({"operation": {"op": "remove", "paths": ["guide.md"]}}, "operation:"),
        ({"edit_id": "deadbeef"}, "edit_id"),
    ],
    ids=[
        "patch-target",
        "empty-operations",
        "scalar-paths",
        "empty-selection",
        "cli-only-glob",
        "copy-source",
        "move-items",
        "single-operation",
        "edit-id",
    ],
)
async def test_prepare_rejects_malformed_requests(
    payload: dict[str, object], field: str
) -> None:
    deps, calls = make_deps({"/ws/a": {}}, fallback_workspace="/ws/a")
    async with Client(create_server(deps)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        with pytest.raises(ValidationError):
            validate(payload, tools["prepare_edit"].input_schema)
        error = await call_error_payload(client, "prepare_edit", payload)
    assert error["code"] == "INVALID_OPERATION"
    assert field in error["message"]
    assert calls == []


async def test_invalid_selection_returns_a_structured_error_before_discovery() -> None:
    def fail_resolve(_inputs: McpWorkspace) -> WorkspaceInfo:
        pytest.fail("workspace discovery must not run on invalid jq")

    deps = McpDependencies(resolve_workspace=fail_resolve)
    async with Client(create_server(deps)) as client:
        input_err = await call_error_payload(
            client, "query", {"select": "select(broken"}
        )
    assert {key: input_err[key] for key in ("error", "code")} == snapshot(
        {"error": "InputError", "code": "INVALID_QUERY"}
    )


@pytest.mark.parametrize(
    ("bad_op", "expected"),
    [
        (
            {"op": "update", "paths": ["guide.md"], "scope": "prose", "new": "x"},
            snapshot(
                {
                    "error": "InputError",
                    "code": "INVALID_OPERATION",
                    "message": "INVALID_OPERATION: old is required for scope='prose'.",
                }
            ),
        ),
        (
            {
                "op": "update",
                "paths": ["guide.md"],
                "scope": "body",
                "old": "",
                "new": "x",
            },
            snapshot(
                {
                    "error": "InputError",
                    "code": "INVALID_OPERATION",
                    "message": "INVALID_OPERATION: old='' requires non-empty before_context or after_context.",
                }
            ),
        ),
        (
            {
                "op": "update",
                "paths": ["guide.md"],
                "scope": "body",
                "old": "a",
                "new": "b",
                "repair_links": False,
            },
            snapshot(
                {
                    "error": "InputError",
                    "code": "INVALID_OPERATION",
                    "message": "INVALID_OPERATION: repair_links is only valid for scope='heading'.",
                }
            ),
        ),
    ],
    ids=[
        "missing-old-prose",
        "empty-old-body",
        "repair-links-on-update",
    ],
)
async def test_mcp_prepare_edit_rejects_invalid_operations(
    mcp_client: Client[FastMCPTransport],
    bad_op: dict[str, object],
    expected: dict[str, object],
) -> None:
    """prepare_edit rejects invalid update/remove combinations with INVALID_OPERATION."""
    err = await call_error_payload(mcp_client, "prepare_edit", {"operations": [bad_op]})
    assert err == expected


@pytest.mark.parametrize("path", ["../x", r".\docs\guide.md"])
async def test_bad_operation_fails_before_workspace_access(
    mcp_client: Client[FastMCPTransport],
    path: str,
) -> None:
    error = await call_error_payload(
        mcp_client,
        "prepare_edit",
        {
            "workspace": "/ws/missing",
            "operations": [{"op": "remove", "paths": [path]}],
        },
    )
    assert error["code"] == "INVALID_PATH"


@pytest.mark.parametrize("ref", ["not-hex!", "-01"])
@pytest.mark.parametrize("tool", ["apply_edit", "undo_edit"])
async def test_bad_reference_fails_before_workspace_access(
    mcp_client: Client[FastMCPTransport], tool: str, ref: str
) -> None:
    error = await call_error_payload(
        mcp_client, tool, {"workspace": "/ws/missing", "edit_id": ref}
    )
    assert error == {
        "error": "InputError",
        "code": "INVALID_OPERATION",
        "message": f"INVALID_OPERATION: Invalid edit ID {ref!r}. Expected an 8-hex EDIT_ID (or 3+ hex prefix) or recent index (e.g. -1).",
    }


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            TransactionError(TransactionCode.EDIT_EXPIRED, "expired"),
            snapshot(
                {
                    "error": "TransactionError",
                    "code": "EDIT_EXPIRED",
                    "message": "EDIT_EXPIRED: expired",
                }
            ),
        ),
        (
            TransactionError(TransactionCode.WORKSPACE_BUSY, "locked"),
            snapshot(
                {
                    "error": "TransactionError",
                    "code": "WORKSPACE_BUSY",
                    "message": "WORKSPACE_BUSY: locked",
                }
            ),
        ),
        (
            TransactionError(
                TransactionCode.EDIT_INCOMPLETE,
                "uncertain",
                reason=Reason.MODIFIED,
                uncertain_paths=("a.md", "b.md"),
            ),
            snapshot(
                {
                    "error": "TransactionError",
                    "code": "EDIT_INCOMPLETE",
                    "message": "EDIT_INCOMPLETE: uncertain",
                    "reason": "modified",
                    "uncertain_paths": ["a.md", "b.md"],
                }
            ),
        ),
        (
            CommitError("io fail", path="a.md", cleanup_warnings=("w",)),
            snapshot(
                {
                    "error": "CommitError",
                    "code": "WRITE_FAILED",
                    "message": "WRITE_FAILED: io fail",
                    "path": "a.md",
                    "cleanup_warnings": ["w"],
                }
            ),
        ),
    ],
    ids=["expired", "busy", "incomplete", "write-failed"],
)
async def test_apply_error_payload(
    error: MdrefitError, expected: dict[str, object]
) -> None:
    deps, calls = make_deps({"/ws/a": {}}, fallback_workspace="/ws/a", error=error)
    async with Client(create_server(deps)) as client:
        payload = await call_error_payload(
            client, "apply_edit", {"edit_id": "deadbeef"}
        )
    assert payload == expected
    assert calls == snapshot([("apply", "/ws/a", "deadbeef")])


async def test_prepare_conflict_payload() -> None:
    deps, _ = make_deps(
        {"/ws/a": {}},
        fallback_workspace="/ws/a",
        error=ConflictError(Reason.MISSING, "missing section"),
    )
    async with Client(create_server(deps)) as client:
        payload = await call_error_payload(
            client,
            "prepare_edit",
            {
                "operations": [
                    {
                        "op": "move",
                        "paths": ["guide.md/# Guide/## Missing"],
                        "destination": "other.md",
                    }
                ]
            },
        )
    assert payload == snapshot(
        {
            "error": "ConflictError",
            "code": "missing",
            "reason": "missing",
            "message": "missing section",
        }
    )


async def test_mcp_prepare_edit_surfaces_schema_reset_warning_and_logs_on_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Real schema-reset storage warnings surface in prepare_edit and log when apply_edit fails."""
    ws = tmp_path / "ws"
    state = tmp_path / "state"
    ws.mkdir()
    state.mkdir()
    (ws / "guide.md").write_text("# Guide\n\nHello.\n", encoding="utf-8")
    monkeypatch.setenv("MDREFIT_STATE_DIR", str(state))
    monkeypatch.setenv("MCP_WORKSPACE_ROOT", str(ws))
    store = SqliteTransactionStore(ws.resolve())
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
        conn.commit()

    async with Client(create_server()) as client:
        prep = await client.call_tool(
            "prepare_edit",
            {
                "operations": [
                    {
                        "op": "update",
                        "paths": ["guide.md"],
                        "scope": "prose",
                        "old": "Hello",
                        "new": "Hi",
                    }
                ]
            },
        )
        assert prep.structured_content is not None
        prep_warnings = prep.structured_content.get("warnings", [])
        assert any("schema version mismatch" in str(item) for item in prep_warnings)
        edit_id = prep.structured_content["edit_id"]

        with closing(sqlite3.connect(store.db_path)) as conn:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
            conn.commit()
        with caplog.at_level(logging.WARNING):
            err = await call_error_payload(client, "apply_edit", {"edit_id": edit_id})

    assert err["code"] == "EDIT_EXPIRED"
    assert any("schema version mismatch" in rec.message for rec in caplog.records)


async def test_mcp_history_tools_prepend_storage_warnings_without_overwriting() -> None:
    """query (saved edit), apply_edit, and undo_edit keep existing warnings after storage warnings."""
    deps, calls = make_deps({"/ws/a": {}}, fallback_workspace="/ws/a")

    def open_with_warning(info: WorkspaceInfo) -> EditBackend:
        sink = STORAGE_WARNINGS.get()
        if sink is not None:
            sink.append("storage reset warning")
        return FakeBackend(
            label=info.root.as_posix(),
            calls=calls,
            preview_warnings=("existing-preview-warning",),
            undo_warnings=("existing-undo-warning",),
        )

    server = create_server(
        McpDependencies(
            resolve_workspace=deps.resolve_workspace,
            open_workspace=deps.open_workspace,
            open_backend=open_with_warning,
        )
    )
    async with Client(server) as client:
        queried = await client.call_tool("query", {"root": "deadbeef"})
        applied = await client.call_tool("apply_edit", {"edit_id": "deadbeef"})
        undone = await client.call_tool("undo_edit", {"edit_id": "deadbeef"})

    assert queried.structured_content is not None
    assert queried.structured_content["warnings"] == [
        "storage reset warning",
        "existing-preview-warning",
    ]
    assert applied.structured_content is not None
    assert applied.structured_content["warnings"] == ["storage reset warning"]
    assert undone.structured_content is not None
    assert undone.structured_content["warnings"] == [
        "storage reset warning",
        "existing-undo-warning",
    ]
