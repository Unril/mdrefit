"""Format query nodes as Markdown links and contents lists."""

from pathlib import Path, PurePosixPath

import pytest

from mdrefit.domain.paths import VfsPath
from mdrefit.errors import InputErrorCode
from mdrefit.jq.selection import Selection
from mdrefit.query import VfsQuery, query_vfs
from mdrefit.storage.filesystem import FileSystem, Snapshot
from tests.assertions import raises_input

from .support import CountingReader


@pytest.mark.parametrize(
    ("origin", "href"),
    [
        ("./docs/notes [1].md", "#line1-line2"),
        (r"docs/notes \[1\].md", "#line1-line2"),
        ("./docs/index.md", "notes%20%5B1%5D.md#line1-line2"),
        ("docs/", "notes%20%5B1%5D.md#line1-line2"),
        ("out/index.md", "../docs/notes%20%5B1%5D.md#line1-line2"),
        ("out/sub/", "../../docs/notes%20%5B1%5D.md#line1-line2"),
        (".", "docs/notes%20%5B1%5D.md#line1-line2"),
        ("./", "docs/notes%20%5B1%5D.md#line1-line2"),
        ("./foo:bar.md", "docs/notes%20%5B1%5D.md#line1-line2"),
        ("/", "/docs/notes%20%5B1%5D.md#line1-line2"),
    ],
)
def test_link_from_a_document_directory_or_root(origin: str, href: str) -> None:
    workspace = FileSystem(
        Snapshot({PurePosixPath("docs/notes [1].md"): b"Line1\nLine2\n=====\n"})
    ).workspace
    result = query_vfs(
        workspace,
        VfsQuery(
            select="traverse | sections | md_link_from($origin)",
            vars={"origin": origin},
        ),
    )
    assert result.items == (f"[Line1 Line2]({href})",)


@pytest.mark.parametrize(
    "origin",
    [
        "../out.md",
        "docs/../out.md",
        "/docs/",
        "//server/share",
        "C:/out.md",
        "c:out.md",
        "https://example.com",
        "mailto:me",
        r"docs\\out.md",
    ],
)
def test_link_from_rejects_origins_outside_the_workspace(origin: str) -> None:
    target = {"kind": "file", "path": "docs/a.txt", "name": "a.txt"}
    selection = Selection.compile("md_link_from($origin)", variables={"origin": origin})
    with raises_input(InputErrorCode.INVALID_QUERY, match="md_link_from"):
        tuple(selection.run(target))


def test_link_from_the_selected_document_overrides_the_receiving_page() -> None:
    selection = Selection.compile("md_link_from(.document)")
    section = {
        "kind": "section",
        "document": r"docs/\[new\].md",
        "title": "Intro",
        "slug": "intro",
    }
    assert tuple(selection.run(section, output=VfsPath.parse("out/list.md"))) == (
        "[Intro](#intro)",
    )


def test_links_escape_labels_and_paths_and_skip_empty_fragments() -> None:
    workspace = FileSystem(
        Snapshot({PurePosixPath("docs/[new] #1(2).md"): b"# !!!\n"})
    ).workspace
    page = query_vfs(
        workspace,
        VfsQuery(select=r'traverse | "See \(md_link)"'),
        root=VfsPath.parse("docs"),
    )
    assert page.items == (
        r"See [\[new\] #1(2).md](docs/%5Bnew%5D%20%231%282%29.md)",
        "See [!!!]()",
    )


def test_link_encodes_a_literal_backslash_in_the_target_name() -> None:
    # Such a filename cannot be created on Windows.
    target = {"kind": "document", "path": r"a\\b.md", "name": r"a\b.md"}
    assert tuple(Selection.compile("md_link").run(target)) == (r"[a\\b.md](a%5Cb.md)",)


def test_link_origin_rejects_backslash_separators(query_snapshot: Snapshot) -> None:
    with raises_input(InputErrorCode.INVALID_QUERY, match="Use '/'"):
        query_vfs(
            FileSystem(query_snapshot).workspace,
            VfsQuery(select=r'md_link_from("docs\\index.md")'),
            root=VfsPath.parse("docs/guide.md"),
        )


def test_absolute_tree_keeps_its_address_but_links_from_the_workspace(
    tmp_path: Path,
) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    guide = docs / "guide.md"
    guide.write_bytes(b"# Guide\n")
    page = query_vfs(
        FileSystem(tmp_path).workspace,
        VfsQuery(
            select='traverse | sections | [.document, md_link_from("lists/"), md_link_from("/")]'
        ),
        root=VfsPath.parse_read(docs.as_posix()),
    )
    assert page.items == (
        [
            guide.as_posix(),
            "[Guide](../docs/guide.md#guide)",
            "[Guide](/docs/guide.md#guide)",
        ],
    )


def test_external_file_can_have_a_relative_link_but_no_site_url(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    guide = tmp_path / "guide.md"
    guide.write_bytes(b"# Intro\n")
    workspace = FileSystem(project).workspace
    root = VfsPath.parse_read(guide.as_posix())
    relative = query_vfs(workspace, VfsQuery(select='md_link_from("out/")'), root=root)
    assert relative.items == ("[guide.md](../../guide.md)",)
    with raises_input(InputErrorCode.INVALID_QUERY, match="outside"):
        query_vfs(workspace, VfsQuery(select='md_link_from("/")'), root=root)


def test_absolute_query_formats_node_and_resolved_target_from_the_same_origin(
    tmp_path: Path,
) -> None:
    guide = tmp_path / "guide.md"
    guide.write_bytes(b"[Setup](setup.md)\n")
    (tmp_path / "setup.md").write_bytes(b"# Setup\n")
    result = query_vfs(
        FileSystem(tmp_path).workspace,
        VfsQuery(
            select='md_link_from("."), (.resolved_links[] | {kind: "document", path: .resolved, name: .label} | md_link_from("."))'
        ),
        root=VfsPath.parse_read(guide.as_posix()),
    )
    assert result.items == ("[guide.md](guide.md)", "[Setup](setup.md)")


def test_cross_drive_source_allows_local_fragments_only() -> None:
    source = "D:/guide.md"
    section = {"kind": "section", "document": source, "title": "Intro", "slug": "intro"}
    local = Selection.compile("md_link")
    assert tuple(local.run(section, source=source, relative=None)) == (
        "[Intro](#intro)",
    )
    output = VfsPath.parse("index.md")
    with raises_input(InputErrorCode.INVALID_QUERY, match="across drives"):
        tuple(local.run(section, source=source, relative=None, output=output))


def test_helper_context_cannot_silently_hide_a_user_variable() -> None:
    with raises_input(InputErrorCode.INVALID_QUERY, match="__mdrefit"):
        VfsQuery(select="$__mdrefit", vars={"__mdrefit": "my own value"})


def test_toc_limits_depth_without_resolving_link_targets() -> None:
    guide = PurePosixPath("docs/guide.md")
    reader = CountingReader(
        Snapshot(
            {
                guide: b"# Guide\n## See [x]\n[link](a.md#here)\n### Next\n## See [x]\n",
                PurePosixPath("docs/a.md"): b"# Here\n",
            }
        )
    )
    result = query_vfs(
        reader.workspace,
        VfsQuery(select="toc(2)"),
        root=VfsPath.parse("docs/guide.md"),
    )
    assert result.items == (
        "- [Guide](#guide)",
        r"  - [See \[x\]](#see-x)",
        r"  - [See \[x\]](#see-x-1)",
    )
    assert reader.read == [guide]


def test_toc_applies_each_maximum_emitted_by_a_single_filter() -> None:
    workspace = FileSystem(
        Snapshot({PurePosixPath("guide.md"): b"# Guide\n## Intro\n# FAQ\n"})
    ).workspace
    page = query_vfs(workspace, VfsQuery(select="toc(range(2; 4))"))
    assert page.items == (
        "- [Guide](#guide)",
        "- [FAQ](#faq)",
        "- [Guide](#guide)",
        "  - [Intro](#intro)",
        "- [FAQ](#faq)",
    )


def test_toc_range_indents_only_included_ancestors() -> None:
    guide = PurePosixPath("guide.md")
    text = (
        b"## Start\n### First\n"
        b"# Title /## Example\n### Direct\n## Next\n### Last\n#### Deep\n"
    )
    page = query_vfs(
        FileSystem(Snapshot({guide: text})).workspace,
        VfsQuery(select="toc($lo; $hi)", vars={"lo": 2, "hi": 3}),
        root=VfsPath.parse("guide.md"),
    )
    assert page.items == (
        "- [First](#first)",
        "- [Direct](#direct)",
        "- [Next](#next)",
        "  - [Last](#last)",
    )


@pytest.mark.parametrize("helper", ["toc", "toc(1; 2)"])
def test_subsection_toc_indents_from_the_selected_section_across_level_gaps(
    helper: str,
) -> None:
    workspace = FileSystem(
        Snapshot(
            {
                PurePosixPath(
                    "guide.md"
                ): b"# Guide\n## Setup\n#### Install\n##### Windows\n"
            }
        )
    ).workspace
    page = query_vfs(
        workspace,
        VfsQuery(select=helper),
        root=VfsPath.parse("guide.md/# Guide/## Setup"),
    )
    assert page.items == ("- [Install](#install)", "  - [Windows](#windows)")
