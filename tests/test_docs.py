"""Verify generated guides and references against their sources."""

import runpy
import subprocess
import sys
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from mdrefit.cli import ExitCode
from tests.cli.helpers import DiskCli

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def test_global_options_are_identified_by_name_when_help_changes() -> None:
    body = """**Parameters**:

- `--foo, -f STR`: New global description.

## mdrefit query

**Parameters**:

- `--foo, -f STR`: Old global description.
- `--foobar STR`: Local description.
"""
    generator = runpy.run_path(str(_SCRIPTS / "generate_docs.py"))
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


def test_refresh_records_streams_without_storing_a_real_edit_id(tmp_path: Path) -> None:
    catalogue = tmp_path / "examples.yaml"
    catalogue.write_text(
        """\
# Keep the setup instructions.
examples:
  move:
    steps:
      - command: mdrefit prepare move docs/setup.md docs/install.md
        note: Leave the file on disk.
        stdout: stale
        stderr: obsolete
        after: pending
      - command: mdrefit query EDIT_ID -s '.changes[] | select(.derived) | .path' -F plain
        stdout: stale
""",
        encoding="utf-8",
    )
    runpy.run_path(str(_SCRIPTS / "update_examples.py"))["refresh"](catalogue)
    text = catalogue.read_text(encoding="utf-8")
    assert text.startswith("# Keep the setup instructions.")
    move, query = YAML(typ="safe", pure=True).load(text)["examples"]["move"]["steps"]
    assert move["note"] == "Leave the file on disk."
    assert move["after"] == "pending"
    assert "Prepared EDIT_ID" in move["stdout"]
    assert "stderr" not in move
    assert query["stdout"] == "docs/guide.md\nREADME.md\n"
    assert query["stderr"].endswith("Apply preview · Edit ID: EDIT_ID\n")


@pytest.mark.parametrize("output", ["Prepared wrong-id", "Prepared"])
def test_refresh_requires_the_stored_edit_id_in_prepare_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    run = DiskCli.run

    def misreport(
        self: DiskCli, *args: str, stdin: str = ""
    ) -> tuple[ExitCode, str, str]:
        result = run(self, *args, stdin=stdin)
        return (result[0], output, "") if args[0] == "prepare" else result

    monkeypatch.setattr(DiskCli, "run", misreport)
    catalogue = tmp_path / "examples.yaml"
    original = """\
examples:
  move:
    steps:
      - command: mdrefit prepare move docs/setup.md docs/install.md
        stdout: stale
        after: pending
"""
    catalogue.write_text(original, encoding="utf-8")
    update = runpy.run_path(str(_SCRIPTS / "update_examples.py"))
    with pytest.raises(AssertionError, match="mdrefit prepare"):
        update["refresh"](catalogue)
    assert catalogue.read_text(encoding="utf-8") == original


def test_refresh_rejects_an_incomplete_rename_without_updating_earlier_steps(
    tmp_path: Path,
) -> None:
    # This move succeeds, but skips the documented heading change and anchor repairs.
    catalogue = tmp_path / "examples.yaml"
    original = """\
examples:
  rename:
    steps:
      - command: mdrefit prepare move docs/setup.md docs/install.md
        stdout: stale
        after: pending
      - command: mdrefit apply EDIT_ID
        stdout: stale
        after: committed
"""
    catalogue.write_text(original, encoding="utf-8")
    update = runpy.run_path(str(_SCRIPTS / "update_examples.py"))
    with pytest.raises(AssertionError, match="mdrefit apply"):
        update["refresh"](catalogue)
    assert catalogue.read_text(encoding="utf-8") == original


def test_workflow_guides_show_results_at_the_right_level_of_detail() -> None:
    root = Path(__file__).resolve().parents[1]
    guides = root / "docs/src/content/docs/guides"
    skill = (root / "src/mdrefit/skills/mdrefit/references/workflows.md").read_text(
        encoding="utf-8"
    )
    cli = (guides / "cli-workflows.md").read_text(encoding="utf-8")
    query = (guides / "querying-with-jq.md").read_text(encoding="utf-8")
    for guide in (skill, cli, query):
        assert "walk | sections | .path" in guide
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
        review = advanced.index(f"mdrefit query {edit_id} -s '.diff' -F raw")
        apply = advanced.index(f"mdrefit apply {edit_id}")
        assert '```diff title="stdout"\ndiff --git ' in advanced[review:apply]
    assert skill.count("mdrefit undo EDIT_ID") == 1
    assert 'select(.level == 2 and .title != "Contents")' in skill
    assert "mdrefit prepare update 'docs/setup.md/# Setup/## Contents'" in skill
    assert "The preview is pending." not in cli


def test_query_references_display_multiline_results_as_readable_blocks() -> None:
    root = _SCRIPTS.parent
    for path in (
        root / "docs/src/content/docs/reference/query-fields.md",
        root / "src/mdrefit/skills/mdrefit/references/jq.md",
    ):
        page = path.read_text(encoding="utf-8")
        assert "```text\nguide.md\n├── FAQ\n│   └── Tips\n└── FAQ\n```" in page
        assert "```text\n- [FAQ](#faq)\n  - [Tips](#tips)\n- [FAQ](#faq-1)\n```" in page
        assert "```diff\ndiff --git a/guide.md b/manual.md" in page


def test_common_queries_are_copyable_in_the_readme_and_skill() -> None:
    root = Path(__file__).resolve().parents[1]
    home = (root / "docs/src/content/docs/index.md").read_text(encoding="utf-8")
    readme = (root / "README.md").read_text(encoding="utf-8")
    skill = (root / "src/mdrefit/skills/mdrefit/references/workflows.md").read_text(
        encoding="utf-8"
    )
    queries = home.split("<!-- examples:queries -->")[1].split("<!-- /examples -->")[0]
    commands = [line[2:] for line in queries.splitlines() if line.startswith("$ ")]
    assert commands
    for command in commands:
        assert f"```sh\n{command}\n```" in readme
        assert f"`{command}`" in skill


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
        assert '```diff title="stdout (selected lines)"' in page
        assert "+1. Read the [guide](../../docs/guide.md)." in page
        assert ("mdrefit apply MOVE_ID" in page) == (path.name != "cli-workflows.md")


def test_generated_input_examples_preserve_markdown_as_literal_text() -> None:
    guides = _SCRIPTS.parent / "docs/src/content/docs/guides"
    start = (guides / "getting-started.md").read_text(encoding="utf-8")
    setup = start.split("<!-- examples:setup -->")[1].split("<!-- /examples -->")[0]
    assert setup.count("'Install `uv` first.'") == 2
    assert setup.count("'Start with [Setup](guide.md#setup).'") == 2
    cli = (guides / "cli-workflows.md").read_text(encoding="utf-8")
    assert (
        r"printf '%s\n' 'Run `uv sync` to install dependencies.' | mdrefit prepare update"
        in cli
    )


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
