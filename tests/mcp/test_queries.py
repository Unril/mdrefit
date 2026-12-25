"""Integration tests for the lean 8-parameter MCP query tool and all 4 templates."""

from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport
from fastmcp.exceptions import ToolError

from .helpers import call_error_payload, call_ok


@pytest.mark.usefixtures("atlas_workspace")
async def test_mcp_query_summary_full_pagination_and_auto_content(
    mcp_client: Client[FastMCPTransport],
) -> None:
    """query returns compact summaries by default, full records on select='.', and paginates lazily."""
    summary_page = await call_ok(
        mcp_client,
        "query",
        {"root": "docs", "max_depth": 1, "heading_depth": 0, "limit": 4},
    )
    assert summary_page["meta"] is None
    assert len(summary_page["items"]) == 4
    assert summary_page["truncated"] is True
    for item in summary_page["items"]:
        assert set(item) <= {"path", "kind", "size"}

    first_page = await call_ok(
        mcp_client,
        "query",
        {
            "root": "docs",
            "heading_depth": 0,
            "select": 'select(.kind == "document") | .path',
            "limit": 3,
        },
    )
    assert len(first_page["items"]) == 3
    assert first_page["truncated"] is True
    assert first_page["next_skip"] == 3

    second_page = await call_ok(
        mcp_client,
        "query",
        {
            "root": "docs",
            "heading_depth": 0,
            "select": 'select(.kind == "document") | .path',
            "skip": first_page["next_skip"],
            "limit": 3,
        },
    )
    assert len(second_page["items"]) == 3
    assert not (set(first_page["items"]) & set(second_page["items"]))

    full = await call_ok(
        mcp_client,
        "query",
        {"root": "docs/setup.md", "heading_depth": 0, "select": "."},
    )
    rec = full["items"][0]
    assert rec["path"] == "docs/setup.md"
    assert rec["suffix"] == ".md"
    assert all(val is not None for val in rec.values())

    needle = await call_ok(
        mcp_client,
        "query",
        {
            "root": "docs",
            "select": 'select(.kind == "section" and ((.body // "") | contains("uv sync"))) | .path',
        },
    )
    assert needle["items"] == ["docs/setup.md/# Setup/## Install"]


async def test_mcp_query_all_four_templates_and_guards(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """broken_links, links, backlinks, and frontmatter templates work with pagination and guards."""
    (workspace / ".gitignore").write_text("hidden.md\n", encoding="utf-8")
    (workspace / "hidden.md").write_text("# Hidden\n", encoding="utf-8")
    (workspace / "a.md").write_text(
        "---\ntitle: Alpha\nstatus: draft\n---\n\n# A\n\n"
        "[One](missing-1.md) [Two](missing-2.md) [Three](missing-3.md) "
        "[Ext](https://example.com) ![Pic](assets/pic.png) [B](b.md#notes-1)\n",
        encoding="utf-8",
    )
    (workspace / "b.md").write_text(
        "# B\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n",
        encoding="utf-8",
    )
    (workspace / "bad.md").write_bytes(b"\xff\xfe")
    (workspace / "assets").mkdir()
    (workspace / "assets" / "pic.png").write_bytes(b"\x89PNG\xff")

    # broken_links auto-enables meta and paginates.
    page1 = await call_ok(
        mcp_client, "query", {"template": "broken_links", "skip": 0, "limit": 2}
    )
    assert page1["meta"] is not None
    assert page1["meta"]["scanned"] == 2
    assert page1["meta"]["total"] == 3
    assert "hidden.md" in page1["meta"]["excluded"]
    assert any("bad.md" in msg for msg in page1["meta"]["skipped"])
    assert len(page1["items"]) == 2
    assert page1["truncated"] is True
    assert page1["next_skip"] == 2

    page2 = await call_ok(
        mcp_client,
        "query",
        {"template": "broken_links", "skip": page1["next_skip"], "limit": 2},
    )
    assert len(page2["items"]) == 1
    assert page2["truncated"] is False
    assert page2["next_skip"] is None
    all_targets = {item["target"] for item in (*page1["items"], *page2["items"])}
    assert all_targets == {"missing-1.md", "missing-2.md", "missing-3.md"}

    # links + select chaining (use root='a.md' so bad.md does not fail closed).
    external = await call_ok(
        mcp_client,
        "query",
        {
            "root": "a.md",
            "template": "links",
            "select": 'select(.status == "external") | .target',
        },
    )
    assert external["meta"] is None
    assert external["items"] == ["https://example.com"]

    images = await call_ok(
        mcp_client,
        "query",
        {
            "root": "a.md",
            "template": "links",
            "select": 'select(.kind == "image") | .target',
        },
    )
    assert images == {
        "items": ["assets/pic.png"],
        "truncated": False,
        "next_skip": None,
        "meta": None,
    }

    # frontmatter template.
    fm = await call_ok(mcp_client, "query", {"root": "a.md", "template": "frontmatter"})
    assert fm["items"] == [
        {"path": "a.md", "frontmatter": {"title": "Alpha", "status": "draft"}}
    ]

    # backlinks on exact duplicate section slug (remove bad.md so non-meta scan succeeds).
    (workspace / "bad.md").unlink()
    back = await call_ok(
        mcp_client,
        "query",
        {"root": "b.md/# B/## Notes[2]", "template": "backlinks"},
    )
    assert [(item["document"], item["fragment"]) for item in back["items"]] == [
        ("a.md", "notes-1")
    ]

    # Explicitly naming a .gitignore'd root auto-opts it in.
    ignored = await call_ok(
        mcp_client,
        "query",
        {"root": "hidden.md", "heading_depth": 0, "select": ".path"},
    )
    assert ignored["items"] == ["hidden.md"]

    # Validation guards.
    with pytest.raises(ToolError):
        await mcp_client.call_tool("query", {"limit": 0})
    with pytest.raises(ToolError):
        await mcp_client.call_tool("query", {"limit": 1001})

    past_end = await call_ok(
        mcp_client, "query", {"root": "a.md", "template": "links", "skip": 50}
    )
    assert past_end == {
        "items": [],
        "truncated": False,
        "next_skip": None,
        "meta": None,
    }

    missing = await call_error_payload(
        mcp_client, "query", {"root": "b.md/# B/## Notess"}
    )
    assert missing["error"] == "ConflictError"
    assert missing["code"] == "missing"
    assert "Notes" in missing["message"]
