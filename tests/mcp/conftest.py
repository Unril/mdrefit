"""Shared fixtures for FastMCP integration tests."""

from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path

import fastmcp
import pytest
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport

from mdrefit.mcp import mcp
from mdrefit.storage.workspace import WORKSPACE_ROOT_ENV

fastmcp.settings.mcp_camelcase_compat = False


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provide an empty isolated workspace bound via MDREFIT_WORKSPACE."""
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setenv(WORKSPACE_ROOT_ENV, str(root))
    return root


@pytest.fixture
def atlas_workspace(atlas_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Bind the shared copied Atlas fixture directory via MDREFIT_WORKSPACE."""
    monkeypatch.setenv(WORKSPACE_ROOT_ENV, str(atlas_dir))
    return atlas_dir


@pytest.fixture
async def mcp_client() -> AsyncGenerator[Client[FastMCPTransport]]:
    """Open an in-process FastMCP client connected to the mdrefit server."""
    async with Client(mcp) as client:
        yield client


@pytest.fixture
def open_client() -> Callable[
    [], AbstractAsyncContextManager[Client[FastMCPTransport]]
]:
    """Return a factory opening a brand-new Client(mcp) session for cross-restart tests."""

    @asynccontextmanager
    async def _open() -> AsyncGenerator[Client[FastMCPTransport]]:
        async with Client(mcp) as client:
            yield client

    return _open
