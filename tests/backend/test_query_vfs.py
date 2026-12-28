"""Tests for structural traversal, field projection, filtering and pagination."""

import json
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest

from mdrefit.common import ContentView
from mdrefit.domain.documents import Document
from mdrefit.domain.frontmatter import Frontmatter
from mdrefit.domain.link_checks import resolve_local_path
from mdrefit.domain.markdown import ParsedSource
from mdrefit.domain.paths import VfsPath
from mdrefit.domain.workspace import VfsEntryKind
from mdrefit.errors import InputErrorCode, Reason
from mdrefit.query import VfsQuery, query_vfs, walk_vfs
from mdrefit.storage.filesystem import FileSystem, Snapshot
from tests.assertions import raises_conflict, raises_input

from .pub_helpers import create_symlink_or_skip
from .support import CountingReader


def test_empty_walk_validates_exclusions_on_first_iteration() -> None:
    fs = FileSystem(Snapshot({})).workspace
    query = VfsQuery(exclude=("../outside",))
    walk = walk_vfs(fs, query, roots=())
    with raises_input(InputErrorCode.INVALID_GLOB):
        next(walk)
    with raises_input(InputErrorCode.INVALID_GLOB):
        query_vfs(fs, query, roots=())


def test_walk_vfs_heading_depth_zero_reads_zero_files(
    query_snapshot: Snapshot,
) -> None:
    """heading_depth=0 without content/links/frontmatter/line_spans opens zero files."""
    reader = CountingReader(query_snapshot)
    nodes = list(
        walk_vfs(
            reader.workspace, VfsQuery(heading_depth=0), roots=(VfsPath.parse("docs"),)
        )
    )
    assert reader.read == []
    paths = [str(node.path) for node in nodes]
    assert "docs" in paths
    assert "docs/guide.md" in paths
    assert "docs/sub/nested.md" in paths
    assert "docs/ignored.md" not in paths
    assert "docs/drafts/secret.md" not in paths
    doc_node = next(n for n in nodes if str(n.path) == "docs/guide.md")
    assert doc_node.line is None
    assert doc_node.suffix == ".md"
    assert doc_node.size is not None
    assert doc_node.size > 0


def test_walk_vfs_depth_combinations_occurrences_slugs_and_opaque_files(
    query_snapshot: Snapshot,
) -> None:
    """max_depth, heading_depth, kinds, duplicate occurrences, slugs, and opaque files work."""
    fs = FileSystem(query_snapshot).workspace

    direct_top = list(
        walk_vfs(
            fs,
            VfsQuery(max_depth=1, heading_depth=1),
            roots=(VfsPath.parse("docs"),),
        )
    )
    direct_paths = {str(n.path) for n in direct_top}
    assert "docs/sub/nested.md" not in direct_paths
    assert "docs/guide.md/@frontmatter.yaml" in direct_paths
    assert "docs/guide.md/# Guide" in direct_paths
    assert "docs/guide.md/# Guide/## Setup" not in direct_paths

    direct_full = list(
        walk_vfs(
            fs,
            VfsQuery(max_depth=1, heading_depth=None),
            roots=(VfsPath.parse("docs"),),
        )
    )
    full_paths = {str(n.path) for n in direct_full}
    assert "docs/sub/nested.md" not in full_paths
    assert "docs/guide.md/# Guide/## Setup/### Notes[1]" in full_paths
    assert "docs/guide.md/# Guide/## Setup/### Notes[2]" in full_paths
    note1 = next(
        n
        for n in direct_full
        if str(n.path) == "docs/guide.md/# Guide/## Setup/### Notes[1]"
    )
    note2 = next(
        n
        for n in direct_full
        if str(n.path) == "docs/guide.md/# Guide/## Setup/### Notes[2]"
    )
    assert note1.occurrence == 1
    assert note2.occurrence == 2
    slugs = query_vfs(
        fs,
        VfsQuery(select='select(.title == "Notes") | .slug'),
        roots=(VfsPath.parse("docs/guide.md"),),
    )
    assert slugs.items == ("notes", "notes-1")
    assert note2.level == 3

    overview = list(
        walk_vfs(
            fs,
            VfsQuery(heading_depth=2),
            roots=(VfsPath.parse("docs"),),
            kinds=frozenset({VfsEntryKind.SECTION}),
        )
    )
    assert all(n.kind is VfsEntryKind.SECTION for n in overview)
    assert any(str(n.path) == "docs/sub/nested.md/# Nested" for n in overview)
    assert not any(
        str(n.path) == "docs/guide.md/# Guide/## Setup/### Notes[1]" for n in overview
    )

    reader = CountingReader(query_snapshot)
    assets = query_vfs(
        reader.workspace, VfsQuery(select="."), roots=(VfsPath.parse("assets"),)
    )
    assert reader.read == []
    logo = next(
        n
        for n in cast(tuple[dict[str, object], ...], assets.items)
        if n["path"] == "assets/logo.png"
    )
    assert (logo["kind"], logo["suffix"], logo["size"]) == ("file", ".png", 5)
    assert logo.keys().isdisjoint(
        {"content", "body", "line", "body_start", "body_end", "links"}
    )


def test_heading_depth_keeps_hidden_descendant_spans_and_following_sibling() -> None:
    first = "Start\n=====\nIntro.\n## Hidden\n### Deep\n[Inside](a.md)\n"
    last = "# Last\n[Outside](b.md)"
    fs = FileSystem(
        Snapshot({Path("guide.md"): ("---\nkey: value\n---\n" + first + last).encode()})
    ).workspace
    page = query_vfs(
        fs,
        VfsQuery(
            heading_depth=1,
            select=(
                'select(.kind == "section") | [.title, .slug, .line, .end_line, '
                ".body_start, .body_end, .body, .content, [.links[] | [.line, .target]]]"
            ),
        ),
    )
    assert page.items == (
        ["Start", "start", 4, 9, 6, 6, "Intro.\n", first, [[9, "a.md"]]],
        ["Last", "last", 10, 11, 11, 11, "[Outside](b.md)", last, [[11, "b.md"]]],
    )


def test_walk_vfs_body_line_spans_atx_setext_frontmatter_and_empty() -> None:
    """body_start/body_end report 1-based inclusive direct body spans or None when empty."""
    snap = Snapshot(
        {
            Path("doc.md"): (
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
            Path("empty_fm.md"): b"---\n---\n# Only\n",
            Path("plain.txt"): b"raw\n",
        }
    )
    fs = FileSystem(snap).workspace
    by_path = {
        str(n.path): n
        for n in walk_vfs(fs, VfsQuery(), roots=(VfsPath.parse("doc.md"),))
    }
    doc = by_path["doc.md"]
    assert (doc.line, doc.end_line, doc.body_start, doc.body_end) == (1, 13, 4, 5)
    fm = by_path["doc.md/@frontmatter.yaml"]
    assert (fm.line, fm.end_line, fm.body_start, fm.body_end) == (1, 3, 2, 2)
    setext = by_path["doc.md/# Setext Title"]
    assert (setext.line, setext.end_line, setext.body_start, setext.body_end) == (
        6,
        13,
        8,
        10,
    )
    empty = by_path["doc.md/# Setext Title/## Empty"]
    assert (empty.line, empty.end_line, empty.body_start, empty.body_end) == (
        11,
        13,
        None,
        None,
    )
    child = by_path["doc.md/# Setext Title/## Empty/### Child"]
    assert (child.line, child.end_line, child.body_start, child.body_end) == (
        12,
        13,
        13,
        13,
    )
    empty_fm_nodes = {
        str(n.path): n
        for n in walk_vfs(fs, VfsQuery(), roots=(VfsPath.parse("empty_fm.md"),))
    }
    efm = empty_fm_nodes["empty_fm.md/@frontmatter.yaml"]
    assert (efm.body_start, efm.body_end) == (None, None)
    txt = next(walk_vfs(fs, VfsQuery(), roots=(VfsPath.parse("plain.txt"),)))
    assert (txt.body_start, txt.body_end) == (None, None)


def test_to_summary_vs_full_to_record_and_omitted_nulls(
    query_snapshot: Snapshot,
) -> None:
    """Default query emits compact summaries while select='.' returns full non-null records."""
    fs = FileSystem(query_snapshot).workspace
    default_dir = query_vfs(
        fs, VfsQuery(max_depth=1, heading_depth=0), roots=(VfsPath.parse("docs"),)
    )
    assert default_dir.meta is None
    by_path = {
        str(cast(dict[str, object], item)["path"]): cast(dict[str, object], item)
        for item in default_dir.items
    }
    assert set(by_path["docs"].keys()) == {"path", "kind"}
    assert set(by_path["docs/guide.md"].keys()) == {"path", "kind", "size"}

    opened = query_vfs(
        fs, VfsQuery(heading_depth=1), roots=(VfsPath.parse("docs/guide.md"),)
    )
    opened_by_path = {
        str(cast(dict[str, object], item)["path"]): cast(dict[str, object], item)
        for item in opened.items
    }
    assert set(opened_by_path["docs/guide.md"].keys()) == {
        "path",
        "kind",
        "line",
        "end_line",
    }

    full = query_vfs(
        fs,
        VfsQuery(heading_depth=0, select="."),
        roots=(VfsPath.parse("docs/guide.md"),),
    )
    rec = cast(dict[str, object], full.items[0])
    assert rec["path"] == "docs/guide.md"
    assert rec["suffix"] == ".md"
    assert rec["content"] == query_snapshot.files[Path("docs/guide.md")].decode()
    assert rec["body"] == "\n"
    assert rec["links"] == []
    assert rec["line"] == 1
    assert rec["end_line"] == 21
    assert rec["frontmatter"] == {
        "title": "Guide",
        "status": "draft",
        "updated": "2026-12-01",
    }
    assert "occurrence" not in rec
    assert all(value is not None for value in rec.values())

    toml = query_vfs(
        fs,
        VfsQuery(heading_depth=0, select=".frontmatter"),
        roots=(VfsPath.parse("docs/toml.md"),),
    )
    assert json.loads(json.dumps(toml.items[0])) == {
        "title": "Toml Doc",
        "date": "2026-12-02",
    }

    subtree = list(
        walk_vfs(
            fs,
            VfsQuery(
                heading_depth=1,
            ),
            roots=(VfsPath.parse("docs/guide.md/# Guide/## Setup"),),
        )
    )
    assert [str(n.path) for n in subtree] == [
        "docs/guide.md/# Guide/## Setup",
        "docs/guide.md/# Guide/## Setup/### Notes[1]",
        "docs/guide.md/# Guide/## Setup/### Notes[2]",
    ]
    assert [n.heading_depth for n in subtree] == [0, 1, 1]


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        (
            'select(.kind == "section" and ((.body // "") | contains("marker-needle"))) | .path',
            ("docs/guide.md/# Guide/## Setup/### Notes[2]",),
        ),
        (
            'select(.kind == "section" and ((.["content"] // "") | contains("marker-needle"))) | .path',
            (
                "docs/guide.md/# Guide",
                "docs/guide.md/# Guide/## Setup",
                "docs/guide.md/# Guide/## Setup/### Notes[2]",
            ),
        ),
        (
            'select(has("body") and .kind == "section" and ((.body // "") | contains("marker-needle"))) | .path',
            ("docs/guide.md/# Guide/## Setup/### Notes[2]",),
        ),
        (
            'select(.kind == "section" and ((getpath(["body"]) // "") | contains("marker-needle"))) | .path',
            ("docs/guide.md/# Guide/## Setup/### Notes[2]",),
        ),
        (
            'select(.kind == "section" and ((getpath(["content"]) // "") | contains("marker-needle"))) | .path',
            (
                "docs/guide.md/# Guide",
                "docs/guide.md/# Guide/## Setup",
                "docs/guide.md/# Guide/## Setup/### Notes[2]",
            ),
        ),
    ],
    ids=["body", "bracket-content", "has-body", "getpath-body", "getpath-content"],
)
def test_query_vfs_auto_content_and_direct_body_avoid_ancestor_false_positives(
    query_snapshot: Snapshot, expr: str, expected: tuple[str, ...]
) -> None:
    """Auto-enabling content matches only the section directly owning marker-needle."""
    fs = FileSystem(query_snapshot).workspace
    result = query_vfs(
        fs, VfsQuery(select=expr), roots=(VfsPath.parse("docs/guide.md"),)
    )
    assert result.items == expected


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
    fs = FileSystem(Snapshot({Path("guide.md"): source.encode()})).workspace
    result = query_vfs(
        fs,
        VfsQuery(
            heading_depth=0,
            select=expression,
            vars={"field": "content"},
        ),
        roots=(VfsPath.parse("guide.md"),),
    )
    assert result.items == (source,)


@pytest.mark.parametrize(
    ("slurp", "expression"),
    [
        (False, 'select(.kind == "document")'),
        (False, ". as $node | $node"),
        (False, "{path, record: .} | .record"),
        (True, ".[]"),
    ],
)
def test_query_preserves_whole_records_through_filters(
    slurp: bool, expression: str
) -> None:
    source = "Read [this](guide.md).\n"
    result = query_vfs(
        FileSystem(Snapshot({Path("guide.md"): source.encode()})).workspace,
        VfsQuery(
            heading_depth=0,
            slurp=slurp,
            select=expression,
        ),
        roots=(VfsPath.parse("guide.md"),),
    )
    (record,) = result.items
    assert isinstance(record, dict)
    assert record["body"] == source
    assert record["content"] == source
    assert record["links"][0]["target"] == "guide.md"


@pytest.mark.parametrize(
    ("expression", "slurp"),
    [
        (None, False),
        (".path", False),
        ("{path,kind,size}", False),
        ('select(.kind == "document") | .path', False),
        (".[$field]", False),
        ("map(.[$field])", True),
        ("map(.path) | sort", True),
        ("[.[] | .path]", True),
        ("length", True),
    ],
)
def test_shallow_query_listing_never_reads_documents(
    query_snapshot: Snapshot, expression: str | None, slurp: bool
) -> None:
    reader = CountingReader(query_snapshot)
    result = query_vfs(
        reader.workspace,
        VfsQuery(
            heading_depth=0,
            select=expression,
            vars={"field": "path"},
            slurp=slurp,
        ),
        roots=(VfsPath.parse("docs"),),
    )
    if expression == ".path":
        assert result.items == (
            "docs",
            "docs/guide.md",
            "docs/sub",
            "docs/sub/nested.md",
            "docs/toml.md",
        )
    elif expression == "length":
        assert result.items == (5,)
    else:
        assert result.items
    assert reader.read == []


def test_written_links_preserve_labels_without_resolving_targets() -> None:
    reader = CountingReader(
        Snapshot(
            {
                Path(
                    "guide.md"
                ): b"# Guide\n[See](a.md#here) ![Img](b.png)\n\n[Ref]: <a.md#here>\n",
                Path("a.md"): b"# Here\n",
            }
        )
    )
    result = query_vfs(
        reader.workspace,
        VfsQuery(heading_depth=0, select=".links[]"),
        roots=(VfsPath.parse("guide.md"),),
    )
    assert reader.read == [Path("guide.md")]
    assert result.items == (
        {
            "source": "guide.md",
            "document": "guide.md",
            "label": "See",
            "target": "a.md#here",
            "fragment": "here",
            "kind": "link",
            "line": 2,
        },
        {
            "source": "guide.md",
            "document": "guide.md",
            "label": "Img",
            "target": "b.png",
            "fragment": None,
            "kind": "image",
            "line": 2,
        },
        {
            "source": "guide.md",
            "document": "guide.md",
            "label": "Ref",
            "target": "a.md#here",
            "fragment": "here",
            "kind": "definition",
            "line": 4,
        },
    )


def test_markdown_filters_compose_without_resolving_links() -> None:
    reader = CountingReader(
        Snapshot(
            {
                Path(
                    "docs/A B.md"
                ): b"# Guide\n## See [x]\n[link](a.md#here)\n### Next\n## See [x]\n",
                Path("docs/a.md"): b"# Here\n",
            }
        )
    )
    roots = (VfsPath.parse("docs/A B.md"),)
    result = query_vfs(reader.workspace, VfsQuery(select="toc(2)"), roots=roots)
    assert result.items == (
        "- [Guide](#guide)",
        r"  - [See \[x\]](#see-x)",
        r"  - [See \[x\]](#see-x-1)",
    )
    assert reader.read == [Path("docs/A B.md")]
    interpolated = query_vfs(
        reader.workspace, VfsQuery(select=r'"See \(md_link)"'), roots=roots
    )
    assert interpolated.items[1] == "See [Guide](#guide)"
    assert Path("docs/a.md") not in reader.read
    other = query_vfs(
        reader.workspace,
        VfsQuery(select='select(.level == 3) | "- " + md_link("out/index.md")'),
        roots=roots,
    )
    assert other.items == ("- [Next](../docs/A%20B.md#next)",)
    assert (
        query_vfs(reader.workspace, VfsQuery(select="toc"), roots=roots).items[2]
        == "    - [Next](#next)"
    )
    assert query_vfs(reader.workspace, VfsQuery(select="md_link"), roots=roots).items[
        :2
    ] == (
        "[A B.md](docs/A%20B.md)",
        "[Guide](#guide)",
    )


def test_markdown_links_escape_file_names_and_reuse_output_directory() -> None:
    fs = FileSystem(Snapshot({Path("docs/[new] #1(2).md"): b"# Guide\n"})).workspace
    result = query_vfs(
        fs,
        VfsQuery(select="md_link($output)", vars={"output": "docs/index.md"}),
        roots=(VfsPath.parse("docs"),),
    )
    assert result.items == (
        r"[\[new\] #1(2).md](%5Bnew%5D%20%231%282%29.md)",
        "[Guide](%5Bnew%5D%20%231%282%29.md#guide)",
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
    workspace = FileSystem(Snapshot({Path("guide.md"): source.encode()})).workspace
    result = query_vfs(
        workspace,
        VfsQuery(select='select(.kind != "frontmatter") | [.body, .content]'),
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
        Snapshot({Path("guide.md"): b"# Guide\nText\n\n[x]: a.md\n"})
    ).workspace
    result = query_vfs(fs, VfsQuery(select="[.kind, .end_line, .links[].target]"))
    assert result.items == (
        ["document", 4, "a.md"],
        ["section", 3],
        ["references", 4, "a.md"],
    )
    raw = query_vfs(
        fs,
        VfsQuery(view=ContentView.RAW),
        roots=(VfsPath.parse("guide.md/@references"),),
    )
    assert raw.items == ({"path": "guide.md/@references", "content": "[x]: a.md\n"},)


def test_selected_sections_share_resolution_and_skip_unmatched_targets() -> None:
    reader = CountingReader(
        Snapshot(
            {
                Path("guide.md"): (
                    b"---\nkey: value\n---\n# Parent\n## Child\n[Inside](a.md#here)\n"
                    b"# Skip\n[Outside](b.md#there)\n"
                ),
                Path("a.md"): b"# Here\n",
                Path("b.md"): b"# There\n",
            }
        )
    )
    with patch("mdrefit.query.resolve_local_path", wraps=resolve_local_path) as resolve:
        page = query_vfs(
            reader.workspace,
            VfsQuery(
                select='select(.kind == "section" and .title != $skip) | .resolved_links[] | [.source, .line, .status]',
                vars={"skip": "Skip"},
            ),
            roots=(VfsPath.parse("guide.md"),),
        )
    assert page.items == (
        ["guide.md/# Parent", 6, "ok"],
        ["guide.md/# Parent/## Child", 6, "ok"],
    )
    assert reader.read == [Path("guide.md"), Path("a.md")]
    assert resolve.call_count == 1


@pytest.mark.parametrize(
    "expression",
    [
        'select(.level == 1, .kind == "section") | .links[].target',
        'select(.title == "A | B", .level == 1) | .links[].target',
        'select(.links[0].target == "a.md") | .links[].target',
    ],
    ids=["two-matches", "quoted-pipe", "links-in-predicate"],
)
def test_select_preserves_link_projection_multiplicity(expression: str) -> None:
    fs = FileSystem(
        Snapshot({Path("guide.md"): b"# A | B\n[Inside](a.md)\n"})
    ).workspace
    page = query_vfs(
        fs,
        VfsQuery(select=expression),
    )
    assert page.items == ("a.md", "a.md")


@pytest.mark.parametrize(
    ("field", "rendered"),
    [("name", ["a.md"]), ("path", ["a.md", "b.md"])],
    ids=["output-only", "shared-with-predicate"],
)
def test_select_projects_structural_fields_once_and_only_when_requested(
    field: str, rendered: list[str]
) -> None:
    fs = FileSystem(Snapshot({Path("a.md"): b"intro", Path("b.md"): b"skip"})).workspace
    with patch.object(
        VfsPath, "__str__", autospec=True, side_effect=VfsPath.__str__
    ) as render:
        page = query_vfs(
            fs,
            VfsQuery(
                heading_depth=0,
                select='select(.[$field] == "a.md") | [.path, .body]',
                vars={"field": field},
            ),
        )
    assert page.items == (["a.md", "intro"],)
    assert [call.args[0] for call in render.call_args_list] == [
        VfsPath.parse(path) for path in rendered
    ]


def test_deferred_fields_preserve_whole_record_key_order() -> None:
    fs = FileSystem(Snapshot({Path("a.md"): b"# Topic\nbody"})).workspace
    select = "select(.body) | keys_unsorted"
    split = query_vfs(fs, VfsQuery(select=select))
    # A pipe inside a jq comment forces the single-program fallback.
    unsplit = query_vfs(fs, VfsQuery(select="# |\n" + select))
    assert len(split.items) == 2
    assert split.items == unsplit.items


def test_targeted_query_counts_duplicates_past_untitled_siblings() -> None:
    fs = FileSystem(
        Snapshot({Path("guide.md"): b"# Topic\nfirst\n#\n# Topic\nsecond\n"})
    ).workspace
    page = query_vfs(
        fs,
        VfsQuery(select="[.line, .content, .slug]"),
        roots=(VfsPath.parse("guide.md/# Topic[2]"),),
    )
    assert page.items == ([4, "# Topic\nsecond\n", "topic-1"],)

    with raises_conflict(Reason.MISSING) as caught:
        query_vfs(fs, VfsQuery(), roots=(VfsPath.parse("guide.md/# Topik"),))
    assert "# Topic[2]" in str(caught.value)


def test_selected_virtual_root_keeps_same_line_links_and_skips_siblings() -> None:
    reader = CountingReader(
        Snapshot(
            {
                Path(
                    "guide.md"
                ): b"# Guide\n## One\n[a](a.md) [b](b.md)\n## Two\n[c](c.md#skip)\n",
                Path("c.md"): b"# Skip\n",
            }
        )
    )
    page = query_vfs(
        reader.workspace,
        VfsQuery(select='select(.title == "One") | [.links[].target]'),
        roots=(VfsPath.parse("guide.md/# Guide"),),
    )
    assert page.items == (["a.md", "b.md"],)
    assert reader.read == [Path("guide.md")]


@pytest.mark.parametrize(
    ("block", "value"),
    [
        ("---\nname: guide\n---\n", "guide"),
        ('+++\nname = "guide"\n+++\n', "guide"),
        ("---\nname: [\n---\n", None),
    ],
)
def test_outline_defers_and_shares_metadata(block: str, value: str | None) -> None:
    fs = FileSystem(
        Snapshot({Path("guide.md"): (block + "# *One*\nText").encode()})
    ).workspace
    with patch.object(
        Frontmatter, "data", autospec=True, side_effect=Frontmatter.data
    ) as decode:
        assert len(query_vfs(fs).items) == 3
        selected = query_vfs(
            fs, VfsQuery(select='select(.kind == "section") | [.slug, .frontmatter]')
        )
        assert selected.items == (["one", None],)
        decode.assert_not_called()
        names = query_vfs(fs, VfsQuery(select=".frontmatter.name"))
        assert names.items == (value, value, None)
        decode.assert_called_once()


@pytest.mark.parametrize(
    ("field", "expected"),
    [("body", "intro\n"), ("content", "# One\nintro\n## Child\nnested\n")],
)
def test_repeated_matches_slice_only_the_requested_range(
    field: str, expected: str
) -> None:
    fs = FileSystem(
        Snapshot({Path("guide.md"): b"# One\nintro\n## Child\nnested\n# Two\nend"})
    ).workspace
    with patch.object(
        ParsedSource, "slice", autospec=True, side_effect=ParsedSource.slice
    ) as cut:
        page = query_vfs(
            fs,
            VfsQuery(
                select=f'select(.title == "One", .line == 1 and .kind == "section") | .{field}'
            ),
        )
    assert page.items == (expected, expected)
    cut.assert_called_once()


def test_shallow_filter_skips_unselected_document_text() -> None:
    fs = CountingReader(
        Snapshot({Path("a.md"): b"# Keep\nText", Path("b.md"): b"\xff"})
    )
    page = query_vfs(
        fs.workspace,
        VfsQuery(heading_depth=0, select='select(.name == "a.md") | .content'),
    )
    assert page.items == ("# Keep\nText",)
    assert fs.read == [Path("a.md")]


def test_query_vfs_ast_auto_load_precision(query_snapshot: Snapshot) -> None:
    """AST inspection avoids .body/.links false positives and auto-loads on keys/has/frontmatter/line."""
    no_body_reader = CountingReader(query_snapshot)
    no_body = query_vfs(
        no_body_reader.workspace,
        VfsQuery(
            heading_depth=0,
            select='{bs: .body_start, fb: .frontmatter.body, tag: "body"}',
        ),
        roots=(VfsPath.parse("docs/guide.md"),),
    )
    assert no_body.items == ({"bs": 6, "fb": None, "tag": "body"},)
    assert no_body_reader.read == [Path("docs/guide.md")]

    fs = FileSystem(query_snapshot).workspace
    has_body = query_vfs(
        fs,
        VfsQuery(
            heading_depth=0,
            select='has("body")',
        ),
        roots=(VfsPath.parse("docs/guide.md"),),
    )
    assert has_body.items == (True,)

    # R05: whole-record introspection builtins (`keys`, etc.) auto-load lazy fields.
    keys_res = query_vfs(
        fs,
        VfsQuery(
            heading_depth=0,
            select='{body_key: (keys | index("body")), line_key: (keys | index("line"))}',
        ),
        roots=(VfsPath.parse("docs/guide.md"),),
    )
    keys_rec = cast(dict[str, object], keys_res.items[0])
    assert isinstance(keys_rec["body_key"], int)
    assert isinstance(keys_rec["line_key"], int)

    fm_reader = CountingReader(query_snapshot)
    fm_only = query_vfs(
        fm_reader.workspace,
        VfsQuery(
            heading_depth=0,
            select="{title: .frontmatter.title}",
        ),
        roots=(VfsPath.parse("docs/guide.md"),),
    )
    assert fm_only.items == ({"title": "Guide"},)
    assert fm_reader.read == [Path("docs/guide.md")]

    lines = query_vfs(
        fs,
        VfsQuery(
            heading_depth=0,
            select="{line: .line, end_line: .end_line}",
        ),
        roots=(VfsPath.parse("docs/guide.md"),),
    )
    assert lines.items == ({"line": 1, "end_line": 21},)


def test_query_vfs_slurp_and_vars(query_snapshot: Snapshot) -> None:
    """slurp aggregates records and vars bind cleanly inside jq expressions."""
    fs = FileSystem(query_snapshot).workspace
    by_doc = query_vfs(
        fs,
        VfsQuery(
            slurp=True,
            select='map(select(.kind == "section")) | group_by(.document) | map({doc: .[0].document, count: length})',
        ),
        roots=(VfsPath.parse("docs"),),
    )
    assert len(by_doc.items) == 1
    assert isinstance(by_doc.items[0], list)
    grouped = cast(list[object], by_doc.items[0])
    assert any(entry == {"doc": "docs/guide.md", "count": 4} for entry in grouped)
    assert by_doc.meta is None

    with_vars = query_vfs(
        fs,
        VfsQuery(
            heading_depth=1,
            select='select(.kind == "document" and .frontmatter.status == $status) | .path',
            vars={"status": "draft"},
        ),
        roots=(VfsPath.parse("docs"),),
    )
    assert with_vars.items == ("docs/guide.md",)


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
    fs = FileSystem(Snapshot({Path("a.md"): b"", Path("b.md"): b""})).workspace
    page = query_vfs(fs, VfsQuery(select=".path", skip=skip, limit=limit))

    assert page.items == expected
    assert not page.truncated
    assert page.next_skip is None


def test_byte_pages_count_escaped_utf8_after_selection_and_skip() -> None:
    fs = FileSystem(Snapshot({Path("a.md"): b"x" * 100})).workspace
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
    fs = FileSystem(Snapshot({Path("a.md"): b""})).workspace
    select = '"a", "ab", "c"'
    first = query_vfs(fs, VfsQuery(select=select, max_page_bytes=5))
    assert first.items == ("a",)
    assert first.next_skip == 1
    with raises_input(InputErrorCode.INVALID_QUERY):
        query_vfs(fs, VfsQuery(select=select, skip=1, max_page_bytes=5))
    assert query_vfs(fs, VfsQuery(select=select)).items == ("a", "ab", "c")


def test_byte_limited_audit_still_counts_all_matches() -> None:
    fs = FileSystem(Snapshot({Path("a.md"): b"[a](a) [b](b) [c](c)"})).workspace
    page = query_vfs(
        fs, VfsQuery(view=ContentView.BROKEN_LINKS, select=".target", max_page_bytes=5)
    )
    assert page.items == ("a",)
    assert page.next_skip == 1
    assert page.meta is not None
    assert page.meta.total == 3


def test_query_vfs_pagination_no_ignore_and_exclude(query_snapshot: Snapshot) -> None:
    """Pagination slices lazily and no_ignore/exclude filter paths accurately."""
    fs = FileSystem(query_snapshot).workspace
    unpaged = query_vfs(
        fs,
        VfsQuery(
            heading_depth=0,
            select='select(.kind == "document") | .path',
        ),
        roots=(VfsPath.parse("docs"),),
    )
    paged = query_vfs(
        fs,
        VfsQuery(
            heading_depth=0,
            skip=1,
            limit=1,
            select='select(.kind == "document") | .path',
        ),
        roots=(VfsPath.parse("docs"),),
    )
    assert paged.items == (unpaged.items[1],)
    assert paged.truncated is True
    assert paged.next_skip == 2

    shown = query_vfs(
        fs,
        VfsQuery(
            heading_depth=0,
            no_ignore=True,
            exclude=("docs/drafts/**",),
            select=".path",
        ),
        roots=(VfsPath.parse("docs"),),
    )
    assert "docs/ignored.md" in shown.items
    assert "docs/drafts/secret.md" not in shown.items


@pytest.mark.parametrize(
    ("query", "expected_code"),
    [
        (VfsQuery(select="select(bad syntax"), InputErrorCode.INVALID_QUERY),
        (VfsQuery(skip=-1), InputErrorCode.INVALID_QUERY),
        (VfsQuery(limit=0), InputErrorCode.INVALID_QUERY),
        (VfsQuery(exclude=("../outside/*.md",)), InputErrorCode.INVALID_GLOB),
    ],
    ids=["bad-jq", "negative-skip", "zero-limit", "outside-exclude-glob"],
)
def test_query_vfs_rejects_invalid_query_parameters(
    query_snapshot: Snapshot, query: VfsQuery, expected_code: InputErrorCode
) -> None:
    """Invalid jq expressions, pagination bounds, and exclude globs raise InputError."""
    with raises_input(expected_code):
        query_vfs(FileSystem(query_snapshot).workspace, query)


@pytest.mark.parametrize(
    ("expression", "code"),
    [("halt", 0), ('1, ("private message" | halt_error(7))', 7)],
)
def test_query_translates_explicit_termination(expression: str, code: int) -> None:
    fs = FileSystem(Snapshot({Path("guide.md"): b"# Guide\n"})).workspace
    with raises_input(InputErrorCode.INVALID_QUERY) as error:
        query_vfs(fs, VfsQuery(select=expression))
    assert f"code {code}" in str(error.value)
    assert "private message" not in str(error.value)


@pytest.mark.parametrize(
    "expression", ["nan", "{data: [{value: infinite}]}", "[-infinite]"]
)
def test_query_rejects_nonfinite_projections(expression: str) -> None:
    fs = FileSystem(Snapshot({Path("guide.md"): b"# Guide\n"})).workspace
    with raises_input(InputErrorCode.INVALID_QUERY):
        query_vfs(fs, VfsQuery(select=expression))


def test_frontmatter_nonfinite_value_can_be_normalized_by_the_filter() -> None:
    fs = FileSystem(
        Snapshot({Path("guide.md"): b"+++\nscore = nan\n+++\n# Guide\n"})
    ).workspace
    with raises_input(InputErrorCode.INVALID_QUERY):
        query_vfs(fs, VfsQuery(view=ContentView.FRONTMATTER))
    expression = ".frontmatter.score | if isnan or isinfinite then null else . end"
    assert query_vfs(
        fs, VfsQuery(view=ContentView.FRONTMATTER, select=expression)
    ).items == (None,)


def test_specialized_query_pages_after_jq_expansion() -> None:
    fs = FileSystem(Snapshot({Path("guide.md"): b"Read [link](guide.md).\n"})).workspace
    page = query_vfs(
        fs,
        VfsQuery(
            view=ContentView.LINKS, select=".target, .line, .kind", skip=1, limit=1
        ),
    )
    assert page.items == (1,)
    assert page.next_skip == 2
    assert page.truncated
    with raises_input(InputErrorCode.INVALID_QUERY):
        query_vfs(fs, VfsQuery(view=ContentView.LINKS, select="select("))


def test_real_disk_git_dir_and_explicit_ignored_root(tmp_path: Path) -> None:
    """.git/ is silently excluded and explicitly named ignored roots auto-opt-in."""
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("ignored_dir/\n", encoding="utf-8")
    (tmp_path / "ignored_dir").mkdir()
    (tmp_path / "ignored_dir" / "note.md").write_text("# Note\n", encoding="utf-8")
    (tmp_path / "real.md").write_text("# Real\n", encoding="utf-8")

    fs = FileSystem(tmp_path).workspace
    root_res = query_vfs(fs, VfsQuery(view=ContentView.BROKEN_LINKS))
    assert root_res.meta is not None
    excluded_strs = {str(p) for p in root_res.meta.excluded}
    assert ".git" not in excluded_strs
    assert "ignored_dir" in excluded_strs

    ignored_root = query_vfs(
        fs, VfsQuery(heading_depth=0), roots=(VfsPath.parse("ignored_dir"),)
    )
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
    create_symlink_or_skip(shared / "loop", ws, is_dir=True)
    create_symlink_or_skip(ws / "ignored", shared, is_dir=True)
    fs = FileSystem(ws).workspace
    page = query_vfs(fs, VfsQuery(select=".path"))
    assert "other/guide.md/# Guide" in page.items
    assert "library/guide.md/# Guide" in page.items
    audit = query_vfs(fs, VfsQuery(view=ContentView.BROKEN_LINKS))
    assert audit.meta is not None
    assert VfsPath.parse("ignored") in audit.meta.excluded
    assert {item.split(": ", 1)[0] for item in audit.meta.skipped} == {
        "library/loop",
        "other/loop",
    }


def test_query_reads_absolute_and_parent_relative_sections(tmp_path: Path) -> None:
    ws = tmp_path / "project"
    ws.mkdir()
    guide = tmp_path / "shared.md"
    guide.write_bytes(b"# Guide\nBody\n")
    for address in ("../shared.md", guide.as_posix()):
        root = VfsPath.parse_read(f"{address}/# Guide")
        page = query_vfs(
            FileSystem(ws).workspace, VfsQuery(select=".content"), roots=(root,)
        )
        assert page.items == ("# Guide\nBody\n",)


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
            {Path("guide.md"): b"---\ntitle: Guide\n---\n# Guide\n## User stories\n"}
        )
    ).workspace
    with raises_conflict(Reason.MISSING) as error:
        query_vfs(fs, roots=(VfsPath.parse(f"guide.md/{leaf}"),))
    message = str(error.value)
    if hint is None:
        assert "Did you mean" not in message
    else:
        assert message.endswith(f"Did you mean: {hint}?")


def test_missing_root_suggestions(query_snapshot: Snapshot) -> None:
    fs = FileSystem(query_snapshot).workspace

    with raises_conflict(Reason.MISSING) as missing:
        query_vfs(
            fs, VfsQuery(), roots=(VfsPath.parse("docs/guide.md/# Guide/## Setop"),)
        )
    assert "Setup" in str(missing.value)

    with raises_conflict(Reason.MISSING):
        query_vfs(fs, VfsQuery(), roots=(VfsPath.parse("docs/nonexistent.md"),))


@pytest.mark.parametrize(
    "line_break", ["\n", "  \n", "\\\n"], ids=["soft", "spaces", "escape"]
)
def test_multiline_setext_heading_and_anchor(line_break: str) -> None:
    text = f"Line 1{line_break}Line 2\n======\n\n[Jump](#line-1-line-2)\n"
    fs = FileSystem(Snapshot({Path("setext.md"): text.encode()})).workspace
    sections = query_vfs(
        fs, VfsQuery(select='select(.kind == "section") | [.path, .slug]')
    )
    assert sections.items == (["setext.md/# Line 1 Line 2", "line-1-line-2"],)
    assert not query_vfs(fs, VfsQuery(view=ContentView.BROKEN_LINKS)).items


@pytest.mark.parametrize(
    ("slurp", "select", "expected"),
    [
        (True, ".[0].links | length", (1,)),
        (True, ".[].links | length", (1,)),
        (True, ".[].content", ("[Second](dup.md#notes-1)\n",)),
        (False, ". as $x | $x.links | length", (1,)),
        (False, ". as {$body} | $body", ("[Second](dup.md#notes-1)\n",)),
        (False, ". as {links: $l} | $l | length", (1,)),
        (True, ". as $arr | $arr[0].links | length", (1,)),
        (True, ". as $arr | $arr[].links | length", (1,)),
        (False, 'select(.kind == "document") as $x | $x.links | length', (1,)),
        (False, '(. | select(.kind == "document")) as $x | $x.links | length', (1,)),
    ],
    ids=[
        "slurp-index-links",
        "slurp-iter-links",
        "slurp-iter-content",
        "var-bind-links",
        "as-shorthand-body",
        "as-named-links",
        "slurp-var-index-links",
        "slurp-var-iter-links",
        "select-var-links",
        "pipe-select-var-links",
    ],
)
def test_ast_auto_loading_for_slurp_and_bound_vars(
    slurp: bool, select: str, expected: tuple[object, ...]
) -> None:
    """--slurp array indexing and `as $x` trigger AST auto-loading."""
    base = Snapshot(
        {
            Path("ref.md"): b"[Second](dup.md#notes-1)\n",
            Path("dup.md"): b"# Notes\n\n## Notes\n\nA.\n\n## Notes\n\nB.\n",
        }
    )
    result = query_vfs(
        FileSystem(base).workspace,
        VfsQuery(
            heading_depth=0,
            slurp=slurp,
            select=select,
        ),
        roots=(VfsPath.parse("ref.md"),),
    )
    assert result.items == expected


def test_query_leaf_match_suggestion_and_empty_slurp() -> None:
    """Missing nested headings suggest close leaf matches; empty slurp returns one empty list."""
    guide_text = b"# Guide\n\n## Install\n\nSteps.\n\n[Asset](asset.bin)\n"
    fs = FileSystem(
        Snapshot(
            {
                Path("docs/guide.md"): guide_text,
                Path("docs/asset.bin"): b"\x00\x01",
            }
        )
    ).workspace
    with raises_conflict(Reason.MISSING) as leaf_err:
        query_vfs(
            fs, VfsQuery(), roots=(VfsPath.parse("docs/guide.md/# Other/## Instal"),)
        )
    assert "Install" in str(leaf_err.value)

    with raises_conflict(Reason.MISSING):
        query_vfs(fs, VfsQuery(), roots=(VfsPath.parse("zzzzzz_nothing_here"),))

    empty_slurp = query_vfs(
        fs,
        VfsQuery(
            slurp=True,
            select='[.[] | select(.name == "nope")]',
        ),
        roots=(VfsPath.parse("docs/guide.md"),),
    )
    assert empty_slurp.items == ([],)

    res = query_vfs(
        fs,
        VfsQuery(
            view=ContentView.LINKS,
        ),
        roots=(VfsPath.parse("docs"),),
    )
    assert any(
        isinstance(item, dict)
        and cast(dict[str, object], item).get("target") == "asset.bin"
        for item in res.items
    )
    assert res.meta is None


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        (
            "{p: .path, c: .content}",
            (
                {
                    "p": "docs/guide.md",
                    "c": "# Guide\n\n## Install\n\nSteps.\n\n[Asset](asset.bin)\n",
                },
            ),
        ),
        (".path, .body", ("docs/guide.md", "")),
        (
            ".resolved_links[]",
            (
                {
                    "source": "docs/guide.md",
                    "document": "docs/guide.md",
                    "target": "asset.bin",
                    "resolved": "docs/asset.bin",
                    "fragment": None,
                    "kind": "link",
                    "status": "ok",
                    "line": 7,
                },
            ),
        ),
    ],
    ids=["object-content", "comma-body", "links-iterator"],
)
def test_ast_auto_loading_object_comma_and_iterator_selects(
    expr: str, expected: tuple[object, ...]
) -> None:
    """AST auto-loading populates .content, .body, and .links[] for composite jq selects."""
    fs = FileSystem(
        Snapshot(
            {
                Path(
                    "docs/guide.md"
                ): b"# Guide\n\n## Install\n\nSteps.\n\n[Asset](asset.bin)\n",
                Path("docs/asset.bin"): b"\x00\x01",
            }
        )
    ).workspace
    result = query_vfs(
        fs,
        VfsQuery(heading_depth=0, select=expr),
        roots=(VfsPath.parse("docs/guide.md"),),
    )
    assert result.items == expected
