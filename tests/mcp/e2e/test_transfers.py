"""Move and copy sections, files and directories through MCP."""

from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport
from inline_snapshot import snapshot

from tests.assertions import snapshot_tree
from tests.mcp.helpers import call_ok


async def test_extract_section_previews_both_directions_and_repairs_links(
    mcp_client: Client[FastMCPTransport], atlas_workspace: Path
) -> None:
    before = snapshot_tree(atlas_workspace)
    extract = {
        "op": "move",
        "paths": ["docs/setup.md/# Setup/## Install"],
        "destination": "docs/install.md",
    }
    preview = await call_ok(mcp_client, "prepare_edit", {"operations": [extract]})
    edit_id = preview["edit_id"]
    assert preview["mode"] == "preview"

    extracted = await call_ok(
        mcp_client,
        "query",
        {
            "root": edit_id,
            "select": '.changes[] | select(.path == "docs/install.md") | .trimmed',
        },
    )
    assert extracted["mode"] == "preview"
    assert "docs/install.md" in extracted["items"][0]
    assert snapshot_tree(atlas_workspace) == before

    ref = {"edit_id": edit_id}
    applied = await call_ok(mcp_client, "apply_edit", ref)
    assert applied["status"] == "applied"
    assert (atlas_workspace / "docs" / "install.md").exists()
    assert "docs/install.md" in (atlas_workspace / "README.md").read_text(
        encoding="utf-8"
    )
    broken = await call_ok(mcp_client, "query", {"select": ".audit.broken[]"})
    assert broken["meta"]["scanned"] > 0
    assert broken["meta"]["skipped"] == []
    assert broken["meta"]["total"] == 0

    undo_preview = await call_ok(
        mcp_client,
        "query",
        {"root": edit_id, "select": ".changes[].trimmed"},
    )
    assert undo_preview["mode"] == "undo_preview"
    assert any(
        "-## Install" in diff and "docs/install.md" in diff
        for diff in undo_preview["items"]
    )

    undone = await call_ok(mcp_client, "undo_edit", ref)
    assert undone["status"] == "undone"
    assert snapshot_tree(atlas_workspace) == before


async def test_extract_two_sections_in_one_review(
    mcp_client: Client[FastMCPTransport], atlas_workspace: Path
) -> None:
    before = snapshot_tree(atlas_workspace)
    docs = atlas_workspace / "docs"
    setup = docs / "setup.md"
    original = setup.read_text(encoding="utf-8")
    intro, sections = original.split("## Requirements", 1)
    requirements, install = sections.split("## Install", 1)

    moves = [
        {
            "op": "move",
            "paths": ["docs/setup.md/# Setup/## Requirements"],
            "destination": "docs/reqs.md",
        },
        {
            "op": "move",
            "paths": ["docs/setup.md/# Setup/## Install"],
            "destination": "docs/inst.md",
        },
    ]
    preview = await call_ok(mcp_client, "prepare_edit", {"operations": moves})
    ref = {"edit_id": preview["edit_id"]}

    await call_ok(mcp_client, "apply_edit", ref)
    assert setup.read_text(encoding="utf-8").rstrip("\n") == intro.rstrip("\n")
    assert (docs / "reqs.md").read_text(encoding="utf-8").rstrip("\n") == (
        "## Requirements" + requirements.rstrip("\n")
    )
    assert (docs / "inst.md").read_text(encoding="utf-8") == "## Install" + install

    await call_ok(mcp_client, "undo_edit", ref)
    assert snapshot_tree(atlas_workspace) == before


async def test_renaming_a_directory_repairs_backlinks_until_undo(
    mcp_client: Client[FastMCPTransport], atlas_workspace: Path
) -> None:
    before = snapshot_tree(atlas_workspace)
    rename = {"op": "move", "paths": ["docs"], "destination": "handbook"}
    preview = await call_ok(mcp_client, "prepare_edit", {"operations": [rename]})
    ref = {"edit_id": preview["edit_id"]}

    await call_ok(mcp_client, "apply_edit", ref)
    assert not (atlas_workspace / "docs").exists()
    assert (atlas_workspace / "handbook" / "guide.md").exists()
    assert "handbook/" in (atlas_workspace / "README.md").read_text(encoding="utf-8")
    broken_after = await call_ok(mcp_client, "query", {"select": ".audit.broken[]"})
    assert broken_after["meta"]["scanned"] > 0
    assert broken_after["meta"]["skipped"] == []
    assert broken_after["meta"]["total"] == 0

    await call_ok(mcp_client, "undo_edit", ref)
    assert snapshot_tree(atlas_workspace) == before


async def test_merge_uses_donor_title_and_undo_restores_both_documents(
    mcp_client: Client[FastMCPTransport], atlas_workspace: Path
) -> None:
    donor = atlas_workspace / "donor.md"
    receiver = atlas_workspace / "recv.md"
    donor.write_text("---\ntitle: Donor\n---\n\n# Donor\n\nBody.\n", encoding="utf-8")
    receiver.write_text("---\ntitle: Receiver\n---\n\n# Recv\n", encoding="utf-8")
    before = snapshot_tree(atlas_workspace)

    merge = {"op": "move", "paths": ["donor.md"], "destination": "recv.md"}
    preview = await call_ok(mcp_client, "prepare_edit", {"operations": [merge]})
    ref = {"edit_id": preview["edit_id"]}

    await call_ok(mcp_client, "apply_edit", ref)
    assert not donor.exists()
    merged = receiver.read_text(encoding="utf-8")
    assert merged.startswith("---\ntitle: Donor\n---\n")
    assert "title: Receiver" not in merged
    assert merged.index("# Recv") < merged.index("# Donor")
    assert "Body." in merged

    await call_ok(mcp_client, "undo_edit", ref)
    assert snapshot_tree(atlas_workspace) == before


@pytest.mark.parametrize(
    ("paths", "destination", "expected"),
    [
        pytest.param(
            ["src_dir/guide.md/# Guide/## One"],
            "one.md",
            snapshot(["## One", "First."]),
            id="single",
        ),
        pytest.param(
            ["src_dir/guide.md/# Guide/## One", "src_dir/guide.md/# Guide/## Two"],
            "bundle.md",
            snapshot(["## One", "First.", "## Two", "Second."]),
            id="bundle",
        ),
    ],
)
@pytest.mark.usefixtures("source_guide")
async def test_copy_sections_preserves_levels_without_adding_a_title(
    mcp_client: Client[FastMCPTransport],
    workspace: Path,
    paths: list[str],
    destination: str,
    expected: list[str],
) -> None:
    before = snapshot_tree(workspace)
    copy = {"op": "copy", "paths": paths, "destination": destination}
    preview = await call_ok(mcp_client, "prepare_edit", {"operations": [copy]})
    ref = {"edit_id": preview["edit_id"]}

    await call_ok(mcp_client, "apply_edit", ref)
    content = (workspace / destination).read_text(encoding="utf-8")
    assert content.startswith("## One\n")
    assert [line for line in content.splitlines() if line] == expected

    await call_ok(mcp_client, "undo_edit", ref)
    assert snapshot_tree(workspace) == before


@pytest.mark.usefixtures("source_guide")
async def test_move_without_link_repair_preserves_file_bytes_and_backlinks(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    before = snapshot_tree(workspace)
    move = {
        "op": "move",
        "paths": ["src_dir/guide.md"],
        "destination": "moved/guide.md",
        "repair_links": False,
    }
    preview = await call_ok(
        mcp_client, "prepare_edit", {"operations": [move], "select": ".changes[].diff"}
    )
    (diff,) = preview["items"]
    assert "src_dir/guide.md" in diff
    assert "moved/guide.md" in diff
    assert "index.md" not in diff
    ref = {"edit_id": preview["edit_id"]}

    await call_ok(mcp_client, "apply_edit", ref)
    assert not (workspace / "src_dir/guide.md").exists()
    assert (workspace / "moved/guide.md").read_bytes() == before["src_dir/guide.md"]
    assert before["index.md"].startswith(b"[G](src_dir/guide.md)")
    assert (workspace / "index.md").read_bytes() == before["index.md"]

    await call_ok(mcp_client, "undo_edit", ref)
    assert snapshot_tree(workspace) == before
