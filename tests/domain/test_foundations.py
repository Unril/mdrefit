import pytest

from mdrefit.domain.changes import TextSlice
from mdrefit.domain.documents import Fragment
from mdrefit.domain.edits import CharOffset, Edit, compose, inverse, shift_offset
from mdrefit.domain.intents import Insert, Update, UpdateContext, UpdateScope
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
        (b"a\r\nb\nc", StorageErrorCode.UNSUPPORTED_LINE_ENDINGS),
        (b"a\rb", StorageErrorCode.UNSUPPORTED_LINE_ENDINGS),
        (b"\xff\xfe\r\n\n", StorageErrorCode.DECODE_ERROR),
    ],
    ids=["mixed-crlf-lf", "bare-cr", "invalid-utf8"],
)
def test_file_text_format_rejects_bad_eol_and_utf8(
    raw: bytes, expected_code: StorageErrorCode
) -> None:
    """FileTextFormat.decode rejects mixed/bare-CR line endings and invalid UTF-8."""
    with raises_storage(expected_code):
        FileTextFormat.decode(raw)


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
