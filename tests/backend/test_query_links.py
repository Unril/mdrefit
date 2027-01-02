"""Exercise written and resolved occurrences, exact backlinks and scoped audits."""

from pathlib import Path, PurePosixPath
from typing import cast
from unittest.mock import patch

import pytest
from dirty_equals import IsPartialDict

from mdrefit.domain.frontmatter import Frontmatter
from mdrefit.domain.intents import Move
from mdrefit.domain.links import LinkKind
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.errors import StorageErrorCode
from mdrefit.query import LinkStatus, VfsQuery, query_vfs
from mdrefit.storage.filesystem import FileSystem, Snapshot, Workspace
from tests.assertions import raises_storage

from .support import CountingReader, commit, plan, prepare_undo, publish


def test_whole_sections_never_scan_for_backlinks() -> None:
    guide = PurePosixPath("guide.md")
    reader = CountingReader(
        Snapshot({guide: b"# Start\nTODO\n## Next\n", PurePosixPath("bad.md"): b"\xff"})
    )
    page = query_vfs(
        reader.workspace,
        VfsQuery(
            select='[traverse | sections] as $rows | $rows, ($rows[] | select(.body | contains("TODO"))), [$rows[].title]'
        ),
        root=VfsPath.parse("guide.md"),
    )
    start = {"path": "guide.md/# Start", "kind": "section"}
    assert page.items == (
        [start, {"path": "guide.md/# Start/## Next", "kind": "section"}],
        start,
        ["Start", "Next"],
    )
    assert reader.read == [guide]


def _backlinks_snapshot() -> Snapshot:
    return Snapshot(
        {
            PurePosixPath("docs/target.md"): (
                b"# Target\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n"
            ),
            PurePosixPath("docs/ref.md"): (
                b"# Ref\n\n"
                b"[Doc](target.md) [N1](target.md#notes) [N2](target.md#notes-1) "
                b"[Img](../assets/logo.png) [Self](ref.md)\n"
            ),
            PurePosixPath("docs/index.md"): b"# Index\n\n[Sub](sub/page.md)\n",
            PurePosixPath("docs/sub/page.md"): b"# Page\n",
            PurePosixPath("assets/logo.png"): b"png",
        },
        frozenset(
            {PurePosixPath("docs"), PurePosixPath("docs/sub"), PurePosixPath("assets")}
        ),
    )


@pytest.fixture
def unreadable_fs(query_snapshot: Snapshot) -> Workspace:
    return FileSystem(
        Snapshot(
            dict(query_snapshot.files) | {PurePosixPath("docs/bad.md"): b"\xff\xfe"},
            query_snapshot.directories,
        )
    ).workspace


def test_audit_reports_complete_metadata(
    unreadable_fs: Workspace,
) -> None:

    fs = unreadable_fs

    broken = query_vfs(
        fs,
        VfsQuery(select=".audit.broken[]"),
        root=VfsPath.parse("docs"),
    )
    assert broken.meta is not None
    assert broken.meta.scanned == 3
    assert any(str(p) == "docs/ignored.md" for p in broken.meta.excluded)
    assert any("docs/bad.md" in msg for msg in broken.meta.skipped)
    broken_records = cast(tuple[dict[str, object], ...], (broken.items))
    assert broken.meta.total == len(broken_records)
    assert all(len(r) == 9 for r in broken_records)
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
        VfsQuery(select=".audit.broken[]"),
        root=VfsPath.parse("assets/logo.png"),
    )
    assert file_broken.items == ()
    assert file_broken.meta is not None
    assert file_broken.meta.scanned == 0


def test_backward_fragment_uses_the_already_scanned_headings() -> None:
    reader = CountingReader(
        Snapshot(
            {
                PurePosixPath("a.md"): b"# *A*\n[other](b.md)",
                PurePosixPath("b.md"): b"[back](a.md#a)",
            }
        )
    )
    links = query_vfs(
        reader.workspace, VfsQuery(select="traverse | .resolved_links[]? | .status")
    )
    assert links.items == ("ok", "ok")
    assert reader.read == [PurePosixPath("a.md"), PurePosixPath("b.md")]


def test_broken_link_pages_include_full_audit_metadata() -> None:
    fs = FileSystem(
        Snapshot(
            {
                PurePosixPath(
                    "a.md"
                ): b"[one](a.txt) [two](b.txt) [three](c.txt) [late](z.md#bad)\n",
                PurePosixPath("sub/nested.md"): b"[nested](absent.txt)\n",
                PurePosixPath("z.md"): b"\xff",
            }
        )
    ).workspace
    links = query_vfs(fs, VfsQuery(limit=1, select="traverse | .links[]? | .target"))
    assert links.items == ("a.txt",)
    assert links.next_skip == 1
    assert links.meta is None

    audit = query_vfs(
        fs,
        VfsQuery(limit=1, skip=1, select=".audit.broken[].target"),
    )
    assert audit.items == ("b.txt",)
    assert audit.next_skip == 2
    assert audit.meta is not None
    assert audit.meta.scanned == 2
    assert audit.meta.total == 4
    assert len(audit.meta.skipped) == 1
    assert audit.meta.skipped[0].startswith("z.md:")


def test_resolved_links_chaining_and_unreadable_file_failure(
    unreadable_fs: Workspace,
) -> None:
    """links classifies targets accurately, chains with select, and fails on unreadable documents."""
    fs = unreadable_fs

    all_links = query_vfs(
        fs,
        VfsQuery(select="traverse | .resolved_links[]?"),
        root=VfsPath.parse("docs/toml.md"),
    )
    by_target = {
        str(r["target"]): r
        for r in cast(tuple[dict[str, object], ...], (all_links.items))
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
            select='traverse | .resolved_links[]? | select(.kind == "image") | .target',
        ),
        root=VfsPath.parse("docs/toml.md"),
    )
    assert images.items == ("../assets/logo.png",)

    with raises_storage(StorageErrorCode.DECODE_ERROR):
        query_vfs(
            fs,
            VfsQuery(select="traverse | .resolved_links[]?"),
            root=VfsPath.parse("docs"),
        )


def test_backlinks_targets_and_duplicate_slugs() -> None:
    """Direct destinations exclude fragment links on their document and directory."""
    fs = FileSystem(_backlinks_snapshot()).workspace

    target = VfsPath.parse("docs/target.md")
    doc_back = query_vfs(fs, VfsQuery(select=".backlinks[]"), root=target)
    assert doc_back.items == (IsPartialDict(fragment=None),)

    subtree = query_vfs(
        fs, VfsQuery(select="traverse | .backlinks[] | .fragment"), root=target
    )
    assert subtree.items == (None, "notes", "notes-1")

    n2_back = query_vfs(
        fs,
        VfsQuery(select=".backlinks[] | [.document, .fragment]"),
        root=VfsPath.parse("docs/target.md/# Target/## Notes[2]"),
    )
    assert n2_back.items == (["docs/ref.md", "notes-1"],)

    dir_back = query_vfs(
        fs,
        VfsQuery(select=".backlinks[]"),
        root=VfsPath.parse("docs/sub"),
    )
    assert dir_back.items == ()

    file_back = query_vfs(
        fs,
        VfsQuery(select=".backlinks[]"),
        root=VfsPath.parse("assets/logo.png"),
    )
    assert len(file_back.items) == 1


def test_absolute_section_resolves_local_links_and_exact_backlinks(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "# Project"
    workspace.mkdir()
    guide = workspace / "guide.md"
    guide.write_bytes(b"# Guide\n[Local](other.md)\n# Guide\n[Gone](gone.md)\n")
    (workspace / "other.md").write_bytes(
        b"[First](guide.md#guide) [Next](guide.md#guide-1)\n"
    )
    first = guide.as_posix() + "/# Guide[1]"
    result = query_vfs(
        FileSystem(workspace).workspace,
        VfsQuery(
            select="[.path, .document, .depth_fs, .resolved_links[].resolved, .backlinks[].label, .audit.total]"
        ),
        root=VfsPath.parse_read(first),
    )
    assert result.items == ([first, guide.as_posix(), 0, "other.md", "First", 0],)


@pytest.mark.parametrize("resolved_first", [False, True])
def test_written_and_resolved_links_keep_distinct_fields(resolved_first: bool) -> None:
    fs = FileSystem(Snapshot({PurePosixPath("a.md"): b"[same](a.md)\n"}))
    selection = (
        "{resolved_links, links}" if resolved_first else "{links, resolved_links}"
    )
    page = query_vfs(
        fs.workspace,
        VfsQuery(select=selection + " | ., (.links[0] | describe)"),
        root=VfsPath.parse("a.md"),
    )
    rows = cast(dict[str, list[dict[str, object]]], page.items[0])
    (written,) = rows["links"]
    assert written["target"] == "a.md"
    assert "status" not in written
    assert "resolved" not in written
    assert rows["resolved_links"] == [{**written, "status": "ok", "resolved": "a.md"}]
    assert page.items[1] == {
        "source": "string",
        "document": "string",
        "label": "string",
        "target": "string",
        "fragment": "string or null",
        "kind": "string",
        "line": "integer",
    }


def test_backlinks_across_nodes_use_one_scan_and_exact_owners() -> None:
    reader = CountingReader(_backlinks_snapshot())
    page = query_vfs(
        reader.workspace,
        VfsQuery(select="traverse | [.path, [.backlinks[].label]]"),
        root=VfsPath.parse("docs/target.md"),
    )
    assert page.items == (
        ["docs/target.md", ["Doc"]],
        ["docs/target.md/# Target", []],
        ["docs/target.md/# Target/## Notes[1]", ["N1"]],
        ["docs/target.md/# Target/## Notes[2]", ["N2"]],
    )
    assert reader.read.count(PurePosixPath("docs/ref.md")) == 1
    assert query_vfs(
        reader.workspace,
        VfsQuery(select=".backlinks[].label"),
        root=VfsPath.parse("docs/ref.md"),
    ).items == ("Self",)


def test_sibling_audits_have_independent_diagnostics_and_combined_metadata() -> None:
    fs = FileSystem(
        Snapshot(
            {
                PurePosixPath("src/a.md"): b"[unreadable](../bad.md#slug)",
                PurePosixPath("src/b.md"): b"[missing](missing.md)",
                PurePosixPath("bad.md"): b"\xff",
            }
        )
    ).workspace
    page = query_vfs(
        fs,
        VfsQuery(
            select=".children[] | [.path, .audit.scanned, (.audit.skipped | length), .audit.total]"
        ),
        root=VfsPath.parse("src"),
    )
    assert page.items == (["src/a.md", 1, 1, 0], ["src/b.md", 1, 0, 1])
    assert page.meta is not None
    assert page.meta.scanned == 2
    assert page.meta.total == 1
    assert len(page.meta.skipped) == 1
    assert page.meta.skipped[0].startswith("bad.md:")


def test_audit_cannot_hide_a_later_ordinary_resolution_failure() -> None:
    fs = FileSystem(
        Snapshot(
            {
                PurePosixPath("a.md"): b"[unreadable](bad.md#slug)",
                PurePosixPath("bad.md"): b"\xff",
            }
        )
    ).workspace
    with raises_storage(StorageErrorCode.DECODE_ERROR, match=r"bad\.md"):
        query_vfs(
            fs,
            VfsQuery(select=".audit.skipped, .resolved_links"),
            root=VfsPath.parse("a.md"),
        )


def test_skipped_referenced_target_and_badge_link() -> None:
    """Unreadable referenced targets classify as SKIPPED; broken badge links classify as BROKEN_FILE."""
    snap = Snapshot(
        {
            PurePosixPath("bad.md"): b"\xff\xfe",
            PurePosixPath("sub/page.md"): (
                b"# Page\n\n"
                b"## Setup\n\n"
                b"[BadEnc](../bad.md#sec) [SelfOk](#setup) [SelfBad](#nope) "
                b"[Encoded](my%20doc.md) [Ext](https://example.com)\n"
            ),
            PurePosixPath("sub/my doc.md"): b"# My Doc\n",
            PurePosixPath(".hidden.md"): b"# Hidden\n",
            PurePosixPath("README.md"): b"[![Badge](img.png)](docs/missing.md)\n",
            PurePosixPath("img.png"): b"png",
        },
        frozenset({PurePosixPath("sub")}),
    )
    fs = FileSystem(snap).workspace
    broken = query_vfs(
        fs,
        VfsQuery(select=".audit.broken[] | [.target, .status]"),
        root=VfsPath.parse("sub"),
    )
    assert broken.meta is not None
    assert broken.meta.scanned == 2
    assert any("bad.md" in msg for msg in broken.meta.skipped)
    assert broken.items == (["#nope", "broken_fragment"],)

    with raises_storage(StorageErrorCode.DECODE_ERROR, match=r"bad\.md.*byte 0"):
        query_vfs(
            fs,
            VfsQuery(select="traverse | .resolved_links[]?"),
            root=VfsPath.parse("sub"),
        )

    hidden = query_vfs(fs, VfsQuery(select=".stem"), root=VfsPath.parse(".hidden.md"))
    assert hidden.items == (".hidden",)

    readme_broken = query_vfs(
        fs,
        VfsQuery(select=".audit.broken[] | [.target, .status]"),
        root=VfsPath.parse("README.md"),
    )
    assert readme_broken.items == (["docs/missing.md", "broken_file"],)


def test_backslash_reserved_links_and_indexed_heading_root() -> None:
    """Backslash and reserved links are BROKEN_FILE, escaping is EXTERNAL, and indexed roots scan once."""
    snap = Snapshot(
        {
            PurePosixPath("links.md"): (
                b"# Links\n\n[Win](dir\\file.md) [Res](CON) [Esc](../../outside.md)\n"
            ),
            PurePosixPath("dup.md"): (
                b"# Top\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n"
            ),
            PurePosixPath("ref.md"): b"[Second](dup.md#notes-1)\n",
        }
    )
    fs = FileSystem(snap).workspace

    links = query_vfs(
        fs,
        VfsQuery(select="traverse | .resolved_links[]? | [.target, .status]"),
        root=VfsPath.parse("links.md"),
    )
    assert links.items == (
        [r"dir\file.md", "broken_file"],
        ["CON", "broken_file"],
        ["../../outside.md", "external"],
    )

    second = VfsPath.parse("dup.md/# Top/## Notes[2]")
    assert query_vfs(fs, VfsQuery(select=".path"), root=second).items == (
        "dup.md/# Top/## Notes[2]",
    )
    bl_res = query_vfs(fs, VfsQuery(select=".backlinks[]"), root=second)
    assert len(bl_res.items) == 1
    assert bl_res.meta is None

    sec_broken = query_vfs(
        fs,
        VfsQuery(
            select=".audit.broken[]",
        ),
        root=VfsPath.parse("dup.md/# Top"),
    )
    assert sec_broken.meta is not None
    assert sec_broken.meta.scanned == 1


def test_section_root_broken_links_does_not_leak_sibling_skipped() -> None:
    """A section audit ignores unreadable targets linked by siblings."""
    base = Snapshot(
        {
            PurePosixPath(
                "doc.md"
            ): b"# Doc\n\n## Good\n\n[Ok](target.md)\n\n## Sibling\n\n[Bad](bad.md#sec)\n",
            PurePosixPath("target.md"): b"# Target\n",
            PurePosixPath("bad.md"): b"\xff\xfe",
        }
    )
    res = query_vfs(
        FileSystem(base).workspace,
        VfsQuery(
            select=".audit.broken[]",
        ),
        root=VfsPath.parse("doc.md/# Doc/## Good"),
    )
    assert res.items == ()
    assert res.meta is not None
    assert res.meta.skipped == ()


def test_malformed_and_virtual_links_classified_without_crashing() -> None:
    """R01: malformed/virtual link targets are reported cleanly in query_vfs and plan()."""
    base = Snapshot(
        {
            PurePosixPath("doc.md"): (
                b"# Doc\n\n"
                b"[Drive](./C:foo.md) "
                b"[Ctrl](a%0Ab.md) "
                b"[Win](dir\\file.md) "
                b"[Esc](foo\\\\bar.md) "
                b"[Missing](missing/%23%20Heading) "
                b"[Frag](missing/%23%20Heading#frag) "
                b"[Fm](doc.md/@frontmatter.yaml)\n"
            ),
            PurePosixPath("other.md"): b"# Other\n",
        }
    )
    fs = FileSystem(base).workspace
    links = query_vfs(
        fs,
        VfsQuery(select="traverse | .resolved_links[]? | [.target, .status]"),
        root=VfsPath.parse("doc.md"),
    )
    assert links.items == (
        ["./C:foo.md", "external"],
        ["a%0Ab.md", "external"],
        [r"dir\file.md", "broken_file"],
        [r"foo\\bar.md", "broken_file"],
        ["missing/%23%20Heading", "broken_file"],
        ["missing/%23%20Heading#frag", "broken_file"],
        ["doc.md/@frontmatter.yaml", "broken_file"],
    )

    tx, cand = plan(
        base,
        (
            Move(
                source=VfsPath.parse("doc.md"),
                destination=VfsDestination.parse("moved.md"),
            ),
        ),
        repair_links=True,
    )
    assert [move.destination for move in cand.batch.relocations] == [
        PurePosixPath("moved.md")
    ]
    assert cand.batch.files == ()
    assert len(tx.steps) == 1


def test_untitled_headings_report_broken_links_and_backlinks_order_independently() -> (
    None
):
    """C03: untitled headings and their descendants report nearest addressable source."""
    base = Snapshot(
        {
            PurePosixPath("doc.md"): (
                b"# \n\n"
                b"[broken1](missing1.md) [ok](target.md)\n\n"
                b"## Titled Child\n\n"
                b"[broken2](missing2.md)\n\n"
                b"# Real\n\n"
                b"## \n\n"
                b"[broken3](missing3.md)\n"
            ),
            PurePosixPath("target.md"): b"# Target\n",
        }
    )
    fs = FileSystem(base).workspace
    audit = query_vfs(fs, VfsQuery(select=".audit.broken[] | [.source, .target]"))
    assert audit.items == (
        ["doc.md", "missing1.md"],
        ["doc.md", "missing2.md"],
        ["doc.md/# Real", "missing3.md"],
    )
    assert audit.meta is not None
    assert audit.meta.total == 3

    backlinks = query_vfs(
        fs,
        VfsQuery(select=".backlinks[] | [.source, .target]"),
        root=VfsPath.parse("target.md"),
    )
    assert backlinks.items == (["doc.md", "target.md"],)

    walked = query_vfs(
        fs,
        VfsQuery(select="traverse | .links[]? | [.source, .label]"),
        root=VfsPath.parse("doc.md"),
    )
    assert walked.items == (
        ["doc.md", "broken1"],
        ["doc.md", "ok"],
        ["doc.md", "broken2"],
        ["doc.md/# Real", "broken3"],
    )

    nested_untitled = Snapshot(
        {
            PurePosixPath("doc.md"): (
                b"# Real\n\n[direct](missing-direct.md)\n\n"
                b"## \n\n### \n\n[deep](missing-deep.md)\n\n"
                b"#### Titled\n\n[leaf](missing-leaf.md)\n"
            ),
        }
    )
    reversed_order = query_vfs(
        FileSystem(nested_untitled).workspace,
        VfsQuery(
            select="[[.children[0].resolved_links[].label], [.audit.broken[].source]]",
        ),
        root=VfsPath.parse("doc.md"),
    )
    assert reversed_order.items == (
        [
            ["direct", "deep", "leaf"],
            ["doc.md/# Real", "doc.md/# Real", "doc.md/# Real"],
        ],
    )


def test_backlinks_short_circuit_on_frontmatter_and_references_without_scanning() -> (
    None
):
    """Backlinks on @frontmatter/@references return [] without scanning other files."""
    reader = CountingReader(
        Snapshot(
            {
                PurePosixPath("doc.md"): (
                    b"---\ntitle: Doc\n---\n# Doc\n\n[ref]: other.md\n"
                ),
                PurePosixPath("other.md"): b"# Other\n\n[back](doc.md)\n",
            }
        )
    )
    for target in ("doc.md/@frontmatter.yaml", "doc.md/@references"):
        page = query_vfs(
            reader.workspace,
            VfsQuery(select=".backlinks"),
            root=VfsPath.parse(target),
        )
        assert page.items == ([],)
    assert PurePosixPath("other.md") not in reader.read


def test_overlapping_audits_count_repeated_same_line_links_by_position() -> None:
    """Repeated identical broken links on one line stay distinct and deduplicate across scopes."""
    fs = FileSystem(
        Snapshot(
            {
                PurePosixPath("doc.md"): (
                    b"# Real\n\n[dup](missing.md) [dup](missing.md)\n"
                ),
            }
        )
    ).workspace
    page = query_vfs(
        fs,
        VfsQuery(select="[.audit.total, .children[0].audit.total]"),
        root=VfsPath.parse("doc.md"),
    )
    assert page.items == ([2, 2],)
    assert page.meta is not None
    assert page.meta.total == 2


def test_move_doc_with_escaped_backslash_link_across_dirs_and_undo() -> None:
    """Cross-dir move + undo never crashes on `[x](a\\\\b.md)`, while audit reports it."""
    base = Snapshot({PurePosixPath("doc.md"): b"# Doc\n\n[x](a\\\\b.md)\n"})
    tx, _ = plan(
        base,
        (
            Move(
                source=VfsPath.parse("doc.md"),
                destination=VfsDestination.parse("sub/moved.md"),
            ),
        ),
        repair_links=True,
    )
    committed, applied = commit(base, tx)
    assert PurePosixPath("sub/moved.md") in applied.files
    audit = query_vfs(
        FileSystem(applied).workspace,
        VfsQuery(select=".audit.broken[] | [.status, .target]"),
    )
    assert audit.items == (["broken_file", r"a\\b.md"],)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_frontmatter_query_excludes_markdown_like_content_and_skips_data_parsing() -> (
    None
):
    """Querying headings, links and code blocks ignores YAML/TOML frontmatter without calling Frontmatter.data."""
    yaml_doc = (
        b"---\n"
        b'title: "# Fake YAML"\n'
        b'link: "[fake](missing.md)"\n'
        b"snippet: |\n"
        b"  ```py\n"
        b"  x = 1\n"
        b"  ```\n"
        b"---\n\n"
        b"# Real YAML\n\n"
        b"[ok](toml.md#real-toml)\n"
    )
    toml_doc = (
        b"+++\n"
        b'title = "# Fake TOML"\n'
        b'link = "[fake](missing.md)"\n'
        b'snippet = """\n'
        b"```py\n"
        b"y = 2\n"
        b"```\n"
        b'"""\n'
        b"+++\n\n"
        b"# Real TOML\n\n"
        b"[ok](yaml.md#real-yaml)\n"
    )
    workspace = FileSystem(
        Snapshot(
            {
                PurePosixPath("yaml.md"): yaml_doc,
                PurePosixPath("toml.md"): toml_doc,
            }
        )
    ).workspace

    with patch.object(
        Frontmatter, "data", autospec=True, wraps=Frontmatter.data
    ) as parse_data:
        headings = query_vfs(
            workspace, VfsQuery(select="traverse | sections | .path")
        ).items
        links = query_vfs(
            workspace,
            VfsQuery(
                select="traverse | sections | .resolved_links[] | [.target, .status]"
            ),
        ).items
        blocks = query_vfs(
            workspace, VfsQuery(select="traverse | documents | .all_code_blocks[]")
        ).items

    assert parse_data.call_count == 0
    assert headings == ("toml.md/# Real TOML", "yaml.md/# Real YAML")
    assert links == (["yaml.md#real-yaml", "ok"], ["toml.md#real-toml", "ok"])
    assert blocks == ()
