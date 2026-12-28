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


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ([], "\ufeff# Title\r\nLast"),
        (["-F", "plain"], "\ufeff# Title\r\nLast\n"),
        (["-s", '"A\\n"', "-F", "raw"], "A\n"),
        (["-s", '"A\\n", "B"', "-F", "plain"], "A\n\nB\n"),
        (["-s", '"A"'], '"A"\n'),
    ],
)
def test_literal_and_selected_strings(arguments: list[str], expected: str) -> None:
    cli = make_cli({"guide.md": b"\xef\xbb\xbf# Title\r\nLast"})
    assert cli.run(["query", "guide.md", *arguments]) == ExitCode.SUCCESS
    assert cli.out.getvalue() == expected


def test_directory_defaults_to_direct_children_only() -> None:
    cli = make_cli(_RICH_DOCS)
    assert cli.run(["query", "docs"]) == ExitCode.SUCCESS
    assert [json.loads(row)["path"] for row in cli.out.getvalue().splitlines()] == [
        "docs/asset.bin",
        "docs/guide.md",
    ]


def test_terminal_directory_listing() -> None:
    cli = make_cli(
        {"docs/page.md": "# Heading\n", "docs/sub/page.md": "text"}, is_tty=True
    )
    assert cli.run(["--color", "never", "query", "docs"]) == ExitCode.SUCCESS
    assert cli.out.getvalue().splitlines() == ["docs/page.md", "docs/sub/"]


def test_terminal_projection_defaults_to_json() -> None:
    cli = make_cli(is_tty=True)
    assert (
        cli.run(["--color", "never", "query", "docs", "-s", ".path"])
        == ExitCode.SUCCESS
    )
    assert json.loads(cli.out.getvalue()) == ["docs"]


def test_empty_audit_with_exclusions_explains_how_to_inspect_skipped_scope() -> None:
    cli = make_cli({"docs/g.md": "[other](other.md)"})
    assert (
        cli.run(["query", "-s", ".audit.broken[]", "-E", "docs", "-F", "json"])
        == ExitCode.SUCCESS
    )
    assert json.loads(cli.out.getvalue()) == []
    assert "No Markdown files scanned" in cli.err.getvalue()
    assert "--no-ignore" in cli.err.getvalue()
    assert "--exclude" in cli.err.getvalue()


@pytest.mark.parametrize(
    ("fmt", "selector"),
    [
        ("plain", "{p: .path}"),
        ("table", ".path"),
        ("raw", "empty"),
        ("raw", ".children"),
        ("raw", '"one", "two"'),
    ],
    ids=[
        "plain-rejects-objects",
        "table-rejects-scalars",
        "raw-rejects-empty",
        "raw-rejects-arrays",
        "raw-rejects-multiple",
    ],
)
def test_query_rejects_incompatible_result_shape(fmt: str, selector: str) -> None:
    bad = make_cli(_RICH_DOCS)
    assert (
        bad.run(["query", "docs", "-s", selector, "-F", fmt]) == ExitCode.INVALID_INPUT
    )
    assert bad.out.getvalue() == ""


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
                "docs/guide.md",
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


def test_paginated_audit_remains_incomplete_when_reads_are_skipped() -> None:
    cli = make_cli({"a.md": "[A](absent.md) [B](missing.md)", "bad.md": b"\xff\xfe"})
    assert (
        cli.run(
            ["query", "-s", ".audit.broken[] | .target", "--limit", "1", "-F", "json"]
        )
        is ExitCode.INCOMPLETE_SCAN
    )
    assert json.loads(cli.out.getvalue()) == ["absent.md"]
    assert cli.err.getvalue() == snapshot("""\
meta: scanned=1 excluded=0 skipped=1 total=2
  skipped: bad.md: DECODE_ERROR: UTF-8 decode error at byte 0: invalid start byte.
""")


@pytest.mark.parametrize("fmt", ["json", "raw", "plain"])
def test_query_fails_on_required_read(fmt: str) -> None:
    cli = make_cli({"bad.md": b"\xff\xfe"})
    assert cli.run(["query", "bad.md", "-F", fmt]) is ExitCode.FAILURE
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


def test_raw_refuses_a_truncated_stream() -> None:
    cli = make_cli()
    assert (
        cli.run(
            ["query", "docs", "-s", ".children[].path", "--limit", "1", "-F", "raw"]
        )
        is ExitCode.INVALID_INPUT
    )
    assert cli.out.getvalue() == ""


@pytest.mark.parametrize(
    "arguments",
    [
        ["docs", "--max-lines", "12"],
        ["docs", "-s", ".path", "-F", "text"],
        ["docs", "--exit-status", "--fail-if-any"],
        ["-1/.", "-F", "patch"],
    ],
)
def test_incompatible_options_fail_before_opening_a_workspace(
    arguments: list[str],
) -> None:
    cli = make_cli()
    assert cli.run(["query", *arguments]) == ExitCode.INVALID_INPUT
    assert cli.calls == []


def test_empty_selection_with_exit_flag_returns_conflict() -> None:
    empty_cli = make_cli()
    assert (
        empty_cli.run(["query", "docs", "-s", 'select(.title == "Nope")', "-e"])
        == ExitCode.CONFLICT
    )
    assert empty_cli.out.getvalue() == ""


def test_broken_links_take_priority_over_skipped_reads() -> None:
    both = make_cli(
        {
            "a.md": "# A\n\n[Missing](nope.md) [Ext](https://example.com)\n",
            "bad.md": b"\xff\xfe",
        }
    )
    assert (
        both.run(
            ["query", "-s", ".audit.broken[].target", "--fail-if-any", "-F", "json"]
        )
        == ExitCode.MATCH_FOUND
    )
    assert json.loads(both.out.getvalue()) == ["nope.md"]
    assert both.err.getvalue() == snapshot("""\
meta: scanned=1 excluded=0 skipped=1 total=1
  skipped: bad.md: DECODE_ERROR: UTF-8 decode error at byte 0: invalid start byte.
""")


def test_skipped_reads_return_incomplete_scan() -> None:
    skipped_only = make_cli({"bad.md": b"\xff\xfe"})
    assert (
        skipped_only.run(["query", "-s", ".audit.broken[]", "--fail-if-any"])
        == ExitCode.INCOMPLETE_SCAN
    )
    assert skipped_only.out.getvalue() == ""
    assert skipped_only.err.getvalue() == snapshot("""\
meta: scanned=0 excluded=0 skipped=1 total=0
  skipped: bad.md: DECODE_ERROR: UTF-8 decode error at byte 0: invalid start byte.
""")


def test_fail_if_any_checks_values_independently_of_link_scans() -> None:
    cli = make_cli()
    assert (
        cli.run(["query", "docs", "-s", "false", "--fail-if-any"])
        is ExitCode.MATCH_FOUND
    )
    assert cli.out.getvalue() == "false\n"


def test_clean_links_return_success() -> None:
    clean = make_cli({"a.md": "# A\n\n[Ok](a.md)\n"})
    assert (
        clean.run(["query", "-s", ".audit.broken[]", "--fail-if-any"])
        == ExitCode.SUCCESS
    )


def test_forced_color_preserves_raw_content(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)

    raw_cli = make_cli({"guide.md": "# Guide\n\nSome **bold** text.\n"})
    assert raw_cli.run(["--color", "always", "query", "guide.md"]) == ExitCode.SUCCESS
    assert raw_cli.out.getvalue() == snapshot("# Guide\n\nSome **bold** text.\n")


def test_colored_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    json_cli = make_cli({"guide.md": "# Guide\n\nIntro.\n"})
    assert (
        json_cli.run(["--color", "always", "query", "guide.md", "-F", "json"])
        == ExitCode.SUCCESS
    )
    assert "\x1b[" in json_cli.out.getvalue()
    assert "# Guide" in json_cli.out.getvalue()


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
                ".children[] | documents | .path",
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
                ".children[] | select(.name == $want and .fs_depth == $depth) | .path",
                "-F",
                "plain",
            ]
        )
        == ExitCode.SUCCESS
    )
    assert include_cli.out.getvalue().splitlines() == ["docs/ignored.md"]
