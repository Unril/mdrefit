"""Tests for structural traversal, field projection, filtering and pagination."""

import sys
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import cast
from unittest.mock import patch

import pytest

from mdrefit.common import EditRef
from mdrefit.domain import markdown
from mdrefit.domain.documents import Document
from mdrefit.domain.frontmatter import Frontmatter
from mdrefit.domain.link_checks import resolve_local_path
from mdrefit.domain.markdown import ParsedSource
from mdrefit.domain.paths import VfsPath
from mdrefit.errors import InputErrorCode, Reason, StorageErrorCode
from mdrefit.query import QueryRoot, VfsQuery, query_vfs
from mdrefit.storage.filesystem import FileSystem, Snapshot
from tests.assertions import raises_conflict, raises_input, raises_storage

from .pub_helpers import create_symlink_or_skip
from .support import CountingReader


def test_describe_uses_shallow_value_types_for_jq_projections() -> None:
    fs = FileSystem(Snapshot({PurePosixPath("guide.md"): b"# Guide\n"}))
    result = query_vfs(
        fs.workspace,
        VfsQuery(
            select=(
                "{path: 1, kind: false, children: [], node: ., title: null, value: nan} | describe, "
                '([null, true, "text", 3, 1.25, infinite, -infinite, []] | map(describe)), (1 | type)'
            )
        ),
    )
    assert result.items == (
        {
            "path": "integer",
            "kind": "boolean",
            "children": "array",
            "node": "object",
            "title": "null",
            "value": "number",
        },
        [
            "null",
            "boolean",
            "string",
            "integer",
            "number",
            "number",
            "number",
            {"type": "array", "length": 0},
        ],
        "number",
    )


@pytest.mark.skipif(
    not sys.get_int_max_str_digits(), reason="integer conversion limit disabled"
)
def test_oversized_heading_occurrence_reports_invalid_path() -> None:
    digits = "1" * (sys.get_int_max_str_digits() + 1)
    with raises_input(InputErrorCode.INVALID_PATH, match="Guide"):
        QueryRoot.parse(f"doc.md/# Guide[{digits}]")


def test_projected_workspace_root_retains_separator() -> None:
    assert QueryRoot.parse("-1/") == QueryRoot.parse("-1/.")
    assert QueryRoot.parse("-1/").path == VfsPath()


@pytest.mark.parametrize("address", ["../shared.md", "/docs/guide.md", "C:/docs/a.md"])
def test_read_addresses_preserve_explicit_live_and_projected_scope(
    address: str,
) -> None:
    expected = VfsPath.parse_read(address)
    assert QueryRoot.parse(f"-1/{address}") == QueryRoot(
        ref=EditRef("-1"), path=expected
    )
    assert QueryRoot.parse(address) == QueryRoot(path=expected)


def test_live_prefix_keeps_leading_parents_relative() -> None:
    assert QueryRoot.parse("./../shared.md").path == VfsPath.parse_read("../shared.md")


def test_traverse_fs_lists_nested_entries_without_reading_files(
    query_snapshot: Snapshot,
) -> None:
    reader = CountingReader(query_snapshot)
    page = query_vfs(
        reader.workspace,
        VfsQuery(select="traverse_fs | [.path, .depth_fs, .depth_h, .depth]"),
        root=VfsPath.parse("docs"),
    )
    assert page.items == (
        ["docs", 1, 0, 1],
        ["docs/guide.md", 2, 0, 2],
        ["docs/sub", 2, 0, 2],
        ["docs/sub/nested.md", 3, 0, 3],
        ["docs/toml.md", 2, 0, 2],
    )
    assets = query_vfs(
        reader.workspace,
        VfsQuery(select="traverse_fs | files | [.path, .suffix, .n_bytes]"),
        root=VfsPath.parse("assets"),
    )
    assert assets.items == (["assets/logo.png", ".png", 5],)
    discovery = query_vfs(
        reader.workspace,
        VfsQuery(
            select='traverse_fs | documents | describe | select(.fields.body == "string") | .path'
        ),
        root=VfsPath.parse("docs"),
    )
    assert discovery.items == ("docs/guide.md", "docs/sub/nested.md", "docs/toml.md")
    assert reader.read == []


@pytest.mark.parametrize(
    ("selector", "expected"),
    [
        ("traverse(1) | .name", ("docs", "guide.md", "sub", "toml.md")),
        ("traverse_fs(1) | .name", ("docs", "guide.md", "sub", "toml.md")),
        ("tree(1)", ("docs", "├── guide.md", "├── sub", "└── toml.md")),
        ("toc(1)", ()),
        ("toc(1.5)", ()),
    ],
)
def test_relative_depth_stops_before_reading_children_at_the_limit(
    query_snapshot: Snapshot, selector: str, expected: tuple[str, ...]
) -> None:
    reader = CountingReader(query_snapshot)
    page = query_vfs(
        reader.workspace, VfsQuery(select=selector), root=VfsPath.parse("docs")
    )
    assert page.items == expected
    assert PurePosixPath("docs/sub") not in reader.listed
    assert reader.read == []


@pytest.mark.parametrize(
    ("raw", "newline", "final"),
    [
        (b"", None, False),
        (b"\xff", None, False),
        (b"one\n", "lf", True),
        (b"one\r\ntwo", "crlf", False),
        (b"one\r", "cr", True),
        (b"\xff\nline\r\n", "mixed", True),
        (b"one\rtwo\nthree", "mixed", False),
    ],
)
def test_format_inspection_shares_one_byte_read_even_for_unsupported_text(
    raw: bytes,
    newline: str | None,
    final: bool,
) -> None:
    asset = PurePosixPath("sample.txt")
    reader = CountingReader(Snapshot({asset: raw, PurePosixPath("skip.md"): b"other"}))
    result = query_vfs(
        reader.workspace,
        VfsQuery(
            select='traverse_fs | files | select(.name == "sample.txt") | [.bom, .newline, .final_newline]'
        ),
    )
    assert result.items == ([False, newline, final],)
    assert reader.read == [asset]
    assert not reader.text_reads


@pytest.mark.parametrize(
    ("filename", "text", "counts"),
    [
        ("guide.md", "\ufeff# Café\r\nHi", [14, 9, 2]),
        ("blank.md", "\ufeff", [3, 0, 0]),
        ("notes.txt", "a\n\n", [3, 3, 2]),
        ("empty.txt", "", [0, 0, 0]),
    ],
)
def test_file_counts_share_normalized_text_without_parsing_markdown(
    filename: str,
    text: str,
    counts: list[int],
) -> None:
    path = PurePosixPath(filename)
    reader = CountingReader(
        Snapshot({path: text.encode(), PurePosixPath("skip.md"): b"\xff"})
    )
    with patch.object(
        markdown, "parse_blocks", side_effect=AssertionError("unexpected parse")
    ):
        result = query_vfs(
            reader.workspace,
            VfsQuery(
                select='traverse_fs | files | select(.name != "skip.md") | [.n_bytes, .n_chars, .[$key]]',
                vars={"key": "n_lines"},
            ),
        )
    assert result.items == (counts,)
    assert reader.read == [path]
    assert reader.text_reads == [path]


def test_documents_filter_files_before_walking_their_headings() -> None:
    reader = CountingReader(
        Snapshot(
            {
                PurePosixPath("bad.md"): b"\xff",
                PurePosixPath("sub/guide.md"): b"# Guide\n### FAQ\n### FAQ\n",
            }
        )
    )
    page = query_vfs(
        reader.workspace,
        VfsQuery(
            select=(
                'traverse_fs | documents | select(.name == "guide.md") | traverse | sections '
                "| [.path, .depth_fs, .depth_h, .level, .occurrence, .slug]"
            )
        ),
    )
    assert page.items == (
        ["sub/guide.md/# Guide", 2, 1, 1, None, "guide"],
        ["sub/guide.md/# Guide/### FAQ[1]", 2, 2, 3, 1, "faq"],
        ["sub/guide.md/# Guide/### FAQ[2]", 2, 2, 3, 2, "faq-1"],
    )
    assert reader.read == [PurePosixPath("sub/guide.md")]


def test_traversals_keep_the_selected_sections_document_ancestry(
    query_snapshot: Snapshot,
) -> None:
    fs = FileSystem(query_snapshot).workspace
    root = VfsPath.parse("docs/guide.md/# Guide/## Setup")
    page = query_vfs(
        fs,
        VfsQuery(select="traverse | [.title, .depth_h, .depth_fs, .depth]"),
        root=root,
    )
    assert page.items == (
        ["Setup", 2, 2, 4],
        ["Notes", 3, 2, 5],
        ["Notes", 3, 2, 5],
    )
    page = query_vfs(
        fs, VfsQuery(select="traverse_fs | .path"), root=VfsPath.parse("docs/guide.md")
    )
    assert page.items == ("docs/guide.md",)


@pytest.mark.parametrize("block", ["@frontmatter.toml", "@references"])
def test_block_depth_matches_traversal_when_queried_directly(
    query_snapshot: Snapshot,
    block: str,
) -> None:
    workspace = FileSystem(query_snapshot).workspace
    address = f"docs/toml.md/{block}"
    depths = "[.depth_fs, .depth_h, .depth]"
    direct = query_vfs(workspace, VfsQuery(select=depths), root=VfsPath.parse(address))
    child = query_vfs(
        workspace,
        VfsQuery(
            select=f".children[] | select(.path == $path) | {depths}",
            vars={"path": address},
        ),
        root=VfsPath.parse("docs/toml.md"),
    )
    assert direct.items == child.items == ([2, 1, 3],)


@pytest.mark.parametrize(
    ("markdown", "style", "headings"),
    [
        ("No headings", None, []),
        ("### Details\n", None, ["atx"]),
        ("Title\n=====\n\n### Details\n", "setext", ["setext", "atx"]),
        ("# Title\n\nDetails\n-------\n", "mixed", ["atx", "setext"]),
        ("# Title\n\n## Details\n", "atx", ["atx", "atx"]),
    ],
)
def test_heading_style_uses_only_levels_with_a_choice(
    markdown: str, style: str | None, headings: list[str]
) -> None:
    fs = FileSystem(Snapshot({PurePosixPath("guide.md"): markdown.encode()}))
    page = query_vfs(
        fs.workspace,
        VfsQuery(
            select='[has("heading_style"), .heading_style, [traverse | sections | .heading_style]]'
        ),
        root=VfsPath.parse("guide.md"),
    )
    assert page.items == ([True, style, headings],)


def test_direct_sections_keep_descendant_spans_and_following_sibling() -> None:
    first = "Start\n=====\nIntro.\n## Hidden\n### Deep\n[Inside](a.md)\n"
    last = "# Last\n[Outside](b.md)"
    fs = FileSystem(
        Snapshot(
            {
                PurePosixPath("guide.md"): (
                    "---\nkey: value\n---\n" + first + last
                ).encode()
            }
        )
    ).workspace
    page = query_vfs(
        fs,
        VfsQuery(
            select=(
                ".children[] | sections | [.title, .slug, .line, .end_line, "
                ".body_start, .body_end, .body, .content, [.links[] | [.line, .target]]]"
            ),
        ),
        root=VfsPath.parse("guide.md"),
    )
    assert page.items == (
        ["Start", "start", 4, 9, 6, 6, "Intro.\n", first, []],
        ["Last", "last", 10, 11, 11, 11, "[Outside](b.md)", last, [[11, "b.md"]]],
    )


def test_body_line_spans_atx_setext_frontmatter_and_empty() -> None:
    """body_start/body_end report 1-based inclusive direct body spans or None when empty."""
    snap = Snapshot(
        {
            PurePosixPath("doc.md"): (
                b"---\n"
                b"title: Demo\n"
                b"---\n"
                b"Preamble.\n"
                b"\n"
                b"Setext Title\n"
                b"============\n"
                b"\n"
                b"Setext body.\n"
                b"\n"
                b"## Empty\n"
                b"### Child\n"
                b"Child body.\n"
            ),
            PurePosixPath("empty_fm.md"): b"---\n---\n# Only\n",
            PurePosixPath("plain.txt"): b"raw\n",
        }
    )
    fs = FileSystem(snap).workspace
    page = query_vfs(
        fs,
        VfsQuery(
            select='traverse | select(.kind != "directory")'
            " | [.path, .line, .end_line, .body_start, .body_end]"
        ),
    )
    assert page.items == (
        ["doc.md", 1, 13, 4, 5],
        ["doc.md/@frontmatter.yaml", 1, 3, 2, 2],
        ["doc.md/# Setext Title", 6, 13, 8, 10],
        ["doc.md/# Setext Title/## Empty", 11, 13, None, None],
        ["doc.md/# Setext Title/## Empty/### Child", 12, 13, 13, 13],
        ["empty_fm.md", 1, 3, None, None],
        ["empty_fm.md/@frontmatter.yaml", 1, 2, None, None],
        ["empty_fm.md/# Only", 3, 3, None, None],
        ["plain.txt", None, None, None, None],
    )


def test_written_links_preserve_labels_without_resolving_targets() -> None:
    reader = CountingReader(
        Snapshot(
            {
                PurePosixPath(
                    "guide.md"
                ): b"# Guide\n[See](a.md#here) ![Img](b.png)\n\n[Ref]: <a.md#here>\n",
                PurePosixPath("a.md"): b"# Here\n",
            }
        )
    )
    result = query_vfs(
        reader.workspace,
        VfsQuery(select="traverse | .links[]?"),
        root=VfsPath.parse("guide.md"),
    )
    assert reader.read == [PurePosixPath("guide.md")]
    assert result.items == (
        {
            "source": "guide.md/# Guide",
            "document": "guide.md",
            "label": "See",
            "target": "a.md#here",
            "fragment": "here",
            "kind": "link",
            "line": 2,
        },
        {
            "source": "guide.md/# Guide",
            "document": "guide.md",
            "label": "Img",
            "target": "b.png",
            "fragment": None,
            "kind": "image",
            "line": 2,
        },
        {
            "source": "guide.md/@references",
            "document": "guide.md",
            "label": "Ref",
            "target": "a.md#here",
            "fragment": "here",
            "kind": "definition",
            "line": 4,
        },
    )


@pytest.mark.parametrize(
    ("body", "definitions"),
    [
        ("", "[a]: photo.png"),
        ("Intro.\n\n", "[a]: photo.png\n"),
        ("Intro.\n\nMain\n====\n## Empty\n", "[a]: photo.png\n\n[b]: page.md"),
        ("# Root\nText\n### Child\nNested body", ""),
    ],
)
def test_query_and_editing_share_body_and_closing_ranges(
    body: str, definitions: str
) -> None:
    source = "+++\ntitle = 'Card'\n+++\n" + body + definitions
    workspace = FileSystem(
        Snapshot({PurePosixPath("guide.md"): source.encode()})
    ).workspace
    result = query_vfs(
        workspace,
        root=VfsPath.parse("guide.md"),
        query=VfsQuery(
            select='traverse | select(.kind != "frontmatter") | [.body, .content]'
        ),
    )
    document = Document.parse(source)
    expected = [[document.body, source]]
    expected.extend(
        [section.body, section.render()] for section in document.children.walk()
    )
    if definitions:
        expected.append([definitions, definitions])
    assert result.items == tuple(expected)
    assert document.references == definitions


def test_closing_references_are_a_document_child() -> None:
    fs = FileSystem(
        Snapshot({PurePosixPath("guide.md"): b"# Guide\nText\n\n[x]: a.md\n"})
    ).workspace
    result = query_vfs(
        fs,
        VfsQuery(select="traverse | [.kind, .end_line, .links[].target]"),
        root=VfsPath.parse("guide.md"),
    )
    assert result.items == (
        ["document", 4],
        ["section", 3],
        ["references", 4, "a.md"],
    )
    raw = query_vfs(
        fs,
        VfsQuery(select=".raw"),
        root=VfsPath.parse("guide.md/@references"),
    )
    assert raw.items == ("[x]: a.md\n",)


def test_selected_sections_share_resolution_and_skip_unmatched_targets() -> None:
    reader = CountingReader(
        Snapshot(
            {
                PurePosixPath("guide.md"): (
                    b"---\nkey: value\n---\n# Parent\n## Child\n[Inside](a.md#here)\n"
                    b"# Skip\n[Outside](b.md#there)\n"
                ),
                PurePosixPath("a.md"): b"# Here\n",
                PurePosixPath("b.md"): b"# There\n",
            }
        )
    )
    with patch(
        "mdrefit.jq.links.resolve_local_path", wraps=resolve_local_path
    ) as resolve:
        page = query_vfs(
            reader.workspace,
            VfsQuery(
                select="traverse | sections | select(.title != $skip) | .resolved_links[] | [.source, .line, .status]",
                vars={"skip": "Skip"},
            ),
            root=VfsPath.parse("guide.md"),
        )
    assert page.items == (["guide.md/# Parent/## Child", 6, "ok"],)
    assert reader.read == [PurePosixPath("guide.md"), PurePosixPath("a.md")]
    assert resolve.call_count == 1


@pytest.mark.parametrize(
    "expression",
    [
        'select(.level == 1, .kind == "section") | .links[].target',
        'select(.title == "A | B", .level == 1) | .links[].target',
        'select(.links[0].target == "a.md", .level == 1) | .links[].target',
    ],
    ids=["two-matches", "quoted-pipe", "links-in-predicate"],
)
def test_select_preserves_link_projection_multiplicity(expression: str) -> None:
    fs = FileSystem(
        Snapshot({PurePosixPath("guide.md"): b"# A | B\n[Inside](a.md)\n"})
    ).workspace
    page = query_vfs(
        fs,
        VfsQuery(select="traverse | sections | " + expression),
    )
    assert page.items == ("a.md", "a.md")


def test_targeted_query_counts_duplicates_past_untitled_siblings() -> None:
    fs = FileSystem(
        Snapshot({PurePosixPath("guide.md"): b"# Topic\nfirst\n#\n# Topic\nsecond\n"})
    ).workspace
    page = query_vfs(
        fs,
        VfsQuery(select="[.line, .content, .slug]"),
        root=VfsPath.parse("guide.md/# Topic[2]"),
    )
    assert page.items == ([4, "# Topic\nsecond\n", "topic-1"],)

    with raises_conflict(Reason.MISSING) as caught:
        query_vfs(fs, VfsQuery(), root=VfsPath.parse("guide.md/# Topik"))
    assert "# Topic[2]" in str(caught.value)


def test_selected_virtual_root_keeps_same_line_links_and_skips_siblings() -> None:
    reader = CountingReader(
        Snapshot(
            {
                PurePosixPath(
                    "guide.md"
                ): b"# Guide\n## One\n[a](a.md) [b](b.md)\n## Two\n[c](c.md#skip)\n",
                PurePosixPath("c.md"): b"# Skip\n",
            }
        )
    )
    page = query_vfs(
        reader.workspace,
        VfsQuery(select='traverse | select(.title == "One") | [.links[].target]'),
        root=VfsPath.parse("guide.md/# Guide"),
    )
    assert page.items == (["a.md", "b.md"],)
    assert reader.read == [PurePosixPath("guide.md")]


@pytest.mark.parametrize(
    ("block", "value"),
    [
        ("---\nname: guide\n---\n", "guide"),
        ('+++\nname = "guide"\n+++\n', "guide"),
        ("---\nname: [\n---\n", None),
        ("---\n- guide\n---\n", None),
    ],
)
def test_query_defers_and_shares_metadata(block: str, value: str | None) -> None:
    fs = FileSystem(
        Snapshot({PurePosixPath("guide.md"): (block + "# *One*\nText").encode()})
    ).workspace
    with patch.object(
        Frontmatter, "data", autospec=True, side_effect=Frontmatter.data
    ) as decode:
        assert len(query_vfs(fs).items) == 1
        assert query_vfs(
            fs,
            VfsQuery(select="traverse | describe | .kind"),
            root=VfsPath.parse("guide.md"),
        ).items == ("document", "frontmatter", "section")
        selected = query_vfs(
            fs,
            VfsQuery(select="traverse | sections | [.slug, .frontmatter]"),
        )
        assert selected.items == (["one", None],)
        decode.assert_not_called()
        metadata = query_vfs(
            fs,
            VfsQuery(select='traverse | [has("frontmatter"), .frontmatter]'),
            root=VfsPath.parse("guide.md"),
        )
        mapping = {"name": value} if value is not None else None
        assert metadata.items == ([True, mapping], [True, mapping], [False, None])
        decode.assert_called_once()


def test_set_metadata_has_stable_order_and_inline_reads_parse_once() -> None:
    path = VfsPath.parse("guide.md")
    workspace = FileSystem(
        Snapshot(
            {
                PurePosixPath(
                    "guide.md"
                ): b"---\ntags: !!set {z, 1, '1', a}\n---\n[Hi](hi.md)\n"
            }
        )
    ).workspace
    with patch.object(ParsedSource, "from_body", wraps=ParsedSource.from_body) as parse:
        page = query_vfs(workspace, VfsQuery(select=".links | length"), root=path)
        assert page.items == (1,)
        parse.assert_called_once()
    assert query_vfs(
        workspace, VfsQuery(select=".frontmatter.tags"), root=path
    ).items == ([1, "1", "a", "z"],)


@pytest.mark.parametrize("name", ["# Missing.md", "docs/# Missing.md"])
def test_missing_heading_like_file_keeps_its_name(name: str) -> None:
    workspace = FileSystem(Snapshot({PurePosixPath("docs/a.md"): b"text"})).workspace
    with raises_conflict(Reason.MISSING) as failure:
        query_vfs(workspace, root=VfsPath.parse(name))
    assert name in str(failure.value)


def test_document_without_frontmatter_has_a_null_field() -> None:
    fs = FileSystem(Snapshot({PurePosixPath("guide.md"): b"# Guide\n"})).workspace
    query = VfsQuery(
        select='traverse_fs | documents | [has("frontmatter"), .frontmatter]'
    )
    assert query_vfs(fs, query).items == ([True, None],)


def test_heading_titles_skip_inline_parsing_until_links_or_slugs_are_requested() -> (
    None
):
    fs = FileSystem(
        Snapshot({PurePosixPath("guide.md"): b"# *One*\n[A](a.md)\n# Two"})
    ).workspace
    with patch.object(markdown, "parse_blocks", wraps=markdown.parse_blocks) as parse:
        titles = query_vfs(fs, VfsQuery(select="traverse | sections | .title"))
        assert titles.items == ("*One*", "Two")
        assert [call.kwargs["inline"] for call in parse.call_args_list] == [False]
        parse.reset_mock()
        rows = query_vfs(
            fs, VfsQuery(select="traverse | sections | [.slug, .links[].target]")
        )
        assert rows.items == (["one", "a.md"], ["two"])
        assert sum(call.kwargs["inline"] for call in parse.call_args_list) == 1


def test_shallow_filter_skips_unselected_document_text() -> None:
    fs = CountingReader(
        Snapshot(
            {PurePosixPath("a.md"): b"# Keep\nText", PurePosixPath("b.md"): b"\xff"}
        )
    )
    page = query_vfs(
        fs.workspace,
        VfsQuery(select='.children[] | select(.name == "a.md") | .content'),
    )
    assert page.items == ("# Keep\nText",)
    assert fs.read == [PurePosixPath("a.md")]


@pytest.mark.parametrize(
    ("skip", "limit", "expected"),
    [
        pytest.param(1, 2**63 - 1, ("b.md",), id="end-beyond-index-range"),
        pytest.param(2**63, 1, (), id="offset-beyond-index-range"),
    ],
)
def test_large_page_bounds_stop_at_the_last_record(
    skip: int, limit: int, expected: tuple[str, ...]
) -> None:
    fs = FileSystem(
        Snapshot({PurePosixPath("a.md"): b"", PurePosixPath("b.md"): b""})
    ).workspace
    page = query_vfs(fs, VfsQuery(select=".children[].path", skip=skip, limit=limit))

    assert page.items == expected
    assert not page.truncated
    assert page.next_skip is None


def test_byte_pages_count_escaped_utf8_after_selection_and_skip() -> None:
    fs = FileSystem(Snapshot({PurePosixPath("a.md"): b"x" * 100})).workspace
    # Two brackets, a comma and two four-byte JSON strings.
    select = '"é", "\\n", "é"'
    exact = query_vfs(fs, VfsQuery(select=select, max_page_bytes=11))
    assert exact.items == ("é", "\n")
    assert exact.truncated
    assert exact.next_skip == 2
    short = query_vfs(fs, VfsQuery(select=select, max_page_bytes=10))
    assert short.items == ("é",)
    assert short.next_skip == 1
    last = query_vfs(fs, VfsQuery(select=select, skip=1, max_page_bytes=11))
    assert short.items + last.items == ("é", "\n", "é")
    assert not last.truncated
    assert last.next_skip is None


def test_byte_pages_do_not_skip_a_large_later_record() -> None:
    fs = FileSystem(Snapshot({PurePosixPath("a.md"): b""})).workspace
    select = '"a", "ab", "c"'
    first = query_vfs(fs, VfsQuery(select=select, max_page_bytes=5))
    assert first.items == ("a",)
    assert first.next_skip == 1
    with raises_input(InputErrorCode.INVALID_QUERY):
        query_vfs(fs, VfsQuery(select=select, skip=1, max_page_bytes=5))
    assert query_vfs(fs, VfsQuery(select=select)).items == ("a", "ab", "c")


def test_query_vfs_pagination_no_ignore_and_exclude(query_snapshot: Snapshot) -> None:
    """Pagination slices lazily and no_ignore/exclude filter paths accurately."""
    fs = FileSystem(query_snapshot).workspace
    paged = query_vfs(
        fs,
        VfsQuery(select="traverse_fs | documents | .path", skip=1, limit=1),
        root=VfsPath.parse("docs"),
    )
    assert paged.items == ("docs/sub/nested.md",)
    assert paged.truncated is True
    assert paged.next_skip == 2

    shown = query_vfs(
        fs,
        VfsQuery(
            no_ignore=True,
            exclude=("docs/drafts/**",),
            select="traverse_fs | .path",
        ),
        root=VfsPath.parse("docs"),
    )
    assert "docs/ignored.md" in shown.items
    assert "docs/drafts/secret.md" not in shown.items


@pytest.mark.parametrize(
    ("make_query", "expected_code"),
    [
        (lambda: VfsQuery(select="select(bad syntax"), InputErrorCode.INVALID_QUERY),
        (lambda: VfsQuery(skip=-1), InputErrorCode.INVALID_QUERY),
        (lambda: VfsQuery(limit=0), InputErrorCode.INVALID_QUERY),
        (
            lambda: VfsQuery(patch=True, max_page_bytes=1024),
            InputErrorCode.INVALID_QUERY,
        ),
        (lambda: VfsQuery(exclude=("../outside/*.md",)), InputErrorCode.INVALID_GLOB),
    ],
    ids=[
        "bad-jq",
        "negative-skip",
        "zero-limit",
        "byte-paged-patch",
        "outside-exclude-glob",
    ],
)
def test_query_rejects_invalid_parameters_before_reading(
    make_query: Callable[[], VfsQuery], expected_code: InputErrorCode
) -> None:
    """Invalid jq expressions, pagination bounds, and exclude globs raise InputError."""
    with raises_input(expected_code):
        make_query()


@pytest.mark.parametrize(
    ("expression", "position"),
    [(".path[", 6), ('"é" |\n .path ]', 14), ("traverse | ^", 11), (". as 1 | .", 6)],
)
def test_query_syntax_positions_are_relative_to_the_selector(
    expression: str, position: int
) -> None:
    with raises_input(InputErrorCode.INVALID_QUERY, match=rf"at position {position}\b"):
        VfsQuery(select=expression)


@pytest.mark.parametrize(
    ("expression", "code"),
    [("halt", 0), ('1, ("private message" | halt_error(7))', 7)],
)
def test_query_translates_explicit_termination(expression: str, code: int) -> None:
    fs = FileSystem(Snapshot({PurePosixPath("guide.md"): b"# Guide\n"})).workspace
    with raises_input(InputErrorCode.INVALID_QUERY) as error:
        query_vfs(fs, VfsQuery(select=expression))
    assert f"code {code}" in str(error.value)
    assert "private message" not in str(error.value)


@pytest.mark.parametrize(
    "expression", ["nan", "{data: [{value: infinite}]}", "[-infinite]"]
)
def test_query_rejects_nonfinite_projections(expression: str) -> None:
    fs = FileSystem(Snapshot({PurePosixPath("guide.md"): b"# Guide\n"})).workspace
    with raises_input(InputErrorCode.INVALID_QUERY):
        query_vfs(fs, VfsQuery(select=expression))


def test_frontmatter_nonfinite_value_can_be_normalized_by_the_filter() -> None:
    fs = FileSystem(
        Snapshot({PurePosixPath("guide.md"): b"+++\nscore = nan\n+++\n# Guide\n"})
    ).workspace
    with raises_input(InputErrorCode.INVALID_QUERY):
        query_vfs(fs, VfsQuery(select="traverse_fs | documents | .frontmatter"))
    expression = ".frontmatter.score | if isnan or isinfinite then null else . end"
    assert query_vfs(
        fs, VfsQuery(select="traverse_fs | documents | " + expression)
    ).items == (None,)


def test_real_disk_git_dir_and_explicit_ignored_root(tmp_path: Path) -> None:
    """.git/ is silently excluded and explicitly named ignored roots auto-opt-in."""
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("ignored_dir/\n", encoding="utf-8")
    (tmp_path / "ignored_dir").mkdir()
    (tmp_path / "ignored_dir" / "note.md").write_text("# Note\n", encoding="utf-8")
    (tmp_path / "real.md").write_text("# Real\n", encoding="utf-8")

    fs = FileSystem(tmp_path).workspace
    root_res = query_vfs(fs, VfsQuery(select=".audit.broken[]"))
    assert root_res.meta is not None
    excluded_strs = {str(p) for p in root_res.meta.excluded}
    assert ".git" not in excluded_strs
    assert "ignored_dir" in excluded_strs

    ignored_root = query_vfs(fs, root=VfsPath.parse("ignored_dir"))
    ignored_paths = {
        str(cast(dict[str, object], item)["path"]) for item in ignored_root.items
    }
    assert "ignored_dir/note.md" in ignored_paths


def test_query_follows_external_links_but_skips_cycles_and_excludes_first(
    tmp_path: Path,
) -> None:
    ws, shared = tmp_path / "project", tmp_path / "shared"
    ws.mkdir()
    shared.mkdir()
    (shared / "guide.md").write_bytes(b"# Guide\n")
    (ws / ".gitignore").write_bytes(b"ignored\n")
    create_symlink_or_skip(ws / "other", shared, is_dir=True)
    create_symlink_or_skip(ws / "library", shared, is_dir=True)
    create_symlink_or_skip(ws / "ignored", shared, is_dir=True)
    fs = FileSystem(ws).workspace
    page = query_vfs(fs, VfsQuery(select="traverse | .path"))
    assert "other/guide.md/# Guide" in page.items
    assert "library/guide.md/# Guide" in page.items
    create_symlink_or_skip(shared / "loop", ws, is_dir=True)
    fs = FileSystem(ws).workspace
    with raises_storage(StorageErrorCode.IO_ERROR):
        query_vfs(fs, VfsQuery(select="traverse | .path"))
    audit = query_vfs(fs, VfsQuery(select=".audit.broken[]"))
    assert audit.meta is not None
    assert VfsPath.parse("ignored") in audit.meta.excluded
    assert {item.split(": ", 1)[0] for item in audit.meta.skipped} == {
        "library/loop",
        "other/loop",
    }


@pytest.mark.parametrize("inside", [True, False])
def test_query_rebases_only_the_document_before_an_indexed_heading(
    tmp_path: Path, *, inside: bool
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    guide = (ws if inside else tmp_path) / "# Guide.md"
    guide.write_bytes(b"# A\none\n# A\ntwo\n")
    workspace = FileSystem(ws).workspace
    for location in (guide.as_posix(), f"../{guide.relative_to(tmp_path).as_posix()}"):
        root = VfsPath.parse_read(f"{location}/# A[2]")
        page = query_vfs(workspace, VfsQuery(select="[.content, .document]"), root=root)
        assert page.items == (["# A\ntwo\n", location],)


def test_query_reads_absolute_and_parent_relative_sections(tmp_path: Path) -> None:
    ws = tmp_path / "project"
    ws.mkdir()
    guide = tmp_path / "shared.md"
    guide.write_bytes(b"# Guide\nBody\n")
    for address in ("../shared.md", guide.as_posix()):
        root = VfsPath.parse_read(f"{address}/# Guide")
        page = query_vfs(
            FileSystem(ws).workspace,
            VfsQuery(select="[.content, .depth_fs, .depth_h, .depth]"),
            root=root,
        )
        assert page.items == (["# Guide\nBody\n", 0, 1, 1],)


@pytest.mark.parametrize(
    ("leaf", "hint"),
    [
        ("## User stories", "guide.md/# Guide/## User stories"),
        ("@frontmatter.toml", "guide.md/@frontmatter.yaml"),
        ("@references", None),
    ],
)
def test_missing_virtual_root_suggests_only_matching_content(
    leaf: str, hint: str | None
) -> None:
    fs = FileSystem(
        Snapshot(
            {
                PurePosixPath(
                    "guide.md"
                ): b"---\ntitle: Guide\n---\n# Guide\n## User stories\n"
            }
        )
    ).workspace
    with raises_conflict(Reason.MISSING) as error:
        query_vfs(fs, root=VfsPath.parse(f"guide.md/{leaf}"))
    message = str(error.value)
    if hint is None:
        assert "Did you mean" not in message
    else:
        assert message.endswith(f"Did you mean: {hint}?")


@pytest.mark.parametrize("tail", ["# Intro", "# Intro[2]", "@references"])
def test_missing_document_suggests_spelling_before_virtual_tail(tail: str) -> None:
    workspace = FileSystem(
        Snapshot({PurePosixPath("Guide.md"): b"# Intro\n"})
    ).workspace
    with raises_conflict(Reason.MISSING) as failure:
        query_vfs(workspace, root=VfsPath.parse(f"guide.md/{tail}"))
    assert "Did you mean: Guide.md?" in str(failure.value)


def test_missing_root_avoids_expanding_ligatures_in_filename_hints() -> None:
    workspace = FileSystem(Snapshot({PurePosixPath("Straße.md"): b"Guide"})).workspace
    with raises_conflict(Reason.MISSING) as failure:
        query_vfs(workspace, root=VfsPath.parse("strasse.md"))
    assert "Did you mean" not in str(failure.value)


def test_missing_root_suggestions(query_snapshot: Snapshot) -> None:
    fs = FileSystem(query_snapshot).workspace

    with raises_conflict(Reason.MISSING) as missing:
        query_vfs(fs, VfsQuery(), root=VfsPath.parse("docs/guide.md/# Guide/## Setop"))
    assert "Setup" in str(missing.value)

    with raises_conflict(Reason.MISSING):
        query_vfs(fs, VfsQuery(), root=VfsPath.parse("docs/nonexistent.md"))


@pytest.mark.parametrize(
    "line_break", ["\n", "  \n", "\\\n"], ids=["soft", "spaces", "escape"]
)
def test_multiline_setext_heading_and_anchor(line_break: str) -> None:
    text = f"Line 1{line_break}Line 2\n======\n\n[Jump](#line-1-line-2)\n"
    fs = FileSystem(Snapshot({PurePosixPath("setext.md"): text.encode()})).workspace
    sections = query_vfs(
        fs, VfsQuery(select="traverse | sections | [.parent, .path, .slug]")
    )
    assert sections.items == (
        ["setext.md", "setext.md/# Line 1 Line 2", "line-1-line-2"],
    )
    assert not query_vfs(fs, VfsQuery(select=".audit.broken[]")).items


@pytest.mark.parametrize(
    "expression",
    [
        ".content",
        ".[$field]",
        "getpath([$field])",
        ". as $node | $node[$field]",
        '("con" + "tent") as $key | .[$key]',
        'select(.kind == "document") | .[$field]',
    ],
)
def test_query_dynamic_fields_match_literal_access(expression: str) -> None:
    source = "Read [this](guide.md).\n"
    fs = FileSystem(Snapshot({PurePosixPath("guide.md"): source.encode()})).workspace
    result = query_vfs(
        fs,
        VfsQuery(
            select=expression,
            vars={"field": "content"},
        ),
        root=VfsPath.parse("guide.md"),
    )
    assert result.items == (source,)


@pytest.mark.parametrize(
    ("field", "expected"),
    [("body", "intro\n"), ("content", "# One\nintro\n## Child\nnested\n")],
)
def test_repeated_matches_slice_only_the_requested_range(
    field: str, expected: str
) -> None:
    fs = FileSystem(
        Snapshot(
            {PurePosixPath("guide.md"): b"# One\nintro\n## Child\nnested\n# Two\nend"}
        )
    ).workspace
    with patch.object(
        ParsedSource, "slice", autospec=True, side_effect=ParsedSource.slice
    ) as cut:
        page = query_vfs(
            fs,
            VfsQuery(
                select=f'traverse | sections | select(.title == "One", .line == 1) | .{field}'
            ),
        )
    assert page.items == (expected, expected)
    cut.assert_called_once()


def test_byte_limited_audit_still_counts_all_matches() -> None:
    fs = FileSystem(
        Snapshot({PurePosixPath("a.md"): b"[a](a) [b](b) [c](c)"})
    ).workspace
    page = query_vfs(fs, VfsQuery(select=".audit.broken[].target", max_page_bytes=5))
    assert page.items == ("a",)
    assert page.next_skip == 1
    assert page.meta is not None
    assert page.meta.total == 3


def test_query_leaf_match_suggestion() -> None:
    guide_text = b"# Guide\n\n## Install\n\nSteps.\n\n[Asset](asset.bin)\n"
    fs = FileSystem(
        Snapshot(
            {
                PurePosixPath("docs/guide.md"): guide_text,
                PurePosixPath("docs/asset.bin"): b"\x00\x01",
            }
        )
    ).workspace
    with raises_conflict(Reason.MISSING) as leaf_err:
        query_vfs(fs, VfsQuery(), root=VfsPath.parse("docs/guide.md/# Other/## Instal"))
    assert "Install" in str(leaf_err.value)

    with raises_conflict(Reason.MISSING):
        query_vfs(fs, VfsQuery(), root=VfsPath.parse("zzzzzz_nothing_here"))


def test_mixed_breaks_preserve_literal_sections_and_normalize_bodies() -> None:
    raw = b"# Top\r\nText\r## Next\rBody\n## End"
    fs = FileSystem(Snapshot({PurePosixPath("a.md"): raw})).workspace
    page = query_vfs(
        fs,
        VfsQuery(select="traverse | sections | [.title, .body, .raw]"),
        root=VfsPath.parse("a.md"),
    )
    assert page.items == (
        ["Top", "Text\n", raw.decode()],
        ["Next", "Body\n", "## Next\rBody\n"],
        ["End", "", "## End"],
    )


def test_single_root_preserves_literal_and_projects_dynamic_children() -> None:
    raw = "\ufeff# Title\r\nBody\r\n## More\r\nTail"
    fs = FileSystem(
        Snapshot(
            {
                PurePosixPath("guide.md"): raw.encode(),
                PurePosixPath("assets/x.txt"): b"data",
            }
        )
    ).workspace
    root = VfsPath.parse("guide.md")
    assert query_vfs(fs, root=root).items == (raw,)
    assert query_vfs(
        fs, VfsQuery(select="[.raw, .bom, .newline, .final_newline]"), root=root
    ).items == ([raw, True, "crlf", False],)
    address = VfsPath.parse("guide.md/# Title")
    assert query_vfs(fs, root=address).items == (raw[1:],)
    with patch.object(type(fs), "read_bytes", wraps=fs.read_bytes) as read:
        ranges = query_vfs(fs, VfsQuery(select="traverse | .raw"), root=root)
        assert ranges.items == (raw, raw[1:], "## More\r\nTail")
        read.assert_called_once_with(root)
    assert query_vfs(
        fs, VfsQuery(select=".body, .children[].title"), root=address
    ).items == ("Body\n", "More")
    result = query_vfs(
        fs, VfsQuery(select="[traverse_fs | files | .[$key]]", vars={"key": "path"})
    )
    assert result.items == (["assets/x.txt", "guide.md"],)


def test_one_root_and_children_listing_are_lazy() -> None:
    reader = CountingReader(
        Snapshot(
            {PurePosixPath("a.md"): b"\xff", PurePosixPath("sub/b.md"): b"invalid"}
        )
    )
    fs = reader.workspace
    assert query_vfs(fs, VfsQuery(select="[.path,.name,.parent,.kind]")).items == (
        ["", "", None, "directory"],
    )
    assert query_vfs(fs, VfsQuery(select=".children[].path")).items == ("a.md", "sub")
    (children,) = query_vfs(fs, VfsQuery(select=".children", max_page_bytes=512)).items
    assert children == [
        {"path": "a.md", "kind": "document"},
        {"path": "sub", "kind": "directory"},
    ]
    assert query_vfs(fs).items == (
        {"path": "a.md", "kind": "document", "n_bytes": 1},
        {"path": "sub", "kind": "directory"},
    )
    assert reader.read == []


def test_whole_record_budget_ignores_cached_body_but_keeps_explicit_values() -> None:
    fs = FileSystem(Snapshot({PurePosixPath("a.md"): b"# A\n" + b"x" * 2048})).workspace
    root = VfsPath.parse("a.md/# A")
    identity = {"path": "a.md/# A", "kind": "section"}
    assert query_vfs(fs, VfsQuery(select="."), root=root).items == (identity,)
    page = query_vfs(
        fs,
        VfsQuery(
            select='select(.body | length > 1000) | {values: [null, false, 0, "", [], {}], row: .}',
            max_page_bytes=512,
        ),
        root=root,
    )
    assert page.items == ({"row": identity, "values": [None, False, 0, "", [], {}]},)
    assert not page.truncated


def test_jq_update_preserves_unread_fields_and_nulls() -> None:
    fs = FileSystem(Snapshot({PurePosixPath("a.md"): b"# Read / write\nBody\n"}))
    result = query_vfs(
        fs.workspace,
        VfsQuery(select='.name = "alias" | [.name, .frontmatter, .children[0].body]'),
        root=VfsPath.parse("a.md"),
    )
    assert result.items == (["alias", None, "Body\n"],)


def test_escaped_slash_in_a_heading_is_never_a_physical_lookup() -> None:
    fs = FileSystem(Snapshot({PurePosixPath("a.md"): b"# Read / write\nBody\n"}))
    section = VfsPath.parse(r"a.md/# Read \/ write")
    assert query_vfs(fs.workspace, root=section).items == ("# Read / write\nBody\n",)


def test_unfiltered_paginate_rejects_unpaired_surrogates() -> None:
    """A25: unfiltered query pagination validates Unicode scalars like filtered pages."""
    with raises_input(InputErrorCode.INVALID_QUERY, match="invalid Unicode"):
        VfsQuery().paginate(iter(("\ud800",)))
    with raises_input(InputErrorCode.INVALID_QUERY, match="invalid Unicode"):
        VfsQuery().paginate(iter(({"path": "bad\ud800.md", "kind": "file"},)))
