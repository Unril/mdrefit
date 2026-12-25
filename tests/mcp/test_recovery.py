"""Integration tests for MCP conflict detection, idempotent retry, expiry, and manual recovery."""

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport

from mdrefit.errors import Reason, TransactionCode, TransactionError
from mdrefit.mcp import format_mcp_error
from mdrefit.storage.batch import FileBatch, PhysicalEvidence
from mdrefit.storage.filesystem import FileSystem
from mdrefit.storage.locks import WorkspaceLock

from .helpers import call_error_payload, call_ok

_ZERO_STATS = {"modified": 0, "added": 0, "deleted": 0, "moved": 0}


async def test_mcp_file_changed_idempotent_retry_discard_and_noop_undo(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    """Verify pending discard, FILE_CHANGED, verified retry, UNDO_FILE_CHANGED, NOOP undo, and wrong-workspace."""
    guide = workspace / "guide.md"
    guide.write_text("# Guide\n\nOriginal body.\n", encoding="utf-8")

    # Undo on pending ID discards it immediately without writing disk.
    pending_discard = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "update",
                "target": "guide.md/# Guide",
                "scope": "body",
                "old": "Original",
                "new": "Discarded",
            }
        },
    )
    discarded = await call_ok(
        mcp_client, "undo_edit", {"edit_id": pending_discard["edit_id"]}
    )
    assert discarded["status"] == "discarded"
    assert discarded["stats"] == _ZERO_STATS
    assert guide.read_text(encoding="utf-8") == "# Guide\n\nOriginal body.\n"

    # Undo on absent valid 8-hex ID returns NOOP idempotently.
    noop = await call_ok(mcp_client, "undo_edit", {"edit_id": "01234567"})
    assert noop["status"] == "noop"
    assert noop["stats"] == _ZERO_STATS

    # External edit before apply fails with FILE_CHANGED.
    pending = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "update",
                "target": "guide.md/# Guide",
                "scope": "body",
                "old": "Original",
                "new": "Updated",
            }
        },
    )
    guide.write_text("# Guide\n\nExternally edited.\n", encoding="utf-8")
    stale = await call_error_payload(
        mcp_client, "apply_edit", {"edit_id": pending["edit_id"]}
    )
    assert stale["error"] == "TransactionError"
    assert stale["code"] == "FILE_CHANGED"
    assert stale["reason"] == "missing"

    # Fresh edit applies and retries idempotently without writing.
    fresh = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "update",
                "target": "guide.md/# Guide",
                "scope": "body",
                "old": "Externally",
                "new": "Cleanly",
            }
        },
    )
    applied = await call_ok(mcp_client, "apply_edit", {"edit_id": fresh["edit_id"]})
    assert applied["status"] == "applied"
    applied_bytes = guide.read_bytes()
    assert b"Cleanly edited." in applied_bytes

    verified = await call_ok(mcp_client, "apply_edit", {"edit_id": fresh["edit_id"]})
    assert verified["status"] == "verified"
    assert verified["stats"] == _ZERO_STATS
    assert guide.read_bytes() == applied_bytes

    # Wrong-workspace valid 8-hex ID fails fast with EDIT_EXPIRED on apply, undo, and prepare_edit.
    other_ws = workspace.parent / "other_ws"
    other_ws.mkdir()
    for tool_name in ("apply_edit", "undo_edit", "prepare_edit"):
        wrong = await call_error_payload(
            mcp_client,
            tool_name,
            {"edit_id": fresh["edit_id"], "workspace": str(other_ws)},
        )
        assert wrong["error"] == "TransactionError"
        assert wrong["code"] == "EDIT_EXPIRED"

    # External drift before undo fails with UNDO_FILE_CHANGED.
    guide.write_text("# Guide\n\nRewritten after commit.\n", encoding="utf-8")
    undo_drift = await call_error_payload(
        mcp_client, "undo_edit", {"edit_id": fresh["edit_id"]}
    )
    assert undo_drift["error"] == "TransactionError"
    assert undo_drift["code"] == "UNDO_FILE_CHANGED"

    # Absent edit_id on apply_edit reports EDIT_EXPIRED.
    expired = await call_error_payload(
        mcp_client, "apply_edit", {"edit_id": "deadbeef"}
    )
    assert expired["error"] == "TransactionError"
    assert expired["code"] == "EDIT_EXPIRED"


async def test_mcp_manual_recovery_persists_busy_in_sqlite(
    mcp_client: Client[FastMCPTransport],
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Uncertain post-write verification persists busy=1 in global SQLite state.db."""
    guide = workspace / "guide.md"
    guide.write_text("# Guide\n\nAlpha.\n", encoding="utf-8")
    preview = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "update",
                "target": "guide.md/# Guide",
                "scope": "body",
                "old": "Alpha.",
                "new": "Beta.",
            }
        },
    )

    from mdrefit.errors import StorageError, StorageErrorCode
    from mdrefit.persistence.store import SqliteTransactionStore

    def fail_finish_commit(
        _self: SqliteTransactionStore, _edit_id: object, _committed: object
    ) -> None:
        raise StorageError(
            StorageErrorCode.STORE_ERROR, "Simulated post-publish SQLite failure."
        )

    monkeypatch.setattr(SqliteTransactionStore, "_finish_commit", fail_finish_commit)
    err = await call_error_payload(
        mcp_client, "apply_edit", {"edit_id": preview["edit_id"]}
    )
    assert err["error"] == "TransactionError"
    assert err["code"] == "MANUAL_RECOVERY"
    assert not (workspace / ".mdrefit").exists()

    db_path = Path(os.environ["MDREFIT_STATE_DIR"]) / "state.db"
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT busy FROM transactions WHERE edit_id = ?",
            (preview["edit_id"],),
        ).fetchone()
    assert row == (1,)

    # Subsequent apply_edit and undo_edit reject the busy=1 row with MANUAL_RECOVERY.
    for tool_name in ("apply_edit", "undo_edit"):
        blocked = await call_error_payload(
            mcp_client, tool_name, {"edit_id": preview["edit_id"]}
        )
        assert blocked["error"] == "TransactionError"
        assert blocked["code"] == "MANUAL_RECOVERY"

    with_paths = json.loads(
        format_mcp_error(
            TransactionError(
                TransactionCode.MANUAL_RECOVERY,
                "Recovery uncertain",
                reason=Reason.MODIFIED,
                uncertain_paths=("guide.md",),
            )
        )
    )
    assert with_paths["uncertain_paths"] == ["guide.md"]


async def test_mcp_manual_recovery_uncertain_paths_workspace_busy_and_malformed_id(
    mcp_client: Client[FastMCPTransport],
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """uncertain_paths via apply_edit, WORKSPACE_BUSY under lock, and malformed edit_id."""
    guide = workspace / "guide.md"
    guide.write_text("# Guide\n\nAlpha.\n", encoding="utf-8")

    # Malformed edit_id rejected cleanly as InputError(INVALID_OPERATION).
    for tool_name in ("apply_edit", "undo_edit", "prepare_edit"):
        bad_id = await call_error_payload(
            mcp_client, tool_name, {"edit_id": "not-hex!"}
        )
        assert bad_id["error"] == "InputError"
        assert bad_id["code"] == "INVALID_OPERATION"

    preview = await call_ok(
        mcp_client,
        "prepare_edit",
        {
            "operation": {
                "op": "update",
                "target": "guide.md/# Guide",
                "scope": "body",
                "old": "Alpha.",
                "new": "Beta.",
            }
        },
    )

    # WORKSPACE_BUSY when another writer holds WorkspaceLock.
    def busy_enter(_self: WorkspaceLock) -> WorkspaceLock:
        raise TransactionError(
            TransactionCode.WORKSPACE_BUSY, "Another edit holds the workspace lock."
        )

    with monkeypatch.context() as mp:
        mp.setattr(WorkspaceLock, "__enter__", busy_enter)
        busy = await call_error_payload(
            mcp_client, "apply_edit", {"edit_id": preview["edit_id"]}
        )
    assert busy["error"] == "TransactionError"
    assert busy["code"] == "WORKSPACE_BUSY"

    # uncertain_paths propagated end-to-end from apply_edit.
    def uncertain_publish(_self: FileSystem, _batch: FileBatch) -> PhysicalEvidence:
        raise TransactionError(
            TransactionCode.MANUAL_RECOVERY,
            "Inspect 'guide.md' manually.",
            uncertain_paths=("guide.md",),
        )

    monkeypatch.setattr(FileSystem, "publish", uncertain_publish)
    err = await call_error_payload(
        mcp_client, "apply_edit", {"edit_id": preview["edit_id"]}
    )
    assert err["error"] == "TransactionError"
    assert err["code"] == "MANUAL_RECOVERY"
    assert err["uncertain_paths"] == ["guide.md"]
