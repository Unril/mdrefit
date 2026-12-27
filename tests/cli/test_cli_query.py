"""Isolated CLI tests for query formatting, tree/table/raw modes, check-links, and jq vars."""

import json
from typing import cast

import pytest

from mdrefit.cli import ExitCode
from mdrefit.cli.context import (
    link_report_highlighter,
    parse_jq_vars,
    render_vfs_tree,
)
from mdrefit.domain.markdown import LineNumber
from mdrefit.domain.paths import VfsEntryKind, VfsPath
from mdrefit.errors import InputErrorCode
from mdrefit.query import VfsNode
from tests.assertions import raises_input

from .helpers import MakeCli

_RICH_DOCS: dict[str, str | bytes] = {
    "docs/guide.md": (
        "---\ntitle: Guide\nmeta:\n  owner: team\ntags:\n  - a\n  - b\n---\n\n"
        "# Guide\n\nIntro.\n\n## Setup\n\nInstall uv.\n"
    ),
    "docs/asset.bin": b"\x00\x01\x02\x03",
}


def test_query_tree_keeps_long_heading_unwrapped_on_pipe(make_cli: MakeCli) -> None:
    """Piped -F tree keeps long heading on one line without trailing padding."""
    long_title = "Very long heading " + ("segment " * 14).strip()
    cli = make_cli({"long.md": f"# {long_title}\n\nBody.\n"})
    assert cli.run(["query", "long.md", "-F", "tree"]) == ExitCode.SUCCESS, (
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
        ["query", "docs", "--template", "links", "-F", "tree"],
        ["query", "docs", "--slurp", "-F", "tree"],
        ["query", "docs", "-s", ".path", "-F", "tree"],
        ["query", "docs", "-C", "2", "-F", "json"],
        ["query", "docs", "-C", "1", "--template", "links"],
        ["query", "docs", "-C", "1", "--slurp"],
        ["query", "docs", "-C", "1", "-s", ".", "-F", "tree"],
    ],
    ids=[
        "tree-with-template",
        "tree-with-slurp",
        "tree-with-non-node-select",
        "context-with-json",
        "context-with-template",
        "context-with-slurp",
        "context-with-select",
    ],
)
def test_query_rejects_incompatible_format_flags(
    make_cli: MakeCli, bad_cmd: list[str]
) -> None:
    """-F tree rejects --template, --slurp, and non-VfsNode --select; -C > 0 rejects non-tree."""
    cli = make_cli()
    assert cli.run(bad_cmd) == ExitCode.INVALID_INPUT


def test_query_tree_accepts_vfs_node_select(
    make_cli: MakeCli,
) -> None:
    """-F tree accepts VfsNode --select projections."""
    cli = make_cli()
    assert (
        cli.run(["query", "docs", "-s", 'select(.kind == "document")', "-F", "tree"])
        == ExitCode.SUCCESS
    ), cli.err.getvalue()
    assert "docs/guide.md" in cli.out.getvalue()


@pytest.mark.parametrize("is_tty", [False, True], ids=["pipe", "terminal"])
def test_query_context_starts_at_first_nonblank_body_line(
    make_cli: MakeCli, is_tty: bool
) -> None:
    cli = make_cli(
        {"guide.md": "# Setup\n\n  \n  **Install** uv.\n\nNext.\nHidden.\n"},
        is_tty=is_tty,
    )
    assert (
        cli.run(["--color", "never", "query", "guide.md", "-C", "3"])
        == ExitCode.SUCCESS
    )
    tree = cli.out.getvalue()
    assert "│   **Install** uv." in tree
    assert "│ Next." in tree
    assert "Hidden." not in tree


def test_render_vfs_tree_formats_line_spans_without_body() -> None:
    """Direct render_vfs_tree formats typed VfsNode entries with L{line}-{end} spans."""
    rendered = render_vfs_tree(
        [
            VfsNode(
                path=VfsPath.parse("a.md/# A"),
                kind=VfsEntryKind.SECTION,
                name="# A",
                parent=VfsPath.parse("a.md"),
                fs_depth=1,
                heading_depth=1,
                title="A",
                level=1,
                line=LineNumber(1),
                end_line=LineNumber(3),
            )
        ]
    )
    assert "1:# A  L1-3" in rendered
    assert "body" not in rendered


def test_query_raw_deduplicates_nested_sections_and_handles_empty_or_non_string(
    make_cli: MakeCli,
) -> None:
    """-F raw skips dirs/opaque files, deduplicates sections, handles empty output, and rejects dicts."""
    cli = make_cli()
    assert cli.run(["query", "docs/guide.md", "-F", "raw"]) == ExitCode.SUCCESS
    assert cli.out.getvalue().count("## Setup") == 1

    rich = make_cli(_RICH_DOCS)
    assert rich.run(["query", "docs", "-F", "raw"]) == ExitCode.SUCCESS
    assert rich.out.getvalue().count("Install uv.") == 1

    bad = make_cli(_RICH_DOCS)
    assert (
        bad.run(["query", "docs", "-s", "{p: .path}", "-F", "raw"])
        == ExitCode.INVALID_INPUT
    )

    empty = make_cli(_RICH_DOCS)
    assert (
        empty.run(
            ["query", "docs", "-s", 'select(.name == "none") | .path', "-F", "raw"]
        )
        == ExitCode.SUCCESS
    )
    assert empty.out.getvalue() == ""


def test_query_table_formats_nested_values_and_rejects_scalars(
    make_cli: MakeCli,
) -> None:
    """-F table formats dict/list/None/scalars, returns empty on zero hits, and rejects scalar select."""
    cli = make_cli(_RICH_DOCS)
    assert (
        cli.run(
            [
                "query",
                "docs",
                "--template",
                "frontmatter",
                "-s",
                "{path, owner: .frontmatter.meta, tags: .frontmatter.tags, empty: null}",
                "-F",
                "table",
            ]
        )
        == ExitCode.SUCCESS
    )
    table_text = cli.out.getvalue()
    assert "docs/guide.md" in table_text
    assert '"team"' in table_text

    empty = make_cli(_RICH_DOCS)
    assert (
        empty.run(["query", "docs", "-s", 'select(.name == "nope")', "-F", "table"])
        == ExitCode.SUCCESS
    )
    assert empty.out.getvalue() == ""

    bad = make_cli(_RICH_DOCS)
    assert (
        bad.run(["query", "docs", "-s", ".path", "-F", "table"])
        == ExitCode.INVALID_INPUT
    )


def test_query_tree_formats_dirs_binary_frontmatter_and_empty_result(
    make_cli: MakeCli,
) -> None:
    """-F tree renders directories, binary byte sizes, frontmatter, headings, --meta, and empty output."""
    cli = make_cli(_RICH_DOCS)
    assert cli.run(["query", "", "-F", "tree", "--meta"]) == ExitCode.SUCCESS
    tree_out = cli.out.getvalue()
    assert "docs/" in tree_out
    assert "docs/asset.bin (4 B)" in tree_out
    assert "@frontmatter.yaml" in tree_out
    assert "## Setup" in tree_out
    assert "meta:" in cli.err.getvalue()

    empty = make_cli({})
    assert (
        empty.run(["query", "", "-s", 'select(.name == "none")', "-F", "tree"])
        == ExitCode.SUCCESS
    )
    assert empty.out.getvalue() == ""


def test_query_meta_slurp_tty_defaults_and_empty_exit_code(
    make_cli: MakeCli,
) -> None:
    """--meta writes diagnostics to stderr, --slurp defaults to JSON, TTY uses JSON, -e exits CONFLICT."""
    meta_cli = make_cli(
        docs={"docs/guide.md": "# Guide\n", "docs/ignored.md": "# Ignored\n"},
        ignored=frozenset({"docs/ignored.md"}),
    )
    assert (
        meta_cli.run(["query", "docs", "--heading-depth", "0", "--meta", "-F", "json"])
        == ExitCode.SUCCESS
    )
    assert isinstance(json.loads(meta_cli.out.getvalue()), list)
    assert "meta: scanned=0 excluded=1 skipped=0 total=2" in meta_cli.err.getvalue()

    slurp_cli = make_cli()
    assert (
        slurp_cli.run(
            ["query", "docs", "--heading-depth", "0", "--slurp", "-s", "length"]
        )
        == ExitCode.SUCCESS
    )
    assert json.loads(slurp_cli.out.getvalue()) == [3]

    tty_cli = make_cli(_RICH_DOCS, is_tty=True)
    assert (
        tty_cli.run(["--color", "never", "query", "docs", "--template", "frontmatter"])
        == ExitCode.SUCCESS
    )
    assert json.loads(tty_cli.out.getvalue())[0]["path"] == "docs/guide.md"

    empty_cli = make_cli()
    assert (
        empty_cli.run(["query", "docs", "-s", 'select(.title == "Nope")', "-e"])
        == ExitCode.CONFLICT
    )
    assert empty_cli.out.getvalue() == ""


def test_check_links_exit_codes_text_and_pure_json_stdout(make_cli: MakeCli) -> None:
    """check-links prioritizes BROKEN_LINKS over INCOMPLETE_SCAN and formats text/JSON cleanly."""
    both = make_cli(
        {
            "a.md": "# A\n\n[Missing](nope.md) [Ext](https://example.com)\n",
            "bad.md": b"\xff\xfe",
        }
    )
    assert both.run(["check-links", "-F", "json"]) == ExitCode.BROKEN_LINKS
    rows = cast(list[object], json.loads(both.out.getvalue()))
    assert isinstance(rows, list)
    assert len(rows) == 1
    first = cast(dict[str, object], rows[0])
    assert first["target"] == "nope.md"
    assert "skipped:" in both.err.getvalue()

    skipped_only = make_cli({"bad.md": b"\xff\xfe"})
    assert skipped_only.run(["check-links", "-F", "text"]) == ExitCode.INCOMPLETE_SCAN
    assert skipped_only.out.getvalue() == ""
    assert "skipped:" in skipped_only.err.getvalue()

    text_broken = make_cli({"a.md": "# A\n\n[Missing](nope.md)\n"})
    assert (
        text_broken.run(["check-links", "a.md", "-F", "text"]) == ExitCode.BROKEN_LINKS
    )
    assert "a.md:3: nope.md (broken_file)" in text_broken.out.getvalue()

    clean = make_cli({"a.md": "# A\n\n[Ok](a.md)\n"})
    assert clean.run(["check-links"]) == ExitCode.SUCCESS


def test_link_report_highlighter_styles_paths_lines_and_errors() -> None:
    """link_report_highlighter highlights file paths, line numbers, and broken link categories."""
    sample = (
        "docs/guide.md:4: missing.md (broken_file)\n"
        "docs/a.md:2: b.md#nope (broken_fragment in b.md)\n"
    )
    highlighted = link_report_highlighter()(sample)
    styled = {(sample[span.start : span.end], span.style) for span in highlighted.spans}
    assert ("broken_file", "mdrefit.error") in styled
    assert ("broken_fragment in b.md", "mdrefit.error") in styled
    assert ("docs/guide.md", "mdrefit.path") in styled
    assert ("4", "mdrefit.lineno") in styled


def test_parse_jq_vars_valid_and_invalid() -> None:
    """parse_jq_vars parses string and JSON values and rejects malformed JSON."""
    assert parse_jq_vars((), ()) is None
    assert parse_jq_vars((("k", "val"),), (("n", "42"),)) == {"k": "val", "n": 42}
    with raises_input(InputErrorCode.INVALID_QUERY):
        parse_jq_vars((), (("n", "{bad"),))


def test_colored_query_and_check_links_emit_ansi(
    make_cli: MakeCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--color always emits ANSI styling for raw, JSON, and check-links text output."""
    monkeypatch.delenv("NO_COLOR", raising=False)

    raw_cli = make_cli({"guide.md": "# Guide\n\nSome **bold** text.\n"})
    assert (
        raw_cli.run(["--color", "always", "query", "guide.md", "-F", "raw"])
        == ExitCode.SUCCESS
    )
    assert "\x1b[" in raw_cli.out.getvalue()
    assert "Some **bold** text." in raw_cli.out.getvalue()

    json_cli = make_cli({"guide.md": "# Guide\n\nIntro.\n"})
    assert (
        json_cli.run(["--color", "always", "query", "guide.md", "-F", "json"])
        == ExitCode.SUCCESS
    )
    assert "\x1b[" in json_cli.out.getvalue()
    assert "guide.md" in json_cli.out.getvalue()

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


def test_query_flags_no_ignore_exclude_and_jq_vars(make_cli: MakeCli) -> None:
    """--no-ignore/-I, --exclude/-E, and valid --arg/--argjson filter results end-to-end."""
    docs: dict[str, str | bytes] = {
        "docs/a.md": "# A\n\nAlpha.\n",
        "docs/skip.md": "# Skip\n\nSkipped.\n",
        "docs/ignored.md": "# Ignored\n\nHidden.\n",
    }
    ignored = frozenset({"docs/ignored.md"})

    default_cli = make_cli(docs=docs, ignored=ignored)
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
                "raw",
            ]
        )
        == ExitCode.SUCCESS
    )
    assert default_cli.out.getvalue().splitlines() == ["docs/a.md"]

    include_cli = make_cli(docs=docs, ignored=ignored)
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
                "raw",
            ]
        )
        == ExitCode.SUCCESS
    )
    assert include_cli.out.getvalue().splitlines() == ["docs/ignored.md"]


@pytest.mark.parametrize(
    "expr",
    [
        ". as {$body} | $body",
        ". as {links: $l} | $l | length",
        'keys | any(. == "body")',
    ],
    ids=["as-shorthand-body", "as-named-links", "keys-introspection"],
)
def test_query_auto_loads_lazy_fields_for_as_destructuring_and_keys(
    make_cli: MakeCli, expr: str
) -> None:
    """R05: purejq object destructuring and introspection builtins auto-enable lazy fields."""
    docs: dict[str, str | bytes] = {
        "docs/a.md": "Preamble text.\n\n# A\n\nSee [B](b.md).\n",
        "docs/b.md": "# B\n",
    }
    cli = make_cli(docs=docs)
    assert (
        cli.run(
            [
                "query",
                "docs/a.md",
                "--heading-depth",
                "0",
                "-s",
                expr,
                "-F",
                "json",
            ]
        )
        == ExitCode.SUCCESS
    ), cli.err.getvalue()
    result = json.loads(cli.out.getvalue())
    if expr.startswith(". as {$body}"):
        assert result == ["Preamble text.\n\n"]
    elif expr.startswith(". as {links:"):
        assert result == [1]
    else:
        assert result == [True]
