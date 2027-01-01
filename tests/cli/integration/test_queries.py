"""CLI integration tests for queries."""

import json
import sys
from dataclasses import replace
from io import BytesIO, TextIOWrapper

import pytest
from inline_snapshot import snapshot
from rich.text import Text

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
        ([], '"\ufeff# Title\\r\\nLast"\n'),
        (["-F", "text"], "\ufeff# Title\r\nLast"),
        (["-s", '"A\\n"', "-F", "raw"], "A\n"),
        (["-s", '"A\\n", "B"', "-F", "text"], "A\n\nB\n"),
        (["-s", '"A"'], '"A"\n'),
        (
            ["-s", '"A", {depth}, [true], null', "-F", "text"],
            'A\n{"depth": 1}\n[true]\nnull\n',
        ),
        (["-s", "{depth}", "-F", "json"], '[{"depth":1}]\n'),
        (["-s", "empty", "-F", "json"], "[]\n"),
        (["-F", "raw"], "\ufeff# Title\r\nLast"),
        (["-s", "null", "-F", "raw"], ""),
        (["-s", '""', "-F", "raw"], ""),
        (["-s", "true", "-F", "raw"], "true"),
        (["-s", "false", "-F", "raw"], "false"),
        (["-s", "(-2)", "-F", "raw"], "-2"),
        (["-s", "1.5", "-F", "raw"], "1.5"),
    ],
)
def test_literal_and_selected_values(arguments: list[str], expected: str) -> None:
    cli = make_cli({"guide.md": b"\xef\xbb\xbf# Title\r\nLast"})
    assert cli.run(["query", "guide.md", *arguments]) == ExitCode.SUCCESS
    assert cli.out.getvalue() == expected


@pytest.mark.parametrize(
    ("argument", "expected"),
    [
        (r".\docs\guide.md", "docs/guide.md"),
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


def test_terminal_projection_defaults_to_text() -> None:
    cli = make_cli(is_tty=True)
    assert (
        cli.run(["--color", "never", "query", "docs", "-s", ".path"])
        == ExitCode.SUCCESS
    )
    assert cli.out.getvalue() == "docs\n"


@pytest.mark.parametrize(
    ("tty", "color", "no_color", "highlighted"),
    [
        (True, "auto", "", True),
        (False, "auto", "", False),
        (True, "auto", "1", False),
        (False, "always", "1", True),
        (True, "never", "", False),
    ],
)
def test_pretty_json_preserves_layout_and_values(
    tty: bool,
    color: str,
    no_color: str,
    highlighted: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_COLOR", no_color)
    selector = '"日", {a: [1, false], b: {leaf: ["x" * 150]}}, null'
    args = ["query", "docs", "-s", selector]
    compact = make_cli()
    pretty = make_cli(is_tty=tty)
    assert compact.run(["--color", "never", *args, "-F", "json"]) is ExitCode.SUCCESS
    assert pretty.run(["--color", color, *args, "-F", "json"]) is ExitCode.SUCCESS
    output = pretty.out.getvalue()
    assert ("\x1b[" in output) == highlighted
    rendered = Text.from_ansi(output).plain if highlighted else output
    if tty:
        assert rendered == (
            '[\n  "日",\n  {\n    "a": [1, false],\n    "b": {\n'
            f'      "leaf": [\n        "{"x" * 150}"\n      ]\n'
            "    }\n  },\n  null\n]\n"
        )
    else:
        assert rendered == compact.out.getvalue()
    assert json.loads(rendered) == json.loads(compact.out.getvalue())


@pytest.mark.parametrize(
    ("width", "expected"),
    [(10, '[{"a": 1}]\n'), (9, '[\n  {\n    "a": 1\n  }\n]\n')],
)
def test_terminal_json_fits_exact_width(width: int, expected: str) -> None:
    cli = make_cli(is_tty=True)
    deps = replace(cli.deps, width=width)
    args = ["--color", "never", "query", "-s", "{a:1}", "-F", "json"]
    assert main(args, deps=deps) is ExitCode.SUCCESS
    assert cli.out.getvalue() == expected


@pytest.mark.parametrize(
    ("size", "expected"),
    [(96, '["' + "x" * 96 + '"]\n'), (97, '[\n  "' + "x" * 97 + '"\n]\n')],
)
def test_redirected_text_uses_fallback_width(size: int, expected: str) -> None:
    cli = make_cli()
    assert cli.run(["query", "-s", f'["x" * {size}]', "-F", "text"]) is ExitCode.SUCCESS
    assert cli.out.getvalue() == expected


def test_raw_rejects_truncated_selection() -> None:
    cli = make_cli()
    assert (
        cli.run(["query", "-s", "1, 2", "--limit", "1", "-F", "raw"])
        is ExitCode.INVALID_INPUT
    )
    assert cli.out.getvalue() == ""
    assert "complete" in cli.err.getvalue()


@pytest.mark.parametrize("options", [[], ["-F", "text"]])
def test_selected_text_highlights_only_structured_values(options: list[str]) -> None:
    cli = make_cli(is_tty=not options)
    selector = '"日\\n", "", true, null, 2, {"a":["é",false]}'
    assert (
        cli.run(["--color", "always", "query", "docs", "-s", selector, *options])
        is ExitCode.SUCCESS
    )
    rendered = cli.out.getvalue()
    assert rendered.startswith("日\n\n\ntrue\nnull\n2\n")
    assert "\x1b[" in rendered
    assert (
        Text.from_ansi(rendered).plain == '日\n\n\ntrue\nnull\n2\n{"a": ["é", false]}\n'
    )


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
        ("table", ".path", "stream of objects"),
        ("table", "[{path}, null]", "array of objects"),
        ("table", "[{path}], [{path}]", ".[]"),
        ("raw", "empty", "raw"),
        ("raw", ".children", "scalar"),
        ("raw", "{}", "scalar"),
        ("raw", "[]", "scalar"),
        ("table", "{a:1}, null", "stream of objects"),
        ("raw", '"one", "two"', "raw"),
    ],
    ids=[
        "table-rejects-scalars",
        "table-rejects-mixed-array",
        "table-rejects-multiple-arrays",
        "raw-rejects-empty",
        "raw-rejects-arrays",
        "raw-rejects-object",
        "raw-rejects-empty-array",
        "table-rejects-late-scalar",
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
        ("text", 'select(.name == "none") | .path'),
        ("table", 'select(.name == "nope")'),
        ("table", "[]"),
        ("table", "{}"),
    ],
    ids=["text", "table", "empty-array", "empty-object"],
)
def test_query_empty_selection(fmt: str, selector: str) -> None:
    empty = make_cli(_RICH_DOCS)
    assert empty.run(["query", "docs", "-s", selector, "-F", fmt]) == ExitCode.SUCCESS
    assert empty.out.getvalue() == ""


@pytest.mark.parametrize("selector", [".", "[.]"])
def test_query_table_formats_nested_values(selector: str) -> None:
    cli = make_cli(_RICH_DOCS)
    assert (
        cli.run(
            [
                "query",
                "docs/guide.md",
                "-s",
                "{path, owner: .frontmatter.meta, tags: .frontmatter.tags, empty: null} | "
                + selector,
                "-F",
                "table",
            ]
        )
        == ExitCode.SUCCESS
    )
    assert cli.out.getvalue().rstrip() == snapshot("""\
path          │ owner            │ tags      │ empty
──────────────┼──────────────────┼───────────┼──────
docs/guide.md │ {"owner":"team"} │ ["a","b"] │ null""")


@pytest.mark.parametrize("selector", [".[]", "."])
def test_table_distinguishes_missing_null_and_numeric_cells(selector: str) -> None:
    cli = make_cli()
    rows = "[{n:1, ok:true, v:null}, {n:12, ok:false, meta:[1,2]}]"
    assert (
        cli.run(["query", "-s", f"{rows} | {selector}", "-F", "table"])
        is ExitCode.SUCCESS
    )
    assert [line.rstrip() for line in cli.out.getvalue().splitlines()] == [
        " n │ ok    │ v    │ meta",
        "───┼───────┼──────┼──────",
        " 1 │ true  │ null │",
        "12 │ false │      │ [1,2]",
    ]


def test_table_uses_ascii_separators_and_keeps_literal_strings_on_a_limited_terminal() -> (
    None
):
    cli = make_cli(is_tty=True)
    buffer = BytesIO()
    stream = TextIOWrapper(buffer, encoding="ascii")
    args = ["--color", "never", "query", "-s", '{a:"[red]", b:1}', "-F", "table"]
    assert main(args, deps=replace(cli.deps, stdout=stream)) is ExitCode.SUCCESS
    stream.flush()
    assert buffer.getvalue().splitlines() == [b"a     | b", b"------+--", b"[red] | 1"]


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


@pytest.mark.parametrize("fmt", ["json", "raw", "ndjson"])
@pytest.mark.parametrize(
    "selector",
    [
        "[nan, infinite]",
        pytest.param(
            f"reduce range({sys.get_int_max_str_digits()}) as $i (1; . * 10)",
            marks=pytest.mark.skipif(
                not sys.get_int_max_str_digits(), reason="Integer digit limit disabled"
            ),
            id="oversized-int",
        ),
    ],
)
def test_query_rejects_unencodable_numbers_before_output(
    fmt: str, selector: str
) -> None:
    cli = make_cli({"guide.md": "# Guide\n"})
    assert (
        cli.run(["query", "guide.md", "-s", selector, "-F", fmt])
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


def test_forced_color_preserves_raw_content(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)

    raw_cli = make_cli({"guide.md": "# Guide\n\nSome **bold** text.\n"})
    assert (
        raw_cli.run(["--color", "always", "query", "guide.md", "-F", "raw"])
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
            "traverse | sections | {path, title}",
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
