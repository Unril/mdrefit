import pytest

from mdrefit.domain.documents import Document
from mdrefit.domain.links import LinkKind, rebase_spelling, scan_links, target_path
from mdrefit.domain.paths import VfsPath, VfsView
from mdrefit.domain.references import ReferenceIndex, RepairPlan
from mdrefit.domain.vfs import VfsDraft
from mdrefit.storage.filesystem import FileSystem, Snapshot, vfs_to_path


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("a%2Fb.md", None),
        ("a%5Cb.md", None),
        ("a%ff.md", None),
        ("a%0Ab.md", None),
        ("%2e%2e/C:/a.md", None),
        ("a%20b.md", "docs/a b.md"),
    ],
)
def test_local_target_decoding(url: str, expected: str | None) -> None:
    assert target_path(url, "docs") == expected


@pytest.mark.parametrize("stop", [" ", "\u2003", "<", ">"])
def test_unclosed_destinations_preserve_next_label(stop: str) -> None:
    text = "[ok](a.md)" + "[x](" * 100 + f"![next{stop}label](b.md#part)"
    first, second = scan_links(text)
    assert first.spelling == "a.md"
    assert first.kind is LinkKind.LINK
    assert second.kind is LinkKind.IMAGE
    assert text[second.start : second.end] == "b.md#part"


@pytest.mark.parametrize(
    "prefix",
    [
        "``` unmatched `` a ` [hidden](x.md) ``",
        r"\`` [hidden](x.md) `",
        r"` [hidden](x.md) \`",
    ],
)
def test_code_spans_hide_only_links_before_the_matching_closer(prefix: str) -> None:
    text = f"start {prefix} [visible](y.md)"
    (target,) = scan_links(text)
    assert text[target.start : target.end] == "y.md"


def test_code_closer_inside_apparent_html_keeps_following_link() -> None:
    text = 'See `<span title="` [real](old.md)">'
    (target,) = scan_links(text)
    assert target.spelling == "old.md"


def test_linked_images_and_balanced_brackets_keep_outer_links() -> None:
    text = (
        '[![Badge](img.png)](docs/guide.md "Guide") and [See [note]](docs/other.md)\n'
    )
    targets = scan_links(text)
    assert [t.spelling for t in targets] == [
        "img.png",
        "docs/guide.md",
        "docs/other.md",
    ]
    assert [text[t.start : t.end] for t in targets] == [
        "img.png",
        "docs/guide.md",
        "docs/other.md",
    ]


def test_nested_inline_link_keeps_inner_link_only() -> None:
    text = "[outer [inner](inner.md)](outer.md)\n"
    (target,) = scan_links(text)
    assert target.spelling == "inner.md"


def test_image_alt_nested_link_empty_dest_and_html_tag_in_label() -> None:
    """F02, F03, F05: image alt isolation, empty destinations, and HTML tags inside labels."""
    nested_img = "[![a [b](1.md)](2.png)](3.md)\n"
    assert [t.spelling for t in scan_links(nested_img)] == [
        "1.md",
        "2.png",
        "3.md",
    ]
    assert scan_links("[outer [inner]()](outer.md)\n") == ()
    assert scan_links("[outer [inner](<>)](outer.md)\n") == ()
    html_label = '[a <span title="](fake.md)"> b](real.md)\n'
    assert [t.spelling for t in scan_links(html_label)] == ["real.md"]


def test_escaped_brackets_multiline_destinations_and_relative_rewrite_formatting() -> (
    None
):
    """Ignore escaped/broken links safely and preserve angle-brackets and trailing slashes."""
    ignored = (
        r"\![alt](a.md) \[text](b.md) [line1"
        "\n\nline2](c.md) [multi](d\ne.md) [ok](f.md)\n"
    )
    # CommonMark treats `\![alt](a.md)` as an escaped `!` followed by a regular link `[alt](a.md)`.
    assert [t.spelling for t in scan_links(ignored)] == ["a.md", "f.md"]

    # Angle-bracket target with spaces and directory trailing slash are preserved.
    angle, use_angle = rebase_spelling(
        "old.md",
        "docs/dir/my file.md",
        "docs",
        inline=True,
        angle=True,
    )
    assert angle == "dir/my file.md"
    assert use_angle is True

    trailing, _ = rebase_spelling(
        "old/",
        "docs/tutorials",
        "docs",
        inline=True,
    )
    assert trailing == "tutorials/"

    assert rebase_spelling(
        "../../docs/guide.md",
        "docs/guide.md",
        "docs/tutorials",
        inline=True,
        preserve_valid=False,
    ) == ("../guide.md", False)


def test_scan_links_keeps_query_only_inline_link() -> None:
    """scan_links preserves query-only links such as [x](?a=1)."""
    links = scan_links("[Filter](?a=1)\n")
    assert len(links) == 1
    assert links[0].query == "?a=1"


def test_reference_index_binds_only_the_supplied_virtual_documents() -> None:
    guide, index, hidden = (
        VfsPath.parse(path) for path in ("guide.md", "index.md", "hidden.md")
    )
    draft = VfsDraft(
        FileSystem(
            Snapshot(
                {
                    vfs_to_path(guide): b"# Topic\n",
                    vfs_to_path(index): b"[Guide](guide.md#topic)\n",
                    vfs_to_path(hidden): b"[Hidden](guide.md#topic)\n",
                }
            )
        )
    )
    owner = draft.resolve_owner(guide)
    referrer = draft.resolve_owner(index)
    draft.resolve_owner(hidden)  # A prior unrelated query must not add bindings.
    assert isinstance(owner, Document)
    assert isinstance(referrer, Document)
    documents = {guide: owner, index: referrer}
    view: VfsView = draft
    bindings = ReferenceIndex(view, documents)
    section = owner.children[0]
    owner.set_heading(section, section.heading.with_source("# Details\n"))
    repairs = bindings.propose_repairs(view, RepairPlan(documents=documents))
    assert len(repairs.edits) == 1
    assert repairs.edits[0].owner is referrer
    assert referrer.render() == "[Guide](guide.md#topic)\n"
