"""Compact helpers for calling FastMCP tools, decoding payloads, and inspecting store state."""

import json
from typing import Any, cast

from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport
from mcp.types import TextContent


async def call_ok(
    client: Client[FastMCPTransport],
    name: str,
    args: dict[str, object] | None = None,
    *,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Invoke a tool expecting success and return its structured JSON dict."""
    __tracebackhide__ = True
    result = await client.call_tool(name, args or {}, meta=meta)
    assert not result.is_error
    assert result.structured_content is not None
    return result.structured_content


async def call_error_payload(
    client: Client[FastMCPTransport],
    name: str,
    args: dict[str, object] | None = None,
    *,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Invoke a tool expecting an MdrefitError JSON payload inside ToolError."""
    __tracebackhide__ = True
    result = await client.call_tool(name, args or {}, meta=meta, raise_on_error=False)
    assert result.is_error
    (block,) = result.content
    assert isinstance(block, TextContent)
    return cast(dict[str, Any], json.loads(block.text))
