"""Resolve retained edits and protect user changes during retries."""

from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport
from inline_snapshot import Is, snapshot

from tests.mcp.helpers import call_error_payload, call_ok

_ZERO_STATS = {"modified": 0, "added": 0, "deleted": 0, "moved": 0}


async def _prepare_body_edit(
    mcp_client: Client[FastMCPTransport], *, old: str, new: str
) -> str:
    update = {
        "op": "update",
        "paths": ["guide.md/# Guide"],
        "scope": "body",
        "old": old,
        "new": new,
    }
    preview = await call_ok(mcp_client, "prepare_edit", {"operations": [update]})
    edit_id = preview["edit_id"]
    assert isinstance(edit_id, str)
    return edit_id


async def test_short_references_select_the_same_edit_and_return_its_full_id(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    guide = workspace / "guide.md"
    guide.write_bytes(b"# Guide\n\nOriginal body.\n")
    edit_id = await _prepare_body_edit(mcp_client, old="Original", new="Revised")

    preview = await call_ok(mcp_client, "query", {"root": "-1"})
    assert preview["edit_id"] == edit_id

    applied = await call_ok(mcp_client, "apply_edit", {"edit_id": edit_id[:3]})
    assert applied["edit_id"] == edit_id
    assert guide.read_bytes() == b"# Guide\n\nRevised body.\n"

    reverse = await call_ok(mcp_client, "query", {"root": edit_id[:7]})
    assert reverse["edit_id"] == edit_id
    assert reverse["mode"] == "undo_preview"

    undone = await call_ok(mcp_client, "undo_edit", {"edit_id": "-1"})
    assert undone["edit_id"] == edit_id
    assert guide.read_bytes() == b"# Guide\n\nOriginal body.\n"


async def test_undo_retains_a_pending_edit_and_ignores_an_unknown_id(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    guide = workspace / "guide.md"
    guide.write_text("# Guide\n\nOriginal body.\n", encoding="utf-8")

    pending_id = await _prepare_body_edit(mcp_client, old="Original", new="Revised")
    undone = await call_ok(mcp_client, "undo_edit", {"edit_id": pending_id})
    assert undone == snapshot(
        {
            "edit_id": Is(pending_id),
            "status": "undone",
            "stats": Is(_ZERO_STATS),
            "replacements": None,
            "warnings": [],
        }
    )
    assert guide.read_text(encoding="utf-8") == "# Guide\n\nOriginal body.\n"

    noop = await call_ok(mcp_client, "undo_edit", {"edit_id": "01234567"})
    assert noop == snapshot(
        {
            "edit_id": "01234567",
            "status": "noop",
            "stats": Is(_ZERO_STATS),
            "replacements": None,
            "warnings": [],
        }
    )

    retained = await call_ok(mcp_client, "query", {"root": "-1"})
    assert retained["edit_id"] == pending_id
    assert retained["mode"] == "preview"


async def test_apply_distinguishes_changed_files_from_an_unknown_edit_id(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    guide = workspace / "guide.md"
    guide.write_text("# Guide\n\nOriginal body.\n", encoding="utf-8")

    pending_id = await _prepare_body_edit(mcp_client, old="Original", new="Updated")
    external = b"# Guide\n\nExternally edited.\n"
    guide.write_bytes(external)

    stale = await call_error_payload(mcp_client, "apply_edit", {"edit_id": pending_id})
    assert stale == snapshot(
        {
            "error": "TransactionError",
            "code": "FILE_CHANGED",
            "message": "FILE_CHANGED: No match in guide.md/# Guide (scope=body).",
            "reason": "missing",
        }
    )
    assert guide.read_bytes() == external

    expired = await call_error_payload(
        mcp_client, "apply_edit", {"edit_id": "deadbeef"}
    )
    assert expired == snapshot(
        {
            "error": "TransactionError",
            "code": "EDIT_EXPIRED",
            "message": "EDIT_EXPIRED: Edit ID 'deadbeef' not found or expired.",
        }
    )
    assert guide.read_bytes() == external


async def test_apply_retry_verifies_the_edit_and_undo_rejects_later_changes(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    guide = workspace / "guide.md"
    guide.write_text("# Guide\n\nExternally edited.\n", encoding="utf-8")

    edit_id = await _prepare_body_edit(mcp_client, old="Externally", new="Cleanly")
    ref: dict[str, object] = {"edit_id": edit_id}
    applied = await call_ok(mcp_client, "apply_edit", ref)
    assert applied == snapshot(
        {
            "edit_id": Is(edit_id),
            "status": "applied",
            "stats": {"modified": 1, "added": 0, "deleted": 0, "moved": 0},
            "replacements": 1,
            "warnings": [],
        }
    )
    applied_bytes = guide.read_bytes()
    assert b"Cleanly edited." in applied_bytes

    verified = await call_ok(mcp_client, "apply_edit", ref)
    assert verified == snapshot(
        {
            "edit_id": Is(edit_id),
            "status": "verified",
            "stats": Is(_ZERO_STATS),
            "replacements": 1,
            "warnings": [],
        }
    )
    assert guide.read_bytes() == applied_bytes

    external = b"# Guide\n\nRewritten after commit.\n"
    guide.write_bytes(external)
    undo_drift = await call_error_payload(mcp_client, "undo_edit", ref)
    assert undo_drift == snapshot(
        {
            "error": "TransactionError",
            "code": "UNDO_FILE_CHANGED",
            "message": "UNDO_FILE_CHANGED: Scoped occurrence count changed",
            "reason": "modified",
        }
    )
    assert guide.read_bytes() == external


@pytest.mark.parametrize(
    ("tool_name", "argument"),
    [("apply_edit", "edit_id"), ("undo_edit", "edit_id"), ("query", "root")],
)
async def test_edit_id_from_another_workspace_is_reported_as_expired(
    mcp_client: Client[FastMCPTransport], workspace: Path, tool_name: str, argument: str
) -> None:
    guide = workspace / "guide.md"
    guide.write_text("# Guide\n\nAlpha.\n", encoding="utf-8")
    edit_id = await _prepare_body_edit(mcp_client, old="Alpha", new="Beta")

    other_ws = workspace.parent / "other_ws"
    other_ws.mkdir()
    wrong = await call_error_payload(
        mcp_client, tool_name, {argument: edit_id, "workspace": str(other_ws)}
    )
    assert wrong == snapshot(
        {
            "error": "TransactionError",
            "code": "EDIT_EXPIRED",
            "message": "EDIT_EXPIRED: Transaction belongs to another workspace.",
        }
    )
