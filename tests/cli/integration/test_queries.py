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
    ("args", "expected"),
    [
        ([], ("mdrefit help jq",)),
        (["fields"], (".path",)),
        (["functions"], ("traverse_fs",)),
        (["examples"], ("mdrefit query",)),
        ([".path"], ("Escaped address", ".all_code_blocks[].path", ".changes[].path")),
        (["traverse_fs"], ("traverse_fs | .kind", "traverse_fs($depth)")),
        (["md_link"], ("On guide.md/# FAQ[1]: md_link",)),
    ],
)
def test_offline_jq_help(args: list[str], expected: tuple[str, ...]) -> None:
    cli = make_cli()
    assert cli.run(["help", "jq", *args]) == ExitCode.SUCCESS
    for phrase in expected:
        assert phrase in cli.out.getvalue()
    assert not cli.err.getvalue()
    assert not cli.calls


def test_unknown_jq_topic_points_to_overview() -> None:
    cli = make_cli()
    assert cli.run(["help", "jq", ".unknown"]) == ExitCode.INVALID_INPUT
    assert ".unknown" in cli.err.getvalue()
    assert "mdrefit help jq" in cli.err.getvalue()
    assert not cli.out.getvalue()
    assert not cli.calls


@pytest.mark.parametrize(
    ("argument", "expected"),
    [
        (r".\docs\guide.md", "docs/guide.md"),
        (r".\docs\guide.md#%73etup", "docs/guide.md/# Guide/## Setup"),
        (r".\docs/guide.md\# Guide/## Setup", "docs/guide.md/# Guide/## Setup"),
        (r".\abc\notes.md", "abc/notes.md"),
        (r"abc.md\# I\/O \[x\] \\ A[2]", r"abc.md/# I\/O \[x\] \\ A[2]"),
    ],
)
def test_query_normalizes_separators_and_preserves_escapes(
    argument: str, expected: str
) -> None:
    heading = "# I/O [x] \\ A\n"
    cli = make_cli({**_RICH_DOCS, "abc/notes.md": "# Notes\n", "abc.md": heading * 2})
    assert cli.run(["query", argument, "-s", ".path"]) == ExitCode.SUCCESS, (
        cli.err.getvalue()
    )
    assert json.loads(cli.out.getvalue()) == expected


def test_fragment_prefers_literal_filename() -> None:
    cli = make_cli({**_RICH_DOCS, "docs/guide.md#setup": "literal"})
    assert cli.run(["query", "docs/guide.md#setup", "-s", ".path"]) is ExitCode.SUCCESS
    assert json.loads(cli.out.getvalue()) == "docs/guide.md#setup"


def test_unknown_fragment_never_returns_the_whole_document() -> None:
    cli = make_cli(_RICH_DOCS)
    assert cli.run(["query", "docs/guide.md#absent"]) is ExitCode.CONFLICT
    assert cli.out.getvalue() == ""
    assert "absent" in cli.err.getvalue()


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


@pytest.mark.parametrize("fmt", ["json", "raw", "text"])
def test_query_fails_on_required_read(fmt: str) -> None:
    cli = make_cli({"docs/bad.md": b"\xef\xbb\xbf# \xff"})
    assert cli.run(["query", "docs/bad.md", "-F", fmt]) is ExitCode.FAILURE
    assert cli.err.getvalue().count("docs/bad.md") == 1
    assert "byte 5: invalid start byte" in cli.err.getvalue()
    assert cli.out.getvalue() == ""


@pytest.mark.parametrize(
    ("arguments", "expected_hint"),
    [
        (["docs", "--max-lines", "12"], "--max-lines"),
        (["docs", "-F", "plain"], "plain"),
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
                "text",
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
                "text",
            ]
        )
        == ExitCode.SUCCESS
    )
    assert include_cli.out.getvalue().splitlines() == ["docs/ignored.md"]
