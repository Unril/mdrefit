"""Read a workspace through MCP, from directory summaries to paginated link audits."""

from pathlib import Path

import pytest
from dirty_equals import IsPartialDict
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport
from inline_snapshot import Is, snapshot

from tests.mcp.helpers import call_error_payload, call_ok


@pytest.mark.usefixtures("atlas_workspace")
async def test_query_description_shows_how_to_collect_frontmatter(
    mcp_client: Client[FastMCPTransport],
) -> None:
    query = next(tool for tool in await mcp_client.list_tools() if tool.name == "query")
    selector = (
        "traverse_fs | documents | select(.frontmatter != null) | {path, frontmatter}"
    )
    assert selector in (query.description or "")
    page = await call_ok(mcp_client, "query", {"select": selector})
    assert page["next_skip"] is None
    assert {item["path"]: item["frontmatter"]["status"] for item in page["items"]} == {
        "docs/operations.md": "reviewed",
        "docs/reference/configuration.md": "stable",
    }


@pytest.mark.parametrize(
    ("tool", "request_args"),
    [
        pytest.param("query", {"root": "large.md"}, id="query"),
        pytest.param(
            "prepare_edit",
            {
                "operations": [
                    {"op": "move", "paths": ["large.md"], "destination": "new.md"}
                ],
                "select": ".changes[].after",
            },
            id="prepare",
        ),
    ],
)
async def test_oversized_result_preserves_workspace_and_returns_any_saved_id(
    mcp_client: Client[FastMCPTransport],
    workspace: Path,
    tool: str,
    request_args: dict[str, object],
) -> None:
    source = workspace / "large.md"
    source.write_bytes(b"x" * (32 * 1024))

    error = await call_error_payload(mcp_client, tool, request_args)
    assert error["code"] == "INVALID_QUERY"
    assert "32 KiB" in error["message"]

    if tool == "prepare_edit":
        review = await call_ok(
            mcp_client, "query", {"root": "-1", "select": ".changes[].path"}
        )
        assert review["edit_id"] in error["message"]
        assert review["items"] == ["new.md"]
    else:
        missing = await call_error_payload(mcp_client, "query", {"root": "-1"})
        assert missing["code"] == "EDIT_EXPIRED"
    assert source.exists()
    assert not (workspace / "new.md").exists()


async def test_read_document_preserves_bom_and_line_endings(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    text = "\ufeff# Heading\r\n\r\nBody without final newline"
    (workspace / "guide.md").write_bytes(text.encode())
    page = await call_ok(mcp_client, "query", {"root": "guide.md"})
    assert page["items"] == [text]


async def test_directory_lists_only_immediate_children(
    mcp_client: Client[FastMCPTransport], atlas_workspace: Path
) -> None:
    summary_page = await call_ok(
        mcp_client,
        "query",
        {"root": "docs", "limit": 3},
    )
    assert summary_page == snapshot(
        {
            "items": [
                {"path": "docs/archive", "kind": "directory"},
                {"path": "docs/concepts", "kind": "directory"},
                {
                    "path": "docs/guide.md",
                    "kind": "document",
                    "n_bytes": Is((atlas_workspace / "docs/guide.md").stat().st_size),
                },
            ],
            "truncated": True,
            "next_skip": 3,
            "meta": None,
        }
    )


@pytest.mark.usefixtures("atlas_workspace")
async def test_document_paths_resume_at_the_returned_cursor(
    mcp_client: Client[FastMCPTransport],
) -> None:
    query: dict[str, object] = {
        "root": "docs",
        "select": "traverse_fs | documents | .path",
        "limit": 3,
    }
    first_page = await call_ok(mcp_client, "query", query)
    assert first_page == snapshot(
        {
            "items": [
                "docs/archive/old-guide.md",
                "docs/concepts/index.md",
                "docs/concepts/notes.md",
            ],
            "truncated": True,
            "next_skip": 3,
            "meta": None,
        }
    )

    second_page = await call_ok(
        mcp_client, "query", {**query, "skip": first_page["next_skip"]}
    )
    assert second_page == snapshot(
        {
            "items": ["docs/concepts/projects.md", "docs/guide.md", "docs/index.md"],
            "truncated": True,
            "next_skip": 6,
            "meta": None,
        }
    )


@pytest.mark.usefixtures("atlas_workspace")
async def test_setup_headings_resume_at_the_next_projected_record(
    mcp_client: Client[FastMCPTransport],
) -> None:
    query: dict[str, object] = {
        "root": "docs/setup.md",
        "select": "traverse | sections | select(.level == 2) | {path, line}",
        "limit": 1,
    }
    first = await call_ok(mcp_client, "query", query)
    assert first == snapshot(
        {
            "items": [{"path": "docs/setup.md/# Setup/## Requirements", "line": 5}],
            "truncated": True,
            "next_skip": 1,
            "meta": None,
        }
    )

    last = await call_ok(mcp_client, "query", {**query, "skip": first["next_skip"]})
    assert last == snapshot(
        {
            "items": [{"path": "docs/setup.md/# Setup/## Install", "line": 28}],
            "truncated": False,
            "next_skip": None,
            "meta": None,
        }
    )


@pytest.mark.usefixtures("atlas_workspace")
async def test_whole_nodes_return_identity_and_explicit_projections_keep_values(
    mcp_client: Client[FastMCPTransport],
) -> None:
    full = await call_ok(
        mcp_client,
        "query",
        {
            "root": "docs/setup.md",
            "select": "., describe, {document, suffix, content, children, end_line, title: .children[0].title}",
        },
    )
    record, description, projection = full["items"]
    assert record == {"path": "docs/setup.md", "kind": "document"}
    assert description == IsPartialDict(record)
    assert description["fields"] == IsPartialDict(
        content="string",
        line="integer",
        depth="integer",
        stem="string",
        n_bytes="integer",
        backlinks="link[]",
    )
    assert projection["content"].startswith("# Setup\n")
    assert projection["children"] == [
        {"path": "docs/setup.md/# Setup", "kind": "section"}
    ]
    assert projection["end_line"] == 34
    assert projection == IsPartialDict(
        document="docs/setup.md", suffix=".md", title="Setup"
    )


@pytest.mark.usefixtures("atlas_workspace")
async def test_select_can_search_section_bodies(
    mcp_client: Client[FastMCPTransport],
) -> None:
    section_filter = (
        'traverse | sections | select((.body // "") | contains("uv sync")) | .path'
    )
    matches = await call_ok(
        mcp_client, "query", {"root": "docs", "select": section_filter}
    )
    assert matches["items"] == ["docs/setup.md/# Setup/## Install"]


@pytest.fixture
def linked_documents(workspace: Path) -> None:
    """One source links to missing files, an image and the second Notes heading."""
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


async def test_links_query_reports_the_unreadable_document(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    (workspace / "bad.md").write_bytes(b"\xff\xfe")
    error = await call_error_payload(
        mcp_client, "query", {"root": "bad.md", "select": ".links[]"}
    )
    assert error["code"] == "DECODE_ERROR"
    assert error["message"].count("bad.md") == 1
    assert "UTF-8 decode error at byte 0: invalid start byte." in error["message"]


@pytest.mark.usefixtures("linked_documents")
async def test_broken_link_pages_share_the_same_scan_diagnostics(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    (workspace / "bad.md").write_bytes(b"\xff\xfe")
    query: dict[str, object] = {"select": ".audit.broken[]", "limit": 2}

    first = await call_ok(mcp_client, "query", {**query, "skip": 0})
    first_targets = [row["target"] for row in first["items"]]
    assert {**first, "items": first_targets} == snapshot(
        {
            "items": ["missing-1.md", "missing-2.md"],
            "truncated": True,
            "next_skip": 2,
            "meta": {
                "scanned": 2,
                "total": 3,
                "excluded": ["hidden.md"],
                "skipped": [
                    "bad.md: DECODE_ERROR: UTF-8 decode error at byte 0: invalid start byte."
                ],
            },
        }
    )

    last = await call_ok(mcp_client, "query", {**query, "skip": first["next_skip"]})
    last_targets = [row["target"] for row in last["items"]]
    assert {**last, "items": last_targets} == snapshot(
        {
            "items": ["missing-3.md"],
            "truncated": False,
            "next_skip": None,
            "meta": Is(first["meta"]),
        }
    )


@pytest.mark.parametrize(
    ("query", "items"),
    [
        pytest.param(
            {
                "root": "a.md",
                "select": 'traverse | .resolved_links[]? | select(.status == "external") | .target',
            },
            snapshot(["https://example.com"]),
            id="external-link",
        ),
        pytest.param(
            {
                "root": "a.md",
                "select": 'traverse | .links[]? | select(.kind == "image") | .target',
            },
            snapshot(["assets/pic.png"]),
            id="image",
        ),
        pytest.param(
            {"root": "a.md", "select": "{path,frontmatter}"},
            snapshot(
                [{"path": "a.md", "frontmatter": {"title": "Alpha", "status": "draft"}}]
            ),
            id="frontmatter",
        ),
        pytest.param(
            {"root": "hidden.md", "select": ".path"},
            snapshot(["hidden.md"]),
            id="explicit-ignored-root",
        ),
    ],
)
@pytest.mark.usefixtures("linked_documents")
async def test_single_page_has_no_continuation(
    mcp_client: Client[FastMCPTransport],
    query: dict[str, object],
    items: list[object],
) -> None:
    page = await call_ok(mcp_client, "query", query)
    assert page == {"items": items, "truncated": False, "next_skip": None, "meta": None}


@pytest.mark.usefixtures("linked_documents")
async def test_backlinks_to_second_same_named_heading(
    mcp_client: Client[FastMCPTransport],
) -> None:
    page = await call_ok(
        mcp_client,
        "query",
        {"root": "b.md/# B/## Notes[2]", "select": ".backlinks[]"},
    )
    assert [
        (item["source"], item["document"], item["fragment"]) for item in page["items"]
    ] == [("a.md/# A", "a.md", "notes-1")]


@pytest.mark.usefixtures("linked_documents")
async def test_query_past_last_link_returns_empty_page(
    mcp_client: Client[FastMCPTransport],
) -> None:
    past_end = await call_ok(
        mcp_client,
        "query",
        {"root": "a.md", "select": "traverse | .links[]?", "skip": 50},
    )
    assert past_end == snapshot(
        {
            "items": [],
            "truncated": False,
            "next_skip": None,
            "meta": None,
        }
    )


@pytest.mark.usefixtures("linked_documents")
async def test_missing_heading_suggests_nearby_name(
    mcp_client: Client[FastMCPTransport],
) -> None:
    missing = await call_error_payload(
        mcp_client, "query", {"root": "b.md/# B/## Notess"}
    )
    assert missing["error"] == "ConflictError"
    assert missing["code"] == "missing"
    assert "Notes" in missing["message"]
