"""Exercise CLI commands against a real workspace and persistent edit history."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastmcp import Client
from inline_snapshot import Is, snapshot

from mdrefit.cli import ExitCode
from mdrefit.mcp import create_server
from mdrefit.storage.roots import WORKSPACE_ROOT_ENV
from tests.assertions import snapshot_tree
from tests.cli.helpers import DiskCli
from tests.mcp.helpers import call_ok
from tests.smoke.cli import run_cli as run_cli_process


@pytest.fixture
def guide_cli(tmp_path: Path) -> DiskCli:
    root = tmp_path / "ws"
    (root / "docs").mkdir(parents=True)
    (root / "docs/guide.md").write_bytes(
        b"# Guide\n\nIntro line.\n\n## Alpha\n\nOld alpha.\n"
    )
    return DiskCli(root)


def test_unknown_prepare_subcommand_does_not_create_state_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "isolated-state"
    monkeypatch.setenv("MDREFIT_STATE_DIR", str(state_dir))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "guide.md").write_text("# Guide\n", encoding="utf-8")

    code, _, err = DiskCli(workspace).run("prepare", "mov")
    assert code is ExitCode.INVALID_INPUT
    assert "did you mean 'move'" in err
    assert not (state_dir / "state.db").exists()


def test_live_query_with_unusable_state_dir(
    guide_cli: DiskCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MDREFIT_STATE_DIR", str(guide_cli.root / "docs/guide.md"))
    assert "Intro line." in guide_cli.text("query", "docs/guide.md")


def test_read_only_cli_commands_never_create_state_dir(atlas_cli: DiskCli) -> None:
    """Queries and link checks leave both local and global state absent."""
    state_dir = atlas_cli.root / ".mdrefit"
    global_db = Path(os.environ["MDREFIT_STATE_DIR"]) / "state.db"

    assert "docs/setup.md" in atlas_cli.text("query", "docs")

    code, out, err = atlas_cli.run(
        "query", "-s", ".audit.broken[]", "--fail-if-any", "-F", "json"
    )
    assert code is ExitCode.SUCCESS, err
    assert json.loads(out) == snapshot([])
    assert "meta: scanned=" in err
    assert "meta: scanned=0" not in err
    assert atlas_cli.run(
        "query", ".", "-s", ".audit.broken[]", "--fail-if-any", "-F", "json"
    ) == (code, out, err)

    counts = atlas_cli.text("query", "-s", "[walk_nodes | .links[]?] | length")
    assert json.loads(counts) > 0

    assert not state_dir.exists()
    assert not global_db.exists()


@pytest.mark.parametrize(
    ("operation", "placement", "warning"),
    [
        ("move", (), "Append guide.md to manual.md and remove guide.md on apply."),
        ("copy", (), "Append guide.md to manual.md and keep guide.md on apply."),
        (
            "move",
            ("--before", "# Manual"),
            "Insert guide.md into manual.md before # Manual and remove guide.md on apply.",
        ),
    ],
)
def test_merge_preview_identifies_overwrites_and_source_fate(
    tmp_path: Path, operation: str, placement: tuple[str, ...], warning: str
) -> None:
    (tmp_path / "guide.md").write_bytes(b"---\nstatus: new\n---\n# Guide\n")
    (tmp_path / "manual.md").write_bytes(b"---\nstatus: old\n---\n# Manual\n")
    preview = DiskCli(tmp_path).json(
        "prepare", operation, "guide.md", "--to", "manual.md", *placement
    )
    assert preview["warnings"] == [
        "Overwrite frontmatter keys in manual.md: status.",
        warning,
    ]


def test_text_review_summarizes_unresolved_links_and_keeps_other_warnings(
    guide_cli: DiskCli,
) -> None:
    (guide_cli.root / "index.md").write_text(
        "\n".join(f"[page](missing{i}.md)" for i in range(8)), encoding="utf-8"
    )
    code, _, err = guide_cli.run(
        "prepare",
        "move",
        "docs/guide.md",
        "start.md",
        "+",
        "move",
        "start.md",
        "readme.md",
        "+",
        "remove",
        "absent.md",
    )
    assert code == ExitCode.SUCCESS, err
    review = guide_cli.json("query", "-1")
    assert (
        len([w for w in review["warnings"] if w.startswith("Unresolved reference")])
        == 8
    )
    assert err.count("Unresolved reference") == 5
    assert "3 more unresolved references" in err
    assert f"query {review['edit_id']} -F json" in err
    assert "absent.md (noop)" in err
    code, _, applied = guide_cli.run("apply", "-1")
    assert code == ExitCode.SUCCESS, applied
    assert "3 more unresolved references" in applied


def test_document_body_miss_explains_why_section_text_was_not_found(
    guide_cli: DiskCli,
) -> None:
    code, out, err = guide_cli.run(
        "prepare",
        "update",
        "docs/guide.md",
        "--scope",
        "body",
        "--old",
        "Old alpha",
        "--new",
        "Updated",
    )
    assert code == ExitCode.CONFLICT
    assert not out
    assert "docs/guide.md" in err
    assert "before the first heading" in err
    assert "prose" in err


def test_distinct_collision_warnings_identify_each_target(guide_cli: DiskCli) -> None:
    for name in ("a.md", "b.md"):
        (guide_cli.root / name).write_bytes(b"old and new\n")
    result = guide_cli.json(
        "prepare",
        "update",
        "a.md",
        "b.md",
        "--scope",
        "prose",
        "--old",
        "old",
        "--new",
        "new",
    )
    first, second = result["warnings"]
    assert "a.md" in first
    assert "b.md" in second


def test_preview_update_as_patch_then_apply_and_undo(guide_cli: DiskCli) -> None:
    guide = guide_cli.root / "docs/guide.md"
    original = guide.read_bytes()

    preview = guide_cli.json(
        "prepare",
        "update",
        "docs/guide.md/# Guide/## Alpha",
        "--scope",
        "body",
        "--old",
        "Old alpha.",
        "--new",
        "New alpha.",
    )
    edit_id = preview["edit_id"]
    assert guide.read_bytes() == original
    assert not (guide_cli.root / ".mdrefit").exists()

    patch = guide_cli.text("--color", "always", "query", edit_id, "-F", "patch")
    assert patch == snapshot("""\
diff --git a/docs/guide.md b/docs/guide.md
--- a/docs/guide.md
+++ b/docs/guide.md
@@ -4,4 +4,4 @@
 \n\
 ## Alpha
 \n\
-Old alpha.
+New alpha.
""")
    assert any(row["edit_id"] == edit_id for row in guide_cli.json("status"))

    assert guide_cli.json("apply", edit_id) == snapshot(
        {
            "edit_id": Is(edit_id),
            "status": "applied",
            "stats": {"modified": 1, "added": 0, "deleted": 0, "moved": 0},
            "replacements": 1,
            "warnings": [],
        }
    )
    assert b"New alpha." in guide.read_bytes()

    undo_preview = guide_cli.json("query", edit_id)
    assert undo_preview["mode"] == "undo_preview"
    assert guide_cli.json("undo", edit_id)["status"] == "undone"
    assert guide.read_bytes() == original


def test_bare_review_totals_follow_direction_and_label_partial_pages(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.md").write_bytes(b"# A\nBody\n")
    (tmp_path / "b.md").write_bytes(b"# B\n")
    cli = DiskCli(tmp_path)
    cli.text("prepare", "remove", "a.md", "b.md")
    assert cli.text("query", "-1").endswith("Total · 2 files · +0 -3\n")
    assert cli.text("query", "-1", "--limit", "1").endswith("Shown · 1 file · +0 -2\n")
    cli.text("apply", "-1")
    assert cli.text("query", "-1").endswith("Total · 2 files · +3 -0\n")


def test_pipe_query_results_into_prepare_move_then_apply_and_undo(
    guide_cli: DiskCli,
) -> None:
    guide = guide_cli.root / "docs/guide.md"
    original = guide.read_bytes()
    before = snapshot_tree(guide_cli.root)

    operations = guide_cli.text(
        "query",
        "docs",
        "-F",
        "json",
        "-s",
        ".children[] | documents "
        '| {op: "move", paths: [.path], destination: ("archive/" + .name)}',
    )

    preview = guide_cli.json("prepare", "--from-json", "-", stdin=operations)
    move_id = preview["edit_id"]
    assert guide_cli.text("query", "-1/archive", "-F", "text") == "archive/guide.md\n"
    moved = guide_cli.text("query", "-1/archive/guide.md")
    assert moved == original.decode()
    assert guide.read_bytes() == original

    guide_cli.text("apply", move_id)
    assert not guide.exists()
    assert (guide_cli.root / "archive/guide.md").read_bytes() == original

    guide_cli.text("undo", move_id)
    assert snapshot_tree(guide_cli.root) == before


def test_undo_restores_the_workspace_after_copy_and_remove(guide_cli: DiskCli) -> None:
    before = snapshot_tree(guide_cli.root)

    copy = guide_cli.json(
        "prepare", "copy", "docs/guide.md/# Guide/## Alpha", "alpha.md"
    )
    guide_cli.text("apply", copy["edit_id"])
    copied = (guide_cli.root / "alpha.md").read_text(encoding="utf-8")
    assert copied.startswith("## Alpha\n")
    guide_cli.text("undo", copy["edit_id"])
    assert snapshot_tree(guide_cli.root) == before

    remove = guide_cli.json("prepare", "remove", "docs/guide.md")
    guide_cli.text("apply", remove["edit_id"])
    assert not (guide_cli.root / "docs/guide.md").exists()
    guide_cli.text("undo", remove["edit_id"])
    assert snapshot_tree(guide_cli.root) == before


def test_gc_rejects_retired_busy_flag(tmp_path: Path) -> None:
    code, _, err = DiskCli(tmp_path).run("gc", "--include-busy")
    assert code is ExitCode.INVALID_INPUT
    assert "--include-busy" in err


def test_expired_edit_json_error(tmp_path: Path) -> None:
    code, _, err = DiskCli(tmp_path).run("--error-format", "json", "apply", "deadbeef")
    assert code is ExitCode.CONFLICT
    assert json.loads(err) == snapshot(
        {
            "error": "TransactionError",
            "message": "EDIT_EXPIRED: Edit ID 'deadbeef' not found or expired.",
            "code": "EDIT_EXPIRED",
        }
    )


def test_gc_zero_duration_removes_pending_edit(tmp_path: Path) -> None:
    cli = DiskCli(tmp_path)
    cli.text("prepare", "insert", "new.md", stdin="# New\n\nBody.\n")
    assert cli.json("gc", "--older-than", "0s") == snapshot({"removed": 1})


@pytest.mark.parametrize("committed", [False, True], ids=["pending", "committed"])
async def test_cli_and_mcp_retry_undo_across_client_sessions(
    tmp_path: Path, *, committed: bool
) -> None:
    """Retry undo -1 across adapters and reapply without selecting the older edit."""
    ws = tmp_path / "shared"
    ws.mkdir()
    doc = ws / "note.md"
    original = b"# Note\n\nBefore.\n"
    doc.write_bytes(original)
    cli = DiskCli(ws)

    older_id = cli.json("prepare", "insert", "older.md", stdin="# Older\n")["edit_id"]
    edit_id = cli.json(
        "prepare",
        "update",
        "note.md/# Note",
        "--scope",
        "body",
        "--old",
        "Before.",
        "--new",
        "After.",
    )["edit_id"]
    assert not (ws / ".mdrefit").exists()

    cli.text("apply", older_id)
    assert [row["edit_id"] for row in cli.json("status")] == [edit_id, older_id]

    latest: dict[str, object] = {"edit_id": "-1", "workspace": str(ws)}
    if committed:
        async with Client(create_server()) as client:
            applied = await call_ok(client, "apply_edit", latest)
        assert applied["status"] == "applied"
        assert doc.read_bytes() == b"# Note\n\nAfter.\n"

    assert cli.json("undo", "-1")["status"] == "undone"
    assert doc.read_bytes() == original

    async with Client(create_server()) as client:
        retry = await call_ok(client, "undo_edit", latest)
        assert retry["status"] == "noop"
        assert retry["edit_id"] == edit_id
        assert doc.read_bytes() == original

        reapplied = await call_ok(
            client, "apply_edit", {"workspace": str(ws), "edit_id": edit_id}
        )
        assert reapplied["status"] == "applied"
        assert reapplied["edit_id"] == edit_id

    assert doc.read_bytes() == b"# Note\n\nAfter.\n"
    assert (ws / "older.md").read_bytes() == b"# Older\n"


def test_python_module_entry_point_smoke(tmp_path: Path) -> None:
    """The module reports missing commands and writes UTF-8 source to pipes."""
    python = Path(sys.executable)
    env = os.environ | {WORKSPACE_ROOT_ENV: str(tmp_path)}
    missing = run_cli_process(python, tmp_path, env, "-m", "mdrefit", expected=2)
    assert b"missing command" in missing.stderr

    (tmp_path / "guide.md").write_text("# Café\n\nBody.\n", encoding="utf-8")
    ok = run_cli_process(
        python,
        tmp_path,
        env,
        "-m",
        "mdrefit",
        "-W",
        str(tmp_path),
        "query",
        "guide.md",
    )
    assert ok.stdout == (tmp_path / "guide.md").read_bytes()


def test_latest_reference_survives_apply_undo_and_retry(atlas_cli: DiskCli) -> None:
    before = snapshot_tree(atlas_cli.root)
    preview = atlas_cli.json("prepare", "move", "docs/tutorials", "guides/tutorials")
    edit_id = preview["edit_id"]

    (row,) = atlas_cli.json("status")
    assert row["ref"] == "-1"
    assert row["edit_id"] == edit_id
    assert row["status"] == "pending"
    assert row["diff_stats"] == "+16 -16"
    assert atlas_cli.json("query", "-1", "-s", ".diff")["edit_id"] == edit_id

    assert atlas_cli.json("apply", "-1")["status"] == "applied"
    assert not (atlas_cli.root / "docs/tutorials").exists()
    assert (atlas_cli.root / "guides/tutorials/index.md").exists()
    assert atlas_cli.json("status")[0]["status"] == "committed"
    assert atlas_cli.text("apply", "-1") == f"Verified {edit_id} · 0 files\n"

    assert atlas_cli.json("undo", "-1")["status"] == "undone"
    assert snapshot_tree(atlas_cli.root) == before
    assert atlas_cli.json("status")[0]["status"] == "undone"
    assert atlas_cli.json("undo", "-1")["status"] == "noop"
    assert atlas_cli.text("undo", "-1") == f"Noop {edit_id} · 0 files\n"


def test_noop_reports_skipped_path_only_on_stderr(guide_cli: DiskCli) -> None:
    assert guide_cli.run("prepare", "remove", "missing.md") == (
        ExitCode.SUCCESS,
        "",
        "warning: missing.md (noop)\n",
    )
    assert guide_cli.json("status") == []


def test_version_and_live_query_load_only_their_dependencies(tmp_path: Path) -> None:
    (tmp_path / "guide.md").write_text("# Guide\n", encoding="utf-8")
    script = """
import sys
from mdrefit.cli import main
assert main(["--version"]) == 0
assert not {"mdrefit.backend", "mdrefit.operations"} & sys.modules.keys()
assert main(["--workspace", sys.argv[1], "query", "guide.md"]) == 0
unneeded = {
    "mdrefit.engine", "mdrefit.persistence.store", "mdrefit.persistence.codec",
    "mdrefit.storage.compilation", "mdrefit.storage.publication", "sqlite3",
    "fastmcp", "mdrefit.mcp", "pydantic",
}
assert not (loaded := unneeded & sys.modules.keys()), loaded
"""
    subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)], check=True, timeout=30
    )
