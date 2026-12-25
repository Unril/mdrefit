"""End-to-end integration workflows across all 5 lean MCP edit operations and restarts."""

import os
import sqlite3
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, closing
from pathlib import Path

from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport

from .helpers import call_ok


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and ".mdrefit" not in path.relative_to(root).parts
    }


def _tx_exists(edit_id: str) -> bool:
    db_path = Path(os.environ["MDREFIT_STATE_DIR"]) / "state.db"
    if not db_path.exists():
        return False
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT 1 FROM transactions WHERE edit_id = ?", (edit_id,)
        ).fetchone()
    return row is not None


async def test_mcp_move_extract_items_dir_rename_and_drop_frontmatter(
    mcp_client: Client[FastMCPTransport], atlas_workspace: Path
) -> None:
    """Exercise section extraction, grouped items, directory rename with backlinks, and drop_donor_frontmatter."""
    before = _snapshot_tree(atlas_workspace)

    # 1. Extract section from docs/setup.md with link repair + re-preview + undo_preview + undo.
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
    assert _snapshot_tree(atlas_workspace) == before

    # 2. Grouped items move + undo.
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
    assert _snapshot_tree(atlas_workspace) == before

    # 3. Directory rename in place with backlink repair + undo (S08).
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
    assert _snapshot_tree(atlas_workspace) == before

    # 4. drop_donor_frontmatter on document merge.
    donor = atlas_workspace / "donor.md"
    recv = atlas_workspace / "recv.md"
    donor.write_text("---\ntitle: Donor\n---\n\n# Donor\n\nBody.\n", encoding="utf-8")
    recv.write_text("# Recv\n", encoding="utf-8")
    with_donor = _snapshot_tree(atlas_workspace)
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
    assert _snapshot_tree(atlas_workspace) == with_donor


async def test_mcp_copy_insert_remove_and_update_workflows(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """Exercise copy, insert, remove, and update (including whole-fragment & multi-match)."""
    guide = workspace / "guide.md"
    guide.write_text(
        "# Guide\n\nIntro line.\n\n## Alpha\n\nOld alpha.\n\n### Leaf\n\nLeaf body.\n",
        encoding="utf-8",
    )
    before = _snapshot_tree(workspace)

    # Copy section into vacant file (promotes to H1).
    copy_p = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "copy",
                "source": "guide.md/# Guide/## Alpha",
                "destination": "alpha.md",
            }
        },
    )
    await call_ok(mcp_client, "apply_edit", {"edit_id": copy_p["edit_id"]})
    assert (workspace / "alpha.md").read_text(encoding="utf-8").startswith("# Alpha\n")
    await call_ok(mcp_client, "undo_edit", {"edit_id": copy_p["edit_id"]})
    assert _snapshot_tree(workspace) == before

    # Insert frontmatter + update body + whole-fragment update (old omitted).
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
    assert "status: published" in guide.read_text(encoding="utf-8")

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
    assert "Replaced alpha." in guide.read_text(encoding="utf-8")

    # Full-doc insert + remove + undo.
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
    assert note.exists()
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


async def test_mcp_cross_restart_sqlite_persistence(
    open_client: Callable[[], AbstractAsyncContextManager[Client[FastMCPTransport]]],
    atlas_workspace: Path,
) -> None:
    """Preview in client 1, apply in client 2, and undo in client 3 via global SQLite state.db."""
    before = _snapshot_tree(atlas_workspace)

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
    assert _tx_exists(edit_id)

    async with open_client() as client2:
        applied = await call_ok(client2, "apply_edit", {"edit_id": edit_id})
    assert applied["status"] == "applied"
    assert "Finish [Setup]" in (atlas_workspace / "docs" / "guide.md").read_text(
        encoding="utf-8"
    )
    assert _tx_exists(edit_id)

    async with open_client() as client3:
        undone = await call_ok(client3, "undo_edit", {"edit_id": edit_id})
    assert undone["status"] == "undone"
    assert _snapshot_tree(atlas_workspace) == before
    assert not _tx_exists(edit_id)


async def test_mcp_copy_wrapper_before_anchor_heading_link_and_repair_opt_out(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """Exercise 2+ copy wrapper, before anchor, repair_links=False, heading/file_link updates, and remove."""
    (workspace / "src_dir").mkdir()
    doc = workspace / "src_dir" / "guide.md"
    doc.write_text(
        "---\ntitle: Guide\n---\n\n# Guide\n\nSee [A](other.md) and foo bar foo.\n\n"
        "## One\n\nFirst.\n\n## Two\n\nSecond.\n",
        encoding="utf-8",
    )
    (workspace / "src_dir" / "other.md").write_text("# Other\n", encoding="utf-8")
    (workspace / "index.md").write_text("[G](src_dir/guide.md)\n", encoding="utf-8")
    before = _snapshot_tree(workspace)

    # 1. Copy 2 sections into one vacant .md -> creates # <stem> wrapper.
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
    assert _snapshot_tree(workspace) == before

    # 2. before anchor insertion + multi-match prose update + undo.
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
    assert _snapshot_tree(workspace) == before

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
    assert _snapshot_tree(workspace) == before

    # 3. Update heading + file_link + move with repair_links=False.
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
    assert "## First Section" in doc.read_text(encoding="utf-8")
    await call_ok(mcp_client, "undo_edit", {"edit_id": hdr_p["edit_id"]})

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
    assert "[A](target.md)" in doc.read_text(encoding="utf-8")
    await call_ok(mcp_client, "undo_edit", {"edit_id": link_p["edit_id"]})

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
    assert _snapshot_tree(workspace) == before

    # 4. Remove section, frontmatter, and directory with undo.
    for target in (
        "src_dir/guide.md/# Guide/## Two",
        "src_dir/guide.md/@frontmatter.yaml",
        "src_dir",
    ):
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
        assert _snapshot_tree(workspace) == before
