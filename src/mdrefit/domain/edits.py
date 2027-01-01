"""Compose and reverse changes expressed in the original character coordinates."""

from collections.abc import Sequence
from dataclasses import dataclass
from operator import attrgetter
from typing import NewType

from ..errors import ConflictError, Reason

__all__ = [
    "CharOffset",
    "Edit",
    "Edits",
    "apply_edits",
    "compose",
    "inverse",
    "normalize_edits",
    "shift_offset",
]

CharOffset = NewType("CharOffset", int)


@dataclass(frozen=True, slots=True, kw_only=True)
class Edit:
    """Keep replacements independent of the order in which they are planned.

    The half-open character range refers to the original text. An empty
    range inserts text at that position.
    """

    start: CharOffset
    end: CharOffset
    text: str

    @property
    def delta(self) -> int:
        """Return the signed length change introduced by this replacement."""
        return len(self.text) - (self.end - self.start)

    def contains(self, offset: CharOffset) -> bool:
        """Test whether offset falls within the replaced half-open span."""
        return self.start <= offset < self.end


type Edits = tuple[Edit, ...]


def apply_edits(source: str, edits: Edits) -> str:
    """Apply a fragment's edits, reporting invalid ranges as edit conflicts."""
    try:
        return compose(edits, source)
    except ValueError as exc:
        raise ConflictError(Reason.CONSTRAINT, str(exc)) from exc


def _ordered(edits: Sequence[Edit]) -> list[Edit]:
    """Sort edits by original start then end offset for single-pass composition and inversion."""
    return sorted(edits, key=attrgetter("start", "end"))


def normalize_edits(edits: Sequence[Edit], source: str) -> Edits:
    """Sort edits in source order and drop identity no-ops."""
    return tuple(
        edit for edit in _ordered(edits) if source[edit.start : edit.end] != edit.text
    )


def shift_offset(edits: Edits, offset: CharOffset) -> CharOffset:
    """Map a surviving character past edits ending at or before it."""
    return CharOffset(offset + sum(e.delta for e in edits if e.end <= offset))


def _append_inverse(
    result: list[Edit],
    start: CharOffset,
    end: CharOffset,
    original: CharOffset,
    previous_origin: CharOffset | None,
    removed: str,
) -> None:
    """Append one live-ordered inverse edit, merging same-gap deletions and rejecting overlaps."""
    if not result:
        result.append(Edit(start=start, end=end, text=removed))
        return
    prev = result[-1]
    if prev.start == prev.end == start == end:
        if previous_origin != original:
            raise ConflictError(
                Reason.AMBIGUOUS, "Distinct gaps now resolve to one position"
            )
        combined = result.pop().text + removed
    elif prev.end > start:
        raise ConflictError(Reason.AMBIGUOUS, "Reordered inverse edits overlap")
    else:
        combined = removed
    result.append(Edit(start=start, end=end, text=combined))


def inverse(
    edits: Edits, before_text: str, *, positions: Sequence[CharOffset] | None = None
) -> Edits:
    """Reverse composed edits, optionally at their verified positions in live text."""
    ordered = _ordered(edits)
    if positions is not None and len(positions) != len(ordered):
        raise ValueError(
            f"Expected {len(ordered)} inverse positions, got {len(positions)}"
        )
    items: list[tuple[CharOffset, CharOffset, CharOffset, int, str]] = []
    delta = 0
    for i, edit in enumerate(ordered):
        original = CharOffset(edit.start + delta)
        start = original if positions is None else positions[i]
        end = CharOffset(start + len(edit.text))
        removed = before_text[edit.start : edit.end]
        items.append((start, end, original, i, removed))
        delta += edit.delta
    # Sort by live coordinates so reordered prose produces ordered, disjoint inverse edits.
    items.sort(key=lambda item: (item[0], item[1], item[3]))
    result: list[Edit] = []
    previous_origin: CharOffset | None = None
    for start, end, original, _, removed in items:
        _append_inverse(result, start, end, original, previous_origin, removed)
        previous_origin = original
    return tuple(result)


def compose(edits: Sequence[Edit], text: str) -> str:
    """Apply disjoint edits in original coordinates; callers must pre-merge same-offset insertions."""
    chunks: list[str] = []
    cursor = 0
    last_insertion = None
    for edit in _ordered(edits):
        if not cursor <= edit.start <= edit.end <= len(text):
            raise ValueError("Overlapping or invalid edit range")
        if edit.start == edit.end:
            if edit.start == last_insertion:
                raise ValueError("Combine insertions at the same position")
            last_insertion = edit.start
        chunks.extend((text[cursor : edit.start], edit.text))
        cursor = edit.end
    chunks.append(text[cursor:])
    return "".join(chunks)
