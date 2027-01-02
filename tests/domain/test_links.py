import pytest

from mdrefit.domain.documents import Document, Fragment
from mdrefit.domain.draft import VfsDraft
from mdrefit.domain.link_checks import (
    DefinitionTarget,
    DefinitionTargetKind,
    Occurrence,
    effective_definitions,
)
from mdrefit.domain.links import (
    LinkKind,
    is_backslash_relative_spelling,
    rebase_spelling,
    relabeled_destinations,
    target_path,
)
from mdrefit.domain.markdown import ParsedSource
from mdrefit.domain.paths import VfsPath
from mdrefit.domain.references import ReferenceIndex, RepairPlan
from mdrefit.errors import Reason
from mdrefit.storage.filesystem import FileSystem, Snapshot
from mdrefit.storage.workspace import vfs_to_path
from tests.assertions import raises_conflict
from tests.domain.support import scan_links


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("a%2Fb.md", None),
        ("a%5Cb.md", None),
        ("a%ff.md", None),
        ("a%0Ab.md", None),
        ("%2e%2e/C:/a.md", None),
        ("a%20b.md", "docs/a b.md"),
        ("", "docs"),
        ("a%2520b.md", "docs/a%20b.md"),
        ("a%23b.md", "docs/a#b.md"),
        ("../sibling.md", "sibling.md"),
        ("../../outside.md", "../outside.md"),
        ("%43%3A/file.md", None),
        ("../%43%3A/file.md", None),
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
        target="old.md",
        final="docs/dir/my file.md",
        parent="docs",
        inline=True,
        angle=True,
    )
    assert angle == "dir/my file.md"
    assert use_angle is True

    trailing, _ = rebase_spelling(
        target="old/",
        final="docs/tutorials",
        parent="docs",
        inline=True,
    )
    assert trailing == "tutorials/"

    assert rebase_spelling(
        target="../../docs/guide.md",
        final="docs/guide.md",
        parent="docs/tutorials",
        inline=True,
        preserve_valid=False,
    ) == ("../guide.md", False)


@pytest.mark.parametrize(
    ("final", "should_encode"),
    [
        ("a&amp;b.md", True),
        ("a&copy;b.md", True),
        ("a&#35;b.md", True),
        ("r&d.md", False),
    ],
)
def test_rebase_spelling_encodes_html_entities_without_escaping_plain_ampersands(
    final: str, should_encode: bool
) -> None:
    rebased, use_angle = rebase_spelling(
        target="old.md", final=final, parent="", inline=True
    )
    assert use_angle is False
    assert target_path(rebased, "") == final
    if should_encode:
        assert "%" in rebased
    else:
        assert rebased == final


def test_commonmark_uses_store_normalized_reference_labels_for_links_and_images() -> (
    None
):
    parsed = ParsedSource(
        "[Text][ mixed  case ] ![alt][MIXED Case] [inline](p)\n\n[Mixed Case]: page.md\n"
    )
    labels = [
        child.meta.get("label")
        for token in parsed.tokens
        for child in token.children or ()
        if child.type in ("link_open", "image")
    ]
    assert labels == ["MIXED CASE", "MIXED CASE", None]


def test_quoted_definition_keeps_the_container_prefix_out_of_the_destination() -> None:
    source = '> [ref]:\n>   images/dog.png "title"\n'
    (link,) = scan_links(source)
    assert link.spelling == "images/dog.png"
    assert source[link.start : link.end] == "images/dog.png"


def test_empty_definition_still_protects_its_literal_title() -> None:
    source = '[key]: <> "[fake](phantom.md)"\n\n[real](<a b.md?q#part>)\n'
    (link,) = scan_links(source)
    assert (link.spelling, link.query, link.fragment) == ("a b.md", "?q", "#part")
    assert source[link.start : link.end] == "<a b.md?q#part>"
    assert link.raw_token == source[link.start : link.end]


def test_scan_links_keeps_query_only_inline_link() -> None:
    """scan_links preserves query-only links such as [x](?a=1)."""
    links = scan_links("[Filter](?a=1)\n")
    assert len(links) == 1
    assert links[0].query == "?a=1"


def test_link_free_source_keeps_line_coordinates() -> None:
    text = "intro\nplain text"
    scan = ParsedSource(text)
    assert scan.line_at(0) == 1
    assert scan.line_at(6) == 2
    assert scan.line_at(len(text)) == 2
    assert ParsedSource(text + "\n").line_at(len(text) + 1) == 3


def test_link_and_prose_spans_share_literal_boundaries() -> None:
    source = (
        r'\![label](<a b.md> "literal [fake](bad.md)") '
        '<span title="[fake](skip.md)"> '
        "<https://example.org/[fake](x.md)> "
        "[outer ![icon](image.png)](ok.md)\n\n"
        "Plain `[ignored](code.md)` and <b>text</b>.\n"
    )
    scan = Document.parse(source).analysis()
    assert [source[a:b] for a, b in scan.prose_exclusions] == [
        '<a b.md> "literal [fake](bad.md)"',
        '<span title="[fake](skip.md)">',
        "<https://example.org/[fake](x.md)>",
        "image.png",
        "ok.md",
        "`[ignored](code.md)`",
        "<b>",
        "</b>",
    ]
    assert [(link.kind, source[link.start : link.end]) for link in scan.links] == [
        (LinkKind.LINK, "<a b.md>"),
        (LinkKind.IMAGE, "image.png"),
        (LinkKind.LINK, "ok.md"),
    ]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('> [text](page.md "title"\n> )\n', 'page.md "title"'),
        ("[empty](<>)", "<>"),
        ("[example](`a`/file.md)", "`a`/file.md"),
    ],
)
def test_link_exclusion_protects_the_destination_and_title_only(
    source: str, expected: str
) -> None:
    scan = Document.parse(source).analysis()
    assert [source[a:b] for a, b in scan.prose_exclusions] == [expected]


def test_invalid_outer_link_leaves_its_literal_title_editable() -> None:
    body = '[outer [inner](a.md "t") ](b.md "secret")\n'
    assert [body[a:b] for a, b in Document.parse(body).analysis().prose_exclusions] == [
        'a.md "t"'
    ]


def test_body_thematic_breaks_preserve_links_and_exclusions_after_frontmatter() -> None:
    body = "---\n\n[Guide](guide.md) and `code`\n\n---\n"
    document = Document.parse("---\ntitle: T\n---\n" + body)
    scan = document.analysis()
    (link,) = scan.links
    assert link.line == 3
    assert body[link.start : link.end] == "guide.md"
    assert [body[start:end] for start, end in scan.prose_exclusions] == [
        "guide.md",
        "`code`",
    ]
    assert document.markdown() == body


def test_link_exclusions_and_definitions_follow_document_edits() -> None:
    path = VfsPath.parse("guide.md")
    body = "[Guide](guide.md)\n\n[asset]: icon.png\n"
    document = Document.parse(f"# Topic\n\n```\n{body}```\n")
    assert document.analysis().links == ()
    assert effective_definitions(path, document) == {}

    document.children[0].body = body
    assert [link.spelling for link in document.analysis().links] == [
        "guide.md",
        "icon.png",
    ]
    assert effective_definitions(path, document) == {
        "ASSET": DefinitionTarget(kind=DefinitionTargetKind.LOCAL, target="icon.png")
    }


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
        ).workspace
    )
    owner = draft.bindings.resolve_owner(guide)
    referrer = draft.bindings.resolve_owner(index)
    draft.bindings.resolve_owner(
        hidden
    )  # A prior unrelated query must not add bindings.
    assert isinstance(owner, Document)
    assert isinstance(referrer, Document)
    documents = {guide: owner, index: referrer}
    bindings = ReferenceIndex(draft.bindings.resolve_physical, documents)
    section = owner.children[0]
    section.set_heading(section.heading.with_source("# Details\n"))
    plan = RepairPlan(documents=documents)
    repairs = bindings.evaluate(
        draft.bindings.resolve_physical, plan, repair_links=True
    )
    assert len(repairs.edits) == 1
    assert repairs.edits[0].owner is referrer
    assert referrer.render() == "[Guide](guide.md#topic)\n"
    # A safety-only pass cannot make the unapplied repair look verified.
    assert not bindings.evaluate(
        draft.bindings.resolve_physical, plan, repair_links=False
    ).edits
    with raises_conflict(Reason.CONSTRAINT):
        repairs.verify(documents)
    draft.splice_links(repairs.edits)
    repairs.verify(documents)


def test_same_document_angle_bracketed_fragment_keeps_angle_brackets() -> None:
    """Rewriting a same-document angle-bracketed fragment link preserves `<...>`."""
    path = VfsPath.parse("doc.md")
    doc = Document.parse("[x](<#a b>)\n")
    (link,) = doc.analysis().links
    occ = Occurrence(
        owner=doc,
        fragment=Fragment.PREAMBLE,
        document=path,
        link=link,
        resolved_posix="doc.md",
        target=path,
    )
    assert occ.destination(path, path, "#a b") == "<#a b>"
    assert occ.destination(path, VfsPath.parse("other.md"), "#a b") == "<other.md#a b>"


def test_backslash_spelling_rejected_from_target_path_and_flagged_for_audit() -> None:
    """Escaped/literal backslashes stay out of target_path but remain detectable for audit."""
    assert target_path(r"a\\b.md", "") is None
    assert is_backslash_relative_spelling(r"a\\b.md") is True
    assert is_backslash_relative_spelling(r"dir\file.md") is True
    assert is_backslash_relative_spelling("https://example.com/a\\b") is False
    assert is_backslash_relative_spelling(r"\abs\path.md") is False


@pytest.mark.parametrize(
    "target",
    [
        r"dir%2Fsub\a",
        r"dir%5Csub\a",
        r"dir%00\a",
        r"dir%ff\a",
        r"dir%0A\a",
        r"&#47;dir\a",
    ],
)
def test_unsafe_targets_are_not_relative_backslash_links(target: str) -> None:
    assert target_path(target, "docs") is None
    assert not is_backslash_relative_spelling(target)


def test_relabeled_destinations_rejects_nested_image_link() -> None:
    """Nested image-in-link returns {} so modified nested image URLs are never silently accepted."""
    before = "[![old](img.png)](page.md)\n"
    after = "[![new](other.png)](page.md)\n"
    assert relabeled_destinations(before, after) == {}


def test_colon_segment_relative_resolution_and_rebasing() -> None:
    """RFC 3986 §4.2: `./12:00.md` resolves and rebasing prefixes `./` when first segment has `:`."""
    assert target_path("./12:00.md", "") == "12:00.md"
    assert target_path("12:00.md", "") is None
    spelled, use_angle = rebase_spelling(
        target="old.md", final="12:00.md", parent="", inline=True
    )
    assert spelled == "./12:00.md"
    assert use_angle is False
    from mdrefit.domain.link_checks import resolve_local_path

    (link,) = scan_links("[t](./C:/foo.md)\n")
    assert resolve_local_path(link, VfsPath.parse("doc.md")) is None


def test_rebase_spelling_encodes_control_chars_and_keeps_nbsp() -> None:
    """ASCII control chars percent-encode; NBSP survives without failing CommonMark validation."""
    encoded, _ = rebase_spelling(
        target="old.md", final="a\x01b.md", parent="", inline=True
    )
    assert "%01" in encoded
    nbsp, use_angle = rebase_spelling(
        target="old.md", final="a\xa0b.md", parent="", inline=True
    )
    assert nbsp == "a\xa0b.md"
    assert use_angle is False


def test_colon_and_percent_encoding_round_trip() -> None:
    """Percent-encoded colon targets keep `./` prefix and round-trip through target_path."""
    spelled, use_angle = rebase_spelling(
        target="../foo:bar%20baz.md",
        final="foo:bar baz.md",
        parent="",
        inline=True,
    )
    assert spelled == "./foo%3Abar baz.md"
    assert use_angle is True
    assert target_path(spelled, "") == "foo:bar baz.md"
    assert target_path("foo%3Abar.md", "") == "foo:bar.md"
    assert target_path("foo:bar.md", "") is None
    assert target_path("%43%3A/file.md", "docs") is None


def test_scan_links_skips_toml_frontmatter_and_shifts_offsets_and_lines() -> None:
    """TOML +++ frontmatter does not hide or misposition body links."""
    source = '+++\ntitle = "[skip](ignored.md)"\n+++\n[keep](real.md)\n'
    (link,) = scan_links(source)
    assert link.spelling == "real.md"
    assert source[link.start : link.end] == "real.md"
    assert link.line == 4
