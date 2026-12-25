from codecs import BOM_UTF8

import pytest

from mdrefit.domain.edits import CharOffset, Edit, compose, inverse, shift_offset
from mdrefit.domain.markdown import LineIndex, ParsedSource
from mdrefit.storage.batch import FileTextFormat


def test_snapshot_coordinates_and_encoding() -> None:
    raw = BOM_UTF8 + "# A\r\né🙂\r\n## B".encode()
    text, fmt = FileTextFormat.decode(raw)
    snapshot = ParsedSource.fragment(text)
    assert [snapshot.offset(LineIndex(line)) for line in (1, 2, 3)] == [4, 7, 11]
    assert snapshot.slice(LineIndex(1), LineIndex(2)) == "é🙂\n"
    assert fmt.encode(snapshot.text) == raw


@pytest.mark.parametrize(
    ("raw", "count"), [(b"", 0), (b"\n", 1), (b"\r\n", 1), (b"\n\n", 2)]
)
def test_blank_lines_keep_their_source_coordinates(raw: bytes, count: int) -> None:
    text, _ = FileTextFormat.decode(raw)
    snapshot = ParsedSource.fragment(text)
    assert snapshot.lines == ("",) * count
    assert snapshot.offset(LineIndex(0)) == 0
    assert snapshot.slice(LineIndex(0), LineIndex(count)) == "\n" * count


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
