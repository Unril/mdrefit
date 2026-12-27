"""Verify the committed references against the live CLI and MCP schemas."""

import subprocess
import sys
from pathlib import Path


def test_generated_references_are_current() -> None:
    # Match CI's isolated imports so test clients cannot alter FastMCP settings.
    subprocess.run(
        [sys.executable, "-I", "scripts/generate_docs.py", "--check"],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=60,
    )
