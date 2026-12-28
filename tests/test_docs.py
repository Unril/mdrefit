"""Verify the committed references against the live CLI and MCP schemas."""

import runpy
import subprocess
import sys
from pathlib import Path


def test_global_options_are_identified_by_name_when_help_changes() -> None:
    body = """**Parameters**:

- `--foo, -f STR`: New global description.

## mdrefit query

**Parameters**:

- `--foo, -f STR`: Old global description.
- `--foobar STR`: Local description.
"""
    generator = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "scripts/generate_docs.py")
    )
    result = generator["_strip_repeated_global_options"](body)
    assert result.count("--foo,") == 1
    assert "New global description" in result
    assert "--foobar STR" in result


def test_generated_references_are_current() -> None:
    # Match CI's isolated imports so test clients cannot alter FastMCP settings.
    subprocess.run(
        [sys.executable, "-I", "scripts/generate_docs.py", "--check"],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=60,
    )


def test_prepare_usage_shows_each_supported_input_form() -> None:
    reference = (
        Path(__file__).resolve().parents[1] / "dev-docs/cli-reference.md"
    ).read_text(encoding="utf-8")
    assert "mdrefit prepare STEP [+ STEP ...] [OPTIONS]" in reference
    assert "mdrefit prepare --from-json FILE [OPTIONS]" in reference
    for operation in ("move", "copy"):
        command = f"mdrefit prepare {operation}"
        assert f"{command} SOURCE DESTINATION [OPTIONS]" in reference
        assert f"{command} SOURCES... --to DESTINATION [OPTIONS]" in reference
        for flag in ("--from-json", "--from-lines"):
            assert f"{command} {flag} FILE --to DESTINATION [OPTIONS]" in reference
