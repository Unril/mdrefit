"""Handle UTF-8 line-ending decoding, LF-delimited lines, and half-open character spans."""

from bisect import bisect_right
from collections.abc import Sequence
from itertools import accumulate
from operator import itemgetter

from .edits import CharOffset

__all__ = [
    "Span",
    "contains_offset",
    "line_offsets",
    "merge_overlapping_spans",
    "missing_blank_separator",
    "source_lines",
    "split_lines_keepends",
]

type Span = tuple[CharOffset, CharOffset]


def source_lines(text: str) -> tuple[str, ...]:
    """A final LF terminates the last line, even when that line is blank."""
    return tuple(text.removesuffix("\n").split("\n")) if text else ()


def split_lines_keepends(source: str) -> list[str]:
    """Split strictly on LF (`\\n`) preserving trailing LFs and ignoring Unicode/control breaks."""
    if not source:
        return []
    parts = source.split("\n")
    lines = [f"{part}\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def line_offsets(text: str, lines: Sequence[str] | None = None) -> tuple[int, ...]:
    """Precompute character start offsets for every line plus an EOF sentinel."""
    if lines is None:
        lines = source_lines(text)
    starts = list(accumulate((len(line) + 1 for line in lines), initial=0))
    starts[-1] = len(text)  # The last line may have no terminator.
    return tuple(starts)


def missing_blank_separator(text: str) -> str:
    """Return only the suffix needed to reach two trailing LFs."""
    if text.endswith("\n\n"):
        return ""
    return "\n" if text.endswith("\n") else "\n\n"


def contains_offset(spans: Sequence[Span], offset: int) -> bool:
    """Test membership in sorted, nonoverlapping half-open spans."""
    index = bisect_right(spans, offset, key=itemgetter(0))
    return index > 0 and offset < spans[index - 1][1]


def merge_overlapping_spans(spans: Sequence[Span]) -> list[Span]:
    """Merge overlapping spans in source order, preserving adjacent spans."""
    merged: list[Span] = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged
