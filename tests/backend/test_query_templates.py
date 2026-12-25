"""Tests for QueryTemplate presets: broken_links, links, backlinks, and frontmatter."""

from pathlib import Path
from typing import cast

from mdrefit.domain.link_checks import LinkStatus
from mdrefit.domain.links import LinkKind
from mdrefit.domain.paths import VfsPath
from mdrefit.errors import InputErrorCode, StorageErrorCode
from mdrefit.query import QueryTemplate, VfsQuery, query_vfs, walk_vfs
from mdrefit.storage.filesystem import FileSystem, Snapshot
from tests.assertions import raises_input, raises_storage


def _backlinks_snapshot() -> Snapshot:
    return Snapshot(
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


def test_broken_links_template_reports_meta_and_fixed_eight_key_records(
    query_snapshot: Snapshot,
) -> None:
    """broken_links reports meta.scanned/excluded/skipped and fixed 8-key ResolvedLink dicts."""
    snap = Snapshot(
        dict(query_snapshot.files) | {Path("docs/bad.md"): b"\xff\xfe"},
        query_snapshot.directories,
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
    assert bad_frag["line"] == 9

    file_broken = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("assets/logo.png"), template=QueryTemplate.BROKEN_LINKS
        ),
    )
    assert file_broken.items == ()
    assert file_broken.meta is not None
    assert file_broken.meta.scanned == 0


def test_links_template_chaining_and_unreadable_file_failure(
    query_snapshot: Snapshot,
) -> None:
    """links classifies targets accurately, chains with select, and fails closed without include_meta."""
    snap = Snapshot(
        dict(query_snapshot.files) | {Path("docs/bad.md"): b"\xff\xfe"},
        query_snapshot.directories,
    )
    fs = FileSystem(snap)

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

    with raises_storage(StorageErrorCode.DECODE_ERROR):
        query_vfs(
            fs,
            VfsQuery(root=VfsPath.parse("docs"), template=QueryTemplate.LINKS),
        )


def test_frontmatter_template_and_heading_depth_guard(
    query_snapshot: Snapshot,
) -> None:
    """frontmatter extracts YAML/TOML mappings and rejects explicit heading_depth."""
    fs = FileSystem(query_snapshot)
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

    with raises_input(InputErrorCode.INVALID_QUERY):
        query_vfs(
            fs,
            VfsQuery(template=QueryTemplate.FRONTMATTER, heading_depth=1),
        )


def test_backlinks_targets_and_duplicate_slugs() -> None:
    """backlinks matches document, file, directory, and exact duplicate section slugs."""
    fs = FileSystem(_backlinks_snapshot())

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


def test_backlinks_self_filter_and_invalid_args() -> None:
    """backlinks includes self-links by default and rejects missing root or max_depth."""
    fs = FileSystem(_backlinks_snapshot())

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

    with raises_input(InputErrorCode.INVALID_QUERY):
        query_vfs(fs, VfsQuery(template=QueryTemplate.BACKLINKS))

    with raises_input(InputErrorCode.INVALID_QUERY):
        query_vfs(
            fs,
            VfsQuery(
                root=VfsPath.parse("docs/target.md"),
                template=QueryTemplate.BACKLINKS,
                max_depth=1,
            ),
        )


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


def test_backslash_reserved_links_and_indexed_heading_root() -> None:
    """Backslash and reserved links are BROKEN_FILE, escaping is EXTERNAL, and indexed roots scan once."""
    snap = Snapshot(
        {
            Path("links.md"): (
                b"# Links\n\n[Win](dir\\file.md) [Res](CON) [Esc](../../outside.md)\n"
            ),
            Path("dup.md"): (b"# Top\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n"),
            Path("ref.md"): b"[Second](dup.md#notes-1)\n",
        }
    )
    fs = FileSystem(snap)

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
    assert bl_res.meta.scanned == 3

    sec_broken = query_vfs(
        fs,
        VfsQuery(
            root=VfsPath.parse("dup.md/# Top"),
            template=QueryTemplate.BROKEN_LINKS,
        ),
    )
    assert sec_broken.meta is not None
    assert sec_broken.meta.scanned == 1


def test_section_root_broken_links_does_not_leak_sibling_skipped() -> None:
    """Querying broken_links on one section ignores unreadable targets linked by siblings."""
    base = Snapshot(
        {
            Path(
                "doc.md"
            ): b"# Doc\n\n## Good\n\n[Ok](target.md)\n\n## Sibling\n\n[Bad](bad.md#sec)\n",
            Path("target.md"): b"# Target\n",
            Path("bad.md"): b"\xff\xfe",
        }
    )
    res = query_vfs(
        FileSystem(base),
        VfsQuery(
            root=VfsPath.parse("doc.md/# Doc/## Good"),
            template=QueryTemplate.BROKEN_LINKS,
        ),
    )
    assert res.items == ()
    assert res.meta is not None
    assert res.meta.skipped == ()


def test_malformed_and_virtual_links_classified_without_crashing() -> None:
    """R01: malformed/virtual link targets are reported cleanly in query_vfs and plan()."""
    from mdrefit.domain.intents import Move
    from mdrefit.domain.paths import VfsDestination
    from mdrefit.engine import plan

    base = Snapshot(
        {
            Path("doc.md"): (
                b"# Doc\n\n"
                b"[Drive](./C:foo.md) "
                b"[Ctrl](a%0Ab.md) "
                b"[Win](dir\\file.md) "
                b"[Esc](foo\\\\bar.md) "
                b"[Missing](missing/%23%20Heading) "
                b"[Frag](missing/%23%20Heading#frag) "
                b"[Fm](doc.md/@frontmatter.yaml)\n"
            ),
            Path("other.md"): b"# Other\n",
        }
    )
    fs = FileSystem(base)
    links = query_vfs(
        fs, VfsQuery(root=VfsPath.parse("doc.md"), template=QueryTemplate.LINKS)
    )
    statuses = {
        str(cast(dict[str, object], item)["target"]): str(
            cast(dict[str, object], item)["status"]
        )
        for item in links.items
    }
    assert statuses["dir\\file.md"] == LinkStatus.BROKEN_FILE.value
    assert statuses["./C:foo.md"] == LinkStatus.EXTERNAL.value
    assert statuses["a%0Ab.md"] == LinkStatus.EXTERNAL.value
    assert statuses["foo\\\\bar.md"] == LinkStatus.BROKEN_FILE.value
    assert statuses["missing/%23%20Heading"] == LinkStatus.BROKEN_FILE.value
    assert statuses["missing/%23%20Heading#frag"] == LinkStatus.BROKEN_FILE.value
    assert statuses["doc.md/@frontmatter.yaml"] == LinkStatus.BROKEN_FILE.value

    tx, cand = plan(
        base,
        (
            Move(
                source=VfsPath.parse("doc.md"),
                destination=VfsDestination(VfsPath.parse("moved.md")),
            ),
        ),
        repair_links=True,
    )
    assert tx is not None
    assert cand is not None
