"""Review proposed edits and their effects on disk."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from mdrefit.cli import ExitCode
from mdrefit.storage.workspace import read_revision
from tests.cli.helpers import DiskCli


@pytest.mark.parametrize("options", [(), ("--no-repair-links",)])
def test_insert_preview_reads_only_receiver_until_apply_checks_undo_links(
    guide_cli: DiskCli, options: tuple[str, ...]
) -> None:
    guide = guide_cli.root / "docs/guide.md"
    original = guide.read_bytes()
    (guide_cli.root / "other.md").write_bytes(b"\xff")
    with patch("mdrefit.storage.filesystem.read_revision", wraps=read_revision) as read:
        edit = guide_cli.json(
            "prepare", "insert", "docs/guide.md/# Guide", *options, stdin="## Added\n"
        )
        assert "Added" in guide_cli.text("query", edit["edit_id"], "-s", ".diff")
        assert {call.args[0] for call in read.call_args_list} == {guide}

    code, _, error = guide_cli.run("apply", edit["edit_id"])
    assert code is ExitCode.FAILURE
    assert "DECODE_ERROR: other.md" in error
    assert guide.read_bytes() == original


def test_fragment_before_inserts_at_the_resolved_sibling(guide_cli: DiskCli) -> None:
    preview = guide_cli.json(
        "prepare",
        "insert",
        "docs/guide.md#guide",
        "--before",
        r".\docs\guide.md#alpha",
        stdin="## First\n",
    )
    projected = guide_cli.text(
        "query", f"{preview['edit_id']}/docs/guide.md", "-F", "raw"
    )
    assert "## First\n\n## Alpha" in projected


def test_before_supports_literal_backslash_siblings_and_hash_dir_fragments(
    tmp_path: Path,
) -> None:
    notes = tmp_path / "# Notes"
    notes.mkdir()
    guide = notes / "guide.md"
    guide.write_bytes(b"# Guide\n\n## C:\\Tools\n\n## Setup\n\n## Setup\n")
    cli = DiskCli(tmp_path)

    for before, heading, expected_pair in (
        (r"## C:\Tools", "## First\n", "## First\n\n## C:\\Tools"),
        ("## Setup[2]", "## Mid\n", "## Mid\n\n## Setup"),
        ("# Notes/guide.md#setup", "## BeforeSetup\n", "## BeforeSetup\n\n## Setup"),
    ):
        preview = cli.json(
            "prepare",
            "insert",
            "# Notes/guide.md/# Guide",
            "--before",
            before,
            stdin=heading,
        )
        projected = cli.text(
            "query", f"{preview['edit_id']}/# Notes/guide.md", "-F", "raw"
        )
        assert expected_pair in projected


@pytest.mark.parametrize("destination", ["docs/guide.md#absent", "missing.md#absent"])
def test_unresolved_fragment_cannot_create_a_file(
    guide_cli: DiskCli, destination: str
) -> None:
    code, out, err = guide_cli.run("prepare", "insert", destination, stdin="## Added\n")
    assert code is ExitCode.CONFLICT
    assert out == ""
    assert destination.partition("#")[0] in err
    assert guide_cli.json("status") == []


@pytest.mark.parametrize(
    ("operation", "placement", "warning"),
    [
        ("move", (), "Append guide.md to manual.md and remove guide.md on apply."),
        ("copy", (), "Append guide.md to manual.md and keep guide.md on apply."),
        (
            "move",
            ("--before", "# Manual"),
            "Insert guide.md into manual.md before # Manual and remove guide.md on apply.",
        ),
    ],
)
def test_merge_preview_identifies_overwrites_and_source_fate(
    tmp_path: Path, operation: str, placement: tuple[str, ...], warning: str
) -> None:
    (tmp_path / "guide.md").write_bytes(b"---\nstatus: new\n---\n# Guide\n")
    (tmp_path / "manual.md").write_bytes(b"---\nstatus: old\n---\n# Manual\n")
    preview = DiskCli(tmp_path).json(
        "prepare", operation, "guide.md", "--to", "manual.md", *placement
    )
    assert preview["warnings"] == [
        "Overwrite frontmatter keys in manual.md: status.",
        warning,
    ]


def test_text_review_summarizes_unresolved_links_and_keeps_other_warnings(
    guide_cli: DiskCli,
) -> None:
    (guide_cli.root / "index.md").write_text(
        "\n".join(f"[page](missing{i}.md)" for i in range(8)), encoding="utf-8"
    )
    code, _, err = guide_cli.run(
        "prepare",
        "move",
        "docs/guide.md",
        "start.md",
        "+",
        "move",
        "start.md",
        "readme.md",
        "+",
        "remove",
        "absent.md",
        "-F",
        "text",
    )
    assert code == ExitCode.SUCCESS, err
    review = guide_cli.json("query", "-1")
    assert (
        len([w for w in review["warnings"] if w.startswith("Unresolved reference")])
        == 8
    )
    assert err.count("Unresolved reference") == 5
    assert "3 more unresolved references" in err
    assert f"query {review['edit_id']} -F json" in err
    assert "absent.md (noop)" in err
    code, _, applied = guide_cli.run("apply", "-1", "-F", "text")
    assert code == ExitCode.SUCCESS, applied
    assert "3 more unresolved references" in applied


def test_document_body_miss_explains_why_section_text_was_not_found(
    guide_cli: DiskCli,
) -> None:
    code, out, err = guide_cli.run(
        "prepare",
        "update",
        "docs/guide.md",
        "--scope",
        "body",
        "--old",
        "Old alpha",
        "--new",
        "Updated",
    )
    assert code == ExitCode.CONFLICT
    assert not out
    assert "docs/guide.md" in err
    assert "before the first heading" in err
    assert "prose" in err


def test_distinct_collision_warnings_identify_each_target(guide_cli: DiskCli) -> None:
    for name in ("a.md", "b.md"):
        (guide_cli.root / name).write_bytes(b"old and new\n")
    result = guide_cli.json(
        "prepare",
        "update",
        "a.md",
        "b.md",
        "--scope",
        "prose",
        "--old",
        "old",
        "--new",
        "new",
    )
    first, second = result["warnings"]
    assert "a.md" in first
    assert "b.md" in second


def test_bare_review_totals_follow_direction_and_label_partial_pages(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.md").write_bytes(b"# A\nBody\n")
    (tmp_path / "b.md").write_bytes(b"# B\n")
    cli = DiskCli(tmp_path)
    cli.text("prepare", "remove", "a.md", "b.md")
    assert cli.text("query", "-1", "-F", "text").endswith("Total · 2 files · +0 -3\n")
    assert cli.text("query", "-1", "-F", "text", "--limit", "1").endswith(
        "Shown · 1 file · +0 -2\n"
    )
    cli.text("apply", "-1")
    assert cli.text("query", "-1", "-F", "text").endswith("Total · 2 files · +3 -0\n")


def test_noop_reports_skips_once_without_an_id(guide_cli: DiskCli) -> None:
    args = ("prepare", "remove", "missing.md")
    code, out, err = guide_cli.run(*args)
    assert (code, err) == (ExitCode.SUCCESS, "")
    assert json.loads(out) == {"status": "noop", "warnings": ["missing.md (noop)"]}
    for options in (("-F", "text"), ("--result", ".changes[]")):
        assert guide_cli.run(*args, *options) == (
            ExitCode.SUCCESS,
            "",
            "warning: missing.md (noop)\n",
        )
    assert guide_cli.json("status") == []


def test_projected_json_keeps_audit_diagnostics(guide_cli: DiskCli) -> None:
    edit = guide_cli.json("prepare", "copy", "docs", "backup")
    code, out, err = guide_cli.run(
        "query", "-1/backup", "-s", ".audit.broken[]", "-F", "json"
    )
    assert code == ExitCode.SUCCESS, err
    assert json.loads(out)["edit_id"] == edit["edit_id"]
    assert "meta: scanned=1" in err
