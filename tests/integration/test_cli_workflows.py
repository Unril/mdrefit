"""End-to-end real-disk CLI workflows, pipelines, CLI+MCP interop, and module smoke."""

import json
import os
import shutil
import subprocess
import sys
from io import StringIO
from pathlib import Path

from fastmcp import Client

from mdrefit.cli import ExitCode, main
from mdrefit.cli.context import CliDependencies
from mdrefit.mcp import mcp
from mdrefit.storage.workspace import WORKSPACE_ROOT_ENV
from tests.mcp.helpers import call_ok

ATLAS = Path(__file__).resolve().parents[1] / "fixtures" / "workspace"


def _run(argv: list[str], *, stdin: str = "") -> tuple[ExitCode, str, str]:
    out = StringIO()
    err = StringIO()
    deps = CliDependencies(stdin=StringIO(stdin), stdout=out, stderr=err, is_tty=False)
    code = main(argv, deps=deps)
    return code, out.getvalue(), err.getvalue()


def test_read_only_cli_commands_never_create_state_dir(tmp_path: Path) -> None:
    """query and check-links leave copied Atlas workspace without `.mdrefit/` or state.db."""
    ws = tmp_path / "atlas"
    shutil.copytree(ATLAS, ws)
    state_dir = ws / ".mdrefit"
    global_db = Path(os.environ["MDREFIT_STATE_DIR"]) / "state.db"

    code, out, err = _run(["-W", str(ws), "query", "docs", "--heading-depth", "0"])
    assert code is ExitCode.SUCCESS, err
    assert "docs/setup.md" in out

    code, out, err = _run(["-W", str(ws), "check-links", "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    assert json.loads(out) == []
    assert "meta: scanned=" in err

    code, out, err = _run(
        ["-W", str(ws), "query", "--template", "links", "--slurp", "-s", "length"]
    )
    assert code is ExitCode.SUCCESS, err
    assert json.loads(out)[0] > 0
    assert not state_dir.exists()
    assert not global_db.exists()


def test_cli_full_prepare_apply_undo_patch_pipeline_status_and_gc(
    tmp_path: Path,
) -> None:
    """Real-disk prepare -> apply -> undo round trips across all ops, -F patch, status, and gc."""
    ws = tmp_path / "ws"
    (ws / "docs").mkdir(parents=True)
    guide = ws / "docs" / "guide.md"
    original = b"# Guide\n\nIntro line.\n\n## Alpha\n\nOld alpha.\n"
    guide.write_bytes(original)

    # 1. prepare update -> re-preview (-F patch) -> apply -> undo preview -> undo.
    code, out, err = _run(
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

    code, patch_out, err = _run(
        ["-W", str(ws), "--color", "always", "prepare", edit_id, "-F", "patch"]
    )
    assert code is ExitCode.SUCCESS, err
    assert "\x1b[" not in patch_out
    assert "-Old alpha." in patch_out
    assert "+New alpha." in patch_out

    code, out, err = _run(["-W", str(ws), "status", "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    assert any(row["edit_id"] == edit_id for row in json.loads(out))

    code, out, err = _run(["-W", str(ws), "apply", edit_id, "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    assert json.loads(out)["status"] == "applied"
    assert b"New alpha." in guide.read_bytes()

    code, out, err = _run(["-W", str(ws), "prepare", edit_id, "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    assert json.loads(out)["mode"] == "undo_preview"

    code, out, err = _run(["-W", str(ws), "undo", edit_id, "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    assert json.loads(out)["status"] == "undone"
    assert guide.read_bytes() == original

    # 2. prepare patch -> apply -> undo.
    code, out, err = _run(
        ["-W", str(ws), "prepare", "patch", "docs/guide.md", "-F", "json"],
        stdin="@@ ## Alpha\n-Old alpha.\n+Patched alpha.\n",
    )
    assert code is ExitCode.SUCCESS, err
    patch_id = json.loads(out)["edit_id"]
    code, _, err = _run(["-W", str(ws), "apply", patch_id])
    assert code is ExitCode.SUCCESS, err
    assert b"Patched alpha." in guide.read_bytes()
    code, _, err = _run(["-W", str(ws), "undo", patch_id])
    assert code is ExitCode.SUCCESS, err
    assert guide.read_bytes() == original

    # 3. Pipeline: query ndjson -> prepare move --from-json - -> apply -> undo.
    code, ndjson, err = _run(["-W", str(ws), "query", "docs", "--heading-depth", "0"])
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
    code, out, err = _run(
        ["-W", str(ws), "prepare", "move", "--from-json", "-", "-F", "json"],
        stdin="\n".join(batch_lines) + "\n",
    )
    assert code is ExitCode.SUCCESS, err
    move_id = json.loads(out)["edit_id"]
    code, _, err = _run(["-W", str(ws), "apply", move_id])
    assert code is ExitCode.SUCCESS, err
    assert not guide.exists()
    assert (ws / "archive" / "guide.md").read_bytes() == original
    code, _, err = _run(["-W", str(ws), "undo", move_id])
    assert code is ExitCode.SUCCESS, err
    assert guide.read_bytes() == original

    # 4. prepare copy + prepare remove + apply + undo.
    code, out, err = _run(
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
    code, _, err = _run(["-W", str(ws), "apply", copy_id])
    assert code is ExitCode.SUCCESS, err
    assert (ws / "alpha.md").read_text(encoding="utf-8").startswith("# Alpha\n")
    code, _, err = _run(["-W", str(ws), "undo", copy_id])
    assert code is ExitCode.SUCCESS, err
    assert not (ws / "alpha.md").exists()

    code, out, err = _run(
        ["-W", str(ws), "prepare", "remove", "docs/guide.md", "-F", "json"]
    )
    assert code is ExitCode.SUCCESS, err
    rm_id = json.loads(out)["edit_id"]
    code, _, err = _run(["-W", str(ws), "apply", rm_id])
    assert code is ExitCode.SUCCESS, err
    assert not guide.exists()
    code, _, err = _run(["-W", str(ws), "undo", rm_id])
    assert code is ExitCode.SUCCESS, err
    assert guide.read_bytes() == original

    # 5. gc --include-busy --all rejected with INVALID_INPUT.
    code, _, err = _run(["-W", str(ws), "gc", "--include-busy", "--all"])
    assert code is ExitCode.INVALID_INPUT
    assert "INVALID_OPERATION" in err or "single workspace" in err.lower()

    # 6. --error-format json on real-disk failure.
    code, _, err = _run(["-W", str(ws), "--error-format", "json", "apply", "deadbeef"])
    assert code is ExitCode.CONFLICT
    err_payload = json.loads(err)
    assert err_payload["error"] == "TransactionError"
    assert err_payload["code"] == "EDIT_EXPIRED"

    # 7. insert preview left unapplied -> gc --older-than 0s removes it.
    code, _, err = _run(
        ["-W", str(ws), "prepare", "insert", "new.md"],
        stdin="# New\n\nBody.\n",
    )
    assert code is ExitCode.SUCCESS, err
    code, out, err = _run(["-W", str(ws), "gc", "--older-than", "0s", "-F", "json"])
    assert code is ExitCode.SUCCESS, err
    assert json.loads(out)["removed"] >= 1


async def test_cli_and_mcp_share_sqlite_transaction_store(tmp_path: Path) -> None:
    """Preview via CLI, apply via FastMCP, and undo via CLI using shared global state.db."""
    ws = tmp_path / "shared"
    ws.mkdir()
    doc = ws / "note.md"
    original = b"# Note\n\nBefore.\n"
    doc.write_bytes(original)

    code, out, err = _run(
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

    code, out, err = _run(["-W", str(ws), "undo", edit_id, "-F", "json"])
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
