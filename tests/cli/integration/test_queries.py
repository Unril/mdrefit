"""CLI integration tests for queries."""

import json
from dataclasses import replace
from io import BytesIO, TextIOWrapper

import pytest
from inline_snapshot import snapshot

from mdrefit.cli import ExitCode, main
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


def test_piped_directory_defaults_to_direct_children_as_ndjson() -> None:
    cli = make_cli({"docs/asset.bin": b"\x00\xff", "docs/sub/page.md": "# Nested\n"})
    assert cli.run(["query", "docs"]) == ExitCode.SUCCESS
    assert [json.loads(row) for row in cli.out.getvalue().splitlines()] == snapshot(
        [
            {"path": "docs/asset.bin", "kind": "file", "n_bytes": 2},
            {"path": "docs/sub", "kind": "directory"},
        ]
    )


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
    ("fmt", "selector", "expected_hint"),
    [
        ("plain", "{p: .path}", "expected string values"),
        ("table", ".path", "table"),
        ("raw", "empty", "raw"),
        ("raw", ".children", "expected string values"),
        ("raw", '"one", "two"', "raw"),
    ],
    ids=[
        "plain-rejects-objects",
        "table-rejects-scalars",
        "raw-rejects-empty",
        "raw-rejects-arrays",
        "raw-rejects-multiple",
    ],
)
def test_query_rejects_incompatible_result_shape(
    fmt: str, selector: str, expected_hint: str
) -> None:
    bad = make_cli(_RICH_DOCS)
    assert (
        bad.run(["query", "docs", "-s", selector, "-F", fmt]) == ExitCode.INVALID_INPUT
    )
    assert bad.out.getvalue() == ""
    assert expected_hint in bad.err.getvalue().lower()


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
    assert "raw" in cli.err.getvalue().lower()


@pytest.mark.parametrize(
    ("arguments", "expected_hint"),
    [
        (["docs", "--max-lines", "12"], "--max-lines"),
        (["docs", "-s", ".path", "-F", "text"], "text"),
        (["docs", "--exit-status", "--fail-if-any"], "--fail-if-any"),
        (["-1/.", "-F", "patch"], "patch"),
    ],
)
def test_incompatible_options_fail_before_opening_a_workspace(
    arguments: list[str], expected_hint: str
) -> None:
    cli = make_cli()
    assert cli.run(["query", *arguments]) == ExitCode.INVALID_INPUT
    assert expected_hint in cli.err.getvalue().lower()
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
    assert "scanned=1" in clean.err.getvalue()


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


def test_colored_ndjson_on_narrow_encoding_pipe_writes_utf8_with_ansi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--color always on a cp1252 non-TTY pipe emits ANSI escapes and UTF-8 bytes safely."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    raw_buf = BytesIO()
    pipe = TextIOWrapper(raw_buf, encoding="cp1252")
    cli = make_cli({"a.md": "# Café\n", "b.md": "# 日本語\n"}, is_tty=False)
    deps = replace(cli.deps, stdout=pipe)
    code = main(
        [
            "--color",
            "always",
            "query",
            "-s",
            "walk_nodes | sections | {path, title}",
            "-F",
            "ndjson",
        ],
        deps=deps,
    )
    pipe.flush()
    assert code is ExitCode.SUCCESS
    rendered = raw_buf.getvalue().decode("utf-8")
    assert "\x1b[" in rendered
    assert "Café" in rendered
    assert "日本語" in rendered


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
                "-I",
                "--arg",
                "want",
                "ignored.md",
                "--argjson",
                "depth",
                "2",
                "-s",
                ".children[] | select(.name == $want and .depth_fs == $depth) | .path",
                "-F",
                "plain",
            ]
        )
        == ExitCode.SUCCESS
    )
    assert include_cli.out.getvalue().splitlines() == ["docs/ignored.md"]
