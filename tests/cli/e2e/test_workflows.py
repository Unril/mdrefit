"""Exercise CLI commands against a real workspace and persistent edit history."""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from dirty_equals import IsPartialDict
from fastmcp import Client
from inline_snapshot import Is, snapshot

from mdrefit.cli import ExitCode
from mdrefit.mcp import create_server
from mdrefit.storage.roots import STATE_DIR_ENV, WORKSPACE_ROOT_ENV
from mdrefit.storage.workspace import read_revision
from tests.assertions import snapshot_tree
from tests.cli.helpers import DiskCli
from tests.mcp.helpers import call_ok
from tests.smoke.cli import run_cli as run_cli_process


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


def test_describe_reads_only_the_file_needed_to_locate_a_heading(
    guide_cli: DiskCli,
) -> None:
    (guide_cli.root / "other.md").write_bytes(b"[Guide](docs/guide.md#guide)\n")
    with patch("mdrefit.storage.filesystem.read_revision", wraps=read_revision) as read:
        rows = guide_cli.json("query", "-s", "traverse_fs | describe")
        fields = {row["path"]: row["fields"] for row in rows}
        assert fields[""]["audit"] == "audit"
        assert fields["docs/guide.md"] == IsPartialDict(
            body="string", frontmatter="object or null", resolved_links="link[]"
        )
        read.assert_not_called()

        (heading,) = guide_cli.json("query", "docs/guide.md/# Guide", "-s", "describe")
        assert heading["kind"] == "section"
        assert heading["fields"]["backlinks"] == "link[]"
        read.assert_called_once_with(guide_cli.root / "docs/guide.md")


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

    counts = atlas_cli.text("query", "-s", "[traverse | .links[]?] | length")
    assert json.loads(counts) > 0

    assert not state_dir.exists()
    assert not global_db.exists()


def test_preview_update_as_patch_then_apply_and_undo(guide_cli: DiskCli) -> None:
    guide = guide_cli.root / "docs/guide.md"
    original = guide.read_bytes()

    preview = guide_cli.json(
        "prepare",
        "update",
        "docs/guide.md#alpha",
        "--scope",
        "body",
        "--old",
        "Old alpha.",
        "--new",
        "New alpha.",
    )
    edit_id = preview["edit_id"]
    projected = f"{edit_id}/docs/guide.md#alpha"
    assert guide_cli.json("query", projected, "-s", ".path")["items"] == [
        "docs/guide.md/# Guide/## Alpha"
    ]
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
    assert json.loads(moved) == original.decode()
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


def test_schema_reset_warning_keeps_json_error_parseable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv(STATE_DIR_ENV, str(state))
    cli = DiskCli(workspace)
    cli.text("status")
    with closing(sqlite3.connect(state / "state.db")) as db:
        db.execute("PRAGMA user_version = 1")
    result = run_cli_process(
        Path(sys.executable),
        workspace,
        os.environ | {WORKSPACE_ROOT_ENV: str(workspace)},
        "-m",
        "mdrefit",
        "--error-format",
        "json",
        "apply",
        "deadbeef",
        expected=ExitCode.CONFLICT,
    )
    assert result.stdout == b""
    error = json.loads(result.stderr)
    assert error["code"] == "EDIT_EXPIRED"
    assert "schema version mismatch" in error["warnings"][0]

    with closing(sqlite3.connect(state / "state.db")) as db:
        db.execute("PRAGMA user_version = 1")
    code, _, err = cli.run("--error-format", "json", "status")
    assert code is ExitCode.SUCCESS
    assert "schema version mismatch" in err
    code, _, err = cli.run("--error-format", "json", "status")
    assert code is ExitCode.SUCCESS
    assert err == ""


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
    """The module reports missing commands and emits a UTF-8 JSON string to a pipe."""
    python = Path(sys.executable)
    env = os.environ | {WORKSPACE_ROOT_ENV: str(tmp_path)}
    missing = run_cli_process(python, tmp_path, env, "-m", "mdrefit", expected=2)
    assert b"missing command" in missing.stderr

    guide = tmp_path / "guide.md"
    guide.write_bytes("# Café\r\n\nBody.".encode())
    env["PYTHONIOENCODING"] = "cp1252"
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
    (line,) = ok.stdout.splitlines()
    assert json.loads(line) == guide.read_bytes().decode()
    assert "Café".encode() in line
    assert (
        run_cli_process(
            python, tmp_path, env, "-m", "mdrefit", "query", guide.name, "-F", "raw"
        ).stdout
        == guide.read_bytes()
    )


@pytest.mark.parametrize(
    "selection", ["traverse", "traverse | sections", "traverse | sections | .path"]
)
def test_explore_whole_sections_in_terminal_and_redirect(
    tmp_path: Path, selection: str
) -> None:
    (tmp_path / "AGENTS.md").write_bytes(b"# Root\r\nBody\n## Child\n")
    (tmp_path / "unrelated.md").write_bytes(b"\xff")
    args = ["query", "./AGENTS.md", "-s", selection]
    cli = DiskCli(tmp_path)
    code, out, err = cli.run("--color", "never", *args, is_tty=True)
    assert code is ExitCode.SUCCESS
    assert not err
    assert out == cli.text(*args, "-F", "text")

    destination = tmp_path / "traverse.ndjson"
    with destination.open("wb") as stream:
        subprocess.run(
            [sys.executable, "-m", "mdrefit", "-W", str(tmp_path), *args],
            stdout=stream,
            check=True,
            timeout=30,
        )
    rows = [json.loads(line) for line in destination.read_bytes().splitlines()]
    paths = ["AGENTS.md/# Root", "AGENTS.md/# Root/## Child"]
    if selection.endswith(".path"):
        assert rows == paths
        assert out == "".join(path + "\n" for path in paths)
    else:
        assert [row["path"] for row in rows] == (
            ["AGENTS.md", *paths] if selection == "traverse" else paths
        )
        assert all("children" not in row and "backlinks" not in row for row in rows)
        assert [json.loads(line) for line in out.splitlines()] == rows


def test_latest_reference_survives_apply_undo_and_retry(atlas_cli: DiskCli) -> None:
    preview = atlas_cli.json("prepare", "move", "docs/tutorials", "guides/tutorials")
    edit_id = preview["edit_id"]

    (row,) = atlas_cli.json("status")
    assert row == IsPartialDict(ref="-1", status="pending", diff_stats="+16 -16")
    assert row["edit_id"] == edit_id
    assert atlas_cli.json("query", "-1", "-s", ".diff")["edit_id"] == edit_id

    assert atlas_cli.json("apply", "-1")["status"] == "applied"
    assert (
        atlas_cli.text("apply", "-1", "-F", "text") == f"Verified {edit_id} · 0 files\n"
    )

    assert atlas_cli.json("undo", "-1")["status"] == "undone"
    assert atlas_cli.json("undo", "-1")["status"] == "noop"
    assert atlas_cli.text("undo", "-1", "-F", "text") == f"Noop {edit_id} · 0 files\n"


def test_version_and_live_query_load_only_their_dependencies(tmp_path: Path) -> None:
    (tmp_path / "guide.md").write_text("# Guide\n", encoding="utf-8")
    script = """
import sys
from mdrefit.cli import main
if main(["--version"]) != 0:
    raise SystemExit("version failed")
if unexpected := {"mdrefit.backend", "mdrefit.operations", "jsonyx"} & sys.modules.keys():
    raise SystemExit(f"unexpected version imports: {sorted(unexpected)}")
if main(["--workspace", sys.argv[1], "query", "guide.md"]) != 0:
    raise SystemExit("query failed")
unneeded = {
    "mdrefit.engine", "mdrefit.persistence.store", "mdrefit.persistence.codec",
    "mdrefit.storage.compilation", "mdrefit.storage.publication", "sqlite3",
    "fastmcp", "mdrefit.mcp", "pydantic",
}
if loaded := unneeded & sys.modules.keys():
    raise SystemExit(f"unexpected query imports: {sorted(loaded)}")
"""
    subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)], check=True, timeout=30
    )
