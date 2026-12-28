"""Exercise broken links, links, backlinks and frontmatter views."""

from pathlib import Path
from typing import cast

import pytest

from mdrefit.common import ContentView
from mdrefit.domain.links import LinkKind
from mdrefit.domain.paths import VfsPath
from mdrefit.errors import InputErrorCode, StorageErrorCode
from mdrefit.query import LinkStatus, VfsQuery, query_vfs, walk_vfs
from mdrefit.storage.filesystem import FileSystem, Snapshot, Workspace
from tests.assertions import raises_input, raises_storage

from .support import CountingReader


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


@pytest.fixture
def unreadable_fs(query_snapshot: Snapshot) -> Workspace:
    return FileSystem(
        Snapshot(
            dict(query_snapshot.files) | {Path("docs/bad.md"): b"\xff\xfe"},
            query_snapshot.directories,
        )
    ).workspace


def _link_statuses(fs: Workspace, path: str) -> dict[str, str]:
    links = query_vfs(
        fs, VfsQuery(view=ContentView.LINKS), roots=(VfsPath.parse(path),)
    )
    records = cast(tuple[dict[str, object], ...], links.items)
    return {str(record["target"]): str(record["status"]) for record in records}


def test_broken_links_view_reports_meta_and_fixed_eight_key_records(
    unreadable_fs: Workspace,
) -> None:
    """broken_links reports meta.scanned/excluded/skipped and fixed 8-key ResolvedLink dicts."""
    fs = unreadable_fs

    broken = query_vfs(
        fs,
        VfsQuery(view=ContentView.BROKEN_LINKS),
        roots=(VfsPath.parse("docs"),),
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
        VfsQuery(view=ContentView.BROKEN_LINKS),
        roots=(VfsPath.parse("assets/logo.png"),),
    )
    assert file_broken.items == ()
    assert file_broken.meta is not None
    assert file_broken.meta.scanned == 0


def test_backward_fragment_uses_the_already_scanned_headings() -> None:
    reader = CountingReader(
        Snapshot(
            {
                Path("a.md"): b"# *A*\n[other](b.md)",
                Path("b.md"): b"[back](a.md#a)",
            }
        )
    )
    links = query_vfs(
        reader.workspace, VfsQuery(view=ContentView.LINKS, select=".status")
    )
    assert links.items == ("ok", "ok")
    assert reader.read == [Path("a.md"), Path("b.md")]


def test_broken_link_pages_include_full_audit_metadata() -> None:
    fs = FileSystem(
        Snapshot(
            {
                Path(
                    "a.md"
                ): b"[one](a.txt) [two](b.txt) [three](c.txt) [late](z.md#bad)\n",
                Path("z.md"): b"\xff",
            }
        )
    ).workspace
    links = query_vfs(fs, VfsQuery(view=ContentView.LINKS, limit=1, select=".target"))
    assert links.items == ("a.txt",)
    assert links.next_skip == 1
    assert links.meta is None

    audit = query_vfs(
        fs,
        VfsQuery(view=ContentView.BROKEN_LINKS, limit=1, skip=1, select=".target"),
    )
    assert audit.items == ("b.txt",)
    assert audit.next_skip == 2
    assert audit.meta is not None
    assert audit.meta.total == 3
    assert len(audit.meta.skipped) == 1
    assert audit.meta.skipped[0].startswith("z.md:")


def test_links_view_chaining_and_unreadable_file_failure(
    unreadable_fs: Workspace,
) -> None:
    """links classifies targets accurately, chains with select, and fails on unreadable documents."""
    fs = unreadable_fs

    all_links = query_vfs(
        fs,
        VfsQuery(view=ContentView.LINKS),
        roots=(VfsPath.parse("docs/toml.md"),),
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
            view=ContentView.LINKS,
            select='select(.kind == "image") | .target',
        ),
        roots=(VfsPath.parse("docs/toml.md"),),
    )
    assert images.items == ("../assets/logo.png",)

    with raises_storage(StorageErrorCode.DECODE_ERROR):
        query_vfs(
            fs,
            VfsQuery(view=ContentView.LINKS),
            roots=(VfsPath.parse("docs"),),
        )


def test_frontmatter_view_and_heading_depth_guard(
    query_snapshot: Snapshot,
) -> None:
    """frontmatter extracts YAML/TOML mappings and rejects explicit heading_depth."""
    fs = FileSystem(query_snapshot).workspace
    fm = query_vfs(
        fs,
        VfsQuery(
            view=ContentView.FRONTMATTER,
        ),
        roots=(VfsPath.parse("docs"),),
    )
    fm_paths = {str(cast(dict[str, object], item)["path"]) for item in fm.items}
    assert fm_paths == {"docs/guide.md", "docs/toml.md"}
    assert len(fm.items) == 2
    for leaf, document in (
        ("docs/guide.md/@frontmatter.yaml", "docs/guide.md"),
        ("docs/toml.md/@frontmatter.toml", "docs/toml.md"),
    ):
        direct = query_vfs(
            fs, VfsQuery(view=ContentView.FRONTMATTER), roots=(VfsPath.parse(leaf),)
        )
        assert direct.items == tuple(
            item
            for item in fm.items
            if cast(dict[str, object], item)["path"] == document
        )

    with raises_input(InputErrorCode.INVALID_QUERY):
        query_vfs(
            fs,
            VfsQuery(view=ContentView.FRONTMATTER, heading_depth=1),
        )


def test_backlinks_targets_and_duplicate_slugs() -> None:
    """backlinks matches document, file, directory, and exact duplicate section slugs."""
    fs = FileSystem(_backlinks_snapshot()).workspace

    doc_back = query_vfs(
        fs,
        VfsQuery(view=ContentView.BACKLINKS),
        roots=(VfsPath.parse("docs/target.md"),),
    )
    assert len(doc_back.items) == 3

    n2_back = query_vfs(
        fs,
        VfsQuery(
            view=ContentView.BACKLINKS,
        ),
        roots=(VfsPath.parse("docs/target.md/# Target/## Notes[2]"),),
    )
    n2_records = cast(list[dict[str, object]], list(n2_back.items))
    assert [(r["document"], r["fragment"]) for r in n2_records] == [
        ("docs/ref.md", "notes-1")
    ]

    dir_back = query_vfs(
        fs,
        VfsQuery(view=ContentView.BACKLINKS),
        roots=(VfsPath.parse("docs/sub"),),
    )
    dir_records = cast(list[dict[str, object]], list(dir_back.items))
    assert [r["document"] for r in dir_records] == ["docs/index.md"]

    file_back = query_vfs(
        fs,
        VfsQuery(view=ContentView.BACKLINKS),
        roots=(VfsPath.parse("assets/logo.png"),),
    )
    assert len(file_back.items) == 1


def test_backlinks_self_filter_and_invalid_args() -> None:
    """backlinks includes self-links by default and rejects missing root or max_depth."""
    fs = FileSystem(_backlinks_snapshot()).workspace

    self_back = query_vfs(
        fs,
        VfsQuery(view=ContentView.BACKLINKS),
        roots=(VfsPath.parse("docs/ref.md"),),
    )
    assert len(self_back.items) == 1
    no_self = query_vfs(
        fs,
        VfsQuery(
            view=ContentView.BACKLINKS,
            select="select(.document != .resolved)",
        ),
        roots=(VfsPath.parse("docs/ref.md"),),
    )
    assert no_self.items == ()

    with raises_input(InputErrorCode.INVALID_QUERY):
        query_vfs(fs, VfsQuery(view=ContentView.BACKLINKS))

    with raises_input(InputErrorCode.INVALID_QUERY):
        query_vfs(
            fs,
            VfsQuery(
                view=ContentView.BACKLINKS,
                max_depth=1,
            ),
            roots=(VfsPath.parse("docs/target.md"),),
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
    fs = FileSystem(snap).workspace
    broken = query_vfs(
        fs, VfsQuery(view=ContentView.BROKEN_LINKS), roots=(VfsPath.parse("sub"),)
    )
    assert broken.meta is not None
    assert broken.meta.scanned == 2
    assert any("bad.md" in msg for msg in broken.meta.skipped)
    broken_records = cast(list[dict[str, object]], list(broken.items))
    assert [(r["target"], r["status"]) for r in broken_records] == [
        ("#nope", LinkStatus.BROKEN_FRAGMENT.value)
    ]

    with raises_storage(StorageErrorCode.DECODE_ERROR, match=r"bad\.md.*byte 0"):
        query_vfs(
            fs,
            VfsQuery(view=ContentView.LINKS),
            roots=(VfsPath.parse("sub"),),
        )

    nodes = {n.path: n for n in walk_vfs(fs, VfsQuery(heading_depth=0))}
    assert nodes[VfsPath.parse(".hidden.md")].stem == ".hidden"

    readme_broken = query_vfs(
        fs,
        VfsQuery(view=ContentView.BROKEN_LINKS),
        roots=(VfsPath.parse("README.md"),),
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
    fs = FileSystem(snap).workspace

    statuses = _link_statuses(fs, "links.md")
    assert statuses["dir\\file.md"] == LinkStatus.BROKEN_FILE.value
    assert statuses["CON"] == LinkStatus.BROKEN_FILE.value
    assert statuses["../../outside.md"] == LinkStatus.EXTERNAL.value

    idx_res = query_vfs(
        fs, VfsQuery(), roots=(VfsPath.parse("dup.md/# Top/## Notes[2]"),)
    )
    assert len(idx_res.items) == 1
    assert (
        str(cast(dict[str, object], idx_res.items[0])["path"])
        == "dup.md/# Top/## Notes[2]"
    )
    bl_res = query_vfs(
        fs,
        VfsQuery(
            view=ContentView.BACKLINKS,
        ),
        roots=(VfsPath.parse("dup.md/# Top/## Notes[2]"),),
    )
    assert len(bl_res.items) == 1
    assert bl_res.meta is None

    sec_broken = query_vfs(
        fs,
        VfsQuery(
            view=ContentView.BROKEN_LINKS,
        ),
        roots=(VfsPath.parse("dup.md/# Top"),),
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
        FileSystem(base).workspace,
        VfsQuery(
            view=ContentView.BROKEN_LINKS,
        ),
        roots=(VfsPath.parse("doc.md/# Doc/## Good"),),
    )
    assert res.items == ()
    assert res.meta is not None
    assert res.meta.skipped == ()


def test_malformed_and_virtual_links_classified_without_crashing() -> None:
    """R01: malformed/virtual link targets are reported cleanly in query_vfs and plan()."""
    from mdrefit.domain.intents import Move
    from mdrefit.domain.paths import VfsDestination
    from tests.backend.support import plan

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
    fs = FileSystem(base).workspace
    statuses = _link_statuses(fs, "doc.md")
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
