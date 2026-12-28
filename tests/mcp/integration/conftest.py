"""FastMCP clients backed by in-memory workspaces."""

from collections.abc import AsyncGenerator

import pytest
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport

from mdrefit.mcp import create_server
from tests.mcp.integration.dependencies import make_deps


@pytest.fixture
async def mcp_client() -> AsyncGenerator[Client[FastMCPTransport]]:
    deps, _ = make_deps(
        {"/ws/a": {"guide.md": "# Guide\n\nBody.\n"}}, fallback_workspace="/ws/a"
    )
    async with Client(create_server(deps)) as client:
        yield client
