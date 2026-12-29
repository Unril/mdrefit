"""Use Atlas query results as inputs to edits."""

import json
import shlex
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from inline_snapshot import snapshot
from ruamel.yaml import YAML

from tests.assertions import snapshot_tree
from tests.cli.helpers import DiskCli

if TYPE_CHECKING:
    from scripts.generate_docs import WorkflowCatalogue

_WORKFLOWS: WorkflowCatalogue = YAML(typ="safe", pure=True).load(
    Path(__file__).resolve().parents[3] / "dev-docs/examples.yaml"
)


@pytest.mark.parametrize("name", _WORKFLOWS["examples"])
def test_documented_workflow(name: str, atlas_cli: DiskCli) -> None:
    """Run each workflow on its own copy, carrying the real ID between steps."""
    original = snapshot_tree(atlas_cli.root)
    files = original
    edit_id = ""
    state = None
    for step in _WORKFLOWS["examples"][name]["steps"]:
        command = step["command"].replace("\\\n", "").replace("EDIT_ID", edit_id)
        executable, action, *args = shlex.split(command)
        assert executable == "mdrefit", name
        assert action in {"query", "prepare", "apply", "undo"}, name
        code, stdout, stderr = atlas_cli.run(action, *args)
        assert code.value == step.get("exit_code", 0), (command, stderr)

        state = step.get("after", state)
        history = atlas_cli.json("status")
        if state is None:
            assert history == []
        else:
            (row,) = history
            edit_id = edit_id or row["edit_id"]
            assert row["edit_id"] == edit_id
            assert row["status"] == state
        assert stdout == step["stdout"].replace("EDIT_ID", edit_id), command
        assert stderr == step.get("stderr", "").replace("EDIT_ID", edit_id), command
        previous_files = files
        files = snapshot_tree(atlas_cli.root)
        if "after" not in step:
            assert files == previous_files, command
        elif state == "committed":
            assert files != original, command
        else:
            assert files == original, command


def test_direct_links_count_each_occurrence_once(atlas_cli: DiskCli) -> None:
    assert atlas_cli.json(
        "query", "docs/setup.md", "-s", "walk_nodes | .links[]? | .line"
    ) == snapshot([18])


def test_copy_examples_to_parallel_directories(atlas_cli: DiskCli) -> None:
    operations = atlas_cli.text(
        "query",
        "docs",
        "-F",
        "json",
        "-e",
        "-s",
        'walk_nodes | select(.kind == "section" and .title == "Example") '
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
        assert atlas_cli.text("query", target).startswith("## Example\n")


def test_backlink_paths_feed_one_prose_update(atlas_cli: DiskCli) -> None:
    pages = atlas_cli.text(
        "query",
        "notes/environment.txt",
        "-s",
        ".backlinks | map(.document) | unique[]",
        "-F",
        "ndjson",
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
