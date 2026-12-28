"""CLI integration tests for queries."""

import json

import pytest
from inline_snapshot import snapshot

from mdrefit.cli import ExitCode
from tests.cli.helpers import make_cli

_RICH_DOCS: dict[str, str | bytes] = {
    "docs/guide.md": (
        "---\ntitle: Guide\nmeta:\n  owner: team\ntags:\n  - a\n  - b\n---\n\n"
        "# Guide\n\nIntro.\n\n## Setup\n\nInstall uv.\n"
    ),
    "docs/asset.bin": b"\x00\x01\x02\x03",
}


def test_query_tree_keeps_long_heading_unwrapped_on_pipe() -> None:
    """Piped -F text keeps long headings on one line without trailing padding."""
    long_title = "Very long heading " + ("segment " * 14).strip()
    cli = make_cli({"long.md": f"# {long_title}\n\nBody.\n"})
    assert cli.run(["query", "long.md", "--format", "text"]) == ExitCode.SUCCESS, (
        cli.err.getvalue()
    )
    heading_lines = [
        line for line in cli.out.getvalue().splitlines() if long_title in line
    ]
    assert len(heading_lines) == 1
    assert heading_lines[0] == heading_lines[0].rstrip()


@pytest.mark.parametrize(
    "bad_cmd",
    [
        ["query", "docs", "-F", "tree"],
        ["query", "docs", "--slurp", "-F", "text"],
        ["query", "docs", "-s", ".path", "-F", "text"],
        ["query", "docs", "-C", "2", "-F", "json"],
        ["query", "docs", "-C", "1", "--view", "links"],
        ["query", "docs", "-C", "1", "--slurp"],
        ["query", "docs", "-C", "1", "-s", ".", "-F", "text"],
    ],
    ids=[
        "retired-tree",
        "text-with-slurp",
        "text-with-select",
        "context-with-json",
        "context-with-template",
        "context-with-slurp",
        "context-with-select",
    ],
)
def test_query_rejects_incompatible_format_flags(bad_cmd: list[str]) -> None:
    """Human formatting requires unprojected records. Context requires an outline."""
    cli = make_cli()
    assert cli.run(bad_cmd) == ExitCode.INVALID_INPUT


@pytest.mark.parametrize(
    ("root", "view", "expected"),
    [
        (
            "docs",
            "links",
            "docs/g.md:1: other.md#setup (ok)\ndocs/g.md:3: lost.md (broken_file)\n",
        ),
        ("docs/other.md", "backlinks", "docs/g.md:1: other.md#setup (ok)\n"),
        ("docs", "broken-links", "docs/g.md:3: lost.md (broken_file)\n"),
    ],
)
def test_query_text_keeps_one_line_per_link(
    root: str, view: str, expected: str
) -> None:
    cli = make_cli(
        {
            "docs/g.md": "[other](other.md#setup)\n\n[missing](lost.md)",
            "docs/other.md": "# Setup\n",
        }
    )
    assert cli.run(["query", root, "--view", view, "-F", "text"]) == ExitCode.SUCCESS
    assert cli.out.getvalue() == expected


def test_empty_audit_with_exclusions_explains_how_to_inspect_skipped_scope() -> None:
    cli = make_cli({"docs/g.md": "[other](other.md)"})
    assert cli.run(["check-links", "-E", "docs", "-F", "json"]) == ExitCode.SUCCESS
    assert json.loads(cli.out.getvalue()) == []
    assert "No Markdown files scanned" in cli.err.getvalue()
    assert "--no-ignore" in cli.err.getvalue()
    assert "--exclude" in cli.err.getvalue()


def test_query_text_stats_counts_live_files_once() -> None:
    cli = make_cli(_RICH_DOCS)
    assert cli.run(["query", "docs", "--view", "stats"]) == ExitCode.SUCCESS
    assert cli.out.getvalue().splitlines() == ["2 files"]


@pytest.mark.parametrize("is_tty", [False, True], ids=["pipe", "terminal"])
def test_query_context_starts_at_first_nonblank_body_line(is_tty: bool) -> None:
    cli = make_cli(
        {"guide.md": "# Setup\n\n  \n  **Install** uv.\n\nNext.\nHidden.\n"},
        is_tty=is_tty,
    )
    assert (
        cli.run(["--color", "never", "query", "guide.md", "-C", "3"])
        == ExitCode.SUCCESS
    )
    assert cli.out.getvalue() == snapshot("""\
guide.md (7 lines)
└── 1:# Setup  L1-7
    │   **Install** uv.
    │ \n\
    │ Next.
""")


def test_query_raw_deduplicates_nested_sections() -> None:
    cli = make_cli()
    assert cli.run(["query", "docs/guide.md", "--view", "raw"]) == ExitCode.SUCCESS
    assert cli.out.getvalue() == snapshot("""\
---
status: draft
---

# Guide

Intro line.

## Setup

Install uv.
""")


def test_query_raw_skips_directories_and_binary_files() -> None:
    rich = make_cli(_RICH_DOCS)
    assert rich.run(["query", "docs", "--view", "raw"]) == ExitCode.SUCCESS
    assert rich.out.getvalue() == snapshot("""\
---
title: Guide
meta:
  owner: team
tags:
  - a
  - b
---

# Guide

Intro.

## Setup

Install uv.
""")


@pytest.mark.parametrize(
    ("fmt", "selector"),
    [("plain", "{p: .path}"), ("table", ".path")],
    ids=["plain-rejects-objects", "table-rejects-scalars"],
)
def test_query_rejects_incompatible_result_shape(fmt: str, selector: str) -> None:
    bad = make_cli(_RICH_DOCS)
    assert (
        bad.run(["query", "docs", "-s", selector, "-F", fmt]) == ExitCode.INVALID_INPUT
    )


@pytest.mark.parametrize(
    ("fmt", "selector"),
    [
        ("plain", 'select(.name == "none") | .path'),
        ("table", 'select(.name == "nope")'),
    ],
    ids=["plain", "table"],
)
def test_query_empty_selection(fmt: str, selector: str) -> None:
    empty = make_cli(_RICH_DOCS)
    assert empty.run(["query", "docs", "-s", selector, "-F", fmt]) == ExitCode.SUCCESS
    assert empty.out.getvalue() == ""


def test_query_table_formats_nested_values() -> None:
    cli = make_cli(_RICH_DOCS)
    assert (
        cli.run(
            [
                "query",
                "docs",
                "--view",
                "frontmatter",
                "-s",
                "{path, owner: .frontmatter.meta, tags: .frontmatter.tags, empty: null}",
                "-F",
                "table",
            ]
        )
        == ExitCode.SUCCESS
    )
    assert cli.out.getvalue().rstrip() == snapshot("""\
path           owner              tags        empty
docs/guide.md  {"owner": "team"}  ["a", "b"]""")


def test_query_tree_formats_dirs_binary_and_frontmatter() -> None:
    """Outline text renders directories, binary sizes, frontmatter and headings."""
    cli = make_cli(_RICH_DOCS)
    assert cli.run(["query", "", "-F", "text"]) == ExitCode.SUCCESS
    assert cli.out.getvalue() == snapshot("""\
docs/
├── docs/asset.bin (4 B)
└── docs/guide.md (16 lines)
    ├── @frontmatter.yaml (1-8)
    └── 10:# Guide  L10-16 (body 11-13)
        └── 14:## Setup  L14-16
""")
    assert cli.err.getvalue() == ""


def test_outline_lists_closing_definitions_beside_headings() -> None:
    cli = make_cli({"a.md": "# Intro\n\nRead [this][p].\n\n[p]: page.md\n"})
    assert cli.run(["query", "a.md", "-F", "text"]) == ExitCode.SUCCESS
    assert cli.out.getvalue().splitlines()[-1] == "└── @references (5-5)"


def test_empty_tree() -> None:
    empty = make_cli({})
    assert empty.run(["query", "", "-F", "text"]) == ExitCode.SUCCESS
    assert empty.out.getvalue() == ""


def test_query_rejects_retired_meta_flag() -> None:
    cli = make_cli({})
    assert cli.run(["query", "--meta"]) is ExitCode.INVALID_INPUT
    assert "--meta" in cli.err.getvalue()


def test_query_broken_links_reports_skips_even_after_limit() -> None:
    cli = make_cli({"a.md": "[A](absent.md) [B](missing.md)", "bad.md": b"\xff\xfe"})
    assert (
        cli.run(["query", "--view", "broken-links", "--limit", "1", "-F", "json"])
        is ExitCode.SUCCESS
    )
    assert json.loads(cli.out.getvalue()) == snapshot(
        [
            {
                "source": "a.md",
                "document": "a.md",
                "target": "absent.md",
                "resolved": None,
                "fragment": None,
                "kind": "link",
                "status": "broken_file",
                "line": 1,
            }
        ]
    )
    assert cli.err.getvalue() == snapshot("""\
meta: scanned=1 excluded=0 skipped=1 total=2
  skipped: bad.md: DECODE_ERROR: UTF-8 decode error at byte 0: invalid start byte.
""")


@pytest.mark.parametrize("fmt", ["json", "text", "plain"])
def test_query_fails_on_required_read(fmt: str) -> None:
    cli = make_cli({"bad.md": b"\xff\xfe"})
    assert (
        cli.run(
            ["query", "bad.md", "--view", "raw", "-F", fmt]
            if fmt == "plain"
            else ["query", "bad.md", "-F", fmt]
        )
        is ExitCode.FAILURE
    )
    assert cli.err.getvalue().count("bad.md") == 1
    assert cli.out.getvalue() == ""


@pytest.mark.parametrize("fmt", ["json", "ndjson"])
def test_query_rejects_nonfinite_numbers_before_output(fmt: str) -> None:
    cli = make_cli({"guide.md": "# Guide\n"})
    assert (
        cli.run(["query", "guide.md", "-s", "[nan, infinite]", "-F", fmt])
        == ExitCode.INVALID_INPUT
    )
    assert cli.out.getvalue() == ""
    assert "INVALID_QUERY" in cli.err.getvalue()


def test_query_slurp_defaults_to_json() -> None:
    slurp_cli = make_cli()
    assert (
        slurp_cli.run(
            ["query", "docs", "--heading-depth", "0", "--slurp", "-s", "length"]
        )
        == ExitCode.SUCCESS
    )
    assert json.loads(slurp_cli.out.getvalue()) == snapshot([3])


def test_frontmatter_tty_defaults_to_json() -> None:
    tty_cli = make_cli(_RICH_DOCS, is_tty=True)
    assert (
        tty_cli.run(["--color", "never", "query", "docs", "--view", "frontmatter"])
        == ExitCode.SUCCESS
    )
    assert json.loads(tty_cli.out.getvalue()) == snapshot(
        [
            {
                "path": "docs/guide.md",
                "frontmatter": {
                    "title": "Guide",
                    "meta": {"owner": "team"},
                    "tags": ["a", "b"],
                },
            }
        ]
    )


def test_empty_selection_with_exit_flag_returns_conflict() -> None:
    empty_cli = make_cli()
    assert (
        empty_cli.run(["query", "docs", "-s", 'select(.title == "Nope")', "-e"])
        == ExitCode.CONFLICT
    )
    assert empty_cli.out.getvalue() == ""


def test_broken_links_take_priority_over_skipped_reads() -> None:
    """check-links prioritizes BROKEN_LINKS over INCOMPLETE_SCAN and formats text/JSON cleanly."""
    both = make_cli(
        {
            "a.md": "# A\n\n[Missing](nope.md) [Ext](https://example.com)\n",
            "bad.md": b"\xff\xfe",
        }
    )
    assert both.run(["check-links", "-F", "json"]) == ExitCode.BROKEN_LINKS
    assert json.loads(both.out.getvalue()) == snapshot(
        [
            {
                "source": "a.md",
                "document": "a.md",
                "target": "nope.md",
                "resolved": None,
                "fragment": None,
                "kind": "link",
                "status": "broken_file",
                "line": 3,
            }
        ]
    )
    assert both.err.getvalue() == snapshot("""\
meta: scanned=1 excluded=0 skipped=1 total=1
  skipped: bad.md: DECODE_ERROR: UTF-8 decode error at byte 0: invalid start byte.
""")


def test_skipped_reads_return_incomplete_scan() -> None:
    skipped_only = make_cli({"bad.md": b"\xff\xfe"})
    assert skipped_only.run(["check-links", "-F", "text"]) == ExitCode.INCOMPLETE_SCAN
    assert skipped_only.out.getvalue() == ""
    assert skipped_only.err.getvalue() == snapshot("""\
meta: scanned=0 excluded=0 skipped=1 total=0
  skipped: bad.md: DECODE_ERROR: UTF-8 decode error at byte 0: invalid start byte.
""")


def test_text_broken_link_location() -> None:
    text_broken = make_cli({"a.md": "# A\n\n[Missing](nope.md)\n"})
    assert (
        text_broken.run(["check-links", "a.md", "-F", "text"]) == ExitCode.BROKEN_LINKS
    )
    assert text_broken.out.getvalue() == snapshot("a.md:3: nope.md (broken_file)\n")


def test_clean_links_return_success() -> None:
    clean = make_cli({"a.md": "# A\n\n[Ok](a.md)\n"})
    assert clean.run(["check-links"]) == ExitCode.SUCCESS


def test_forced_color_preserves_raw_content(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)

    raw_cli = make_cli({"guide.md": "# Guide\n\nSome **bold** text.\n"})
    assert (
        raw_cli.run(["--color", "always", "query", "guide.md", "--view", "raw"])
        == ExitCode.SUCCESS
    )
    assert raw_cli.out.getvalue() == snapshot("# Guide\n\nSome **bold** text.\n")


def test_colored_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    json_cli = make_cli({"guide.md": "# Guide\n\nIntro.\n"})
    assert (
        json_cli.run(["--color", "always", "query", "guide.md", "-F", "json"])
        == ExitCode.SUCCESS
    )
    assert "\x1b[" in json_cli.out.getvalue()
    assert "guide.md" in json_cli.out.getvalue()


def test_colored_link_report(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    links_cli = make_cli(
        {
            "docs/a.md": "# A\n\n[Bad](b.md#nope)\n[Missing](gone.md)\n",
            "docs/b.md": "# B\n\nOk.\n",
        }
    )
    assert (
        links_cli.run(["--color", "always", "check-links", "docs", "-F", "text"])
        == ExitCode.BROKEN_LINKS
    )
    assert "\x1b[" in links_cli.out.getvalue()
    assert "broken_fragment in docs/b.md" in links_cli.out.getvalue()
    assert "broken_file" in links_cli.out.getvalue()


def test_query_flags_no_ignore_exclude_and_jq_vars() -> None:
    """--no-ignore/-I, --exclude/-E, and valid --arg/--argjson filter results end-to-end."""
    docs: dict[str, str | bytes] = {
        ".gitignore": "/docs/ignored.md\n",
        "docs/a.md": "# A\n\nAlpha.\n",
        "docs/skip.md": "# Skip\n\nSkipped.\n",
        "docs/ignored.md": "# Ignored\n\nHidden.\n",
    }

    default_cli = make_cli(docs)
    assert (
        default_cli.run(
            [
                "query",
                "docs",
                "--heading-depth",
                "0",
                "-E",
                "**/skip.md",
                "-s",
                'select(.kind == "document") | .path',
                "-F",
                "plain",
            ]
        )
        == ExitCode.SUCCESS
    )
    assert default_cli.out.getvalue().splitlines() == ["docs/a.md"]

    include_cli = make_cli(docs)
    assert (
        include_cli.run(
            [
                "query",
                "docs",
                "--heading-depth",
                "0",
                "-I",
                "--arg",
                "want",
                "ignored.md",
                "--argjson",
                "depth",
                "1",
                "-s",
                "select(.name == $want and .fs_depth == $depth) | .path",
                "-F",
                "plain",
            ]
        )
        == ExitCode.SUCCESS
    )
    assert include_cli.out.getvalue().splitlines() == ["docs/ignored.md"]
