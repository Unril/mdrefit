"""Scope-aware text matching and contextual location over pure text slices."""

import re
from dataclasses import replace
from itertools import groupby

from ..errors import ConflictError, Reason
from .changes import (
    TextChange,
    TextSlice,
)
from .documents import (
    Fragment,
    MarkdownText,
    occurrences,
)
from .edits import CharOffset, Edit, Edits
from .intents import (
    Update,
    UpdateContext,
    UpdateScope,
)
from .markdown import ParsedSource
from .paths import VfsPath
from .text import Span

__all__ = [
    "change_groups",
    "context_position",
    "drifted_edits",
    "exact_position",
    "is_heading_level_edit",
    "merge_insertions",
    "replacement_starts",
    "scoped_position",
    "substitution_edits",
    "verify_postimage",
]


def substitution_edits(operation: Update, starts: list[int]) -> Edits:
    """Build non-overlapping edits covering len(operation.old) at each start offset."""
    assert operation.old is not None
    old_len = len(operation.old)
    return tuple(
        Edit(
            start=CharOffset(start), end=CharOffset(start + old_len), text=operation.new
        )
        for start in starts
    )


def _heading_regions(text: str) -> tuple[tuple[int, int], tuple[int, int]]:
    """Return `(title_span, level_marker_span)` for an ATX or Setext heading."""
    stripped = text.rstrip("\n")
    heading = ParsedSource.fragment(text).headings[0]
    if "\n" in stripped:
        first_line = heading.title.splitlines()[0] if heading.title else ""
        title_start = text.find(first_line)
        last_nl = stripped.rfind("\n")
        return (title_start, last_nl), (last_nl + 1, len(stripped))
    marker = re.search(rf"#{{{heading.level}}}(?=[ \t]|$)", text)
    assert marker is not None
    title_start = text.find(heading.title, marker.end())
    return (title_start, title_start + len(heading.title)), (
        marker.start(),
        marker.end(),
    )


def is_heading_level_edit(text: str, edits: Edits) -> bool:
    """Report whether any edit intersects an ATX `#` marker prefix or Setext underline."""
    _, (level_start, level_end) = _heading_regions(text)
    return any(edit.start < level_end and edit.end > level_start for edit in edits)


def replacement_starts(
    text: str, operation: Update, *, excluded: tuple[Span, ...] = ()
) -> list[int]:
    """Return non-overlapping offsets outside excluded, clipped to the heading for HEADING and context."""
    assert operation.old is not None
    old_len = len(operation.old)
    matches = MarkdownText(text).matches(operation.old, excluded=excluded)
    if operation.context is not None:
        context = operation.context
        matches = [
            start for start in matches if context.matches(text, start, start + old_len)
        ]
    if operation.scope == UpdateScope.HEADING:
        (title_start, title_end), (level_start, level_end) = _heading_regions(text)
        title_hits = [
            start
            for start in matches
            if title_start <= start and start + old_len <= title_end
        ]
        if title_hits:
            return title_hits
        stripped_len = len(text.rstrip("\n"))
        return [
            start
            for start in matches
            if start >= 0
            and start + old_len <= stripped_len
            and start < level_end
            and start + old_len > level_start
        ]
    return matches


def change_groups(
    changes: tuple[TextChange, ...], *, inverse: bool = False
) -> list[tuple[TextChange, ...]]:
    """Partition consecutive changes sharing owner, fragment and source, using after when inverse."""

    def key(change: TextChange) -> tuple[VfsPath, Fragment, str]:
        """Select the owner, fragment and source key from after on inverse replay or before otherwise."""
        endpoint = change.after if inverse else change.before
        return endpoint.owner, endpoint.fragment, endpoint.source

    return [tuple(group) for _, group in groupby(changes, key)]


def _matches_context_boundary(
    text: str,
    start: int,
    context: str,
    *,
    offset: int,
    value_len: int,
    at_bof: bool,
    at_eof: bool,
    required: UpdateContext | None,
) -> bool:
    """Verify line, BOF/EOF, and contextual constraints for one candidate slice."""
    if start > 0 and text[start - 1] != "\n":
        return False
    if at_bof and start != 0:
        return False
    if (at_eof or not context.endswith("\n")) and start + len(context) != len(text):
        return False
    return required is None or required.matches(
        text, start + offset, start + offset + value_len
    )


def context_position(
    text: str, endpoint: TextSlice, required: UpdateContext | None = None
) -> CharOffset:
    """Locate an exact occurrence, or prove both sides of a gap."""
    source = endpoint.source
    gap = not endpoint.value
    left = source.rfind("\n", 0, endpoint.start) + 1
    if gap and left == endpoint.start and left:
        left = source.rfind("\n", 0, left - 1) + 1
    at_bof = gap and endpoint.start == 0
    at_eof = gap and endpoint.end == len(source)
    right = source.find("\n", endpoint.end)
    right = len(source) if right == -1 else right + 1
    context = source[left:right]
    offset = endpoint.start - left
    matches = [
        start + offset
        for start in occurrences(text, context, overlapping=True)
        if _matches_context_boundary(
            text,
            start,
            context,
            offset=offset,
            value_len=len(endpoint.value),
            at_bof=at_bof,
            at_eof=at_eof,
            required=required,
        )
    ]
    if len(matches) != 1:
        raise ConflictError(
            Reason.AMBIGUOUS, "Exact contextual occurrence cannot be proved"
        )
    return CharOffset(matches[0])


def exact_position(
    text: str, endpoint: TextSlice, required: UpdateContext | None = None
) -> CharOffset:
    """Return endpoint.start for identical text, else prove both source and live offsets via context."""
    if text == endpoint.source:
        return endpoint.start
    # A unique survivor need not be the reviewed occurrence.
    if context_position(endpoint.source, endpoint, required) != endpoint.start:
        raise ConflictError(
            Reason.AMBIGUOUS, "Exact context selects a different source offset"
        )
    return context_position(text, endpoint, required)


def verify_postimage(
    change: TextChange,
    endpoint: TextSlice,
    text: str,
    start: CharOffset,
    excluded: tuple[Span, ...],
) -> None:
    """Raise ConflictError(MODIFIED) if context or relative excluded-span boundaries drifted at start."""
    if change.context is not None:
        change.context.verify(text, start, start + len(endpoint.value))
    if endpoint.protection_at(start, excluded) != endpoint.protection_at(
        endpoint.start, endpoint.excluded
    ):
        raise ConflictError(Reason.MODIFIED, "Committed Markdown protection changed")


def _local_left(text: str, start: int) -> str:
    """Return immediate preceding whitespace and word context on the same line."""
    line_start = text.rfind("\n", 0, start) + 1
    if start == line_start:
        return "\n"
    cursor = start
    while cursor > line_start and text[cursor - 1] in " \t":
        cursor -= 1
    while cursor > line_start and text[cursor - 1] not in " \t":
        cursor -= 1
    return text[cursor:start]


def _local_right(text: str, end: int) -> str:
    """Return immediate following whitespace and word context on the same line."""
    line_end = text.find("\n", end)
    limit = len(text) if line_end == -1 else line_end
    if end == limit:
        return "\n"
    cursor = end
    while cursor < limit and text[cursor] in " \t":
        cursor += 1
    while cursor < limit and text[cursor] not in " \t":
        cursor += 1
    return text[end:cursor]


def _matches_local_context(
    source: str, src_start: int, text: str, txt_start: int, length: int
) -> bool:
    """Verify the immediate same-line left and right neighborhoods match around a candidate."""
    return _local_left(source, src_start) == _local_left(
        text, txt_start
    ) and _local_right(source, src_start + length) == _local_right(
        text, txt_start + length
    )


def scoped_position(
    text: str, before: TextSlice, new: str, excluded: tuple[Span, ...]
) -> CharOffset:
    """Follow a unique match when counts and local context hold, else require exact line context."""
    live = MarkdownText(text)
    reviewed = MarkdownText(before.source)
    matches = live.matches(before.value, excluded=excluded) if before.value else []
    if before.value and len(matches) != len(
        reviewed.matches(before.value, excluded=before.excluded)
    ):
        raise ConflictError(Reason.MODIFIED, "Scoped match set changed")
    if new and len(live.matches(new, excluded=excluded)) != len(
        reviewed.matches(new, excluded=before.excluded)
    ):
        raise ConflictError(Reason.MODIFIED, "Scoped collision set changed")
    if len(matches) == 1 and new:
        candidate = matches[0]
        if not _matches_local_context(
            before.source, before.start, text, candidate, len(before.value)
        ):
            raise ConflictError(Reason.MODIFIED, "Scoped occurrence context changed")
        if not before.overlaps_at(text, candidate, new):
            return CharOffset(candidate)
    return exact_position(text, before)


def drifted_edits(
    text: str,
    pairs: list[tuple[TextSlice, TextSlice]],
    *,
    contextual: bool,
    context: UpdateContext | None,
    excluded: tuple[Span, ...],
) -> Edits:
    """Locate drifted pairs via exact context when contextual or scoped rules otherwise."""
    edits: list[Edit] = []
    for before, after in pairs:
        start = (
            exact_position(text, before, context)
            if contextual
            else scoped_position(text, before, after.value, excluded)
        )
        edits.append(
            Edit(
                start=start,
                end=CharOffset(start + len(before.value)),
                text=after.value,
            )
        )
    return tuple(edits)


def merge_insertions(edits: Edits, pairs: list[tuple[TextSlice, TextSlice]]) -> Edits:
    """Collapse zero-width insertions from one original offset; raise AMBIGUOUS if distinct gaps collide."""
    # Adjacent deletions collapse to one insertion point in the inverse.
    merged: list[Edit] = []
    previous_start = None
    for edit, (before, _) in zip(edits, pairs, strict=True):
        if merged and merged[-1].start == merged[-1].end == edit.start == edit.end:
            if previous_start != before.start:
                raise ConflictError(
                    Reason.AMBIGUOUS, "Distinct gaps now resolve to one position"
                )
            merged[-1] = replace(edit, text=merged[-1].text + edit.text)
        else:
            merged.append(edit)
        previous_start = before.start
    return tuple(merged)
