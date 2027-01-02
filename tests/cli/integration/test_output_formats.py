"""CLI output formats, terminal rendering and redirected streams."""

import json
import re
import sys
from dataclasses import replace
from io import BytesIO, TextIOWrapper
from pathlib import Path
from typing import get_args

import pytest
from inline_snapshot import snapshot
from rich.text import Text

from mdrefit.cli import ExitCode, main
from mdrefit.cli.context import ValueFormat
from mdrefit.cli.output import QueryFormat, StatusFormat
from tests.cli.helpers import make_cli


@pytest.mark.parametrize(
    ("fmt", "expected"),
    [
        ("text", "Introduction\nInstallation\n"),
        ("json", '["Introduction","Installation"]\n'),
        ("ndjson", '"Introduction"\n"Installation"\n'),
    ],
)
def test_heading_titles_by_format(fmt: str, expected: str) -> None:
    cli = make_cli({"guide.md": "# Introduction\n\n## Installation\n"})
    args = ["query", "guide.md", "-s", "traverse | sections | .title", "-F", fmt]
    assert cli.run(args) is ExitCode.SUCCESS
    assert cli.out.getvalue() == expected


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ([], '"\ufeff# Title\\r\\nLast"\n'),
        (["-F", "text"], "\ufeff# Title\r\nLast"),
        (["-s", '"A\\n"', "-F", "raw"], "A\n"),
        (["-s", '"A\\n", "B", "", "  C\\r\\n\\n"', "-F", "text"], "A\nB\n\n  C\r\n\n"),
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


@pytest.mark.parametrize("selection", [[], ["-s", ".content"], ["-s", ".body"]])
def test_terminal_markdown_keeps_source_at_narrow_width(selection: list[str]) -> None:
    source = "**bold** [red] " + "x" * 100
    cli = make_cli({"guide.md": source}, is_tty=True)
    args = ["--color", "always", "query", "guide.md", *selection, "-F", "text"]
    assert main(args, deps=replace(cli.deps, width=9)) == ExitCode.SUCCESS
    output = cli.out.getvalue()
    assert "\x1b[" in output
    assert Text.from_ansi(output).plain == source + ("\n" if selection else "")


@pytest.mark.parametrize("color", ["always", "never"])
def test_terminal_previews_only_original_blocks(color: str) -> None:
    cli = make_cli(
        {"a.md": "```py\nprint(42)\n```\n\n```no-such-language\n[red]\n```\n"},
        is_tty=True,
    )
    args = ["--color", color, "query", "a.md", "-s", ".all_code_blocks[]", "-F", "text"]
    assert cli.run(args) == ExitCode.SUCCESS
    output = cli.out.getvalue()
    assert ("\x1b[" in output) == (color == "always")
    assert output.endswith("\n\n[red]\n")
    assert Text.from_ansi(output).plain == "print(42)\n\n[red]\n"


@pytest.mark.parametrize("tty", [True, False])
def test_selected_code_keeps_its_line_endings(tty: bool) -> None:
    cli = make_cli({"a.md": "```py\n  print(42)\n\n```\n"}, is_tty=tty)
    args = [
        "--color",
        "always",
        "query",
        "a.md",
        "-s",
        ".code_blocks[0].code",
        "-F",
        "text",
    ]
    assert cli.run(args) == ExitCode.SUCCESS
    output = cli.out.getvalue()
    assert ("\x1b[" in output) == tty
    assert Text.from_ansi(output).plain == "  print(42)\n\n"


def test_highlighted_body_normalizes_terminal_line_endings() -> None:
    cli = make_cli({"a.md": "**first**\nsecond"}, is_tty=True)
    args = [
        "--color",
        "always",
        "query",
        "a.md",
        "-s",
        '.content + "\\r\\n"',
        "-F",
        "text",
    ]
    assert cli.run(args) == ExitCode.SUCCESS
    output = cli.out.getvalue()
    assert "\x1b[" in output
    assert Text.from_ansi(output).plain == "**first**\nsecond\n"


def test_source_and_raw_pipes_ignore_forced_highlighting() -> None:
    docs: dict[str, str | bytes] = {"a.md": "```py\nprint(42)\n```\n"}
    for fmt in ("text", "raw"):
        cli = make_cli(docs)
        args = [
            "--color",
            "always",
            "query",
            "a.md",
            "-s",
            ".code_blocks[].code",
            "-F",
            fmt,
        ]
        assert cli.run(args) == ExitCode.SUCCESS
        assert cli.out.getvalue() == "print(42)\n"


@pytest.mark.parametrize(
    ("tty", "selection", "fmt"),
    [
        (False, ".code_blocks[]", "text"),
        (True, ".code_blocks[]", "json"),
        (True, ".code_blocks[] | {path, lang, line, end_line}", "text"),
    ],
)
def test_block_summary_excludes_preview_metadata(
    tty: bool, selection: str, fmt: str
) -> None:
    cli = make_cli({"a.md": "```py\nprint(42)\n```\n"}, is_tty=tty)
    args = ["--color", "never", "query", "a.md", "-s", selection, "-F", fmt]
    assert cli.run(args) == ExitCode.SUCCESS
    expected = {"path": "a.md", "lang": "py", "line": 1, "end_line": 3}
    assert json.loads(cli.out.getvalue()) == ([expected] if fmt == "json" else expected)


@pytest.mark.parametrize("fmt", ["text", "raw"])
def test_terminal_source_respects_color_controls(
    fmt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    cli = make_cli({"guide.md": "# [red] Title\n"}, is_tty=True)
    mode = "always" if fmt == "raw" else "auto"
    assert (
        cli.run(["--color", mode, "query", "guide.md", "-F", fmt]) is ExitCode.SUCCESS
    )
    assert cli.out.getvalue() == "# [red] Title\n"


def test_tree_highlights_literal_captions_and_guides() -> None:
    cli = make_cli({"guide.md": "# [red] Title\n\n# [red] Title\n"}, is_tty=True)
    assert (
        cli.run(["--color", "always", "query", "guide.md", "-s", "tree"])
        is ExitCode.SUCCESS
    )
    output = cli.out.getvalue()
    assert "\x1b[" in output
    assert Text.from_ansi(output).plain == (
        "guide.md\n├── # \\[red\\] Title[1]\n└── # \\[red\\] Title[2]\n"
    )
    assert "\x1b[2m└── " in output
    assert "\x1b[36m# " in output
    assert "\x1b[2;33m[2]" in output


def test_table_highlights_selected_code_but_preserves_literal_strings() -> None:
    cli = make_cli({"a.md": "```py\nprint(42)\n```\n"}, is_tty=True)
    selector = '.code_blocks[] | {code, status:"pending", literal:"[red]"}'
    assert (
        cli.run(["--color", "always", "query", "a.md", "-s", selector, "-F", "table"])
        == ExitCode.SUCCESS
    )
    output = cli.out.getvalue()
    assert "\x1b[2m─" in output
    assert "pending" in output
    assert "[red]" in output
    assert "print(42)" in Text.from_ansi(output).plain
    assert "print(42)" not in output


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
    assert rendered.startswith("日\n\ntrue\nnull\n2\n")
    assert "\x1b[" in rendered
    assert (
        Text.from_ansi(rendered).plain == '日\n\ntrue\nnull\n2\n{"a": ["é", false]}\n'
    )


@pytest.mark.parametrize(
    ("fmt", "selector", "expected_hint"),
    [
        ("table", ".path", "stream of objects"),
        ("table", "[{path}, null]", "array of objects"),
        ("table", "[{path}], [{path}]", ".[]"),
        ("raw", "empty", "exactly one scalar"),
        ("raw", ".children", "scalar"),
        ("raw", "{}", "scalar"),
        ("raw", "[]", "scalar"),
        ("table", "{a:1}, null", "stream of objects"),
        ("raw", '"one", "two"', "exactly one scalar"),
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
    bad = make_cli({"docs/guide.md": "# Guide\n"})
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
    empty = make_cli({"docs/guide.md": "# Guide\n"})
    assert empty.run(["query", "docs", "-s", selector, "-F", fmt]) == ExitCode.SUCCESS
    assert empty.out.getvalue() == ""


@pytest.mark.parametrize("selector", [".", "[.]"])
def test_query_table_formats_nested_values(selector: str) -> None:
    cli = make_cli(
        {
            "docs/guide.md": "---\nmeta:\n  owner: team\ntags:\n  - a\n  - b\n---\n\n# Guide\n"
        }
    )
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


@pytest.mark.parametrize("fmt", ["json", "raw", "ndjson"])
@pytest.mark.parametrize(
    ("selector", "expected_detail"),
    [
        ("[nan, infinite]", "NaN or infinity"),
        pytest.param(
            f"reduce range({sys.get_int_max_str_digits()}) as $i (1; . * 10)",
            "integer digit limit",
            marks=pytest.mark.skipif(
                not sys.get_int_max_str_digits(), reason="Integer digit limit disabled"
            ),
            id="oversized-int",
        ),
    ],
)
def test_query_rejects_unencodable_numbers_before_output(
    fmt: str, selector: str, expected_detail: str
) -> None:
    cli = make_cli({"guide.md": "# Guide\n"})
    assert (
        cli.run(["query", "guide.md", "-s", selector, "-F", fmt])
        == ExitCode.INVALID_INPUT
    )
    assert cli.out.getvalue() == ""
    err = cli.err.getvalue()
    assert "INVALID_QUERY" in err
    assert expected_detail in err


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
    output = json_cli.out.getvalue()
    assert "\x1b[" in output
    assert json.loads(Text.from_ansi(output).plain) == ["# Guide\n\nIntro.\n"]


def test_output_formats_doc_matches_cli_literals_and_defaults() -> None:
    doc = (
        Path(__file__).resolve().parents[3]
        / "docs/src/content/docs/reference/output-formats.md"
    ).read_text(encoding="utf-8")
    section = doc.split("## Choose a format\n", 1)[1].split("\n## ", 1)[0]
    rows: dict[str, str] = {}
    for line in section.splitlines():
        if not line.startswith("| `"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        rows[cells[0].strip("`")] = cells[2]

    value_formats = set(get_args(ValueFormat))
    status_formats = set(get_args(StatusFormat))
    query_formats = set(get_args(QueryFormat))
    assert set(rows) == query_formats
    for fmt, commands in rows.items():
        if fmt in value_formats:
            assert commands.startswith("All")
        elif fmt in status_formats:
            assert set(re.findall(r"`([a-z]+)`", commands)) == {
                "query",
                "prepare",
                "status",
            }
        else:
            assert set(re.findall(r"`([a-z]+)`", commands)) == {"query", "prepare"}

    tty = make_cli({"a.md": "# A\n"}, is_tty=True)
    assert tty.run(["--color", "never", "query", "a.md"]) is ExitCode.SUCCESS
    assert tty.out.getvalue() == "# A\n"
    piped = make_cli({"a.md": "# A\n"}, is_tty=False)
    assert piped.run(["query", "a.md"]) is ExitCode.SUCCESS
    assert piped.out.getvalue() == '"# A\\n"\n'

    for fmt in status_formats:
        cli = make_cli()
        assert cli.run(["status", "-F", fmt]) is ExitCode.SUCCESS
    for fmt in query_formats - status_formats:
        cli = make_cli()
        assert cli.run(["status", "-F", fmt]) is ExitCode.INVALID_INPUT

    for fmt in query_formats - {"raw"}:
        cli = make_cli()
        assert cli.run(["query", "-1", "-F", fmt]) is ExitCode.SUCCESS
    raw_cli = make_cli({"a.md": "# A\n"})
    assert raw_cli.run(["query", "a.md", "-F", "raw"]) is ExitCode.SUCCESS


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
