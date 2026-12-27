"""Integration tests for the lean 8-parameter MCP query tool and all 4 templates."""

from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport
from fastmcp.exceptions import ToolError

from .helpers import call_error_payload, call_ok


@pytest.mark.usefixtures("atlas_workspace")
async def test_mcp_query_summary_and_lazy_pagination(
    mcp_client: Client[FastMCPTransport],
) -> None:
    """query returns compact summaries by default and paginates lazily with next_skip."""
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


@pytest.mark.usefixtures("atlas_workspace")
async def test_mcp_query_full_record_omits_inapplicable_fields(
    mcp_client: Client[FastMCPTransport],
) -> None:
    """select='.' returns non-null document node fields at heading_depth=0."""
    full = await call_ok(
        mcp_client,
        "query",
        {"root": "docs/setup.md", "heading_depth": 0, "select": "."},
    )
    rec = full["items"][0]
    assert set(rec) == {
        "path",
        "kind",
        "name",
        "parent",
        "fs_depth",
        "heading_depth",
        "stem",
        "suffix",
        "size",
        "document",
        "line",
        "end_line",
        "body",
        "content",
        "links",
    }
    assert rec["content"].startswith("# Setup\n")
    assert rec["end_line"] == 34
    assert rec["path"] == "docs/setup.md"
    assert rec["document"] == "docs/setup.md"
    assert rec["suffix"] == ".md"
    assert rec["kind"] == "document"


@pytest.mark.usefixtures("atlas_workspace")
async def test_mcp_query_auto_loads_section_body_for_select(
    mcp_client: Client[FastMCPTransport],
) -> None:
    """Referencing .body in select auto-loads section body text."""
    needle = await call_ok(
        mcp_client,
        "query",
        {
            "root": "docs",
            "select": 'select(.kind == "section" and ((.body // "") | contains("uv sync"))) | .path',
        },
    )
    assert needle["items"] == ["docs/setup.md/# Setup/## Install"]


def _seed_query_template_workspace(
    workspace: Path, *, include_bad: bool = False
) -> None:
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
    (workspace / "assets").mkdir()
    (workspace / "assets" / "pic.png").write_bytes(b"\x89PNG\xff")
    if include_bad:
        (workspace / "bad.md").write_bytes(b"\xff\xfe")


async def test_mcp_query_broken_links_paginates_with_meta(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """broken_links auto-enables meta, reports skipped/excluded, and paginates."""
    _seed_query_template_workspace(workspace, include_bad=True)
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


async def test_mcp_query_links_frontmatter_and_backlinks_templates(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """links, frontmatter, backlinks, and explicit ignored roots work without fixture mutation."""
    _seed_query_template_workspace(workspace, include_bad=False)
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

    fm = await call_ok(mcp_client, "query", {"root": "a.md", "template": "frontmatter"})
    assert fm["items"] == [
        {"path": "a.md", "frontmatter": {"title": "Alpha", "status": "draft"}}
    ]

    back = await call_ok(
        mcp_client,
        "query",
        {"root": "b.md/# B/## Notes[2]", "template": "backlinks"},
    )
    assert [(item["document"], item["fragment"]) for item in back["items"]] == [
        ("a.md", "notes-1")
    ]

    ignored = await call_ok(
        mcp_client,
        "query",
        {"root": "hidden.md", "heading_depth": 0, "select": ".path"},
    )
    assert ignored["items"] == ["hidden.md"]


async def test_mcp_query_validation_guards_and_past_end(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """limit bounds, past-end pagination, and missing-root suggestions fail/return cleanly."""
    _seed_query_template_workspace(workspace, include_bad=False)
    with pytest.raises(ToolError, match=r"limit"):
        await mcp_client.call_tool("query", {"limit": 0})
    with pytest.raises(ToolError, match=r"limit"):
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
