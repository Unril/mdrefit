"""Run the portable skill's CLI examples in isolated workspaces."""

import json
import re
import shlex
from pathlib import Path

import pytest

from mdrefit.cli import ExitCode
from scripts.docs.markdown import SKILL
from tests.cli.helpers import DiskCli


def test_skill_cli_selects_only_drafts_for_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "published.md").write_text(
        "---\nstatus: published\n---\n\nUse OldTool.\n", encoding="utf-8"
    )
    page = (SKILL / "references/mdrefit-cli.md").read_text(encoding="utf-8")
    query, prepare = re.findall(r"^mdrefit (.+)$", page, re.MULTILINE)
    cli = DiskCli(tmp_path)
    command, output = query.split(" > ")
    args = shlex.split(command)
    code, paths, _ = cli.run(*args)
    assert code is ExitCode.CONFLICT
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
    entry = (SKILL / "SKILL.md").read_text(encoding="utf-8")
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
        (SKILL / "references" / name).read_text(encoding="utf-8")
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
    moved_and_renamed = json.loads(previews[0])
    assert {
        (item["old_path"], item["path"]) for item in moved_and_renamed["items"]
    } == {("intro.md", "docs/intro.md"), ("guide.md", "docs/guide.md")}
    assert cli.text(
        "query", f"{moved_and_renamed['edit_id']}/docs/intro.md", "-F", "raw"
    ).splitlines() == ["# Start"]

    reordered_preview = json.loads(previews[1])
    reordered = cli.text(
        "query", f"{reordered_preview['edit_id']}/guide.md", "-F", "raw"
    )
    assert reordered.index("## Tests") < reordered.index("## Release")

    assert previews[2].index("## Tips") < previews[2].index("## Release")

    retargeted_preview = json.loads(previews[3])
    assert retargeted_preview["replacements"] == 1
    assert "[sdk]: docs/sdk.md" in cli.text(
        "query", f"{retargeted_preview['edit_id']}/guide.md", "-F", "raw"
    )

    assert "- [Guide](guide.md#guide)" in previews[4]
    assert "  - [Release](guide.md#release)" in previews[4]
    assert "  - [Tests](guide.md#tests)" in previews[4]

    assert "- [Calls](api.md#calls)" in previews[5]
    assert "[Contents]" not in previews[5]

    reviews = cli.json("status")
    assert len(reviews) == len(commands)
    assert all(review["status"] == "pending" for review in reviews)
