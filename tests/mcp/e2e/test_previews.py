"""MCP preview filtering, warnings and pagination."""

from pathlib import Path

from dirty_equals import IsStr
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport
from inline_snapshot import snapshot

from tests.mcp.helpers import call_ok


async def test_skipped_paths_are_reported_once_and_never_replayed(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    existing = workspace / "a.md"
    missing = workspace / "missing.md"
    existing.write_bytes(b"# A\n")

    remove = {"op": "remove", "paths": ["missing.md", "a.md", "a.md"]}
    mixed = await call_ok(mcp_client, "prepare_edit", {"operations": [remove]})
    assert mixed == snapshot(
        {
            "edit_id": IsStr(regex=r"[0-9a-f]{8}"),
            "mode": "preview",
            "items": [
                {
                    "path": "a.md",
                    "action": "delete",
                    "derived": False,
                    "added": 0,
                    "removed": 1,
                }
            ],
            "truncated": False,
            "next_skip": None,
            "meta": None,
            "warnings": ["missing.md (noop)", "a.md (noop)"],
            "stats": {"modified": 0, "added": 0, "deleted": 1, "moved": 0},
            "replacements": None,
            "diff_stats": "+0 -1",
        }
    )

    noop = await call_ok(
        mcp_client,
        "prepare_edit",
        {"operations": [{"op": "remove", "paths": ["missing.md"]}]},
    )
    assert noop == snapshot({"status": "noop", "warnings": ["missing.md (noop)"]})

    # The skipped path has appeared since preparation. Applying must leave it alone.
    missing.write_bytes(b"Later.\n")
    newest = await call_ok(mcp_client, "query", {"root": "-1"})
    assert newest == snapshot(
        {
            "edit_id": mixed["edit_id"],
            "mode": "preview",
            "warnings": [],
            "items": mixed["items"],
            "truncated": False,
            "next_skip": None,
            "meta": None,
        }
    )

    ref = {"edit_id": mixed["edit_id"]}
    await call_ok(mcp_client, "apply_edit", ref)
    assert not existing.exists()
    assert missing.read_bytes() == b"Later.\n"

    await call_ok(mcp_client, "undo_edit", ref)
    assert existing.read_bytes() == b"# A\n"
    assert missing.read_bytes() == b"Later.\n"


async def test_empty_directory_copy_and_restoration_appear_in_previews(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    (workspace / "empty").mkdir()

    copy = {"op": "copy", "paths": ["empty"], "destination": "backup"}
    copied = await call_ok(mcp_client, "prepare_edit", {"operations": [copy]})
    assert copied["items"][0]["path"] == "backup/"
    assert not (workspace / "backup").exists()

    remove = {"op": "remove", "paths": ["empty"]}
    removal = await call_ok(mcp_client, "prepare_edit", {"operations": [remove]})
    ref = {"edit_id": removal["edit_id"]}
    await call_ok(mcp_client, "apply_edit", ref)
    assert not (workspace / "empty").exists()

    inverse = await call_ok(mcp_client, "query", {"root": ref["edit_id"]})
    assert inverse["items"][0]["path"] == "empty/"

    await call_ok(mcp_client, "undo_edit", ref)
    assert (workspace / "empty").is_dir()


async def test_filtered_copy_counts_an_empty_sibling_once(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    (workspace / "src" / "empty").mkdir(parents=True)
    (workspace / "src" / "guide.md").write_bytes(b"# Guide\n")

    copy = {"op": "copy", "paths": ["src"], "destination": "backup"}
    preview = await call_ok(mcp_client, "prepare_edit", {"operations": [copy]})
    assert preview["stats"] == snapshot(
        {"moved": 0, "modified": 0, "deleted": 0, "added": 1}
    )

    result = await call_ok(
        mcp_client,
        "query",
        {
            "root": "-1",
            "select": '.changes[] | select(.path == "backup/guide.md") | {path,action,added}',
        },
    )
    assert result == snapshot(
        {
            "edit_id": preview["edit_id"],
            "mode": "preview",
            "items": [
                {
                    "path": "backup/guide.md",
                    "action": "add",
                    "added": 1,
                }
            ],
            "truncated": False,
            "next_skip": None,
            "meta": None,
            "warnings": ["Applying this edit changes 2 entries."],
        }
    )


async def test_filtered_move_warns_about_hidden_link_repairs_in_both_directions(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    (workspace / "old.md").write_bytes(b"# Guide\n")
    index = workspace / "index.md"
    index.write_bytes(b"[Read](old.md)\n")

    move = {"op": "move", "paths": ["old.md"], "destination": "new.md"}
    preview = await call_ok(mcp_client, "prepare_edit", {"operations": [move]})
    assert preview["stats"] == snapshot(
        {"moved": 1, "modified": 1, "deleted": 0, "added": 0}
    )

    projected = await call_ok(
        mcp_client, "query", {"root": "-1/.", "select": ".children[].path"}
    )
    assert sorted(projected["items"]) == ["index.md", "new.md"]
    assert not (workspace / "new.md").exists()

    moves = '.changes[] | select(.action == "move") | {path,old_path,action,derived,added,removed}'
    forward = await call_ok(mcp_client, "query", {"root": "-1", "select": moves})
    assert forward == snapshot(
        {
            "edit_id": preview["edit_id"],
            "mode": "preview",
            "items": [
                {
                    "path": "new.md",
                    "old_path": "old.md",
                    "action": "move",
                    "derived": False,
                    "added": 0,
                    "removed": 0,
                }
            ],
            "truncated": False,
            "next_skip": None,
            "meta": None,
            "warnings": ["Applying this edit changes 2 files."],
        }
    )

    repairs = await call_ok(
        mcp_client,
        "query",
        {"root": "-1", "select": ".changes[] | select(.derived) | .path"},
    )
    assert repairs["items"] == ["index.md"]
    assert repairs["warnings"] == ["Applying this edit changes 2 files."]

    ref = {"edit_id": preview["edit_id"]}
    await call_ok(mcp_client, "apply_edit", ref)
    assert index.read_bytes() == b"[Read](new.md)\n"

    inverse = await call_ok(
        mcp_client, "query", {"root": ref["edit_id"], "select": moves}
    )
    assert inverse == snapshot(
        {
            "edit_id": preview["edit_id"],
            "mode": "undo_preview",
            "items": [
                {
                    "path": "old.md",
                    "old_path": "new.md",
                    "action": "move",
                    "derived": False,
                    "added": 0,
                    "removed": 0,
                }
            ],
            "truncated": False,
            "next_skip": None,
            "meta": None,
            "warnings": ["Undoing this edit changes 2 files."],
        }
    )

    await call_ok(mcp_client, "undo_edit", ref)
    assert index.read_bytes() == b"[Read](old.md)\n"


async def test_bulk_preview_includes_the_last_query_page(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """Collect both pages of a 101-document selection before preparing one edit."""
    documents = [f"guide-{index:03}.md" for index in range(101)]
    for path in documents:
        (workspace / path).write_text("Legacy text.\n", encoding="utf-8")

    query: dict[str, object] = {
        "heading_depth": 0,
        "select": "walk_nodes | documents | .path",
    }
    first = await call_ok(mcp_client, "query", query)
    assert first["truncated"] is True
    assert first["next_skip"] == 100

    second = await call_ok(mcp_client, "query", {**query, "skip": first["next_skip"]})
    assert second["truncated"] is False
    assert second["next_skip"] is None
    (last_path,) = second["items"]
    targets = first["items"] + second["items"]
    assert sorted(targets) == documents

    update = {
        "op": "update",
        "paths": targets,
        "scope": "prose",
        "old": "Legacy",
        "new": "Current",
    }
    preview = await call_ok(mcp_client, "prepare_edit", {"operations": [update]})
    assert preview["stats"]["modified"] == 101
    assert preview["replacements"] == 101
    assert preview["next_skip"] == 100
    assert preview["warnings"] == [
        "Showing 100 of 101 files. Applying this edit changes all 101."
    ]

    projected = await call_ok(
        mcp_client, "query", {"root": preview["edit_id"], "select": "1, 2", "limit": 1}
    )
    assert projected["items"] == [1]
    assert projected["warnings"] == ["Applying this edit changes 101 files."]

    last_page = await call_ok(
        mcp_client,
        "query",
        {"root": preview["edit_id"], "skip": preview["next_skip"]},
    )
    assert [item["path"] for item in last_page["items"]] == [last_path]
    assert last_page["next_skip"] is None
    assert last_page["truncated"] is False
    assert last_page["warnings"] == [
        "Showing 1 of 101 files. Applying this edit changes all 101."
    ]
