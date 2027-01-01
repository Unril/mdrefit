"""Handle UTF-8 line-ending decoding, LF-delimited lines, and half-open character spans."""

import re
from bisect import bisect_right
from codecs import BOM_UTF8
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import accumulate
from operator import itemgetter
from typing import Literal

from ..common import check_file_size
from ..errors import InputError, InputErrorCode, StorageError, StorageErrorCode
from .edits import CharOffset

__all__ = [
    "FileTextFormat",
    "Span",
    "contains_offset",
    "decode_utf8",
    "is_escaped",
    "line_count",
    "line_offsets",
    "merge_overlapping_spans",
    "missing_blank_separator",
    "normalize_input",
    "occurrences",
    "source_lines",
    "split_lines_keepends",
]

type Span = tuple[CharOffset, CharOffset]


def decode_utf8(raw: bytes) -> str:
    """Keep BOM and line endings so error offsets count original file bytes."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise StorageError(
            StorageErrorCode.DECODE_ERROR,
            f"UTF-8 decode error at byte {error.start}: {error.reason}.",
        ) from error


@dataclass(frozen=True, slots=True)
class FileTextFormat:
    """UTF-8 BOM and uniform line-ending policy preserved across edits (LF default)."""

    bom: bool = False
    newline: Literal["\n", "\r\n"] = "\n"

    @staticmethod
    def detect_newline(raw: bytes) -> Literal["lf", "crlf", "cr", "mixed"] | None:
        """Inspect line breaks without requiring decodable or editable text."""
        if b"\r" not in raw:
            return "lf" if b"\n" in raw else None
        if b"\n" not in raw:
            return "cr"
        return (
            "crlf"
            if raw.count(b"\r") == raw.count(b"\r\n") == raw.count(b"\n")
            else "mixed"
        )

    @classmethod
    def decode(cls, raw: bytes) -> tuple[str, FileTextFormat]:
        """Decode UTF-8 to LF text and choose LF for a mixed file's next rewrite."""
        check_file_size(len(raw))
        text = decode_utf8(raw).removeprefix("\ufeff")
        style = cls.detect_newline(raw)
        if style == "cr":
            raise StorageError(
                StorageErrorCode.UNSUPPORTED_LINE_ENDINGS,
                "Bare CR line ending. Convert the file to LF or CRLF.",
            )
        return _normalize_breaks(text), cls(
            raw.startswith(BOM_UTF8), "\r\n" if style == "crlf" else "\n"
        )

    def encode(self, text: str) -> bytes:
        """Restore the captured UTF-8 BOM and line-ending style onto LF text."""
        assert "\r" not in text
        return (BOM_UTF8 if self.bom else b"") + text.replace(
            "\n", self.newline
        ).encode()


def _normalize_breaks(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def normalize_input(text: str) -> str:
    """Normalize external Markdown and selectors to the draft's LF convention."""
    if "\r" in text and "\n" not in text:
        raise InputError(InputErrorCode.INVALID_OPERATION, "Bare CR in Markdown input")
    return _normalize_breaks(text)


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
    """Compute line starts plus an EOF sentinel. Supply LF-stripped lines from source_lines()."""
    if lines is None:
        separator = r"\r\n?|\n" if "\r" in text else "\n"
        starts = [0, *(match.end() for match in re.finditer(separator, text))]
        if starts[-1] != len(text):
            starts.append(len(text))
        return tuple(starts)
    starts = list(accumulate((len(line) + 1 for line in lines), initial=0))
    starts[-1] = len(text)  # The last line may have no terminator.
    return tuple(starts)


def is_escaped(text: str, offset: int) -> bool:
    """Return True when an odd run of backslashes immediately precedes offset."""
    count = 0
    index = offset - 1
    while index >= 0 and text[index] == "\\":
        count += 1
        index -= 1
    return bool(count & 1)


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
