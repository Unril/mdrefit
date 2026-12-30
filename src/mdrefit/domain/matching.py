"""Scope-aware text matching and contextual location over pure text slices."""

from collections.abc import Callable
from functools import cache

from ..errors import ConflictError, Reason
from .changes import (
    DerivedKind,
    ReplayMode,
    TextChange,
    TextSlice,
)
from .documents import (
    Fragment,
    Heading,
)
from .edits import CharOffset, Edit, Edits, inverse
from .intents import (
    Update,
    UpdateContext,
    UpdateScope,
)
from .links import relabeled_destinations
from .text import Span, occurrences

__all__ = [
    "context_position",
    "exact_position",
    "is_heading_level_edit",
    "replacement_starts",
    "resolve_inverse",
    "scoped_locator",
    "substitution_edits",
]


def substitution_edits(
    operation: Update, starts: list[int], *, at_file_start: bool = False
) -> Edits:
    """Build non-overlapping edits covering len(operation.old) at each start offset."""
    assert operation.old is not None
    old_len = len(operation.old)
    return tuple(
        Edit(
            start=CharOffset(start),
            end=CharOffset(start + old_len),
            text=(
                operation.replacement.removeprefix("\ufeff")
                if at_file_start and start == 0
                else operation.replacement
            ),
        )
        for start in starts
    )


def is_heading_level_edit(heading: Heading, edits: Edits) -> bool:
    """Report whether any edit intersects an ATX `#` marker prefix or Setext underline."""
    _, (level_start, level_end) = heading.regions()
    return any(edit.start < level_end and edit.end > level_start for edit in edits)


def _matches(text: str, value: str, excluded: tuple[Span, ...]) -> list[int]:
    """Walk non-overlapping matches and sorted, merged exclusions in source order."""
    starts = occurrences(text, value)
    if not excluded:
        return starts
    eligible: list[int] = []
    index = 0
    for start in starts:
        while index < len(excluded) and excluded[index][1] <= start:
            index += 1
        if index == len(excluded) or start + len(value) <= excluded[index][0]:
            eligible.append(start)
    return eligible


def replacement_starts(
    text: str,
    operation: Update,
    *,
    heading: Heading | None = None,
    excluded: tuple[Span, ...] = (),
) -> list[int]:
    """Return non-overlapping offsets outside excluded, clipped to the heading for HEADING and context."""
    assert operation.old is not None
    old_len = len(operation.old)
    matches = _matches(text, operation.old, excluded)
    if operation.context is not None:
        context = operation.context
        matches = [
            start for start in matches if context.matches(text, start, start + old_len)
        ]
    if operation.scope == UpdateScope.HEADING:
        assert heading is not None
        (title_start, title_end), (level_start, level_end) = heading.regions()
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


def _matches_context_boundary(
    text: str,
    endpoint: TextSlice,
    start: int,
    *,
    left: int,
    right: int,
    required: UpdateContext | None,
) -> bool:
    """Verify line and file boundaries around this occurrence, including empty gaps."""
    if start > 0 and text[start - 1] != "\n":
        return False
    if not endpoint.value and endpoint.start == 0 and start != 0:
        return False
    gap_at_end = not endpoint.value and endpoint.end == len(endpoint.source)
    end = start + right - left
    if gap_at_end and end != len(text):
        return False
    if (
        not endpoint.source.endswith("\n", left, right)
        and end < len(text)
        and text[end] != "\n"
    ):
        return False
    position = start + endpoint.start - left
    return required is None or required.matches(
        text, position, position + len(endpoint.value)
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
    right = source.find("\n", endpoint.end)
    right = len(source) if right == -1 else right + 1
    matches = [
        start + endpoint.start - left
        for start in occurrences(text, source[left:right], overlapping=True)
        if _matches_context_boundary(
            text, endpoint, start, left=left, right=right, required=required
        )
    ]
    if len(matches) != 1:
        raise ConflictError(
            Reason.AMBIGUOUS, "Exact contextual occurrence cannot be proved"
        )
    return CharOffset(matches[0])


def exact_position(
    text: str,
    endpoint: TextSlice,
    required: UpdateContext | None = None,
    *,
    relabeled: dict[CharOffset, CharOffset] | None = None,
) -> CharOffset:
    """Use identical text or a proven label-only shift, otherwise verify both contexts."""
    if text == endpoint.source:
        return endpoint.start
    if relabeled and endpoint.start in relabeled:
        return relabeled[endpoint.start]
    # A unique survivor need not be the reviewed occurrence.
    if context_position(endpoint.source, endpoint, required) != endpoint.start:
        raise ConflictError(
            Reason.AMBIGUOUS, "Exact context selects a different source offset"
        )
    return context_position(text, endpoint, required)


def _verify_postimage(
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


def scoped_locator(
    text: str, excluded: tuple[Span, ...]
) -> Callable[[TextSlice, str], CharOffset]:
    """Share scans of the live and reviewed fragments across edits in one change."""

    @cache
    def checked(source: str, exclusions: tuple[Span, ...], value: str) -> list[int]:
        if not value:
            return []
        hits = _matches(text, value, excluded)
        if len(hits) != len(_matches(source, value, exclusions)):
            raise ConflictError(Reason.MODIFIED, "Scoped occurrence count changed")
        return hits

    def locate(reviewed: TextSlice, other: str) -> CharOffset:
        matches = checked(reviewed.source, reviewed.excluded, reviewed.value)
        checked(reviewed.source, reviewed.excluded, other)
        if len(matches) == 1 and other:
            candidate = matches[0]
            if not _matches_local_context(
                reviewed.source, reviewed.start, text, candidate, len(reviewed.value)
            ):
                raise ConflictError(
                    Reason.MODIFIED, "Scoped occurrence context changed"
                )
            if not reviewed.overlaps_at(text, candidate, other):
                return CharOffset(candidate)
        return exact_position(text, reviewed)

    return locate


def resolve_inverse(
    change: TextChange,
    text: str,
    excluded: tuple[Span, ...] = (),
    *,
    retry: bool = False,
) -> tuple[Edits, list[tuple[TextSlice, CharOffset]]]:
    """Rebind a whole splice against one live revision for retry or undo."""
    locate = scoped_locator(text, excluded)
    positions: list[CharOffset] = []
    links: list[tuple[TextSlice, CharOffset]] = []
    relabeled: dict[CharOffset, CharOffset] = {}
    for edit, after in change.after_slices(retry=retry):
        if (
            not positions
            and change.fragment == Fragment.REFERENCES
            and text
            and not after.source
        ):
            raise ConflictError(
                Reason.MODIFIED, "Removed closing definitions were replaced"
            )
        if not positions and change.derived_kind == DerivedKind.LINK_REPAIR:
            relabeled = relabeled_destinations(after.source, text)
        if text == after.source or change.replay_mode is ReplayMode.EXACT:
            start = exact_position(text, after, change.context, relabeled=relabeled)
        else:
            original = change.source[edit.start : edit.end]
            start = locate(after, original)
        _verify_postimage(change, after, text, start, excluded)
        if change.scope == UpdateScope.FILE_LINK:
            links.append((after, start))
        positions.append(start)
    return inverse(change.edits, change.source, positions=positions), links
