import pytest

from mdrefit.domain.changes import TextSlice
from mdrefit.domain.documents import Fragment
from mdrefit.domain.edits import CharOffset, Edit, compose, inverse, shift_offset
from mdrefit.domain.intents import UpdateContext
from mdrefit.domain.markdown import LineIndex, ParsedSource
from mdrefit.domain.matching import exact_position
from mdrefit.domain.paths import VfsPath
from mdrefit.errors import Reason
from tests.assertions import raises_conflict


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
