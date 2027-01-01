"""Verify generated guides and references against their sources."""

import json
import re
import runpy
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from mdrefit.cli import ExitCode, app
from mdrefit.cli.context import CliContext, CliDependencies
from mdrefit.cli.output import default_format
from tests.cli.helpers import DiskCli

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_SKILL = _SCRIPTS.parent / "src/mdrefit/skills/mdrefit"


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


def test_output_formats_match_cli_choices_and_defaults() -> None:
    catalogue = YAML(typ="safe", pure=True).load(
        _SCRIPTS.parent / "dev-docs/output-formats.yaml"
    )
    choices: dict[str, set[str]] = {}
    for section in app.generate_docs().split("\n## mdrefit ")[1:]:
        command = section.splitlines()[0]
        if match := re.search(
            r"`--format, -F CHOICE`.*?\[choices: ([^\]]+)\]", section
        ):
            choices[command] = set(match[1].split(", "))

    assert choices == {
        command: set(names) for command, names in catalogue["commands"].items()
    }
    assert set(catalogue["formats"]) == set[str]().union(*choices.values())
    assert catalogue["defaults"] == {
        "terminal": default_format(CliContext(deps=CliDependencies(is_tty=True))),
        "redirected": default_format(CliContext(deps=CliDependencies(is_tty=False))),
    }


def test_output_formats_reference_and_command_links() -> None:
    generator = runpy.run_path(str(_SCRIPTS / "generate_docs.py"))
    cli = generator["render_cli_markdown"](generator["_cli_markdown"]())
    reference = generator["render_output_formats"]()

    for command in ("query", "prepare", "status", "apply", "undo", "gc"):
        section = cli.split(f"## mdrefit {command}\n")[1].split("\n## ")[0]
        assert "[Output formats](/mdrefit/reference/output-formats/)" in section
        assert f"[`{command}`](/mdrefit/reference/cli/#mdrefit-{command})" in reference
    assert "mdrefit query guide.md -F raw > ../guide.txt" in reference
    assert (
        "| Selection | One LF after each value | One JSON value per result |"
        in reference
    )


def test_generated_docs_are_current() -> None:
    # Match CI's isolated imports so test clients cannot alter FastMCP settings.
    subprocess.run(
        [sys.executable, "-I", "scripts/generate_docs.py", "--check"],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=60,
    )


@pytest.mark.parametrize(
    ("options", "stream"),
    [
        ("", "stdout"),
        (" -F ndjson", "stdout"),
        (" -F json", "stdout"),
        (""" --result '"Prepared draft", .changes[].path'""", "stderr"),
    ],
)
def test_refresh_records_streams_without_storing_a_real_edit_id(
    tmp_path: Path, options: str, stream: str
) -> None:
    catalogue = tmp_path / "examples.yaml"
    catalogue.write_text(
        f"""\
# Keep the setup instructions.
examples:
  move:
    steps:
      - command: mdrefit prepare move docs/setup.md docs/install.md{options}
        note: Leave the file on disk.
        stdout: stale
        stderr: obsolete
        after: pending
      - command: mdrefit query EDIT_ID -s '.changes[] | select(.derived) | .path'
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
    if options in {" -F json", " -F ndjson"}:
        assert json.loads(move[stream])["edit_id"] == "EDIT_ID"
    else:
        assert "Prepared EDIT_ID" in move[stream]
    if stream == "stderr":
        assert (
            move["stdout"]
            == "Prepared draft\ndocs/guide.md\nREADME.md\ndocs/install.md\n"
        )
    else:
        assert "stderr" not in move
    assert query["stdout"] == "docs/guide.md\nREADME.md\n"
    assert query["stderr"].endswith("Apply preview · Edit ID: EDIT_ID\n")


@pytest.mark.parametrize(
    "output",
    [
        "Prepared wrong-id",
        "Prepared",
        '{"edit_id": "wrong-id", "warnings": [" EDIT_ID "]}',
    ],
)
def test_refresh_requires_the_stored_edit_id_in_prepare_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    run = DiskCli.run

    def misreport(
        self: DiskCli, *args: str, stdin: str = "", is_tty: bool = False
    ) -> tuple[ExitCode, str, str]:
        result = run(self, *args, stdin=stdin, is_tty=is_tty)
        if "prepare" in args:
            stored = json.loads(result[1])["edit_id"]
            return result[0], output.replace("EDIT_ID", stored), ""
        return result

    monkeypatch.setattr(DiskCli, "run", misreport)
    catalogue = tmp_path / "examples.yaml"
    original = """\
examples:
  move:
    steps:
      - command: mdrefit prepare move docs/setup.md docs/install.md -F json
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
    cli = (guides / "cli-workflows.md").read_text(encoding="utf-8")
    query = (guides / "querying-with-jq.md").read_text(encoding="utf-8")
    start = (guides / "getting-started.md").read_text(encoding="utf-8")
    assert "mdrefit query guide.md -s 'traverse | .path'" in start
    fields = start.split("mdrefit query guide.md -s '{kind, path}' -F json\n", 1)[1]
    assert (
        '```json title="stdout"\n[{"kind": "document", "path": "guide.md"}]\n```'
        in fields.split("```sh", 1)[0]
    )
    for guide in (cli, query):
        assert "mdrefit query guide.md -s 'traverse | .path'" not in guide
        assert "traverse | sections | .path" in guide
        assert "docs/setup.md/# Setup/## Requirements" in guide
    intro, recipes = query.split("## Choose how far to search")
    assert "**Before**" not in intro
    assert "**Before**" in recipes
    advanced = (guides / "advanced-workflows.md").read_text(encoding="utf-8")
    assert "meta: scanned=20 excluded=0 skipped=0 total=2" in advanced
    assert "Undone AUDIT_ID · 0 files" in advanced
    assert "Undone AUDIT_ID · 0 files" not in cli
    assert "Noop RENAME_ID · 0 files" in advanced
    for edit_id in ("RENAME_ID", "CONTENTS_ID"):
        review = advanced.index(f"mdrefit query {edit_id} -s '.diff' -F raw")
        apply = advanced.index(f"mdrefit apply {edit_id}")
        assert '```diff title="stdout"\ndiff --git ' in advanced[review:apply]
    assert "The preview is pending." not in cli


def test_public_query_reference_displays_multiline_results_as_readable_blocks() -> None:
    path = _SCRIPTS.parent / "docs/src/content/docs/reference/query-fields.md"
    page = path.read_text(encoding="utf-8")
    assert (
        "```text\n.\n└── guide.md\n    ├── FAQ\n    │   └── Tips\n    └── FAQ\n```"
        in page
    )
    assert "```text\n- [FAQ](#faq)\n  - [Tips](#tips)\n- [FAQ](#faq-1)\n```" in page
    assert "```diff\ndiff --git a/guide.md b/manual.md" in page


def test_skill_needs_no_tutorial_workspace() -> None:
    for path in _SKILL.rglob("*.md"):
        page = path.read_text(encoding="utf-8")
        assert "Atlas" not in page
        assert "<!-- examples:" not in page
    entry = (_SKILL / "SKILL.md").read_text(encoding="utf-8")
    assert "traverse | sections | .path" in entry
    assert ".audit.broken[]" in entry
    assert "prepare_edit" in entry
    routes = set(re.findall(r"\]\(references/([^#)]+)", entry))
    assert routes == {path.name for path in (_SKILL / "references").glob("*.md")}


def test_skill_cli_selects_only_drafts_for_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "published.md").write_text(
        "---\nstatus: published\n---\n\nUse OldTool.\n", encoding="utf-8"
    )
    page = (_SKILL / "references/mdrefit-cli.md").read_text(encoding="utf-8")
    query, prepare = re.findall(r"^mdrefit (.+)$", page, re.MULTILINE)
    cli = DiskCli(tmp_path)
    command, output = query.split(" > ")
    args = shlex.split(command)
    code, paths, _ = cli.run(*args)
    assert code == 3
    assert not paths
    assert cli.json("status") == []

    (docs / "Sam's draft.md").write_text(
        "---\nstatus: draft\n---\n\nUse OldTool.\n", encoding="utf-8"
    )
    paths = cli.text(*args)
    assert json.loads(paths) == "docs/Sam's draft.md"
    Path(output).write_text(paths, encoding="utf-8")
    review = cli.json(*shlex.split(prepare))
    result = cli.json("query", review["edit_id"], "-s", ".changes[] | {path, after}")
    [change] = result["items"]
    assert change["path"] == "docs/Sam's draft.md"
    assert change["after"].splitlines()[-1] == "Use NewTool."


def test_skill_recovers_a_saved_preview_after_raw_export_fails(tmp_path: Path) -> None:
    guide = tmp_path / "guide.md"
    guide.write_bytes(b"# Setup\n")
    (tmp_path / "index.md").write_bytes(b"[Setup](guide.md#setup)\n")
    entry = (_SKILL / "SKILL.md").read_text(encoding="utf-8")
    (command,) = re.findall(r"`mdrefit (prepare update [^`]+)`", entry)
    cli = DiskCli(tmp_path)
    code, out, error = cli.run(
        *shlex.split(command), "--result", ".changes[].after", "-F", "raw"
    )
    assert code is ExitCode.INVALID_INPUT
    assert not out
    [review] = cli.json("status")
    edit_id = review["edit_id"]
    assert edit_id in error
    paths = cli.json("query", edit_id, "-s", ".changes[].path")
    assert set(paths["items"]) == {"guide.md", "index.md"}
    assert cli.text("query", f"{edit_id}/index.md", "-F", "raw") == (
        "[Setup](guide.md#installation)\n"
    )
    assert guide.read_bytes() == b"# Setup\n"


def test_skill_workflows_prepare_independent_edits(tmp_path: Path) -> None:
    (tmp_path / "intro.md").write_text("# Intro\n", encoding="utf-8")
    (tmp_path / "guide.md").write_text(
        "# Guide\n\n## Release\n\n## Tests\n\n[sdk]: docs/api.md\n",
        encoding="utf-8",
    )
    page = "\n".join(
        (_SKILL / "references" / name).read_text(encoding="utf-8")
        for name in ("editing.md", "links.md", "generation.md")
    )
    commands = re.findall(r"^mdrefit (prepare .+)$", page, re.MULTILINE)
    assert len(commands) == 6
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "index.md").write_text("# Index\n\n## Contents\n", encoding="utf-8")
    (docs / "api.md").write_text("# API\n\n## Calls\n", encoding="utf-8")
    cli = DiskCli(tmp_path)
    previews = [
        cli.text(*shlex.split(command), stdin="## Tips\n") for command in commands
    ]
    [inserted] = [preview for preview in previews if "## Tips" in preview]
    assert inserted.index("## Tips") < inserted.index("## Release")
    assert any(
        "- [Calls](api.md#calls)" in preview and "[Contents]" not in preview
        for preview in previews
    )
    reviews = cli.json("status")
    assert len(reviews) == len(commands)
    assert all(review["status"] == "pending" for review in reviews)


def test_skill_jq_covers_the_catalogue_without_sample_output() -> None:
    pages = {
        name: (_SKILL / f"references/{name}.md").read_text(encoding="utf-8")
        for name in ("mdrefit-jq", "links", "frontmatter", "generation")
    }
    page = "\n".join(pages.values())
    catalogue = YAML(typ="safe", pure=True).load(_SCRIPTS.parent / "dev-docs/jq.yaml")
    assert "guide.md" not in pages["mdrefit-jq"]
    assert "```diff" not in page
    assert not re.search(r"\b(eager|lazy)\b|[EL] ·", page, re.IGNORECASE)
    for query in catalogue["queries"].values():
        assert f"`{query['select']}`" in pages[query.get("reference", "mdrefit-jq")]
    helpers = re.findall(r"^- `([^`]+)`", page, re.MULTILINE)
    assert sorted(helpers) == sorted(catalogue["functions"])
    entries = [
        name
        for line in page.splitlines()
        if line.startswith("- **")
        for name in re.findall(r"`(\.\w+)`", line)
    ]
    fields = [
        f".{name}"
        for record in catalogue["types"].values()
        for name in record["fields"]
    ]
    assert sorted(entries) == sorted(fields)


def test_common_queries_are_copyable_in_the_readme() -> None:
    root = Path(__file__).resolve().parents[1]
    home = (root / "docs/src/content/docs/index.md").read_text(encoding="utf-8")
    readme = (root / "README.md").read_text(encoding="utf-8")
    queries = home.split("<!-- examples:queries -->")[1].split("<!-- /examples -->")[0]
    commands = [line[2:] for line in queries.splitlines() if line.startswith("$ ")]
    assert commands
    for command in commands:
        assert f"```sh\n{command}\n```" in readme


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
