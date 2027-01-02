"""Exercise the installed stdio MCP server entry point outside the checkout."""

import asyncio
import os
import stat
from pathlib import Path
from typing import cast

from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from mcp.types import TextResourceContents

from tests.assertions import snapshot_tree
from tests.mcp.helpers import call_ok

EXPECTED_TOOLS = {
    "workspace",
    "query",
    "prepare_edit",
    "apply_edit",
    "undo_edit",
}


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

    skill_uris = {
        "skill://mdrefit/SKILL.md",
        "skill://mdrefit/references/editing.md",
        "skill://mdrefit/references/frontmatter.md",
        "skill://mdrefit/references/generation.md",
        "skill://mdrefit/references/links.md",
        "skill://mdrefit/references/mdrefit-cli.md",
        "skill://mdrefit/references/mdrefit-jq.md",
    }
    assert client.instructions
    assert "skill://mdrefit/SKILL.md" in client.instructions
    assert "skill://mdrefit/references/links.md" in client.instructions
    assert "skill://mdrefit/references/mdrefit-jq.md" in client.instructions
    resources = {str(resource.uri) for resource in await client.list_resources()}
    assert skill_uris <= resources
    for uri in sorted(skill_uris):
        (guide,) = await client.read_resource(uri)
        assert isinstance(guide, TextResourceContents)
        assert guide.text
        if uri.endswith("/mdrefit-jq.md"):
            assert "traverse" in guide.text

    ws = await call_ok(client, "workspace")
    ws_path = ws["workspace"]
    assert isinstance(ws_path, str)
    assert Path(ws_path).resolve() == root.resolve()

    page = await call_ok(
        client,
        "query",
        {"root": "readme.md", "select": "traverse | sections | {kind,title}"},
    )
    items = cast(list[dict[str, object]], page["items"])
    assert any(item["kind"] == "section" and item["title"] == "Child" for item in items)

    report = await call_ok(client, "query", {"select": ".audit.broken[]"})
    meta = cast(dict[str, object], report["meta"])
    assert meta["total"] == 0
    assert cast(int, meta["scanned"]) > 0
    assert meta["skipped"] == []

    links_page = await call_ok(
        client, "query", {"root": "ref.md", "select": "traverse | .resolved_links[]?"}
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
    preview = await call_ok(
        client, "prepare_edit", {"operations": [operation], "select": ".diff"}
    )
    edit_id = preview["edit_id"]
    (diff,) = cast(list[str], preview["items"])
    assert isinstance(edit_id, str)
    assert len(edit_id) == 8
    assert diff_fragment in diff
    assert snapshot_tree(root) == original

    applied = await call_ok(client, "apply_edit", {"edit_id": edit_id})
    assert applied["edit_id"] == edit_id
    assert applied["status"] == "applied"
    assert snapshot_tree(root) == expected, operation
    if os.name == "posix":
        if "readme.md" in expected:
            assert stat.S_IMODE((root / "readme.md").stat().st_mode) == 0o640
        if "copied.md" in expected:
            assert stat.S_IMODE((root / "copied.md").stat().st_mode) == 0o600

    undone = await call_ok(client, "undo_edit", {"edit_id": edit_id})
    assert undone["edit_id"] == edit_id
    assert undone["status"] == "undone"
    assert snapshot_tree(root) == original, operation
    assert [path for path in root.rglob("*") if path.is_dir()] == [root / "docs"]
    if os.name == "posix":
        assert stat.S_IMODE((root / "readme.md").stat().st_mode) == 0o640


def _smoke_cases(
    original: dict[str, bytes],
) -> list[tuple[dict[str, object], dict[str, bytes], str]]:
    return [
        (
            {
                "op": "patch",
                "path": "readme.md/# Top/## Child",
                "patch": "@@\n-Body\n+Patched\n",
            },
            original | {"readme.md": b"# Top\n\n## Child\nPatched\n"},
            "+Patched",
        ),
        (
            {
                "op": "update",
                "paths": ["readme.md/# Top/## Child"],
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
            {"op": "remove", "paths": ["sections.md/# B"]},
            original | {"sections.md": b"# A\n\nbody A\n\n"},
            "-# B",
        ),
        (
            {
                "op": "move",
                "paths": ["docs"],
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
                "paths": ["sections.md/# B"],
                "destination": "copied.md",
            },
            original | {"copied.md": b"# B\n\nbody B\n"},
            "+# B",
        ),
    ]


async def exercise_installed_mcp(
    executable: Path, root: Path, env: dict[str, str]
) -> None:
    """Run all 5 lean MCP tools and 6 edit operations (plus dir rename) against an installed executable."""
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
        args=["mcp", "--workspace-tool", "--skill"],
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
