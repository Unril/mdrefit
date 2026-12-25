import pytest

from mdrefit.domain.links import LinkKind, scan_links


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
    from mdrefit.domain.links import rebase_spelling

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
