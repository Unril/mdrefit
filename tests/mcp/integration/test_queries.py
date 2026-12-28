"""MCP validation and projection through the in-memory workspace."""

import pytest
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport
from fastmcp.exceptions import ToolError
from inline_snapshot import snapshot

from tests.mcp.helpers import call_error_payload, call_ok


@pytest.mark.parametrize("limit", [0, 1001])
async def test_reject_out_of_range_limit(
    mcp_client: Client[FastMCPTransport], limit: int
) -> None:
    with pytest.raises(ToolError, match="limit"):
        await mcp_client.call_tool("query", {"limit": limit})


async def test_query_rejects_nonfinite_projection(
    mcp_client: Client[FastMCPTransport],
) -> None:
    error = await call_error_payload(
        mcp_client, "query", {"root": "guide.md", "select": "{data: [infinite]}"}
    )
    assert error["code"] == "INVALID_QUERY"


async def test_live_query_forwards_paging_and_projection(
    mcp_client: Client[FastMCPTransport],
) -> None:
    page = await call_ok(
        mcp_client,
        "query",
        {"root": "guide.md", "select": "walk_nodes | .path", "skip": 1, "limit": 1},
    )
    assert page == snapshot(
        {
            "items": ["guide.md/# Guide"],
            "truncated": False,
            "next_skip": None,
            "meta": None,
        }
    )
