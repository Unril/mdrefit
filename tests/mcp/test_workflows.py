"""End-to-end integration workflows across all 5 lean MCP edit operations and restarts."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport

from tests.assertions import snapshot_tree

from .helpers import call_ok, tx_exists


def _seed_src_dir(workspace: Path) -> Path:
    (workspace / "src_dir").mkdir()
    doc = workspace / "src_dir" / "guide.md"
    doc.write_text(
        "---\ntitle: Guide\n---\n\n# Guide\n\nSee [A](other.md) and foo bar foo.\n\n"
        "## One\n\nFirst.\n\n## Two\n\nSecond.\n",
        encoding="utf-8",
    )
    (workspace / "src_dir" / "other.md").write_text("# Other\n", encoding="utf-8")
    (workspace / "index.md").write_text("[G](src_dir/guide.md)\n", encoding="utf-8")
    return doc


async def test_empty_directory_copy_and_restoration_appear_in_previews(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    (workspace / "empty").mkdir()
    copied = await call_ok(
        mcp_client,
        "prepare_edit",
        {"operation": {"op": "copy", "source": "empty", "destination": "backup"}},
    )
    assert copied["summary"] == "backup/ (new dir)"
    assert not (workspace / "backup").exists()
    removal = await call_ok(
        mcp_client, "prepare_edit", {"operation": {"op": "remove", "target": "empty"}}
    )
    ref = {"edit_id": removal["edit_id"]}
    await call_ok(mcp_client, "apply_edit", ref)
    inverse = await call_ok(mcp_client, "prepare_edit", {**ref, "files": ["empty"]})
    assert inverse["summary"] == "empty/ (new dir)"
    await call_ok(mcp_client, "undo_edit", ref)
    assert (workspace / "empty").is_dir()


async def test_filtered_copy_counts_an_empty_sibling_once(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    (workspace / "src" / "empty").mkdir(parents=True)
    (workspace / "src" / "guide.md").write_bytes(b"# Guide\n")
    result = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {"op": "copy", "source": "src", "destination": "backup"},
            "files": ["backup/guide.md"],
        },
    )
    assert result["warnings"] == [
        "Showing 1 of 2 entries. Applying this edit changes all 2."
    ]
    assert result["stats"] == {"moved": 0, "modified": 0, "deleted": 0, "added": 1}
    assert "empty" not in result["summary"]


async def test_filtered_move_warns_about_hidden_link_repairs_in_both_directions(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    (workspace / "old.md").write_bytes(b"# Guide\n")
    index = workspace / "index.md"
    index.write_bytes(b"[Read](old.md)\n")
    preview = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {"op": "move", "source": "old.md", "destination": "new.md"},
            "files": ["old.md"],
        },
    )
    assert preview["warnings"] == [
        "Showing 1 of 2 files. Applying this edit changes all 2."
    ]
    assert preview["stats"] == {"moved": 1, "modified": 1, "deleted": 0, "added": 0}
    assert "index.md" not in preview["diff"]
    ref = {"edit_id": preview["edit_id"]}
    await call_ok(mcp_client, "apply_edit", ref)
    assert index.read_bytes() == b"[Read](new.md)\n"

    inverse = await call_ok(mcp_client, "prepare_edit", {**ref, "files": ["new.md"]})
    assert inverse["warnings"] == [
        "Showing 1 of 2 files. Undoing this edit changes all 2."
    ]
    assert inverse["stats"] == preview["stats"]
    await call_ok(mcp_client, "undo_edit", ref)
    assert index.read_bytes() == b"[Read](old.md)\n"


async def test_mcp_extract_section_repreview_apply_and_undo(
    mcp_client: Client[FastMCPTransport], atlas_workspace: Path
) -> None:
    """Section extraction supports re-preview, link repair, undo_preview, and exact undo."""
    before = snapshot_tree(atlas_workspace)
    preview = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "move",
                "source": "docs/setup.md/# Setup/## Install",
                "destination": "docs/install.md",
            }
        },
    )
    assert preview["mode"] == "preview"
    repreview = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "edit_id": preview["edit_id"],
            "diff": "trimmed",
            "files": ["docs/install.md"],
        },
    )
    assert repreview["mode"] == "preview"
    assert "docs/install.md" in repreview["diff"]

    applied = await call_ok(mcp_client, "apply_edit", {"edit_id": preview["edit_id"]})
    assert applied["status"] == "applied"
    assert (atlas_workspace / "docs" / "install.md").exists()
    assert "docs/install.md" in (atlas_workspace / "README.md").read_text(
        encoding="utf-8"
    )
    broken = await call_ok(mcp_client, "query", {"template": "broken_links"})
    assert broken["meta"]["total"] == 0

    undo_preview = await call_ok(
        mcp_client,
        "prepare_edit",
        {"edit_id": preview["edit_id"], "diff": "trimmed"},
    )
    assert undo_preview["mode"] == "undo_preview"

    undone = await call_ok(mcp_client, "undo_edit", {"edit_id": preview["edit_id"]})
    assert undone["status"] == "undone"
    assert snapshot_tree(atlas_workspace) == before


async def test_mcp_grouped_items_move_and_undo(
    mcp_client: Client[FastMCPTransport], atlas_workspace: Path
) -> None:
    """Grouped move items extract multiple sections and undo cleanly."""
    before = snapshot_tree(atlas_workspace)
    items_preview = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "move",
                "items": [
                    {
                        "source": "docs/setup.md/# Setup/## Requirements",
                        "destination": "docs/reqs.md",
                    },
                    {
                        "source": "docs/setup.md/# Setup/## Install",
                        "destination": "docs/inst.md",
                    },
                ],
            }
        },
    )
    await call_ok(mcp_client, "apply_edit", {"edit_id": items_preview["edit_id"]})
    assert (atlas_workspace / "docs" / "reqs.md").exists()
    assert (atlas_workspace / "docs" / "inst.md").exists()
    await call_ok(mcp_client, "undo_edit", {"edit_id": items_preview["edit_id"]})
    assert snapshot_tree(atlas_workspace) == before


async def test_mcp_directory_rename_repairs_backlinks_and_undoes(
    mcp_client: Client[FastMCPTransport], atlas_workspace: Path
) -> None:
    """Renaming a directory repairs inbound links and restores the snapshot on undo."""
    before = snapshot_tree(atlas_workspace)
    dir_preview = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "move",
                "source": "docs",
                "destination": "handbook",
            }
        },
    )
    await call_ok(mcp_client, "apply_edit", {"edit_id": dir_preview["edit_id"]})
    assert not (atlas_workspace / "docs").exists()
    assert (atlas_workspace / "handbook" / "guide.md").exists()
    assert "handbook/" in (atlas_workspace / "README.md").read_text(encoding="utf-8")
    broken_after = await call_ok(mcp_client, "query", {"template": "broken_links"})
    assert broken_after["meta"]["total"] == 0
    await call_ok(mcp_client, "undo_edit", {"edit_id": dir_preview["edit_id"]})
    assert snapshot_tree(atlas_workspace) == before


async def test_mcp_move_drop_donor_frontmatter_and_undo(
    mcp_client: Client[FastMCPTransport], atlas_workspace: Path
) -> None:
    """drop_donor_frontmatter strips donor metadata on merge and restores it on undo."""
    donor = atlas_workspace / "donor.md"
    recv = atlas_workspace / "recv.md"
    donor.write_text("---\ntitle: Donor\n---\n\n# Donor\n\nBody.\n", encoding="utf-8")
    recv.write_text("# Recv\n", encoding="utf-8")
    before = snapshot_tree(atlas_workspace)

    merge_preview = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "move",
                "source": "donor.md",
                "destination": "recv.md",
                "drop_donor_frontmatter": True,
            }
        },
    )
    await call_ok(mcp_client, "apply_edit", {"edit_id": merge_preview["edit_id"]})
    assert not donor.exists()
    merged = recv.read_text(encoding="utf-8")
    assert "title: Donor" not in merged
    assert "# Donor" in merged
    assert "Body." in merged
    await call_ok(mcp_client, "undo_edit", {"edit_id": merge_preview["edit_id"]})
    assert snapshot_tree(atlas_workspace) == before


async def test_mcp_copy_section_and_multi_section_wrapper_and_undo(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """Single copy promotes to H1; copying 2 sections creates a # <stem> wrapper."""
    _seed_src_dir(workspace)
    before = snapshot_tree(workspace)

    copy_p = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "copy",
                "source": "src_dir/guide.md/# Guide/## One",
                "destination": "one.md",
            }
        },
    )
    await call_ok(mcp_client, "apply_edit", {"edit_id": copy_p["edit_id"]})
    assert (workspace / "one.md").read_text(encoding="utf-8").startswith("# One\n")
    await call_ok(mcp_client, "undo_edit", {"edit_id": copy_p["edit_id"]})
    assert snapshot_tree(workspace) == before

    wrap_p = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "copy",
                "source": [
                    "src_dir/guide.md/# Guide/## One",
                    "src_dir/guide.md/# Guide/## Two",
                ],
                "destination": "bundle.md",
            }
        },
    )
    await call_ok(mcp_client, "apply_edit", {"edit_id": wrap_p["edit_id"]})
    bundle_text = (workspace / "bundle.md").read_text(encoding="utf-8")
    assert bundle_text.startswith("# bundle\n")
    assert "## One" in bundle_text
    assert "## Two" in bundle_text
    await call_ok(mcp_client, "undo_edit", {"edit_id": wrap_p["edit_id"]})
    assert snapshot_tree(workspace) == before


async def test_mcp_insert_and_update_frontmatter_and_whole_body(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """Insert frontmatter, update its field, and replace a whole section body with old omitted."""
    guide = workspace / "guide.md"
    guide.write_text(
        "# Guide\n\nIntro line.\n\n## Alpha\n\nOld alpha.\n\n### Leaf\n\nLeaf body.\n",
        encoding="utf-8",
    )

    fm_p = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "insert",
                "destination": "guide.md/@frontmatter.yaml",
                "content": "title: Guide\nstatus: active\n",
            }
        },
    )
    await call_ok(mcp_client, "apply_edit", {"edit_id": fm_p["edit_id"]})
    assert guide.read_text(encoding="utf-8").startswith("---\ntitle: Guide\n")

    fm_upd = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "update",
                "target": "guide.md/@frontmatter.yaml",
                "scope": "body",
                "old": "active",
                "new": "published",
            }
        },
    )
    await call_ok(mcp_client, "apply_edit", {"edit_id": fm_upd["edit_id"]})
    fm_text = guide.read_text(encoding="utf-8")
    assert "status: published" in fm_text
    assert "status: active" not in fm_text

    whole_p = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "update",
                "target": "guide.md/# Guide/## Alpha",
                "scope": "body",
                "new": "\nReplaced alpha.\n\n",
            }
        },
    )
    await call_ok(mcp_client, "apply_edit", {"edit_id": whole_p["edit_id"]})
    whole_text = guide.read_text(encoding="utf-8")
    assert "Replaced alpha." in whole_text
    assert "Old alpha." not in whole_text
    assert "### Leaf" in whole_text


async def test_mcp_insert_full_doc_and_before_anchor_and_undo(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """Full-doc insert+remove+undo and before-anchor section insertion round-trip cleanly."""
    doc = _seed_src_dir(workspace)
    before = snapshot_tree(workspace)

    ins_p = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "insert",
                "destination": "src_dir/guide.md/# Guide",
                "before": "## One",
                "content": "## Zero\n\nPrepended.\n",
            }
        },
    )
    await call_ok(mcp_client, "apply_edit", {"edit_id": ins_p["edit_id"]})
    text_after = doc.read_text(encoding="utf-8")
    assert text_after.index("## Zero") < text_after.index("## One")
    await call_ok(mcp_client, "undo_edit", {"edit_id": ins_p["edit_id"]})
    assert snapshot_tree(workspace) == before

    ins_doc = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "insert",
                "destination": "note.md",
                "content": "---\ntitle: Note\n---\n\n# Note\n\nHi.\n",
            }
        },
    )
    await call_ok(mcp_client, "apply_edit", {"edit_id": ins_doc["edit_id"]})
    note = workspace / "note.md"
    note_bytes = note.read_bytes()
    rem_p = await call_ok(
        mcp_client,
        "prepare_edit",
        {"operation": {"op": "remove", "target": "note.md"}},
    )
    await call_ok(mcp_client, "apply_edit", {"edit_id": rem_p["edit_id"]})
    assert not note.exists()
    await call_ok(mcp_client, "undo_edit", {"edit_id": rem_p["edit_id"]})
    assert note.read_bytes() == note_bytes


async def test_mcp_bulk_preview_includes_the_last_query_page(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """Collect both pages of a 101-document selection before preparing one edit."""
    documents = [f"guide-{index:03}.md" for index in range(101)]
    for path in documents:
        (workspace / path).write_text("Legacy text.\n", encoding="utf-8")

    query: dict[str, object] = {
        "heading_depth": 0,
        "select": 'select(.kind == "document") | .path',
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

    preview = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "update",
                "target": targets,
                "scope": "prose",
                "old": "Legacy",
                "new": "Current",
            }
        },
    )
    assert preview["stats"]["modified"] == 101
    assert preview["replacements"] == 101
    assert preview["summary"].count(last_path) == 1


async def test_mcp_update_prose_heading_and_file_link_and_undo(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """Multi-match prose, heading rename, and file_link updates apply and undo cleanly."""
    doc = _seed_src_dir(workspace)
    before = snapshot_tree(workspace)

    multi_p = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "update",
                "target": "src_dir/guide.md",
                "scope": "prose",
                "old": "foo",
                "new": "baz",
            }
        },
    )
    assert multi_p["replacements"] == 2
    await call_ok(mcp_client, "apply_edit", {"edit_id": multi_p["edit_id"]})
    assert "baz bar baz." in doc.read_text(encoding="utf-8")
    await call_ok(mcp_client, "undo_edit", {"edit_id": multi_p["edit_id"]})
    assert snapshot_tree(workspace) == before

    hdr_p = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "update",
                "target": "src_dir/guide.md/# Guide/## One",
                "scope": "heading",
                "new": "First Section",
            }
        },
    )
    await call_ok(mcp_client, "apply_edit", {"edit_id": hdr_p["edit_id"]})
    hdr_text = doc.read_text(encoding="utf-8")
    assert "## First Section" in hdr_text
    assert "## One" not in hdr_text
    await call_ok(mcp_client, "undo_edit", {"edit_id": hdr_p["edit_id"]})
    assert snapshot_tree(workspace) == before

    link_p = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "update",
                "target": "src_dir/guide.md",
                "scope": "file_link",
                "old": "src_dir/other.md",
                "new": "src_dir/target.md",
            }
        },
    )
    await call_ok(mcp_client, "apply_edit", {"edit_id": link_p["edit_id"]})
    link_text = doc.read_text(encoding="utf-8")
    assert "[A](target.md)" in link_text
    assert "[A](other.md)" not in link_text
    await call_ok(mcp_client, "undo_edit", {"edit_id": link_p["edit_id"]})
    assert snapshot_tree(workspace) == before


async def test_mcp_move_repair_links_false_leaves_backlinks_and_undoes(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """move with repair_links=False leaves inbound links untouched and undoes cleanly."""
    _seed_src_dir(workspace)
    before = snapshot_tree(workspace)
    move_norep = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "move",
                "source": "src_dir/guide.md",
                "destination": "moved/guide.md",
                "repair_links": False,
            },
            "diff": "full",
        },
    )
    await call_ok(mcp_client, "apply_edit", {"edit_id": move_norep["edit_id"]})
    assert "[G](src_dir/guide.md)" in (workspace / "index.md").read_text(
        encoding="utf-8"
    )
    await call_ok(mcp_client, "undo_edit", {"edit_id": move_norep["edit_id"]})
    assert snapshot_tree(workspace) == before


async def test_mcp_cross_restart_sqlite_persistence(
    open_client: Callable[[], AbstractAsyncContextManager[Client[FastMCPTransport]]],
    atlas_workspace: Path,
) -> None:
    """Preview in client 1, apply in client 2, and undo in client 3 via global SQLite state.db."""
    before = snapshot_tree(atlas_workspace)

    async with open_client() as client1:
        preview = await call_ok(
            client1,
            "prepare_edit",
            {
                "operation": {
                    "op": "update",
                    "target": "docs/guide.md/# Guide/## First steps",
                    "scope": "body",
                    "old": "Complete",
                    "new": "Finish",
                }
            },
        )
    edit_id = preview["edit_id"]
    assert not (atlas_workspace / ".mdrefit").exists()
    assert tx_exists(edit_id)

    async with open_client() as client2:
        applied = await call_ok(client2, "apply_edit", {"edit_id": edit_id})
    assert applied["status"] == "applied"
    assert "Finish [Setup]" in (atlas_workspace / "docs" / "guide.md").read_text(
        encoding="utf-8"
    )
    assert tx_exists(edit_id)

    async with open_client() as client3:
        undone = await call_ok(client3, "undo_edit", {"edit_id": edit_id})
    assert undone["status"] == "undone"
    assert snapshot_tree(atlas_workspace) == before
    assert not tx_exists(edit_id)


@pytest.mark.parametrize(
    "target",
    [
        "src_dir/guide.md/# Guide/## Two",
        "src_dir/guide.md/@frontmatter.yaml",
        "src_dir",
    ],
    ids=["section", "frontmatter", "directory"],
)
async def test_mcp_remove_and_undo_restores_snapshot(
    mcp_client: Client[FastMCPTransport], workspace: Path, target: str
) -> None:
    """remove + undo restores exact bytes for section, frontmatter, and directory targets."""
    doc = _seed_src_dir(workspace)
    before = snapshot_tree(workspace)

    rem_p = await call_ok(
        mcp_client,
        "prepare_edit",
        {"operation": {"op": "remove", "target": target}},
    )
    await call_ok(mcp_client, "apply_edit", {"edit_id": rem_p["edit_id"]})
    if target == "src_dir":
        assert not (workspace / "src_dir").exists()
    elif "@frontmatter" in target:
        assert not doc.read_text(encoding="utf-8").startswith("---\n")
    else:
        assert "## Two" not in doc.read_text(encoding="utf-8")
    await call_ok(mcp_client, "undo_edit", {"edit_id": rem_p["edit_id"]})
    assert snapshot_tree(workspace) == before
