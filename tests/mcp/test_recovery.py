"""Integration tests for MCP conflict detection, idempotent retry, expiry, and manual recovery."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport

from mdrefit.errors import TransactionCode, TransactionError
from mdrefit.storage.batch import FileBatch, PhysicalEvidence
from mdrefit.storage.filesystem import FileSystem
from mdrefit.storage.locks import WorkspaceLock

from .helpers import call_error_payload, call_ok

_ZERO_STATS = {"modified": 0, "added": 0, "deleted": 0, "moved": 0}


async def _prepare_body_edit(
    mcp_client: Client[FastMCPTransport], old: str, new: str
) -> str:
    preview = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "update",
                "target": "guide.md/# Guide",
                "scope": "body",
                "old": old,
                "new": new,
            }
        },
    )
    return str(preview["edit_id"])


async def test_short_references_select_the_same_edit_and_return_its_full_id(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    guide = workspace / "guide.md"
    guide.write_bytes(b"# Guide\n\nOriginal body.\n")
    edit_id = await _prepare_body_edit(mcp_client, "Original", "Revised")

    preview = await call_ok(mcp_client, "prepare_edit", {"edit_id": "-1"})
    assert preview["edit_id"] == edit_id
    applied = await call_ok(mcp_client, "apply_edit", {"edit_id": edit_id[:3]})
    assert applied["edit_id"] == edit_id
    assert guide.read_bytes() == b"# Guide\n\nRevised body.\n"
    reverse = await call_ok(mcp_client, "prepare_edit", {"edit_id": edit_id[:7]})
    assert reverse["mode"] == "undo_preview"
    undone = await call_ok(mcp_client, "undo_edit", {"edit_id": "-1"})
    assert undone["edit_id"] == edit_id
    assert guide.read_bytes() == b"# Guide\n\nOriginal body.\n"


@pytest.mark.parametrize("tool", ["prepare_edit", "apply_edit", "undo_edit"])
async def test_bad_reference_fails_before_workspace_access(
    mcp_client: Client[FastMCPTransport], tmp_path: Path, tool: str
) -> None:
    error = await call_error_payload(
        mcp_client, tool, {"workspace": str(tmp_path / "missing"), "edit_id": "-01"}
    )
    assert error["code"] == "INVALID_OPERATION"


async def test_mcp_undo_discards_pending_and_noops_absent_id(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """undo_edit discards pending IDs without disk writes and NOOPs absent valid 8-hex IDs."""
    guide = workspace / "guide.md"
    guide.write_text("# Guide\n\nOriginal body.\n", encoding="utf-8")

    pending_id = await _prepare_body_edit(mcp_client, "Original", "Discarded")
    discarded = await call_ok(mcp_client, "undo_edit", {"edit_id": pending_id})
    assert discarded["status"] == "discarded"
    assert discarded["stats"] == _ZERO_STATS
    assert guide.read_text(encoding="utf-8") == "# Guide\n\nOriginal body.\n"

    noop = await call_ok(mcp_client, "undo_edit", {"edit_id": "01234567"})
    assert noop["status"] == "noop"
    assert noop["stats"] == _ZERO_STATS


async def test_mcp_apply_rejects_external_edit_with_file_changed(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """External modification before apply fails with FILE_CHANGED and Reason.MISSING."""
    guide = workspace / "guide.md"
    guide.write_text("# Guide\n\nOriginal body.\n", encoding="utf-8")

    pending_id = await _prepare_body_edit(mcp_client, "Original", "Updated")
    guide.write_text("# Guide\n\nExternally edited.\n", encoding="utf-8")
    stale = await call_error_payload(mcp_client, "apply_edit", {"edit_id": pending_id})
    assert stale["error"] == "TransactionError"
    assert stale["code"] == "FILE_CHANGED"
    assert stale["reason"] == "missing"

    expired = await call_error_payload(
        mcp_client, "apply_edit", {"edit_id": "deadbeef"}
    )
    assert expired["error"] == "TransactionError"
    assert expired["code"] == "EDIT_EXPIRED"


async def test_mcp_apply_retry_verifies_idempotently_and_undo_detects_drift(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """Re-applying a committed edit returns verified without writing; undo rejects post-commit drift."""
    guide = workspace / "guide.md"
    guide.write_text("# Guide\n\nExternally edited.\n", encoding="utf-8")

    edit_id = await _prepare_body_edit(mcp_client, "Externally", "Cleanly")
    applied = await call_ok(mcp_client, "apply_edit", {"edit_id": edit_id})
    assert applied["status"] == "applied"
    applied_bytes = guide.read_bytes()
    assert b"Cleanly edited." in applied_bytes

    verified = await call_ok(mcp_client, "apply_edit", {"edit_id": edit_id})
    assert verified["status"] == "verified"
    assert verified["stats"] == _ZERO_STATS
    assert guide.read_bytes() == applied_bytes

    guide.write_text("# Guide\n\nRewritten after commit.\n", encoding="utf-8")
    undo_drift = await call_error_payload(mcp_client, "undo_edit", {"edit_id": edit_id})
    assert undo_drift["error"] == "TransactionError"
    assert undo_drift["code"] == "UNDO_FILE_CHANGED"


@pytest.mark.parametrize("tool_name", ["apply_edit", "undo_edit", "prepare_edit"])
async def test_mcp_wrong_workspace_id_fails_fast_with_edit_expired(
    mcp_client: Client[FastMCPTransport], workspace: Path, tool_name: str
) -> None:
    """A valid 8-hex ID belonging to another workspace fails fast with EDIT_EXPIRED."""
    guide = workspace / "guide.md"
    guide.write_text("# Guide\n\nAlpha.\n", encoding="utf-8")
    edit_id = await _prepare_body_edit(mcp_client, "Alpha", "Beta")

    other_ws = workspace.parent / "other_ws"
    other_ws.mkdir()
    wrong = await call_error_payload(
        mcp_client, tool_name, {"edit_id": edit_id, "workspace": str(other_ws)}
    )
    assert wrong["error"] == "TransactionError"
    assert wrong["code"] == "EDIT_EXPIRED"


async def test_mcp_edit_incomplete_persists_busy_in_sqlite(
    mcp_client: Client[FastMCPTransport],
    workspace: Path,
) -> None:
    """Uncertain post-write verification persists busy=1 in global SQLite state.db."""
    guide = workspace / "guide.md"
    guide.write_text("# Guide\n\nAlpha.\n", encoding="utf-8")
    edit_id = await _prepare_body_edit(mcp_client, "Alpha.", "Beta.")

    db_path = Path(os.environ["MDREFIT_STATE_DIR"]) / "state.db"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "CREATE TRIGGER fail_commit_update "
            "BEFORE UPDATE OF status ON transactions "
            "WHEN NEW.status = 'committed' "
            "BEGIN SELECT RAISE(ABORT, 'Simulated post-publish SQLite failure.'); END;"
        )
        conn.commit()

    err = await call_error_payload(mcp_client, "apply_edit", {"edit_id": edit_id})
    assert err["error"] == "TransactionError"
    assert err["code"] == "EDIT_INCOMPLETE"
    assert not (workspace / ".mdrefit").exists()

    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT busy FROM transactions WHERE edit_id = ?", (edit_id,)
        ).fetchone()
    assert row == (1,)

    for tool_name in ("apply_edit", "undo_edit"):
        blocked = await call_error_payload(mcp_client, tool_name, {"edit_id": edit_id})
        assert blocked["error"] == "TransactionError"
        assert blocked["code"] == "EDIT_INCOMPLETE"


async def test_mcp_edit_incomplete_uncertain_paths_workspace_busy_and_malformed_id(
    mcp_client: Client[FastMCPTransport],
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """uncertain_paths via apply_edit, WORKSPACE_BUSY under lock, and malformed edit_id."""
    guide = workspace / "guide.md"
    guide.write_text("# Guide\n\nAlpha.\n", encoding="utf-8")

    for tool_name in ("apply_edit", "undo_edit", "prepare_edit"):
        bad_id = await call_error_payload(
            mcp_client, tool_name, {"edit_id": "not-hex!"}
        )
        assert bad_id["error"] == "InputError"
        assert bad_id["code"] == "INVALID_OPERATION"

    edit_id = await _prepare_body_edit(mcp_client, "Alpha.", "Beta.")

    def busy_enter(_self: WorkspaceLock) -> WorkspaceLock:
        raise TransactionError(
            TransactionCode.WORKSPACE_BUSY, "Another edit holds the workspace lock."
        )

    with monkeypatch.context() as mp:
        mp.setattr(WorkspaceLock, "__enter__", busy_enter)
        busy = await call_error_payload(mcp_client, "apply_edit", {"edit_id": edit_id})
    assert busy["error"] == "TransactionError"
    assert busy["code"] == "WORKSPACE_BUSY"

    def uncertain_publish(_self: FileSystem, _batch: FileBatch) -> PhysicalEvidence:
        raise TransactionError(
            TransactionCode.EDIT_INCOMPLETE,
            "Inspect 'guide.md' manually.",
            uncertain_paths=("guide.md",),
        )

    monkeypatch.setattr(FileSystem, "publish", uncertain_publish)
    err = await call_error_payload(mcp_client, "apply_edit", {"edit_id": edit_id})
    assert err["error"] == "TransactionError"
    assert err["code"] == "EDIT_INCOMPLETE"
    assert err["uncertain_paths"] == ["guide.md"]

    db_path = Path(os.environ["MDREFIT_STATE_DIR"]) / "state.db"
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT busy, uncertain_paths FROM transactions WHERE edit_id = ?",
            (edit_id,),
        ).fetchone()
    assert row == (1, '["guide.md"]')

    follow_up = await call_error_payload(mcp_client, "apply_edit", {"edit_id": edit_id})
    assert follow_up["error"] == "TransactionError"
    assert follow_up["code"] == "EDIT_INCOMPLETE"
    assert follow_up["uncertain_paths"] == ["guide.md"]
