"""Real workspace fixtures for FastMCP end-to-end tests."""

from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport

from mdrefit.mcp import create_server
from mdrefit.storage.roots import WORKSPACE_ROOT_ENV


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Bind an empty isolated workspace via MCP_WORKSPACE_ROOT."""
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setenv(WORKSPACE_ROOT_ENV, str(root))
    return root


@pytest.fixture
def atlas_workspace(atlas_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Bind the copied Atlas fixture via MCP_WORKSPACE_ROOT."""
    monkeypatch.setenv(WORKSPACE_ROOT_ENV, str(atlas_dir))
    return atlas_dir


@pytest.fixture
def source_guide(workspace: Path) -> Path:
    """Create a two-section guide with an outgoing link and a backlink."""
    (workspace / "src_dir").mkdir()
    doc = workspace / "src_dir" / "guide.md"
    doc.write_text(
        "---\ntitle: Guide\n---\n\n# Guide\n\nSee [A](other.md) and foo bar foo.\n\n"
        "## One\n\nFirst.\n\n## Two\n\nSecond.\n",
        encoding="utf-8",
    )
    (workspace / "src_dir" / "other.md").write_text("# Other\n", encoding="utf-8")
    (workspace / "index.md").write_text("[G](src_dir/guide.md)\n", encoding="utf-8")
    return doc


@pytest.fixture
async def mcp_client() -> AsyncGenerator[Client[FastMCPTransport]]:
    """Open an in-process FastMCP client connected to the mdrefit server."""
    async with Client(create_server()) as client:
        yield client


@pytest.fixture
async def scoped_client() -> AsyncGenerator[Client[FastMCPTransport]]:
    """Enable scoped workspace overrides for clients that need them."""
    async with Client(create_server(workspace_tool=True)) as client:
        yield client
