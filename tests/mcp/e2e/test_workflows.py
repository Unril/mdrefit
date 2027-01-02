"""Edit document content and verify the resulting files across MCP sessions."""

import json
import re
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport
from inline_snapshot import snapshot
from mcp.types import TextResourceContents

from mdrefit.mcp import create_server
from tests.assertions import snapshot_tree
from tests.mcp.helpers import call_error_payload, call_ok


async def test_skill_appends_a_separated_section(workspace: Path) -> None:
    (workspace / "guide.md").write_bytes(b"# Guide\n\n## Tests\n\nRun tests.\n")
    async with Client(create_server(skill=True)) as client:
        (resource,) = await client.read_resource(
            "skill://mdrefit/references/editing.md"
        )
        assert isinstance(resource, TextResourceContents)
        text = resource.text.replace("\r\n", "\n")
        (example,) = re.findall(r"```json\n(.*?)\n```", text, re.DOTALL)
        preview = await call_ok(client, "prepare_edit", json.loads(example))
        result = await call_ok(
            client, "query", {"root": f"{preview['edit_id']}/guide.md"}
        )
    assert result["items"] == [
        "# Guide\n\n## Tests\n\nRun tests.\n\n## Release\n\nShip it.\n"
    ]


async def test_v4a_patch_apply_and_undo(
    mcp_client: Client[FastMCPTransport], source_guide: Path
) -> None:
    original = source_guide.read_bytes()
    patch = {
        "op": "patch",
        "path": "src_dir/guide.md/# Guide/## One",
        "patch": "@@\n-First.\n+Patched.\n",
    }
    preview = await call_ok(
        mcp_client, "prepare_edit", {"operations": [patch], "select": ".changes[].diff"}
    )
    assert "+Patched." in preview["items"][0]
    assert source_guide.read_bytes() == original

    ref = {"edit_id": preview["edit_id"]}
    await call_ok(mcp_client, "apply_edit", ref)
    assert source_guide.read_bytes() == original.replace(b"First.", b"Patched.")

    await call_ok(mcp_client, "undo_edit", ref)
    assert source_guide.read_bytes() == original


async def test_heading_rename_repairs_two_links_and_reverses_the_preview(
    mcp_client: Client[FastMCPTransport], atlas_workspace: Path
) -> None:
    before = snapshot_tree(atlas_workspace)
    rename = {
        "op": "update",
        "paths": ["docs/setup.md/# Setup/## Install"],
        "scope": "heading",
        "old": "Install",
        "new": "Installation",
    }
    review = await call_ok(mcp_client, "prepare_edit", {"operations": [rename]})
    assert review["replacements"] == 1
    assert review["diff_stats"] == "+3 -3"
    assert [(item["path"], item["derived"]) for item in review["items"]] == snapshot(
        [
            ("docs/guide.md", True),
            ("docs/setup.md", False),
            ("README.md", True),
        ]
    )
    assert snapshot_tree(atlas_workspace) == before

    edit_id = review["edit_id"]
    ref = {"edit_id": edit_id}
    applied = await call_ok(mcp_client, "apply_edit", ref)
    assert applied["status"] == "applied"
    assert applied["stats"]["modified"] == 3
    expected = before.copy()
    for path in ("README.md", "docs/guide.md"):
        expected[path] = before[path].replace(b"#install)", b"#installation)")
    expected["docs/setup.md"] = before["docs/setup.md"].replace(
        b"## Install\n", b"## Installation\n"
    )
    assert snapshot_tree(atlas_workspace) == expected

    content = await call_ok(mcp_client, "query", {"root": f"{edit_id}/docs/setup.md"})
    assert content["mode"] == "preview"
    assert content["items"] == [expected["docs/setup.md"].decode()]

    reverse = await call_ok(
        mcp_client, "query", {"root": edit_id, "select": ".changes[].diff"}
    )
    assert reverse["mode"] == "undo_preview"
    assert "-## Installation\n+## Install\n" in reverse["items"][1]

    undone = await call_ok(mcp_client, "undo_edit", ref)
    assert undone["status"] == "undone"
    assert snapshot_tree(atlas_workspace) == before


async def test_edit_frontmatter_then_replace_only_the_parent_section_body(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    guide = workspace / "guide.md"
    original = (
        "# Guide\n\nIntro line.\n\n## Alpha\n\nOld alpha.\n\n### Leaf\n\nLeaf body.\n"
    )
    guide.write_text(original, encoding="utf-8")
    metadata = "guide.md/@frontmatter.yaml"

    insert = {
        "op": "insert",
        "destination": metadata,
        "content": "title: Guide\nstatus: active\n",
    }
    insertion = await call_ok(mcp_client, "prepare_edit", {"operations": [insert]})
    await call_ok(mcp_client, "apply_edit", {"edit_id": insertion["edit_id"]})
    active = guide.read_text(encoding="utf-8")
    assert active.startswith("---\ntitle: Guide\nstatus: active\n---\n")
    assert active.endswith(original)

    publish = {
        "op": "update",
        "paths": [metadata],
        "scope": "body",
        "old": "active",
        "new": "published",
    }
    publication = await call_ok(mcp_client, "prepare_edit", {"operations": [publish]})
    await call_ok(mcp_client, "apply_edit", {"edit_id": publication["edit_id"]})
    published = guide.read_text(encoding="utf-8")
    assert published == active.replace("status: active", "status: published")

    # Omitting "old" replaces the entire body but leaves the child section intact.
    replace_body = {
        "op": "update",
        "paths": ["guide.md/# Guide/## Alpha"],
        "scope": "body",
        "new": "\nReplaced alpha.\n\n",
    }
    replacement = await call_ok(
        mcp_client, "prepare_edit", {"operations": [replace_body]}
    )
    await call_ok(mcp_client, "apply_edit", {"edit_id": replacement["edit_id"]})
    assert guide.read_text(encoding="utf-8") == published.replace(
        "Old alpha.", "Replaced alpha."
    )


async def test_fragment_destination_tracks_renamed_duplicate_in_draft(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    guide = workspace / "guide.md"
    original = b"# Guide\n\n## Group\n\n### Setup\n\n### Setup\n"
    guide.write_bytes(original)
    rename = {
        "op": "update",
        "paths": ["guide.md#setup-1"],
        "scope": "heading",
        "old": "Setup",
        "new": "Install",
    }
    insert = {
        "op": "insert",
        "destination": "guide.md#install",
        "content": "#### Run\n",
    }
    preview = await call_ok(
        mcp_client, "prepare_edit", {"operations": [rename, insert]}
    )
    ref = {"edit_id": preview["edit_id"]}
    projected = await call_ok(
        mcp_client,
        "query",
        {"root": f"{preview['edit_id']}/guide.md#run", "select": ".path"},
    )
    assert projected["items"] == ["guide.md/# Guide/## Group/### Install/#### Run"]
    assert guide.read_bytes() == original
    await call_ok(mcp_client, "apply_edit", ref)
    assert (
        guide.read_bytes()
        == b"# Guide\n\n## Group\n\n### Setup\n\n### Install\n#### Run\n"
    )
    await call_ok(mcp_client, "undo_edit", ref)
    assert guide.read_bytes() == original


async def test_insert_section_before_sibling_and_undo(
    mcp_client: Client[FastMCPTransport], workspace: Path, source_guide: Path
) -> None:
    before = snapshot_tree(workspace)

    insert = {
        "op": "insert",
        "destination": "src_dir/guide.md/# Guide",
        "before": "## One",
        "content": "## Zero\n\nPrepended.\n",
    }
    preview = await call_ok(mcp_client, "prepare_edit", {"operations": [insert]})
    ref = {"edit_id": preview["edit_id"]}

    await call_ok(mcp_client, "apply_edit", ref)
    text_after = source_guide.read_text(encoding="utf-8")
    assert text_after.index("## Zero") < text_after.index("## One")

    await call_ok(mcp_client, "undo_edit", ref)
    assert snapshot_tree(workspace) == before


async def test_undo_removal_restores_inserted_document(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    note = workspace / "note.md"
    content = "---\ntitle: Note\n---\n\n# Note\n\nHi.\n"
    insert = {"op": "insert", "destination": "note.md", "content": content}
    insertion = await call_ok(mcp_client, "prepare_edit", {"operations": [insert]})
    await call_ok(mcp_client, "apply_edit", {"edit_id": insertion["edit_id"]})
    assert note.read_bytes() == content.encode()

    removal = await call_ok(
        mcp_client,
        "prepare_edit",
        {"operations": [{"op": "remove", "paths": ["note.md"]}]},
    )
    ref = {"edit_id": removal["edit_id"]}
    await call_ok(mcp_client, "apply_edit", ref)
    assert not note.exists()

    await call_ok(mcp_client, "undo_edit", ref)
    assert note.read_bytes() == content.encode()


@pytest.mark.parametrize(
    ("update", "original", "replacement", "count"),
    [
        pytest.param(
            {
                "paths": ["src_dir/guide.md"],
                "scope": "prose",
                "old": "foo",
                "new": "baz",
            },
            "foo bar foo.",
            "baz bar baz.",
            2,
            id="prose",
        ),
        pytest.param(
            {
                "paths": ["src_dir/guide.md/# Guide/## One"],
                "scope": "heading",
                "new": "First Section",
            },
            "## One",
            "## First Section",
            1,
            id="heading",
        ),
        pytest.param(
            {
                "paths": ["src_dir/guide.md"],
                "scope": "file_link",
                "old": "src_dir/other.md",
                "new": "src_dir/target.md",
            },
            "[A](other.md)",
            "[A](target.md)",
            1,
            id="relative-link",
        ),
    ],
)
async def test_update_changes_only_the_requested_scope_and_undo_restores_files(
    mcp_client: Client[FastMCPTransport],
    workspace: Path,
    source_guide: Path,
    update: dict[str, object],
    original: str,
    replacement: str,
    count: int,
) -> None:
    before = snapshot_tree(workspace)
    source = source_guide.read_text(encoding="utf-8")
    assert original in source

    preview = await call_ok(
        mcp_client, "prepare_edit", {"operations": [{"op": "update", **update}]}
    )
    assert preview["replacements"] == count

    ref = {"edit_id": preview["edit_id"]}
    await call_ok(mcp_client, "apply_edit", ref)
    assert source_guide.read_text(encoding="utf-8") == source.replace(
        original, replacement
    )

    await call_ok(mcp_client, "undo_edit", ref)
    assert snapshot_tree(workspace) == before


async def test_prepare_apply_and_undo_across_client_sessions(
    atlas_workspace: Path,
) -> None:
    """Each client can resume the same edit by its public ID."""
    before = snapshot_tree(atlas_workspace)

    update = {
        "op": "update",
        "paths": ["docs/guide.md/# Guide/## First steps"],
        "scope": "body",
        "old": "Complete",
        "new": "Finish",
    }
    async with Client(create_server()) as client:
        preview = await call_ok(client, "prepare_edit", {"operations": [update]})
    edit_id = preview["edit_id"]
    ref = {"edit_id": edit_id}
    assert not (atlas_workspace / ".mdrefit").exists()
    assert snapshot_tree(atlas_workspace) == before

    async with Client(create_server()) as client:
        applied = await call_ok(client, "apply_edit", ref)
    assert applied["status"] == "applied"
    assert "Finish [Setup]" in (atlas_workspace / "docs" / "guide.md").read_text(
        encoding="utf-8"
    )

    async with Client(create_server()) as client:
        undone = await call_ok(client, "undo_edit", ref)
    assert undone["status"] == "undone"
    assert snapshot_tree(atlas_workspace) == before

    async with Client(create_server()) as client:
        retained = await call_ok(client, "query", {"root": edit_id})
    assert retained["edit_id"] == edit_id
    assert retained["mode"] == "preview"


@pytest.mark.parametrize(
    ("target", "removed"),
    [
        pytest.param("src_dir/guide.md/# Guide/## Two", "## Two", id="section"),
        pytest.param("src_dir/guide.md/@frontmatter.yaml", "---\n", id="frontmatter"),
    ],
)
async def test_remove_document_part_and_undo(
    mcp_client: Client[FastMCPTransport],
    workspace: Path,
    source_guide: Path,
    target: str,
    removed: str,
) -> None:
    before = snapshot_tree(workspace)
    assert removed in source_guide.read_text(encoding="utf-8")
    remove = {"op": "remove", "paths": [target]}
    preview = await call_ok(mcp_client, "prepare_edit", {"operations": [remove]})
    ref = {"edit_id": preview["edit_id"]}

    await call_ok(mcp_client, "apply_edit", ref)
    remaining = source_guide.read_text(encoding="utf-8")
    assert removed not in remaining
    assert "## One\n\nFirst." in remaining

    await call_ok(mcp_client, "undo_edit", ref)
    assert snapshot_tree(workspace) == before


@pytest.mark.usefixtures("source_guide")
async def test_undo_directory_removal_restores_all_files(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    before = snapshot_tree(workspace)
    remove = {"op": "remove", "paths": ["src_dir"]}
    preview = await call_ok(mcp_client, "prepare_edit", {"operations": [remove]})
    ref = {"edit_id": preview["edit_id"]}

    await call_ok(mcp_client, "apply_edit", ref)
    assert not (workspace / "src_dir").exists()

    await call_ok(mcp_client, "undo_edit", ref)
    assert snapshot_tree(workspace) == before


async def test_prepare_edit_invalid_select_fails_before_workspace_or_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    missing_ws = tmp_path / "missing-workspace"
    monkeypatch.setenv("MDREFIT_STATE_DIR", str(state_dir))
    async with Client(create_server()) as client:
        error = await call_error_payload(
            client,
            "prepare_edit",
            {
                "operations": [{"op": "remove", "paths": ["a.md"]}],
                "select": "[invalid",
                "workspace": str(missing_ws),
            },
        )
    assert error["code"] == "INVALID_QUERY"
    assert not state_dir.exists()
