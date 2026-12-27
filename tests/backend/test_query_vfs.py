"""Tests for walk_vfs, AST auto-loading, pagination, filtering, and query_nodes."""

import json
import os
from pathlib import Path
from typing import cast

import pytest

from mdrefit.domain.paths import VfsEntryKind, VfsPath
from mdrefit.errors import InputErrorCode, Reason
from mdrefit.query import (
    QueryTemplate,
    VfsNode,
    VfsQuery,
    query_nodes,
    query_vfs,
    walk_vfs,
)
from mdrefit.storage.filesystem import FileSystem, Snapshot
from tests.assertions import raises_conflict, raises_input

from .support import CountingReader


def test_walk_vfs_heading_depth_zero_reads_zero_files(
    query_snapshot: Snapshot,
) -> None:
    """heading_depth=0 without content/links/frontmatter/line_spans opens zero files."""
    reader = CountingReader(query_snapshot)
    nodes = list(
        walk_vfs(reader, VfsQuery(root=VfsPath.parse("docs"), heading_depth=0))
    )
    assert reader.read == []
    paths = [str(node.path) for node in nodes]
    assert "docs" in paths
    assert "docs/guide.md" in paths
    assert "docs/sub/nested.md" in paths
    assert "docs/ignored.md" not in paths
    assert "docs/drafts/secret.md" not in paths
    doc_node = next(n for n in nodes if str(n.path) == "docs/guide.md")
    assert doc_node.frontmatter is None
    assert doc_node.line is None
    assert doc_node.content is None
    assert doc_node.suffix == ".md"
    assert doc_node.size is not None
    assert doc_node.size > 0


def test_walk_vfs_depth_combinations_occurrences_slugs_and_opaque_files(
    query_snapshot: Snapshot,
) -> None:
    """max_depth, heading_depth, kinds, duplicate occurrences, slugs, and opaque files work."""
    fs = FileSystem(query_snapshot)

    direct_top = list(
        walk_vfs(
            fs,
            VfsQuery(root=VfsPath.parse("docs"), max_depth=1, heading_depth=1),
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
            VfsQuery(root=VfsPath.parse("docs"), max_depth=1, heading_depth=None),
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
    assert note1.slug == "notes"
    assert note2.occurrence == 2
    assert note2.slug == "notes-1"
    assert note2.level == 3

    overview = list(
        walk_vfs(
            fs,
            VfsQuery(root=VfsPath.parse("docs"), heading_depth=2),
            kinds=frozenset({VfsEntryKind.SECTION}),
        )
    )
    assert all(n.kind is VfsEntryKind.SECTION for n in overview)
    assert any(str(n.path) == "docs/sub/nested.md/# Nested" for n in overview)
    assert not any(
        str(n.path) == "docs/guide.md/# Guide/## Setup/### Notes[1]" for n in overview
    )

    reader = CountingReader(query_snapshot)
    assets = list(
        walk_vfs(reader, VfsQuery(root=VfsPath.parse("assets")), content=True)
    )
    assert reader.read == []
    logo = next(n for n in assets if str(n.path) == "assets/logo.png")
    assert logo.kind is VfsEntryKind.FILE
    assert logo.suffix == ".png"
    assert logo.size == 5
    assert logo.content is None
    assert logo.body is None
    assert logo.line is None
    assert logo.body_start is None
    assert logo.body_end is None
    assert logo.links is None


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
    fs = FileSystem(snap)
    by_path = {
        str(n.path): n for n in walk_vfs(fs, VfsQuery(root=VfsPath.parse("doc.md")))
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
        for n in walk_vfs(fs, VfsQuery(root=VfsPath.parse("empty_fm.md")))
    }
    efm = empty_fm_nodes["empty_fm.md/@frontmatter.yaml"]
    assert (efm.body_start, efm.body_end) == (None, None)
    txt = next(walk_vfs(fs, VfsQuery(root=VfsPath.parse("plain.txt"))))
    assert (txt.body_start, txt.body_end) == (None, None)


def test_to_summary_vs_full_to_record_and_omitted_nulls(
    query_snapshot: Snapshot,
) -> None:
    """Default query emits compact summaries while select='.' returns full non-null records."""
    fs = FileSystem(query_snapshot)
    default_dir = query_vfs(
        fs, VfsQuery(root=VfsPath.parse("docs"), max_depth=1, heading_depth=0)
    )
    assert default_dir.meta is None
    by_path = {
        str(cast(dict[str, object], item)["path"]): cast(dict[str, object], item)
        for item in default_dir.items
    }
    assert set(by_path["docs"].keys()) == {"path", "kind"}
    assert set(by_path["docs/guide.md"].keys()) == {"path", "kind", "size"}

    opened = query_vfs(
        fs, VfsQuery(root=VfsPath.parse("docs/guide.md"), heading_depth=1)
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
        fs, VfsQuery(root=VfsPath.parse("docs/guide.md"), heading_depth=0, select=".")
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

    nodes = list(walk_vfs(fs, VfsQuery(root=VfsPath.parse("docs/guide.md"))))
    assert isinstance(nodes[0], VfsNode)
    decoded = json.loads(json.dumps(nodes[0].to_record()))
    assert decoded["frontmatter"] == {
        "title": "Guide",
        "status": "draft",
        "updated": "2026-12-01",
    }

    toml_node = next(walk_vfs(fs, VfsQuery(root=VfsPath.parse("docs/toml.md"))))
    toml_record = json.loads(json.dumps(toml_node.to_record()))
    assert toml_record["frontmatter"] == {"title": "Toml Doc", "date": "2026-12-02"}

    subtree = list(
        walk_vfs(
            fs,
            VfsQuery(
                root=VfsPath.parse("docs/guide.md/# Guide/## Setup"),
                heading_depth=1,
            ),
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
    fs = FileSystem(query_snapshot)
    result = query_vfs(fs, VfsQuery(root=VfsPath.parse("docs/guide.md"), select=expr))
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
    fs = FileSystem(Snapshot({Path("guide.md"): source.encode()}))
    result = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("guide.md"),
            heading_depth=0,
            select=expression,
            vars={"field": "content"},
        ),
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
        FileSystem(Snapshot({Path("guide.md"): source.encode()})),
        VfsQuery(
            heading_depth=0,
            root=VfsPath.parse("guide.md"),
            slurp=slurp,
            select=expression,
        ),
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
        reader,
        VfsQuery(
            root=VfsPath.parse("docs"),
            heading_depth=0,
            select=expression,
            vars={"field": "path"},
            slurp=slurp,
        ),
    )
    assert result.items
    assert reader.read == []


def test_query_vfs_ast_auto_load_precision(query_snapshot: Snapshot) -> None:
    """AST inspection avoids .body/.links false positives and auto-loads on keys/has/frontmatter/line."""
    no_body_reader = CountingReader(query_snapshot)
    no_body = query_vfs(
        no_body_reader,
        VfsQuery(
            root=VfsPath.parse("docs/guide.md"),
            heading_depth=0,
            select='{bs: .body_start, fb: .frontmatter.body, tag: "body"}',
        ),
    )
    assert no_body.items == ({"bs": 6, "fb": None, "tag": "body"},)
    assert no_body_reader.read == [Path("docs/guide.md")]

    fs = FileSystem(query_snapshot)
    has_body = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs/guide.md"),
            heading_depth=0,
            select='has("body")',
        ),
    )
    assert has_body.items == (True,)

    # R05: whole-record introspection builtins (`keys`, etc.) auto-load lazy fields.
    keys_res = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs/guide.md"),
            heading_depth=0,
            select='{body_key: (keys | index("body")), line_key: (keys | index("line"))}',
        ),
    )
    keys_rec = cast(dict[str, object], keys_res.items[0])
    assert isinstance(keys_rec["body_key"], int)
    assert isinstance(keys_rec["line_key"], int)

    fm_reader = CountingReader(query_snapshot)
    fm_only = query_vfs(
        fm_reader,
        VfsQuery(
            root=VfsPath.parse("docs/guide.md"),
            heading_depth=0,
            select="{title: .frontmatter.title}",
        ),
    )
    assert fm_only.items == ({"title": "Guide"},)
    assert fm_reader.read == [Path("docs/guide.md")]

    lines = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs/guide.md"),
            heading_depth=0,
            select="{line: .line, end_line: .end_line}",
        ),
    )
    assert lines.items == ({"line": 1, "end_line": 21},)


def test_query_vfs_slurp_and_vars(query_snapshot: Snapshot) -> None:
    """slurp aggregates records and vars bind cleanly inside jq expressions."""
    fs = FileSystem(query_snapshot)
    by_doc = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs"),
            slurp=True,
            include_meta=True,
            select='map(select(.kind == "section")) | group_by(.document) | map({doc: .[0].document, count: length})',
        ),
    )
    assert len(by_doc.items) == 1
    assert isinstance(by_doc.items[0], list)
    grouped = cast(list[object], by_doc.items[0])
    assert any(entry == {"doc": "docs/guide.md", "count": 4} for entry in grouped)
    assert by_doc.meta is not None
    assert by_doc.meta.total == 1

    with_vars = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs"),
            heading_depth=1,
            select='select(.kind == "document" and .frontmatter.status == $status) | .path',
            vars={"status": "draft"},
        ),
    )
    assert with_vars.items == ("docs/guide.md",)


def test_query_vfs_pagination_no_ignore_and_exclude(query_snapshot: Snapshot) -> None:
    """Pagination slices lazily and no_ignore/exclude filter paths accurately."""
    fs = FileSystem(query_snapshot)
    unpaged = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs"),
            heading_depth=0,
            select='select(.kind == "document") | .path',
        ),
    )
    paged = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs"),
            heading_depth=0,
            skip=1,
            limit=1,
            select='select(.kind == "document") | .path',
        ),
    )
    assert paged.items == (unpaged.items[1],)
    assert paged.truncated is True
    assert paged.next_skip == 2

    shown = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs"),
            heading_depth=0,
            no_ignore=True,
            exclude=("docs/drafts/**",),
            select=".path",
        ),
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
        query_vfs(FileSystem(query_snapshot), query)


def test_real_disk_git_dir_and_explicit_ignored_root(tmp_path: Path) -> None:
    """.git/ is silently excluded and explicitly named ignored roots auto-opt-in."""
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("ignored_dir/\n", encoding="utf-8")
    (tmp_path / "ignored_dir").mkdir()
    (tmp_path / "ignored_dir" / "note.md").write_text("# Note\n", encoding="utf-8")
    (tmp_path / "real.md").write_text("# Real\n", encoding="utf-8")

    fs = FileSystem(tmp_path)
    root_res = query_vfs(fs, VfsQuery(heading_depth=0, include_meta=True))
    assert root_res.meta is not None
    excluded_strs = {str(p) for p in root_res.meta.excluded}
    assert ".git" not in excluded_strs
    assert "ignored_dir" in excluded_strs

    ignored_root = query_vfs(
        fs, VfsQuery(root=VfsPath.parse("ignored_dir"), heading_depth=0)
    )
    ignored_paths = {
        str(cast(dict[str, object], item)["path"]) for item in ignored_root.items
    }
    assert "ignored_dir/note.md" in ignored_paths


def test_real_disk_symlinks_skipped_safely(tmp_path: Path) -> None:
    """Symlinks are skipped safely with meta.skipped; ignored symlinks stay silently excluded."""
    (tmp_path / ".gitignore").write_text("ignored_link.md\n", encoding="utf-8")
    (tmp_path / "real.md").write_text("# Real\n", encoding="utf-8")
    try:
        os.symlink(tmp_path / "real.md", tmp_path / "link.md")
        os.symlink(tmp_path / "real.md", tmp_path / "ignored_link.md")
    except OSError as exc:
        pytest.skip(f"symlinks unsupported on this host: {exc}")

    fs = FileSystem(tmp_path)
    root_res = query_vfs(fs, VfsQuery(heading_depth=0, include_meta=True))
    assert root_res.meta is not None
    excluded_strs = {str(p) for p in root_res.meta.excluded}
    assert "ignored_link.md" in excluded_strs
    assert any("link.md" in msg for msg in root_res.meta.skipped)
    assert not any("ignored_link.md" in msg for msg in root_res.meta.skipped)

    sym_root = query_vfs(fs, VfsQuery(root=VfsPath.parse("link.md"), include_meta=True))
    assert sym_root.items == ()
    assert sym_root.meta is not None
    assert any("link.md" in msg for msg in sym_root.meta.skipped)


def test_query_nodes_and_missing_root_suggestions(query_snapshot: Snapshot) -> None:
    """query_nodes returns typed VfsNodes, rejects select/template, and missing roots suggest matches."""
    fs = FileSystem(query_snapshot)
    res = query_nodes(
        fs, VfsQuery(root=VfsPath.parse("docs/guide.md"), heading_depth=1)
    )
    assert all(isinstance(n, VfsNode) for n in res.items)
    assert res.items[0].path == VfsPath.parse("docs/guide.md")

    with pytest.raises(ValueError, match="select or template"):
        query_nodes(fs, VfsQuery(select=".path"))

    with pytest.raises(ValueError, match="select or template"):
        query_nodes(fs, VfsQuery(template=QueryTemplate.LINKS))

    with raises_conflict(Reason.MISSING) as missing:
        query_vfs(fs, VfsQuery(root=VfsPath.parse("docs/guide.md/# Guide/## Setop")))
    assert "Setup" in str(missing.value)

    with raises_conflict(Reason.MISSING):
        query_vfs(fs, VfsQuery(root=VfsPath.parse("docs/nonexistent.md")))


def test_multiline_setext_heading_queries_cleanly() -> None:
    """Multi-line Setext headings query cleanly without INVALID_PATH."""
    fs = FileSystem(Snapshot({Path("setext.md"): b"Line 1\nLine 2\n======\n\nBody.\n"}))
    setext_res = query_vfs(
        fs, VfsQuery(root=VfsPath.parse("setext.md"), heading_depth=1)
    )
    assert any(
        str(cast(dict[str, object], item)["path"]) == "setext.md/# Line 1 Line 2"
        for item in setext_res.items
    )


@pytest.mark.parametrize(
    ("slurp", "select", "expected"),
    [
        (True, ".[0].links | length", (1,)),
        (True, ".[].links | length", (1,)),
        (True, ".[].content", ("[Second](dup.md#notes-1)\n",)),
        (False, ". as $x | $x.links | length", (1,)),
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
        FileSystem(base),
        VfsQuery(
            root=VfsPath.parse("ref.md"),
            heading_depth=0,
            slurp=slurp,
            select=select,
        ),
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
                Path("docs/bad.md"): b"\xff\xfe",
            }
        )
    )
    with raises_conflict(Reason.MISSING) as leaf_err:
        query_vfs(fs, VfsQuery(root=VfsPath.parse("docs/guide.md/# Other/## Instal")))
    assert "Install" in str(leaf_err.value)

    with raises_conflict(Reason.MISSING):
        query_vfs(fs, VfsQuery(root=VfsPath.parse("zzzzzz_nothing_here")))

    empty_slurp = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs/guide.md"),
            slurp=True,
            select='[.[] | select(.name == "nope")]',
        ),
    )
    assert empty_slurp.items == ([],)

    res = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs"),
            template=QueryTemplate.LINKS,
            include_meta=True,
        ),
    )
    assert any(
        isinstance(item, dict)
        and cast(dict[str, object], item).get("target") == "asset.bin"
        for item in res.items
    )
    assert res.meta is not None
    assert any(entry.startswith("docs/bad.md:") for entry in res.meta.skipped)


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
            ".links[]",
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
    )
    result = query_vfs(
        fs,
        VfsQuery(root=VfsPath.parse("docs/guide.md"), heading_depth=0, select=expr),
    )
    assert result.items == expected
