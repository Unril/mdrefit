"""Verify generated guides and references against their sources."""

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


def test_generated_docs_are_current() -> None:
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


def test_prepare_groups_only_options_with_the_same_meaning() -> None:
    root = Path(__file__).resolve().parents[1]
    for path in ("dev-docs/cli-reference.md", "docs/src/content/docs/reference/cli.md"):
        page = (root / path).read_text(encoding="utf-8")
        prepare, query = page.split("\n## mdrefit query\n")
        assert prepare.count("jq expression over the prepared edit") == 1
        assert prepare.count("Glob bypassing .gitignore") == 1
        assert "- `--from-json STR`: Read a nonempty JSON array" in prepare
        assert (
            "| `--from-json STR` | move, copy, remove, update | Read a JSON array or NDJSON"
            in prepare
        )
        assert "| `--select, -s STR` | copy, insert, update |" in prepare
        assert "| `--no-repair-links` | move, copy, insert |" in prepare
        assert (
            "valid only with --scope heading"
            in prepare.split("### mdrefit prepare update")[1]
        )
        assert "jq expression over the addressed object" in query
