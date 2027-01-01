"""Use Atlas query results as inputs to edits."""

import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from inline_snapshot import snapshot
from ruamel.yaml import YAML

from tests.cli.examples import CATALOGUE, example_cli, replay
from tests.cli.helpers import DiskCli

if TYPE_CHECKING:
    from scripts.generate_docs import WorkflowCatalogue

_WORKFLOWS: WorkflowCatalogue = YAML(typ="safe", pure=True).load(CATALOGUE)


@pytest.mark.parametrize("name", _WORKFLOWS["examples"])
def test_documented_workflow(name: str, tmp_path: Path) -> None:
    """Run each workflow on its own copy, carrying the real ID between steps."""
    workflow = _WORKFLOWS["examples"][name]
    cli = example_cli(_WORKFLOWS, workflow, tmp_path / "workspace")
    for step, stdout, stderr in replay(name, workflow, cli):
        assert stdout == step["stdout"], step["command"]
        assert stderr == step.get("stderr", ""), step["command"]


@pytest.mark.parametrize(
    "selection", [".audit.broken[]", "traverse | .resolved_links[]? | broken"]
)
def test_broken_link_filters_find_section_links_from_a_directory(
    tmp_path: Path, selection: str
) -> None:
    (tmp_path / "a.md").write_text(
        "# A\n\n[OK](#a) [Missing](gone.md)\n", encoding="utf-8"
    )
    rows = DiskCli(tmp_path).json(
        "query", ".", "-s", selection + " | [.source, .target, .line]"
    )
    assert rows == [["a.md/# A", "gone.md", 3]]


def test_direct_links_count_each_occurrence_once(atlas_cli: DiskCli) -> None:
    assert atlas_cli.json(
        "query", "docs/setup.md", "-s", "traverse | .links[]? | .line"
    ) == snapshot([18])


def test_copy_examples_to_parallel_directories(atlas_cli: DiskCli) -> None:
    operations = atlas_cli.text(
        "query",
        "docs",
        "-F",
        "json",
        "-e",
        "-s",
        'traverse | sections | select(.title == "Example") '
        '| {op: "copy", paths: [.path], destination: ("examples/" + .document)}',
    )

    preview = atlas_cli.json(
        "prepare",
        "--from-json",
        "-",
        "--result",
        ".changes[] | {path, action, added}",
        stdin=operations,
    )
    assert [
        (item["path"], item["action"], item["added"]) for item in preview["items"]
    ] == snapshot(
        [
            ("examples/docs/concepts/projects.md", "add", 13),
            ("examples/docs/reference/configuration.md", "add", 9),
        ]
    )
    for item in preview["items"]:
        target = f"{preview['edit_id']}/{item['path']}"
        assert atlas_cli.text("query", target, "-F", "raw").startswith("## Example\n")


def test_backlink_paths_feed_one_prose_update(atlas_cli: DiskCli) -> None:
    pages = atlas_cli.text(
        "query",
        "notes/environment.txt",
        "-s",
        ".backlinks | map(.document) | unique[]",
        "-e",
    )
    assert [json.loads(line) for line in pages.splitlines()] == snapshot(
        [
            "docs/reference/index.md",
            "docs/setup.md",
        ]
    )

    preview = atlas_cli.json(
        "prepare",
        "update",
        "--from-json",
        "-",
        "--scope",
        "prose",
        "--old",
        "workspace",
        "--new",
        "working directory",
        stdin=pages,
    )
    assert preview["stats"] == snapshot(
        {"modified": 2, "added": 0, "deleted": 0, "moved": 0}
    )
    assert preview["replacements"] == 3
