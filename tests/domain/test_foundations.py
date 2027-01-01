import pytest

from mdrefit.domain.changes import TextSlice
from mdrefit.domain.documents import Fragment
from mdrefit.domain.edits import CharOffset, Edit, compose, inverse, shift_offset
from mdrefit.domain.intents import (
    Insert,
    Remove,
    Step,
    Update,
    UpdateContext,
    UpdateScope,
)
from mdrefit.domain.markdown import LineIndex, ParsedSource
from mdrefit.domain.matching import exact_position
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.domain.text import FileTextFormat
from mdrefit.errors import InputErrorCode, Reason, StorageErrorCode
from tests.assertions import raises_conflict, raises_input, raises_storage


def test_slug_uses_formatted_image_alt_text() -> None:
    assert ParsedSource("# ![**Hi** [there](url)](img.png)\n").slugs == ("hi-there",)


@pytest.mark.parametrize(
    ("raw", "expected_code"),
    [
        (b"a\rb", StorageErrorCode.UNSUPPORTED_LINE_ENDINGS),
        (b"\xff\xfe\r\n\n", StorageErrorCode.DECODE_ERROR),
    ],
    ids=["bare-cr", "invalid-utf8"],
)
def test_file_text_format_rejects_bad_eol_and_utf8(
    raw: bytes, expected_code: StorageErrorCode
) -> None:
    with raises_storage(expected_code):
        FileTextFormat.decode(raw)


def test_mixed_breaks_count_crlf_once_and_keep_the_bom() -> None:
    raw = b"\xef\xbb\xbfA\r\nB\rC\nD"
    text, fmt = FileTextFormat.decode(raw)
    assert text == "A\nB\nC\nD"
    assert fmt.encode(text) == b"\xef\xbb\xbfA\nB\nC\nD"
    insert = Insert(destination=VfsDestination.parse("a.md"), content=raw.decode())
    assert insert.content == text


def test_normalized_markdown_payloads() -> None:
    target = VfsPath.parse("a.md")
    insert = Insert(destination=VfsDestination.parse("a.md"), content="\ufeffA\r\n")
    assert insert.content == "A\n"
    update = Update(
        target=target,
        scope=UpdateScope.BODY,
        old="a\r\n",
        new="b\r\n",
        context=UpdateContext(before="c\r\n", after="d\r\n"),
    )
    assert update.old == "a\n"
    assert update.new == "b\n"
    assert update.context == UpdateContext(before="c\n", after="d\n")


@pytest.mark.parametrize(
    ("path", "scope", "old", "context"),
    [
        ("a.md", UpdateScope.BODY, "", UpdateContext()),
        ("a.md", UpdateScope.BODY, "a\rb", UpdateContext()),
        ("doc.md/# Guide", UpdateScope.BODY, "", None),
        ("guide.md/@frontmatter.yaml", UpdateScope.BODY, "", None),
        ("guide.md", UpdateScope.FILE_LINK, "", None),
        ("guide.md/# Guide", UpdateScope.PROSE, None, None),
        ("guide.md/# Guide", UpdateScope.ALL, None, None),
        ("guide.md", UpdateScope.HEADING, "Guide", None),
        ("# Guide.md", UpdateScope.HEADING, "Guide", None),
        ("guide.md/@frontmatter.yaml", UpdateScope.PROSE, "Hi", None),
        ("guide.md/@references", UpdateScope.HEADING, None, None),
    ],
)
def test_invalid_update_match(
    path: str, scope: UpdateScope, old: str | None, context: UpdateContext | None
) -> None:
    with raises_input(InputErrorCode.INVALID_OPERATION):
        Update(
            target=VfsPath.parse(path),
            scope=scope,
            old=old,
            new="replacement",
            context=context,
        )


@pytest.mark.parametrize(
    ("new", "code"),
    [
        ("", InputErrorCode.INVALID_OPERATION),
        ("folder/# Entry[2]", InputErrorCode.INVALID_PATH),
    ],
)
def test_file_link_requires_a_physical_file(new: str, code: InputErrorCode) -> None:
    with raises_input(code):
        Update(
            target=VfsPath.parse("guide.md"),
            scope=UpdateScope.FILE_LINK,
            old="a.md",
            new=new,
        )


def test_step_rejects_external_write_target() -> None:
    with raises_input(InputErrorCode.INVALID_OPERATION):
        Step(operation=Remove(target=VfsPath.parse_read("../outside.md")))


def test_structural_outline_preserves_list_ownership_and_refuses_invented_slugs() -> (
    None
):
    source = ParsedSource("- # *Release* 2\n", inline=False)
    assert source.headings[0].list_items == (0,)
    with pytest.raises(ValueError, match="inline"):
        _ = source.slugs


def test_parsed_source_coordinates_preserve_unicode_offsets() -> None:
    text = "# A\né🙂\n## B"
    snapshot = ParsedSource(text)
    assert [snapshot.offset(LineIndex(line)) for line in (1, 2, 3)] == [4, 7, 11]
    assert snapshot.slice(LineIndex(1), LineIndex(2)) == "é🙂\n"
    assert snapshot.text == text


@pytest.mark.parametrize(("text", "count"), [("", 0), ("\n", 1), ("\n\n", 2)])
def test_blank_lines_keep_their_source_coordinates(text: str, count: int) -> None:
    snapshot = ParsedSource(text)
    assert snapshot.offset(LineIndex(count)) == len(text)
    with pytest.raises(IndexError):
        snapshot.offset(LineIndex(count + 1))
    assert snapshot.offset(LineIndex(0)) == 0
    assert snapshot.slice(LineIndex(0), LineIndex(count)) == "\n" * count


def test_exact_evidence_rejects_a_unique_committed_match_at_the_wrong_offset() -> None:
    recorded = TextSlice(
        owner=VfsPath.parse("guide.md"),
        fragment=Fragment.BODY,
        source="B\nB\nB\nTail\n",
        start=CharOffset(0),
        value="B\nB",
    )
    with raises_conflict(Reason.AMBIGUOUS):
        exact_position("B\nB\nTail\n", recorded, UpdateContext(after="\nTail\n"))


def test_compose_uses_original_coordinates() -> None:
    left = Edit(start=CharOffset(0), end=CharOffset(1), text="longer")
    right = Edit(start=CharOffset(1), end=CharOffset(2), text="X")
    edits = (right, left)
    result = compose(edits, "abc")
    assert result == "longerXc"
    assert compose(inverse(edits, "abc"), result) == "abc"


def test_inverse_combines_adjacent_deletions() -> None:
    edits = (
        Edit(start=CharOffset(1), end=CharOffset(2), text=""),
        Edit(start=CharOffset(2), end=CharOffset(4), text=""),
    )
    assert inverse(edits, "abcde") == (
        Edit(start=CharOffset(1), end=CharOffset(1), text="bcd"),
    )


def test_edits_inverse_rejects_mismatched_positions_length() -> None:
    """inverse() raises ValueError when positions count does not match edits."""
    edits = (Edit(start=CharOffset(0), end=CharOffset(1), text="x"),)
    with pytest.raises(ValueError, match="inverse positions"):
        inverse(edits, "a", positions=())


def test_inverse_sorts_reordered_positions() -> None:
    """inverse() orders reversed edits by live offset so composition restores prior text."""
    edits = (
        Edit(start=CharOffset(0), end=CharOffset(3), text="ONE"),
        Edit(start=CharOffset(4), end=CharOffset(7), text="TWO"),
    )

    inv = inverse(edits, "one two", positions=(CharOffset(4), CharOffset(0)))

    assert inv == (
        Edit(start=CharOffset(0), end=CharOffset(3), text="two"),
        Edit(start=CharOffset(4), end=CharOffset(7), text="one"),
    )
    assert compose(inv, "TWO ONE") == "two one"


def test_inverse_collapses_adjacent_deletions_at_shared_gap() -> None:
    """Adjacent deletions resolving to the same live gap combine in original order."""
    adjacent_deletions = (
        Edit(start=CharOffset(1), end=CharOffset(2), text=""),
        Edit(start=CharOffset(2), end=CharOffset(3), text=""),
    )

    inv = inverse(adjacent_deletions, "abcd", positions=(CharOffset(2), CharOffset(2)))

    assert inv == (Edit(start=CharOffset(2), end=CharOffset(2), text="bc"),)


def test_inverse_rejects_distinct_gaps_colliding_at_one_position() -> None:
    """Distinct deleted gaps that map to the same live position fail as ambiguous."""
    distinct_deletions = (
        Edit(start=CharOffset(0), end=CharOffset(1), text=""),
        Edit(start=CharOffset(2), end=CharOffset(3), text=""),
    )

    with raises_conflict(Reason.AMBIGUOUS, match="Distinct gaps"):
        inverse(distinct_deletions, "aXb", positions=(CharOffset(1), CharOffset(1)))


def test_inverse_rejects_overlapping_reordered_edits() -> None:
    """Reordered inverse spans that overlap in live coordinates fail as ambiguous."""
    edits = (
        Edit(start=CharOffset(0), end=CharOffset(3), text="ONE"),
        Edit(start=CharOffset(4), end=CharOffset(7), text="TWO"),
    )

    with raises_conflict(Reason.AMBIGUOUS, match="overlap"):
        inverse(edits, "one two", positions=(CharOffset(2), CharOffset(0)))


def test_offset_at_insertion_follows_inserted_text() -> None:
    offset = CharOffset(1)
    insertion = Edit(start=offset, end=offset, text="🙂")
    assert not insertion.contains(offset)
    assert shift_offset((insertion,), offset) == 2


@pytest.mark.parametrize(
    ("spans", "message"),
    [
        ([(0, 2), (1, 3)], "invalid edit range"),
        ([(1, 1), (1, 1)], "insertions at the same position"),
        ([(-1, 0)], "invalid edit range"),
        ([(2, 1)], "invalid edit range"),
        ([(1, 4)], "invalid edit range"),
    ],
)
def test_compose_rejects_conflicting_or_invalid_spans(
    spans: list[tuple[int, int]],
    message: str,
) -> None:
    edits = [
        Edit(start=CharOffset(start), end=CharOffset(end), text="X")
        for start, end in spans
    ]
    with pytest.raises(ValueError, match=message):
        compose(edits, "abc")
