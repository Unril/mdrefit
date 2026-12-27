"""End-to-end real-disk CLI workflows, pipelines, CLI+MCP interop, and module smoke."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastmcp import Client

from mdrefit.cli import ExitCode
from mdrefit.mcp import mcp
from mdrefit.storage.workspace import WORKSPACE_ROOT_ENV
from tests.assertions import snapshot_tree
from tests.mcp.helpers import call_ok

from .helpers import run_cli


def _seed_guide_workspace(tmp_path: Path) -> tuple[Path, Path, bytes]:
    ws = tmp_path / "ws"
    (ws / "docs").mkdir(parents=True)
    guide = ws / "docs" / "guide.md"
    original = b"# Guide\n\nIntro line.\n\n## Alpha\n\nOld alpha.\n"
    guide.write_bytes(original)
    return ws, guide, original


def test_read_only_cli_commands_never_create_state_dir(atlas_dir: Path) -> None:
    """query and check-links leave copied Atlas workspace without `.mdrefit/` or state.db."""
    state_dir = atlas_dir / ".mdrefit"
    global_db = Path(os.environ["MDREFIT_STATE_DIR"]) / "state.db"

    code, out, err = run_cli(
        ["-W", str(atlas_dir), "query", "docs", "--heading-depth", "0"]
    )
    assert code is ExitCode.SUCCESS, err
    assert "docs/setup.md" in out

    code, out, err = run_cli(["-W", str(atlas_dir), "check-links", "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    assert json.loads(out) == []
    assert "meta: scanned=" in err

    code, out, err = run_cli(
        [
            "-W",
            str(atlas_dir),
            "query",
            "--template",
            "links",
            "--slurp",
            "-s",
            "length",
        ]
    )
    assert code is ExitCode.SUCCESS, err
    assert json.loads(out)[0] > 0
    assert not state_dir.exists()
    assert not global_db.exists()


def test_cli_update_repreview_patch_status_apply_and_undo(tmp_path: Path) -> None:
    """prepare update -> re-preview (-F patch) -> status -> apply -> undo preview -> undo."""
    ws, guide, original = _seed_guide_workspace(tmp_path)

    code, out, err = run_cli(
        [
            "-W",
            str(ws),
            "prepare",
            "update",
            "docs/guide.md/# Guide/## Alpha",
            "--scope",
            "body",
            "--old",
            "Old alpha.",
            "--new",
            "New alpha.",
            "-F",
            "json",
        ]
    )
    assert code is ExitCode.SUCCESS, err
    edit_id = json.loads(out)["edit_id"]
    assert guide.read_bytes() == original
    assert not (ws / ".mdrefit").exists()

    code, patch_out, err = run_cli(
        ["-W", str(ws), "--color", "always", "prepare", edit_id, "-F", "patch"]
    )
    assert code is ExitCode.SUCCESS, err
    assert "\x1b[" not in patch_out
    assert "-Old alpha." in patch_out
    assert "+New alpha." in patch_out

    code, out, err = run_cli(["-W", str(ws), "status", "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    assert any(row["edit_id"] == edit_id for row in json.loads(out))

    code, out, err = run_cli(["-W", str(ws), "apply", edit_id, "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    assert json.loads(out)["status"] == "applied"
    assert b"New alpha." in guide.read_bytes()

    code, out, err = run_cli(["-W", str(ws), "prepare", edit_id, "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    assert json.loads(out)["mode"] == "undo_preview"

    code, out, err = run_cli(["-W", str(ws), "undo", edit_id, "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    assert json.loads(out)["status"] == "undone"
    assert guide.read_bytes() == original


@pytest.mark.parametrize(
    "payload", [b"\x89PNG\xff", b"\x00\x01\x02"], ids=["invalid-utf8", "nul"]
)
def test_patch_refuses_binary_content_without_partial_output(
    tmp_path: Path, payload: bytes
) -> None:
    ws, _, _ = _seed_guide_workspace(tmp_path)
    (ws / "image.png").write_bytes(payload)
    root = ["-W", str(ws)]
    code, out, err = run_cli(
        [*root, "prepare", "copy", "image.png", "new.png", "-F", "json"]
    )
    assert code is ExitCode.SUCCESS, err
    edit_id = json.loads(out)["edit_id"]
    code, out, err = run_cli([*root, "prepare", edit_id, "-F", "patch"])
    assert code is ExitCode.INVALID_INPUT
    assert out == ""
    assert "new.png" in err
    assert "binary" in err
    assert "apply" in err
    assert not (ws / "new.png").exists()
    code, _, err = run_cli([*root, "apply", edit_id])
    assert code is ExitCode.SUCCESS, err
    assert (ws / "new.png").read_bytes() == payload


def test_patch_refuses_a_directory_only_change(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    code, out, err = run_cli(
        ["-W", str(tmp_path), "prepare", "copy", "empty", "backup", "-F", "patch"]
    )
    assert code is ExitCode.INVALID_INPUT
    assert out == ""
    assert "directory" in err


@pytest.mark.parametrize(
    ("leaf", "with_file"),
    [("", False), ("nested/empty", False), ("empty", True)],
    ids=["empty-root", "nested-empty", "mixed"],
)
def test_patch_refuses_partial_directory_move_before_and_after_apply(
    tmp_path: Path,
    leaf: str,
    with_file: bool,
) -> None:
    (tmp_path / "old" / leaf).mkdir(parents=True)
    if with_file:
        (tmp_path / "old" / "a.md").write_bytes(b"hi\n")
    root = ["-W", str(tmp_path)]
    code, out, err = run_cli([*root, "prepare", "move", "old", "new", "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    edit_id = json.loads(out)["edit_id"]
    patch = [*root, "prepare", edit_id, "-F", "patch"]
    code, out, err = run_cli(patch)
    assert code is ExitCode.INVALID_INPUT, out
    assert out == ""
    assert "directory" in err

    code, _, err = run_cli([*root, "apply", edit_id])
    assert code is ExitCode.SUCCESS, err
    assert (tmp_path / "new" / leaf).is_dir()
    code, out, err = run_cli(patch)
    assert code is ExitCode.INVALID_INPUT, out
    assert out == ""
    assert "directory" in err


def test_cli_v4a_patch_apply_and_undo(tmp_path: Path) -> None:
    """Real-disk prepare patch -> apply -> undo restores exact bytes."""
    ws, guide, original = _seed_guide_workspace(tmp_path)

    code, out, err = run_cli(
        ["-W", str(ws), "prepare", "patch", "docs/guide.md", "-F", "json"],
        stdin="@@ ## Alpha\n-Old alpha.\n+Patched alpha.\n",
    )
    assert code is ExitCode.SUCCESS, err
    patch_id = json.loads(out)["edit_id"]

    code, _, err = run_cli(["-W", str(ws), "apply", patch_id])
    assert code is ExitCode.SUCCESS, err
    assert b"Patched alpha." in guide.read_bytes()

    code, _, err = run_cli(["-W", str(ws), "undo", patch_id])
    assert code is ExitCode.SUCCESS, err
    assert guide.read_bytes() == original


def test_cli_query_to_move_pipeline_apply_and_undo(tmp_path: Path) -> None:
    """query ndjson -> prepare move --from-json - -> apply -> undo round trips."""
    ws, guide, original = _seed_guide_workspace(tmp_path)
    before = snapshot_tree(ws)

    code, ndjson, err = run_cli(
        ["-W", str(ws), "query", "docs", "--heading-depth", "0"]
    )
    assert code is ExitCode.SUCCESS, err
    batch_lines = [
        json.dumps(
            {
                "source": rec["path"],
                "destination": f"archive/{rec['path'].split('/')[-1]}",
            }
        )
        for rec in (json.loads(line) for line in ndjson.splitlines())
        if rec["kind"] == "document"
    ]
    code, out, err = run_cli(
        ["-W", str(ws), "prepare", "move", "--from-json", "-", "-F", "json"],
        stdin="\n".join(batch_lines) + "\n",
    )
    assert code is ExitCode.SUCCESS, err
    move_id = json.loads(out)["edit_id"]

    code, _, err = run_cli(["-W", str(ws), "apply", move_id])
    assert code is ExitCode.SUCCESS, err
    assert not guide.exists()
    assert (ws / "archive" / "guide.md").read_bytes() == original

    code, _, err = run_cli(["-W", str(ws), "undo", move_id])
    assert code is ExitCode.SUCCESS, err
    assert snapshot_tree(ws) == before


def test_cli_copy_and_remove_apply_and_undo(tmp_path: Path) -> None:
    """Real-disk prepare copy and prepare remove apply and undo cleanly."""
    ws, guide, _original = _seed_guide_workspace(tmp_path)
    before = snapshot_tree(ws)

    code, out, err = run_cli(
        [
            "-W",
            str(ws),
            "prepare",
            "copy",
            "docs/guide.md/# Guide/## Alpha",
            "alpha.md",
            "-F",
            "json",
        ]
    )
    assert code is ExitCode.SUCCESS, err
    copy_id = json.loads(out)["edit_id"]
    code, _, err = run_cli(["-W", str(ws), "apply", copy_id])
    assert code is ExitCode.SUCCESS, err
    assert (ws / "alpha.md").read_text(encoding="utf-8").startswith("# Alpha\n")
    code, _, err = run_cli(["-W", str(ws), "undo", copy_id])
    assert code is ExitCode.SUCCESS, err
    assert snapshot_tree(ws) == before

    code, out, err = run_cli(
        ["-W", str(ws), "prepare", "remove", "docs/guide.md", "-F", "json"]
    )
    assert code is ExitCode.SUCCESS, err
    rm_id = json.loads(out)["edit_id"]
    code, _, err = run_cli(["-W", str(ws), "apply", rm_id])
    assert code is ExitCode.SUCCESS, err
    assert not guide.exists()
    code, _, err = run_cli(["-W", str(ws), "undo", rm_id])
    assert code is ExitCode.SUCCESS, err
    assert snapshot_tree(ws) == before


def test_cli_gc_guards_and_json_error_on_real_disk(tmp_path: Path) -> None:
    """gc --include-busy --all fails, --error-format json reports EDIT_EXPIRED, gc --older-than 0s sweeps."""
    ws, _, _ = _seed_guide_workspace(tmp_path)

    code, _, err = run_cli(["-W", str(ws), "gc", "--include-busy", "--all"])
    assert code is ExitCode.INVALID_INPUT
    assert "INVALID_OPERATION" in err or "single workspace" in err.lower()

    code, _, err = run_cli(
        ["-W", str(ws), "--error-format", "json", "apply", "deadbeef"]
    )
    assert code is ExitCode.CONFLICT
    err_payload = json.loads(err)
    assert err_payload["error"] == "TransactionError"
    assert err_payload["code"] == "EDIT_EXPIRED"

    code, _, err = run_cli(
        ["-W", str(ws), "prepare", "insert", "new.md"],
        stdin="# New\n\nBody.\n",
    )
    assert code is ExitCode.SUCCESS, err
    code, out, err = run_cli(["-W", str(ws), "gc", "--older-than", "0s", "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    assert json.loads(out)["removed"] >= 1


async def test_cli_and_mcp_share_sqlite_transaction_store(tmp_path: Path) -> None:
    """Preview via CLI, apply via FastMCP, and undo via CLI using shared global state.db."""
    ws = tmp_path / "shared"
    ws.mkdir()
    doc = ws / "note.md"
    original = b"# Note\n\nBefore.\n"
    doc.write_bytes(original)

    code, out, err = run_cli(
        [
            "-W",
            str(ws),
            "prepare",
            "update",
            "note.md/# Note",
            "--scope",
            "body",
            "--old",
            "Before.",
            "--new",
            "After.",
            "-F",
            "json",
        ]
    )
    assert code is ExitCode.SUCCESS, err
    edit_id = json.loads(out)["edit_id"]
    assert not (ws / ".mdrefit").exists()

    async with Client(mcp) as client:
        applied = await call_ok(
            client, "apply_edit", {"edit_id": edit_id, "workspace": str(ws)}
        )
    assert applied["status"] == "applied"
    assert doc.read_bytes() == b"# Note\n\nAfter.\n"

    code, out, err = run_cli(["-W", str(ws), "undo", edit_id, "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    assert json.loads(out)["status"] == "undone"
    assert doc.read_bytes() == original


def test_python_module_entry_point_smoke(tmp_path: Path) -> None:
    """Subprocess `python -m mdrefit` returns exit 2 without command and UTF-8 tree with query."""
    env = os.environ.copy()
    env[WORKSPACE_ROOT_ENV] = str(tmp_path)
    missing = subprocess.run(
        [sys.executable, "-m", "mdrefit"],
        cwd=tmp_path,
        capture_output=True,
        check=False,
        timeout=30,
        env=env,
    )
    assert missing.returncode == 2
    assert b"missing command" in missing.stderr

    (tmp_path / "guide.md").write_text("# Café\n\nBody.\n", encoding="utf-8")
    ok = subprocess.run(
        [sys.executable, "-m", "mdrefit", "-W", str(tmp_path), "query", "-F", "tree"],
        cwd=tmp_path,
        capture_output=True,
        check=False,
        timeout=30,
        env=env,
    )
    assert ok.returncode == 0, ok.stderr
    assert "Café" in ok.stdout.decode("utf-8")


def test_cli_status_and_relative_stack_refs_real_disk(atlas_dir: Path) -> None:
    """Real-disk prepare move -> status (-1, +A -R) -> prepare -1 -> apply -1 -> undo -1."""
    before = snapshot_tree(atlas_dir)

    code, out, err = run_cli(
        [
            "-W",
            str(atlas_dir),
            "prepare",
            "move",
            "docs/tutorials",
            "guides/tutorials",
            "-F",
            "json",
        ]
    )
    assert code is ExitCode.SUCCESS, err
    edit_id = json.loads(out)["edit_id"]

    code, status_out, err = run_cli(["-W", str(atlas_dir), "status", "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    rows = json.loads(status_out)
    assert len(rows) == 1
    assert rows[0]["ref"] == "-1"
    assert rows[0]["edit_id"] == edit_id
    assert rows[0]["status"] == "pending"
    assert rows[0]["diff_stats"] == "+16 -16"

    code, preview_out, err = run_cli(
        ["-W", str(atlas_dir), "prepare", "-1", "--diff", "full", "-F", "json"]
    )
    assert code is ExitCode.SUCCESS, err
    assert json.loads(preview_out)["edit_id"] == edit_id

    code, apply_out, err = run_cli(["-W", str(atlas_dir), "apply", "-1", "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    assert json.loads(apply_out)["status"] == "applied"
    assert not (atlas_dir / "docs" / "tutorials").exists()
    assert (atlas_dir / "guides" / "tutorials" / "index.md").exists()

    code, status_out, err = run_cli(["-W", str(atlas_dir), "status", "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    assert json.loads(status_out)[0]["status"] == "committed"

    code, undo_out, err = run_cli(["-W", str(atlas_dir), "undo", "-1", "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    assert json.loads(undo_out)["status"] == "undone"
    assert snapshot_tree(atlas_dir) == before

    code, status_out, err = run_cli(["-W", str(atlas_dir), "status", "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    assert json.loads(status_out) == []

    code, _, err = run_cli(["-W", str(atlas_dir), "undo", "-1"])
    assert code is ExitCode.CONFLICT
    assert "EDIT_EXPIRED" in err
