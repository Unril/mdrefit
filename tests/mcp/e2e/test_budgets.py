"""Exercise MCP context limits on one logical response, independent of host rendering."""

import json
from pathlib import Path

from dirty_equals import HasLen, IsPartialDict
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport
from mcp.types import TextContent

from tests.mcp.helpers import call_ok


def _size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


async def test_optional_workspace_response_stays_compact(
    scoped_client: Client[FastMCPTransport], atlas_workspace: Path
) -> None:
    workspace = await scoped_client.call_tool("workspace", {})
    (text,) = workspace.content
    assert isinstance(text, TextContent)
    assert json.loads(text.text) == workspace.structured_content
    assert json.loads(text.text)["workspace"] == str(atlas_workspace.resolve())
    assert len(text.text.encode()) <= 1024


async def test_atlas_review_stays_compact_through_undo(
    mcp_client: Client[FastMCPTransport], atlas_workspace: Path
) -> None:
    outline = await call_ok(mcp_client, "query", {"select": "traverse | {path,kind}"})
    assert len(outline["items"]) == 100
    assert outline["truncated"]
    assert _size(outline) <= 16 * 1024

    move = {"op": "move", "paths": ["docs/guide.md"], "destination": "guide.md"}
    review = await call_ok(mcp_client, "prepare_edit", {"operations": [move]})
    assert review["stats"]["moved"] == 1
    assert len({item["path"] for item in review["items"] if item["derived"]}) == 10
    assert _size(review) <= 8192
    for tool, status in (("apply_edit", "applied"), ("undo_edit", "undone")):
        result = await call_ok(mcp_client, tool, {"edit_id": review["edit_id"]})
        assert result["status"] == status
        assert _size(result) <= 1024

    error = await mcp_client.call_tool(
        "query", {"root": "missing.md"}, raise_on_error=False
    )
    (text,) = error.content
    assert error.is_error
    assert isinstance(text, TextContent)
    assert "missing.md" in text.text
    assert len(text.text.encode()) <= 1024


async def test_partial_preview_registers_one_complete_reversible_edit(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    names = ["a.md", "b.md"]
    for name in names:
        (workspace / name).write_bytes(b"x" * 18000)
    remove = {"op": "remove", "paths": names}
    first = await call_ok(
        mcp_client,
        "prepare_edit",
        {"operations": [remove], "select": ".changes[] | {path,diff}"},
    )
    assert first["next_skip"] == 1
    assert first["truncated"]
    assert _size(first["items"]) <= 32 * 1024
    assert first["stats"]["deleted"] == 2
    assert first["warnings"] == ["Applying this edit changes 2 files."]
    ref = {"edit_id": first["edit_id"]}
    query: dict[str, object] = {
        "root": first["edit_id"],
        "select": ".changes[] | {path,diff}",
    }
    last = await call_ok(mcp_client, "query", {**query, "skip": 1})
    assert not last["truncated"]
    assert [row["path"] for row in first["items"] + last["items"]] == names
    await call_ok(mcp_client, "apply_edit", ref)
    assert not any((workspace / name).exists() for name in names)
    inverse = await call_ok(mcp_client, "query", query)
    assert inverse["mode"] == "undo_preview"
    assert inverse["next_skip"] == 1
    await call_ok(mcp_client, "undo_edit", ref)
    for name in names:
        assert (workspace / name).read_bytes() == b"x" * 18000


async def test_long_paragraph_review_shows_the_replacement_and_its_inverse(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    path = workspace / "long.md"
    original = b"# Long\n\n" + b"hello " * 5000 + b"here\n"
    path.write_bytes(original)
    update = {
        "op": "update",
        "paths": ["long.md"],
        "scope": "prose",
        "old": "here",
        "new": "there",
    }
    review = await call_ok(
        mcp_client,
        "prepare_edit",
        {"operations": [update], "select": ".changes[].trimmed"},
    )
    assert not review["truncated"]
    excerpt = review["items"][0]
    assert "hello here" in excerpt
    assert "hello there" in excerpt
    assert len(excerpt) < 600
    ref = {"edit_id": review["edit_id"]}
    query: dict[str, object] = {
        "root": review["edit_id"],
        "select": ".changes[].trimmed",
    }
    assert (await call_ok(mcp_client, "query", query))["items"] == [excerpt]
    await call_ok(mcp_client, "apply_edit", ref)
    assert path.read_bytes() == original.replace(b"here", b"there")
    (inverse,) = (await call_ok(mcp_client, "query", query))["items"]
    assert inverse.index("hello there") < inverse.index("hello here")
    await call_ok(mcp_client, "undo_edit", ref)
    assert path.read_bytes() == original


async def test_repeated_noops_keep_examples_and_total(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    remove = {"op": "remove", "paths": [f"missing-{i}.md" for i in range(100)]}
    result = await call_ok(mcp_client, "prepare_edit", {"operations": [remove]})
    assert result["status"] == "noop"
    assert "edit_id" not in result
    assert len(result["warnings"]) == 6
    assert "missing-0.md" in result["warnings"][0]
    assert "100" in result["warnings"][-1]

    (workspace / "old.md").write_bytes(b"# Guide\n")
    (workspace / "index.md").write_bytes(b"[Read](old.md)\n")
    delete = {"op": "remove", "paths": ["old.md"]}
    mixed = await call_ok(mcp_client, "prepare_edit", {"operations": [remove, delete]})
    assert "edit_id" in mixed
    assert len(mixed["warnings"]) == 7
    assert any(
        "index.md" in warning and "old.md" in warning for warning in mixed["warnings"]
    )


async def test_audit_examples_have_separate_counts_even_on_empty_pages(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    (workspace / ".gitignore").write_bytes(b"ignore*.txt\n")
    for i in range(7):
        (workspace / f"ignore-{i}.txt").touch()
    for i in range(6):
        (workspace / f"bad-{i}.md").write_bytes(b"\xff")
    result = await call_ok(
        mcp_client, "query", {"select": ".audit.broken[]", "limit": 1}
    )
    assert not result["items"]
    assert not result["truncated"]
    assert result["meta"] == IsPartialDict(
        excluded_count=7,
        excluded=HasLen(5),
        skipped_count=6,
        skipped=HasLen(5),
        total=0,
    )

    selection: dict[str, object] = {"select": ".audit.skipped[]", "limit": 4}
    first = await call_ok(mcp_client, "query", selection)
    assert first["next_skip"] == 4
    last = await call_ok(mcp_client, "query", {**selection, "skip": first["next_skip"]})
    assert last["next_skip"] is None
    diagnostics = first["items"] + last["items"]
    assert len(diagnostics) == 6
    for i in range(6):
        assert any(f"bad-{i}.md" in message for message in diagnostics)
