"""Generate Markdown from a query and recheck its inputs before applying."""

from pathlib import Path

from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport

from tests.mcp.helpers import call_error_payload, call_ok


async def test_generated_copy_reads_prior_step_and_rechecks_output(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    guide = workspace / "guide.md"
    original = b"# Guide\n\n## Setup\n"
    guide.write_bytes(original)
    index = workspace / "index.md"

    rename = {
        "op": "update",
        "paths": ["guide.md/# Guide/## Setup"],
        "scope": "heading",
        "old": "Setup",
        "new": "Install",
    }
    generate_index = {
        "op": "copy",
        "paths": ["guide.md"],
        "destination": "index.md",
        "select": 'walk_nodes | sections | select(.level == 2) | "- " + .title',
    }
    preview = await call_ok(
        mcp_client,
        "prepare_edit",
        {"operations": [rename, generate_index], "select": ".operations[]"},
    )
    assert preview["items"] == [
        "update: guide.md/# Guide/## Setup",
        "generate: guide.md -> index.md",
    ]
    ref = {"edit_id": preview["edit_id"]}
    assert not index.exists()
    assert guide.read_bytes() == original

    # A new heading would change the generated index after review.
    changed = original + b"\n## More\n"
    guide.write_bytes(changed)
    error = await call_error_payload(mcp_client, "apply_edit", ref)
    assert error["code"] == "FILE_CHANGED"
    assert not index.exists()
    assert guide.read_bytes() == changed

    guide.write_bytes(original)
    await call_ok(mcp_client, "apply_edit", ref)
    assert guide.read_bytes() == b"# Guide\n\n## Install\n"
    assert index.read_bytes() == b"- Install"

    await call_ok(mcp_client, "undo_edit", ref)
    assert not index.exists()
    assert guide.read_bytes() == original


async def test_generated_update_rejects_non_string_without_saving(
    mcp_client: Client[FastMCPTransport], workspace: Path
) -> None:
    path = workspace / "guide.md"
    path.write_bytes(b"# Start\n")
    update = {
        "op": "update",
        "paths": ["guide.md"],
        "scope": "body",
        "new": {"root": "guide.md", "select": ".children[].level"},
    }
    error = await call_error_payload(
        mcp_client, "prepare_edit", {"operations": [update]}
    )
    assert error["code"] == "INVALID_QUERY"
    missing = await call_error_payload(mcp_client, "query", {"root": "-1"})
    assert missing["code"] == "EDIT_EXPIRED"
    assert path.read_bytes() == b"# Start\n"
