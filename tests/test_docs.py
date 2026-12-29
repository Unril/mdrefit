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


def test_workflow_guides_show_results_at_the_right_level_of_detail() -> None:
    root = Path(__file__).resolve().parents[1]
    guides = root / "docs/src/content/docs/guides"
    skill = (root / "src/mdrefit/skills/mdrefit/references/workflows.md").read_text(
        encoding="utf-8"
    )
    cli = (guides / "cli-workflows.md").read_text(encoding="utf-8")
    query = (guides / "querying-with-jq.md").read_text(encoding="utf-8")
    for guide in (skill, cli, query):
        assert "walk_nodes | sections | .path" in guide
    for guide in (cli, query):
        assert "docs/setup.md/# Setup/## Requirements" in guide
    assert "docs/setup.md/# Setup/## Requirements" not in skill
    assert "meta: scanned=" not in skill
    advanced = (guides / "advanced-workflows.md").read_text(encoding="utf-8")
    assert "meta: scanned=20 excluded=0 skipped=0 total=2" in advanced
    assert "Undone AUDIT_ID · 0 files" in advanced
    assert "Undone AUDIT_ID · 0 files" not in cli
    assert "Noop RENAME_ID · 0 files" in advanced
    for edit_id in ("RENAME_ID", "CONTENTS_ID"):
        review = f"mdrefit query {edit_id} -s '.diff' -F raw"
        assert advanced.index(review) < advanced.index(f"mdrefit apply {edit_id}")
    assert skill.count("mdrefit undo EDIT_ID") == 1
    assert 'select(.level == 2 and .title != "Contents")' in skill
    assert "mdrefit prepare update 'docs/setup.md/# Setup/## Contents'" in skill
    assert "The preview is pending." not in cli


def test_folder_move_is_the_same_example_at_each_entry_point() -> None:
    root = Path(__file__).resolve().parents[1]
    pages = root / "docs/src/content/docs"
    for path in (
        root / "README.md",
        pages / "index.md",
        pages / "guides/cli-workflows.md",
    ):
        page = path.read_text(encoding="utf-8")
        assert "mdrefit prepare move docs/tutorials guides/tutorials" in page
        assert "Prepared MOVE_ID · 10 files · +16 -16" in page


def test_prepare_usage_shows_each_supported_input_form() -> None:
    reference = (
        Path(__file__).resolve().parents[1] / "dev-docs/cli-reference.md"
    ).read_text(encoding="utf-8")
    assert "mdrefit prepare STEP [+ STEP ...] [OPTIONS]" in reference
    assert "mdrefit prepare --from-json FILE [OPTIONS]" in reference
    assert "mdrefit query [ROOT] [OPTIONS]" in reference
    assert "mdrefit prepare update TARGETS... --scope CHOICE [OPTIONS]" in reference
    assert "mdrefit prepare remove TARGETS... [OPTIONS]" in reference
    assert "[ARGS" not in reference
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
