"""Use Atlas query results as inputs to edits."""

import json
import shlex
from pathlib import Path

from inline_snapshot import snapshot
from ruamel.yaml import YAML

from tests.cli.helpers import DiskCli


def test_shared_workflow_commands_run_on_atlas(atlas_cli: DiskCli) -> None:
    path = Path(__file__).resolve().parents[3] / "dev-docs/examples.yaml"
    commands: dict[str, str] = YAML(typ="safe", pure=True).load(path)
    assert commands
    for name, command in commands.items():
        executable, action, *args = shlex.split(command)
        assert executable == "mdrefit", name
        assert action in {"query", "prepare"}, name
        output = atlas_cli.text(action, *args)
        if "--fail-if-any" in args:
            assert output == "", name
        else:
            assert output.strip(), name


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


def test_refreshing_unchanged_contents_skips_the_update(atlas_cli: DiskCli) -> None:
    section = "docs/setup.md/# Setup/## Contents"
    chapters = (
        'walk_nodes | select(.level == 2 and .title != "Contents") | "- " + md_link'
    )
    update = (
        "update",
        section,
        "--scope",
        "body",
        "--from",
        "docs/setup.md",
        "-s",
        chapters,
    )

    preview = atlas_cli.json(
        "prepare",
        "insert",
        "docs/setup.md/# Setup",
        "--before",
        "## Requirements",
        "--content",
        "## Contents",
        "+",
        *update,
        "--result",
        ".changes[].path",
    )
    assert preview["items"] == ["docs/setup.md"]
    edit_id = preview["edit_id"]
    contents = atlas_cli.text("query", f"{edit_id}/{section}")
    assert contents == snapshot("""\
## Contents
- [Requirements](#requirements)
- [Install](#install)
""")

    assert atlas_cli.json("apply", edit_id)["status"] == "applied"
    setup = (atlas_cli.root / "docs/setup.md").read_text(encoding="utf-8")
    assert contents in setup
    assert setup.index("## Contents") < setup.index("## Requirements")

    assert atlas_cli.json("prepare", *update) == snapshot(
        {
            "status": "noop",
            "warnings": ["docs/setup.md/# Setup/## Contents (noop)"],
        }
    )
