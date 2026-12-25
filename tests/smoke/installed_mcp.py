"""Exercise the installed stdio MCP server entry point outside the checkout."""

import asyncio
import os
import stat
from pathlib import Path
from typing import cast

from fastmcp import Client
from fastmcp.client.transports import StdioTransport

EXPECTED_TOOLS = {
    "workspace",
    "query",
    "prepare_edit",
    "apply_edit",
    "undo_edit",
}


def _markdown_files(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*.md"))
    }


async def _call_ok(
    client: Client[StdioTransport],
    name: str,
    arguments: dict[str, object] | None = None,
) -> dict[str, object]:
    result = await client.call_tool(name, arguments or {})
    assert not result.is_error, (name, result)
    assert result.structured_content is not None, (name, result)
    return cast(dict[str, object], result.structured_content)


async def _check_discovery_and_reads(
    client: Client[StdioTransport], root: Path
) -> None:
    tools = {tool.name: tool for tool in await client.list_tools()}
    assert set(tools) == EXPECTED_TOOLS
    for tool in tools.values():
        assert tool.annotations is not None
        assert tool.annotations.open_world_hint is False
        assert tool.output_schema is not None
    query_ann = tools["query"].annotations
    assert query_ann is not None
    assert query_ann.read_only_hint is True

    ws = await _call_ok(client, "workspace")
    ws_path = ws["workspace"]
    assert isinstance(ws_path, str)
    assert Path(ws_path).resolve() == root.resolve()

    page = await _call_ok(client, "query", {"root": "readme.md", "select": "."})
    items = cast(list[dict[str, object]], page["items"])
    assert any(item["kind"] == "section" and item["title"] == "Child" for item in items)

    report = await _call_ok(client, "query", {"template": "broken_links"})
    meta = cast(dict[str, object], report["meta"])
    assert meta["total"] == 0
    assert meta["skipped"] == []

    links_page = await _call_ok(
        client, "query", {"root": "ref.md", "template": "links"}
    )
    links = cast(list[dict[str, object]], links_page["items"])
    assert any(link["target"] == "readme.md#child" for link in links)


async def _round_trip(
    client: Client[StdioTransport],
    root: Path,
    operation: dict[str, object],
    original: dict[str, bytes],
    expected: dict[str, bytes],
    diff_fragment: str,
) -> None:
    preview = await _call_ok(
        client, "prepare_edit", {"operation": operation, "diff": "full"}
    )
    edit_id = preview["edit_id"]
    diff = preview["diff"]
    assert isinstance(edit_id, str)
    assert edit_id
    assert isinstance(diff, str)
    assert diff_fragment in diff
    assert _markdown_files(root) == original

    applied = await _call_ok(client, "apply_edit", {"edit_id": edit_id})
    assert applied["edit_id"] == edit_id
    assert applied["status"] == "applied"
    assert _markdown_files(root) == expected, operation
    if os.name == "posix":
        if "readme.md" in expected:
            assert stat.S_IMODE((root / "readme.md").stat().st_mode) == 0o640
        if "copied.md" in expected:
            assert stat.S_IMODE((root / "copied.md").stat().st_mode) == 0o600

    undone = await _call_ok(client, "undo_edit", {"edit_id": edit_id})
    assert undone["edit_id"] == edit_id
    assert undone["status"] == "undone"
    assert _markdown_files(root) == original, operation
    if os.name == "posix":
        assert stat.S_IMODE((root / "readme.md").stat().st_mode) == 0o640


def _smoke_cases(
    original: dict[str, bytes],
) -> list[tuple[dict[str, object], dict[str, bytes], str]]:
    return [
        (
            {
                "op": "update",
                "target": "readme.md/# Top/## Child",
                "scope": "heading",
                "old": "Child",
                "new": "Renamed",
            },
            original
            | {
                "readme.md": b"# Top\n\n## Renamed\nBody\n",
                "ref.md": b"[doc](readme.md#renamed) [n](docs/note.md)\n",
            },
            "+[doc](readme.md#renamed)",
        ),
        (
            {
                "op": "insert",
                "destination": "sections.md",
                "before": "# B",
                "content": "# X\n\nbody X\n",
            },
            original
            | {"sections.md": b"# A\n\nbody A\n\n# X\n\nbody X\n\n# B\n\nbody B\n"},
            "+# X",
        ),
        (
            {"op": "remove", "target": "sections.md/# B"},
            original | {"sections.md": b"# A\n\nbody A\n\n"},
            "-# B",
        ),
        (
            {
                "op": "move",
                "items": [
                    {"source": "readme.md", "destination": "guide.md"},
                    {"source": "ref.md", "destination": "index.md"},
                ],
            },
            {
                "guide.md": original["readme.md"],
                "index.md": b"[doc](guide.md#child) [n](docs/note.md)\n",
                "sections.md": original["sections.md"],
                "docs/note.md": original["docs/note.md"],
            },
            "+[doc](guide.md#child)",
        ),
        (
            {
                "op": "move",
                "source": "docs",
                "destination": "guides",
            },
            {
                "readme.md": original["readme.md"],
                "sections.md": original["sections.md"],
                "ref.md": b"[doc](readme.md#child) [n](guides/note.md)\n",
                "guides/note.md": original["docs/note.md"],
            },
            "+[doc](readme.md#child) [n](guides/note.md)",
        ),
        (
            {
                "op": "copy",
                "source": "sections.md/# B",
                "destination": "copied.md",
            },
            original | {"copied.md": b"# B\n\nbody B\n"},
            "+# B",
        ),
    ]


async def exercise_installed_mcp(
    executable: Path, root: Path, env: dict[str, str]
) -> None:
    """Run all 5 lean MCP tools and 5 edit operations (plus dir rename) against an installed executable."""
    original = {
        "readme.md": b"# Top\n\n## Child\nBody\n",
        "sections.md": b"# A\n\nbody A\n\n# B\n\nbody B\n",
        "ref.md": b"[doc](readme.md#child) [n](docs/note.md)\n",
        "docs/note.md": b"# Note\n",
    }
    (root / "docs").mkdir(exist_ok=True)
    for name, content in original.items():
        (root / name).write_bytes(content)
    if os.name == "posix":
        (root / "readme.md").chmod(0o640)

    transport = StdioTransport(
        command=str(executable),
        args=["mcp"],
        env=env,
        cwd=str(root),
        keep_alive=False,
    )
    previous_mask = os.umask(0o077) if os.name == "posix" else None
    try:
        async with (
            asyncio.timeout(90),
            Client(transport, timeout=15, init_timeout=60) as client,
        ):
            await _check_discovery_and_reads(client, root)
            for operation, expected, fragment in _smoke_cases(original):
                await _round_trip(client, root, operation, original, expected, fragment)
    finally:
        if previous_mask is not None:
            os.umask(previous_mask)
