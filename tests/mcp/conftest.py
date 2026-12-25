"""Shared fixtures for FastMCP integration tests."""

import shutil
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

ATLAS_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "workspace"


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provide an empty isolated workspace bound via MDREFIT_WORKSPACE."""
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setenv(WORKSPACE_ROOT_ENV, str(root))
    return root


@pytest.fixture
def atlas_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Copy the shared Atlas fixture workspace into tmp_path and bind MDREFIT_WORKSPACE."""
    root = tmp_path / "atlas"
    shutil.copytree(ATLAS_FIXTURE, root)
    monkeypatch.setenv(WORKSPACE_ROOT_ENV, str(root))
    return root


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
