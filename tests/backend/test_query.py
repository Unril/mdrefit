"""Tests for the unified read-only VFS and link query layer."""

import json
import os
from pathlib import Path
from typing import cast

import pytest

from mdrefit.domain.link_checks import LinkStatus
from mdrefit.domain.links import LinkKind
from mdrefit.domain.paths import VfsEntryKind, VfsPath
from mdrefit.errors import (
    ConflictError,
    InputError,
    InputErrorCode,
    Reason,
    StorageError,
)
from mdrefit.query import (
    QueryTemplate,
    VfsNode,
    VfsQuery,
    query_nodes,
    query_vfs,
    walk_vfs,
)
from mdrefit.storage.filesystem import FileSystem, Snapshot

from .test_lazy_reader import CountingReader


def _workspace_snapshot() -> Snapshot:
    return Snapshot(
        {
            Path(".gitignore"): b"ignored.md\ndrafts/\n",
            Path("docs/guide.md"): (
                b"---\n"
                b"title: Guide\n"
                b"status: draft\n"
                b"updated: 2026-12-01\n"
                b"---\n\n"
                b"# Guide\n\n"
                b"Preamble note.\n\n"
                b"## Setup\n\n"
                b"Install with uv.\n\n"
                b"### Notes\n\n"
                b"First notes.\n\n"
                b"### Notes\n\n"
                b"Second notes with marker-needle.\n"
            ),
            Path("docs/toml.md"): (
                b"+++\n"
                b'title = "Toml Doc"\n'
                b"date = 2026-12-02\n"
                b"+++\n\n"
                b"# Toml\n\n"
                b"See [Guide](guide.md#setup) and ![Logo](../assets/logo.png).\n"
                b"[Missing](missing.md) [BadFrag](guide.md#nope) [Ext](https://example.com) "
                b"[Out](../../outside.md).\n"
                b"[Ref][r]\n\n"
                b'[r]: <guide.md> "Title"\n'
            ),
            Path("docs/sub/nested.md"): b"# Nested\n\nNested body.\n",
            Path("docs/ignored.md"): b"# Ignored\n\nHidden.\n",
            Path("docs/drafts/secret.md"): b"# Secret\n\nHidden dir.\n",
            Path("assets/logo.png"): b"\x89PNG\xff",
        },
        frozenset(
            {Path("docs"), Path("docs/sub"), Path("docs/drafts"), Path("assets")}
        ),
    )


def test_walk_vfs_heading_depth_zero_reads_zero_files() -> None:
    """heading_depth=0 without content/links/frontmatter/line_spans opens zero files."""
    reader = CountingReader(_workspace_snapshot())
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


def test_walk_vfs_depth_combinations_occurrences_slugs_and_opaque_files() -> None:
    """max_depth, heading_depth, kinds, duplicate occurrences, slugs, and opaque files work."""
    fs = FileSystem(_workspace_snapshot())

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

    reader = CountingReader(_workspace_snapshot())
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


def test_to_summary_vs_full_to_record_and_omitted_nulls() -> None:
    """Default query emits compact summaries while select='.' returns full non-null records."""
    fs = FileSystem(_workspace_snapshot())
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
    assert "content" not in rec
    assert "body" not in rec
    assert "links" not in rec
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
    "expr",
    [
        'select(.kind == "section" and ((.body // "") | contains("marker-needle"))) | .path',
        'select(.kind == "section" and ((.["content"] // "") | contains("marker-needle"))) | .path',
        'select(has("body") and .kind == "section" and ((.body // "") | contains("marker-needle"))) | .path',
        'select(.kind == "section" and ((getpath(["body"]) // "") | contains("marker-needle"))) | .path',
        'select(.kind == "section" and ((getpath(["content"]) // "") | contains("marker-needle"))) | .path',
    ],
)
def test_query_vfs_auto_content_and_direct_body_avoid_ancestor_false_positives(
    expr: str,
) -> None:
    """Auto-enabling content matches only the section directly owning marker-needle."""
    fs = FileSystem(_workspace_snapshot())
    result = query_vfs(fs, VfsQuery(root=VfsPath.parse("docs/guide.md"), select=expr))
    if "content" in expr:
        assert "docs/guide.md/# Guide/## Setup/### Notes[2]" in result.items
    else:
        assert result.items == ("docs/guide.md/# Guide/## Setup/### Notes[2]",)


def test_query_vfs_ast_auto_load_precision() -> None:
    """AST inspection avoids .body false positives and loads .frontmatter/.line at heading_depth=0."""
    fs = FileSystem(_workspace_snapshot())

    # .body_start, .frontmatter.body, and string literal "body" must NOT trigger .body loading.
    no_body = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs/guide.md"),
            heading_depth=0,
            select='{bs: .body_start, fb: .frontmatter.body, tag: "body", body_key: (keys | index("body"))}',
        ),
    )
    rec = cast(dict[str, object], no_body.items[0])
    assert rec["bs"] == 6
    assert rec["fb"] is None
    assert rec["tag"] == "body"
    assert rec["body_key"] is None

    has_body = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs/guide.md"),
            heading_depth=0,
            select='has("body")',
        ),
    )
    assert has_body.items == (True,)

    # .frontmatter alone at heading_depth=0 extracts frontmatter without opening heading spans.
    fm_only = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs/guide.md"),
            heading_depth=0,
            select='{title: .frontmatter.title, line_key: (keys | index("line"))}',
        ),
    )
    assert fm_only.items == ({"title": "Guide", "line_key": None},)

    # .line triggers line_spans at heading_depth=0.
    lines = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs/guide.md"),
            heading_depth=0,
            select="{line: .line, end_line: .end_line}",
        ),
    )
    assert lines.items == ({"line": 1, "end_line": 21},)


def test_query_vfs_slurp_vars_pagination_no_ignore_exclude_and_errors() -> None:
    """slurp aggregation, jq vars, pagination, no_ignore/exclude, and InputErrors work cleanly."""
    fs = FileSystem(_workspace_snapshot())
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

    with pytest.raises(InputError) as bad_jq:
        query_vfs(fs, VfsQuery(select="select(bad syntax"))
    assert bad_jq.value.code is InputErrorCode.INVALID_QUERY

    with pytest.raises(InputError) as bad_skip:
        query_vfs(fs, VfsQuery(skip=-1))
    assert bad_skip.value.code is InputErrorCode.INVALID_QUERY

    with pytest.raises(InputError) as bad_limit:
        query_vfs(fs, VfsQuery(limit=0))
    assert bad_limit.value.code is InputErrorCode.INVALID_QUERY

    with pytest.raises(InputError) as bad_glob:
        query_vfs(fs, VfsQuery(exclude=("../outside/*.md",)))
    assert bad_glob.value.code is InputErrorCode.INVALID_GLOB


def test_templates_broken_links_links_frontmatter_and_chaining() -> None:
    """All built-in link/frontmatter templates, fixed 8-key ResolvedLink, and chaining work."""
    snap = Snapshot(
        dict(_workspace_snapshot().files) | {Path("docs/bad.md"): b"\xff\xfe"},
        _workspace_snapshot().directories,
    )
    fs = FileSystem(snap)

    broken = query_vfs(
        fs,
        VfsQuery(root=VfsPath.parse("docs"), template=QueryTemplate.BROKEN_LINKS),
    )
    assert broken.meta is not None
    assert broken.meta.scanned == 3
    assert any(str(p) == "docs/ignored.md" for p in broken.meta.excluded)
    assert any("docs/bad.md" in msg for msg in broken.meta.skipped)
    broken_records = cast(list[dict[str, object]], list(broken.items))
    assert broken.meta.total == len(broken_records)
    assert all(len(r) == 8 for r in broken_records)
    statuses = {(r["target"], r["status"]) for r in broken_records}
    assert ("missing.md", LinkStatus.BROKEN_FILE.value) in statuses
    assert ("guide.md#nope", LinkStatus.BROKEN_FRAGMENT.value) in statuses
    missing_rec = next(r for r in broken_records if r["target"] == "missing.md")
    assert "resolved" in missing_rec
    assert missing_rec["resolved"] is None
    bad_frag = next(r for r in broken_records if r["target"] == "guide.md#nope")
    assert bad_frag["fragment"] == "nope"
    # Frontmatter spans 4 lines (+++, title, date, +++), blank line 5, # Toml line 6, links line 8/9.
    assert bad_frag["line"] == 9

    all_links = query_vfs(
        fs,
        VfsQuery(root=VfsPath.parse("docs/toml.md"), template=QueryTemplate.LINKS),
    )
    by_target = {
        str(r["target"]): r
        for r in cast(list[dict[str, object]], list(all_links.items))
    }
    assert by_target["guide.md#setup"]["status"] == LinkStatus.OK.value
    assert by_target["../assets/logo.png"]["kind"] == LinkKind.IMAGE.value
    assert by_target["https://example.com"]["status"] == LinkStatus.EXTERNAL.value
    assert by_target["../../outside.md"]["status"] == LinkStatus.EXTERNAL.value
    assert by_target["../../outside.md"]["resolved"] is None
    assert by_target["guide.md"]["kind"] == LinkKind.DEFINITION.value

    images = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs/toml.md"),
            template=QueryTemplate.LINKS,
            select='select(.kind == "image") | .target',
        ),
    )
    assert images.items == ("../assets/logo.png",)

    # Opaque file root yields empty broken_links with meta.scanned == 0.
    file_broken = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("assets/logo.png"), template=QueryTemplate.BROKEN_LINKS
        ),
    )
    assert file_broken.items == ()
    assert file_broken.meta is not None
    assert file_broken.meta.scanned == 0

    # Frontmatter template extracts YAML/TOML mappings and rejects explicit heading_depth.
    fm = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs"),
            template=QueryTemplate.FRONTMATTER,
            include_meta=True,
        ),
    )
    fm_paths = {str(cast(dict[str, object], item)["path"]) for item in fm.items}
    assert fm_paths == {"docs/guide.md", "docs/toml.md"}

    with pytest.raises(InputError) as bad_hd:
        query_vfs(
            fs,
            VfsQuery(template=QueryTemplate.FRONTMATTER, heading_depth=1),
        )
    assert bad_hd.value.code is InputErrorCode.INVALID_QUERY

    # Without include_meta, unreadable files fail closed with StorageError.
    with pytest.raises(StorageError):
        query_vfs(
            fs,
            VfsQuery(root=VfsPath.parse("docs"), template=QueryTemplate.LINKS),
        )


def test_backlinks_template_and_duplicate_slugs() -> None:
    """backlinks matches doc, file, dir, exact duplicate section slug, and rejects invalid args."""
    snap = Snapshot(
        {
            Path("docs/target.md"): (
                b"# Target\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n"
            ),
            Path("docs/ref.md"): (
                b"# Ref\n\n"
                b"[Doc](target.md) [N1](target.md#notes) [N2](target.md#notes-1) "
                b"[Img](../assets/logo.png) [Self](ref.md)\n"
            ),
            Path("docs/index.md"): b"# Index\n\n[Sub](sub/page.md)\n",
            Path("docs/sub/page.md"): b"# Page\n",
            Path("assets/logo.png"): b"png",
        },
        frozenset({Path("docs"), Path("docs/sub"), Path("assets")}),
    )
    fs = FileSystem(snap)

    doc_back = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs/target.md"), template=QueryTemplate.BACKLINKS
        ),
    )
    assert len(doc_back.items) == 3

    n2_back = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs/target.md/# Target/## Notes[2]"),
            template=QueryTemplate.BACKLINKS,
        ),
    )
    n2_records = cast(list[dict[str, object]], list(n2_back.items))
    assert [(r["document"], r["fragment"]) for r in n2_records] == [
        ("docs/ref.md", "notes-1")
    ]

    dir_back = query_vfs(
        fs,
        VfsQuery(root=VfsPath.parse("docs/sub"), template=QueryTemplate.BACKLINKS),
    )
    dir_records = cast(list[dict[str, object]], list(dir_back.items))
    assert [r["document"] for r in dir_records] == ["docs/index.md"]

    file_back = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("assets/logo.png"), template=QueryTemplate.BACKLINKS
        ),
    )
    assert len(file_back.items) == 1

    # Self-links are included by default and filterable via select.
    self_back = query_vfs(
        fs,
        VfsQuery(root=VfsPath.parse("docs/ref.md"), template=QueryTemplate.BACKLINKS),
    )
    assert len(self_back.items) == 1
    no_self = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs/ref.md"),
            template=QueryTemplate.BACKLINKS,
            select="select(.document != .resolved)",
        ),
    )
    assert no_self.items == ()

    with pytest.raises(InputError) as empty_root:
        query_vfs(fs, VfsQuery(template=QueryTemplate.BACKLINKS))
    assert empty_root.value.code is InputErrorCode.INVALID_QUERY

    with pytest.raises(InputError) as with_depth:
        query_vfs(
            fs,
            VfsQuery(
                root=VfsPath.parse("docs/target.md"),
                template=QueryTemplate.BACKLINKS,
                max_depth=1,
            ),
        )
    assert with_depth.value.code is InputErrorCode.INVALID_QUERY


def test_skipped_referenced_target_and_badge_link() -> None:
    """Unreadable referenced targets classify as SKIPPED; broken badge links classify as BROKEN_FILE."""
    snap = Snapshot(
        {
            Path("bad.md"): b"\xff\xfe",
            Path("sub/page.md"): (
                b"# Page\n\n"
                b"## Setup\n\n"
                b"[BadEnc](../bad.md#sec) [SelfOk](#setup) [SelfBad](#nope) "
                b"[Encoded](my%20doc.md) [Ext](https://example.com)\n"
            ),
            Path("sub/my doc.md"): b"# My Doc\n",
            Path(".hidden.md"): b"# Hidden\n",
            Path("README.md"): b"[![Badge](img.png)](docs/missing.md)\n",
            Path("img.png"): b"png",
        },
        frozenset({Path("sub")}),
    )
    fs = FileSystem(snap)
    broken = query_vfs(
        fs, VfsQuery(root=VfsPath.parse("sub"), template=QueryTemplate.BROKEN_LINKS)
    )
    assert broken.meta is not None
    assert broken.meta.scanned == 2
    assert any("bad.md" in msg for msg in broken.meta.skipped)
    broken_records = cast(list[dict[str, object]], list(broken.items))
    assert [(r["target"], r["status"]) for r in broken_records] == [
        ("#nope", LinkStatus.BROKEN_FRAGMENT.value)
    ]

    all_sub = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("sub"),
            template=QueryTemplate.LINKS,
            include_meta=True,
        ),
    )
    bad_link = next(
        r
        for r in cast(list[dict[str, object]], list(all_sub.items))
        if r["target"] == "../bad.md#sec"
    )
    assert bad_link["status"] == LinkStatus.SKIPPED.value

    nodes = {n.path: n for n in walk_vfs(fs, VfsQuery(heading_depth=0))}
    assert nodes[VfsPath.parse(".hidden.md")].stem == ".hidden"

    readme_broken = query_vfs(
        fs,
        VfsQuery(root=VfsPath.parse("README.md"), template=QueryTemplate.BROKEN_LINKS),
    )
    assert [
        (r["target"], r["status"])
        for r in cast(list[dict[str, object]], list(readme_broken.items))
    ] == [("docs/missing.md", LinkStatus.BROKEN_FILE.value)]


def test_real_disk_symlinks_git_dir_and_explicit_ignored_root(tmp_path: Path) -> None:
    """Symlinks are skipped safely, .git/ is silently excluded, and ignored roots auto-opt-in."""
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text(
        "ignored_dir/\nignored_link.md\n", encoding="utf-8"
    )
    (tmp_path / "ignored_dir").mkdir()
    (tmp_path / "ignored_dir" / "note.md").write_text("# Note\n", encoding="utf-8")
    (tmp_path / "real.md").write_text("# Real\n", encoding="utf-8")
    symlink_supported = True
    try:
        os.symlink(tmp_path / "real.md", tmp_path / "link.md")
        os.symlink(tmp_path / "real.md", tmp_path / "ignored_link.md")
    except OSError:
        symlink_supported = False

    fs = FileSystem(tmp_path)
    root_res = query_vfs(fs, VfsQuery(heading_depth=0, include_meta=True))
    assert root_res.meta is not None
    excluded_strs = {str(p) for p in root_res.meta.excluded}
    assert ".git" not in excluded_strs
    assert "ignored_dir" in excluded_strs
    if symlink_supported:
        assert "ignored_link.md" in excluded_strs
        assert any("link.md" in msg for msg in root_res.meta.skipped)
        assert not any("ignored_link.md" in msg for msg in root_res.meta.skipped)
        sym_root = query_vfs(
            fs, VfsQuery(root=VfsPath.parse("link.md"), include_meta=True)
        )
        assert sym_root.items == ()
        assert sym_root.meta is not None
        assert any("link.md" in msg for msg in sym_root.meta.skipped)

    # Explicitly naming a .gitignore'd directory root auto-opts it in.
    ignored_root = query_vfs(
        fs, VfsQuery(root=VfsPath.parse("ignored_dir"), heading_depth=0)
    )
    ignored_paths = {
        str(cast(dict[str, object], item)["path"]) for item in ignored_root.items
    }
    assert "ignored_dir/note.md" in ignored_paths


def test_query_nodes_and_missing_root_suggestions() -> None:
    """query_nodes returns typed VfsNodes, rejects select/template, and missing roots suggest matches."""
    fs = FileSystem(_workspace_snapshot())
    res = query_nodes(
        fs, VfsQuery(root=VfsPath.parse("docs/guide.md"), heading_depth=1)
    )
    assert all(isinstance(n, VfsNode) for n in res.items)
    assert res.items[0].path == VfsPath.parse("docs/guide.md")

    with pytest.raises(ValueError, match="select or template"):
        query_nodes(fs, VfsQuery(select=".path"))

    with pytest.raises(ValueError, match="select or template"):
        query_nodes(fs, VfsQuery(template=QueryTemplate.LINKS))

    with pytest.raises(ConflictError) as missing:
        query_vfs(fs, VfsQuery(root=VfsPath.parse("docs/guide.md/# Guide/## Setop")))
    assert missing.value.reason is Reason.MISSING
    assert "Setup" in str(missing.value)

    with pytest.raises(ConflictError) as missing_file:
        query_vfs(fs, VfsQuery(root=VfsPath.parse("docs/nonexistent.md")))
    assert missing_file.value.reason is Reason.MISSING


def test_phase9_query_regressions_links_indexed_root_setext_meta_and_ast() -> None:
    """Cover TR-F01, QR-F11, TR-F02, TR-F04, QR-F10, and QR-F12/TR-F10."""
    snap = Snapshot(
        {
            Path("links.md"): (
                b"# Links\n\n[Win](dir\\file.md) [Res](CON) [Esc](../../outside.md)\n"
            ),
            Path("dup.md"): (b"# Top\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n"),
            Path("ref.md"): b"[Second](dup.md#notes-1)\n",
            Path("setext.md"): b"Line 1\nLine 2\n======\n\nBody.\n",
        }
    )
    fs = FileSystem(snap)

    # TR-F01 part 2 & QR-F11: backslash and reserved-name links classify as BROKEN_FILE; escaping stays EXTERNAL.
    link_res = query_vfs(
        fs, VfsQuery(root=VfsPath.parse("links.md"), template=QueryTemplate.LINKS)
    )
    statuses = {
        str(cast(dict[str, object], item)["target"]): str(
            cast(dict[str, object], item)["status"]
        )
        for item in link_res.items
    }
    assert statuses["dir\\file.md"] == LinkStatus.BROKEN_FILE.value
    assert statuses["CON"] == LinkStatus.BROKEN_FILE.value
    assert statuses["../../outside.md"] == LinkStatus.EXTERNAL.value

    # TR-F02: indexed virtual heading root works in query_vfs and backlinks.
    idx_res = query_vfs(fs, VfsQuery(root=VfsPath.parse("dup.md/# Top/## Notes[2]")))
    assert len(idx_res.items) == 1
    assert (
        str(cast(dict[str, object], idx_res.items[0])["path"])
        == "dup.md/# Top/## Notes[2]"
    )
    bl_res = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("dup.md/# Top/## Notes[2]"),
            template=QueryTemplate.BACKLINKS,
            include_meta=True,
        ),
    )
    assert len(bl_res.items) == 1
    assert bl_res.meta is not None
    assert bl_res.meta.scanned == 4

    # TR-F04: multi-line Setext heading queries cleanly without INVALID_PATH.
    setext_res = query_vfs(
        fs, VfsQuery(root=VfsPath.parse("setext.md"), heading_depth=1)
    )
    assert any(
        str(cast(dict[str, object], item)["path"]) == "setext.md/# Line 1 Line 2"
        for item in setext_res.items
    )

    # QR-F10: meta.scanned on SECTION root is not double-counted.
    sec_broken = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("dup.md/# Top"),
            template=QueryTemplate.BROKEN_LINKS,
        ),
    )
    assert sec_broken.meta is not None
    assert sec_broken.meta.scanned == 1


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
    tmp_path: Path, slurp: bool, select: str, expected: tuple[object, ...]
) -> None:
    """QR-F12 / TR-F10: --slurp array indexing and `as $x` trigger AST auto-loading."""
    (tmp_path / "ref.md").write_text("[Second](dup.md#notes-1)\n", encoding="utf-8")
    (tmp_path / "dup.md").write_text(
        "# Notes\n\n## Notes\n\nA.\n\n## Notes\n\nB.\n", encoding="utf-8"
    )
    result = query_vfs(
        FileSystem(tmp_path),
        VfsQuery(
            root=VfsPath.parse("ref.md"),
            heading_depth=0,
            slurp=slurp,
            select=select,
        ),
    )
    assert result.items == expected


def test_section_root_broken_links_does_not_leak_sibling_skipped(
    tmp_path: Path,
) -> None:
    """F11: Querying broken_links on one section ignores unreadable targets linked by siblings."""
    (tmp_path / "doc.md").write_text(
        "# Doc\n\n## Good\n\n[Ok](target.md)\n\n## Sibling\n\n[Bad](bad.md#sec)\n",
        encoding="utf-8",
    )
    (tmp_path / "target.md").write_text("# Target\n", encoding="utf-8")
    (tmp_path / "bad.md").write_bytes(b"\xff\xfe")
    res = query_vfs(
        FileSystem(tmp_path),
        VfsQuery(
            root=VfsPath.parse("doc.md/# Doc/## Good"),
            template=QueryTemplate.BROKEN_LINKS,
        ),
    )
    assert res.items == ()
    assert res.meta is not None
    assert res.meta.skipped == ()


def test_query_missing_root_suggestions_slurp_empty_invalid_jq_and_skipped(
    tmp_path: Path,
) -> None:
    """Cover leaf-match missing suggestions, empty slurp, bad jq syntax, and skipped files."""
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text(
        "# Guide\n\n## Install\n\nSteps.\n\n[Asset](asset.bin)\n",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "asset.bin").write_bytes(b"\x00\x01")
    (tmp_path / "docs" / "bad.md").write_bytes(b"\xff\xfe")
    fs = FileSystem(tmp_path)

    # Missing nested heading whose leaf closely matches an existing heading suggests it.
    with pytest.raises(ConflictError) as leaf_err:
        query_vfs(fs, VfsQuery(root=VfsPath.parse("docs/guide.md/# Other/## Instal")))
    assert leaf_err.value.reason is Reason.MISSING
    assert "Install" in str(leaf_err.value)

    # Completely unrelated missing root raises MISSING cleanly.
    with pytest.raises(ConflictError) as none_err:
        query_vfs(fs, VfsQuery(root=VfsPath.parse("zzzzzz_nothing_here")))
    assert none_err.value.reason is Reason.MISSING

    # Slurp over zero matching records returns a single empty list item.
    empty_slurp = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs/guide.md"),
            slurp=True,
            select='[.[] | select(.name == "nope")]',
        ),
    )
    assert empty_slurp.items == ([],)

    # Invalid jq expression raises INVALID_QUERY.
    with pytest.raises(InputError) as jq_err:
        query_vfs(fs, VfsQuery(root=VfsPath.parse("docs"), select="select(("))
    assert jq_err.value.code is InputErrorCode.INVALID_QUERY

    # Links to non-document opaque files resolve cleanly, and unreadable bad.md is skipped.
    res = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("docs"),
            template=QueryTemplate.LINKS,
            include_meta=True,
        ),
    )
    from typing import cast

    assert any(
        isinstance(item, dict)
        and cast(dict[str, object], item).get("target") == "asset.bin"
        for item in res.items
    )
    assert res.meta is not None
    assert any(entry.startswith("docs/bad.md:") for entry in res.meta.skipped)

    # AST auto-loading covers object/comma/iterator select expressions.
    for expr in ("{p: .path, c: .content}", ".path, .body", ".links[]"):
        r = query_vfs(
            fs,
            VfsQuery(root=VfsPath.parse("docs/guide.md"), heading_depth=0, select=expr),
        )
        assert r.items
