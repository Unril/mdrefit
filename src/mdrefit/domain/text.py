"""Handle UTF-8 line-ending decoding, LF-delimited lines, and half-open character spans."""

import re
from bisect import bisect_right
from codecs import BOM_UTF8
from collections.abc import Sequence
from itertools import accumulate
from operator import itemgetter
from typing import Literal

from ..common import check_file_size
from ..errors import StorageError, StorageErrorCode
from .edits import CharOffset

__all__ = [
    "Span",
    "contains_offset",
    "decode_utf8_text",
    "line_count",
    "line_offsets",
    "merge_overlapping_spans",
    "missing_blank_separator",
    "occurrences",
    "source_lines",
    "split_lines_keepends",
]

type Span = tuple[CharOffset, CharOffset]


def decode_utf8_text(raw: bytes) -> tuple[str, bool, Literal["\n", "\r\n"]]:
    """Decode UTF-8 within MAX_FILE_BYTES with uniform LF/CRLF endings, returning LF text, BOM flag, and EOL."""
    check_file_size(len(raw))
    crlf_count = raw.count(b"\r\n")
    if raw.count(b"\r") > crlf_count:
        raise StorageError(
            StorageErrorCode.UNSUPPORTED_LINE_ENDINGS, "bare CR line ending"
        )
    if crlf_count and raw.count(b"\n") > crlf_count:
        raise StorageError(
            StorageErrorCode.UNSUPPORTED_LINE_ENDINGS,
            "mixed LF and CRLF line endings",
        )
    try:
        text = raw.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeDecodeError as error:
        raise StorageError(
            StorageErrorCode.DECODE_ERROR,
            f"UTF-8 decode error at byte {error.start}: {error.reason}.",
        ) from error
    return text, raw.startswith(BOM_UTF8), "\r\n" if crlf_count else "\n"


def occurrences(text: str, value: str, *, overlapping: bool = False) -> list[int]:
    """Return match start offsets, covering every boundary when `value` is empty."""
    if not value:
        return list(range(len(text) + 1))
    result: list[int] = []
    start = 0
    step = 1 if overlapping else len(value)
    while (index := text.find(value, start)) != -1:
        result.append(index)
        start = index + step
    return result


def line_count(text: str) -> int:
    """Count LF-delimited lines, including a final unterminated line."""
    return text.count("\n") + int(bool(text) and not text.endswith("\n"))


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
        starts = [0, *(match.end() for match in re.finditer("\n", text))]
        if starts[-1] != len(text):
            starts.append(len(text))
        return tuple(starts)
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
