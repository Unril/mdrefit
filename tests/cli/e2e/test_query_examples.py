"""Use Atlas query results as inputs to edits."""

import json

from inline_snapshot import snapshot

from tests.cli.helpers import DiskCli


def test_link_view_counts_each_occurrence_once(atlas_cli: DiskCli) -> None:
    # One occurrence on line 18 belongs to the document, Setup and Requirements.
    assert atlas_cli.json(
        "query", "docs/setup.md", "-s", ".resolved_links[] | .line"
    ) == snapshot([18, 18, 18])
    assert atlas_cli.json(
        "query", "docs/setup.md", "--view", "links", "-s", ".line"
    ) == snapshot([18])


def test_copy_examples_to_parallel_directories(atlas_cli: DiskCli) -> None:
    operations = atlas_cli.text(
        "query",
        "docs",
        "-F",
        "json",
        "-e",
        "-s",
        'select(.kind == "section" and .title == "Example") '
        '| {op: "copy", paths: [.path], destination: ("examples/" + .document)}',
    )

    preview = atlas_cli.json(
        "prepare", "--from-json", "-", "--view", "ops", stdin=operations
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
        assert atlas_cli.text("query", target, "--view", "raw").startswith(
            "## Example\n"
        )


def test_backlink_paths_feed_one_prose_update(atlas_cli: DiskCli) -> None:
    pages = atlas_cli.text(
        "query",
        "notes/environment.txt",
        "--view",
        "backlinks",
        "--slurp",
        "-s",
        "map(.document) | unique | .[]",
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
    chapters = 'select(.level == 2 and .title != "Contents") | "- " + md_link'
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
    )
    edit_id = preview["edit_id"]
    contents = atlas_cli.text("query", f"{edit_id}/{section}", "--view", "raw")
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
