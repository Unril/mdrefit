"""Offline checks for the same shell and MCP setup as the live cases."""

import os
import shutil
import subprocess
from pathlib import Path

from fastmcp import Client
from fastmcp.client.transports import StdioTransport

from tests.evals.codex.runner import WINDOWS, server_args


def test_shell_preflight(atlas: Path, codex_home: Path) -> None:
    """Run the CLI in Codex's sandbox without contacting a model."""
    codex = shutil.which("codex")
    mdrefit = shutil.which("mdrefit")
    assert codex
    assert mdrefit
    subprocess.run([codex, "login", "status"], cwd=atlas, check=True, timeout=10)
    shell = subprocess.run(
        [
            codex,
            "-c",
            'sandbox_mode="workspace-write"',
            *WINDOWS,
            "sandbox",
            "--",
            mdrefit,
            "query",
            "docs/setup.md",
            "-F",
            "raw",
        ],
        cwd=atlas,
        capture_output=True,
        timeout=90,
        check=False,
    )
    assert shell.returncode == 0, shell.stderr
    assert b"## Install" in shell.stdout.splitlines()


async def test_mcp_preflight(atlas: Path) -> None:
    """Resolve backlinks from the copied tree even when launched elsewhere."""
    mdrefit = shutil.which("mdrefit")
    assert mdrefit
    transport = StdioTransport(
        command=mdrefit, args=server_args(atlas), env=dict(os.environ)
    )
    async with Client(transport) as client:
        assert {tool.name for tool in await client.list_tools()} == {
            "query",
            "prepare_edit",
            "apply_edit",
            "undo_edit",
        }
        result = await client.call_tool(
            "query",
            {
                "root": "docs/setup.md/# Setup/## Install",
                "select": ".backlinks[].document",
            },
        )
        assert result.structured_content
        assert sorted(result.structured_content["items"]) == [
            "README.md",
            "docs/guide.md",
        ]
