"""Translate a V4A update patch to exact, scoped Markdown body edits."""

# Update parsing adapted from the OpenAI Agents SDK:
# https://github.com/openai/openai-agents-python/blob/6d49dda977db72e14eb47e0aebfd1e0436b09f1a/src/agents/apply_diff.py
#
# MIT License
#
# Copyright (c) 2025 OpenAI
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

from collections import Counter
from collections.abc import Iterable

from more_itertools import one, rlocate

from ..errors import ConflictError, InputError, InputErrorCode, Reason
from .changes import TextSlice
from .edits import CharOffset, Edit, Edits
from .intents import (
    HunkConstraints,
    Update,
    UpdateContext,
    UpdateScope,
)
from .markdown import LineIndex
from .paths import VfsPath
from .text import line_offsets, source_lines

__all__ = [
    "anchor_context",
    "parse_v4a",
    "resolve_hunks",
]

_END_FILE = "*** End of File"
_REJECTED_ENVELOPES = (
    "*** Begin Patch",
    "*** Update File:",
    "*** Add File:",
    "*** Delete File:",
)


def _reject_header_or_envelope(lines: tuple[str, ...], index: int) -> None:
    """Reject git diff headers and outer patch envelopes with INVALID_OPERATION."""
    raw = lines[index]
    if raw.startswith(_REJECTED_ENVELOPES) or (
        raw.startswith("--- ")
        and index + 1 < len(lines)
        and lines[index + 1].startswith("+++ ")
    ):
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"Unsupported patch header or envelope: {raw!r}",
        )


def _read_anchors(lines: tuple[str, ...], index: int) -> tuple[tuple[str, ...], int]:
    """Consume consecutive @@ hunk headers starting at index and return anchor texts with next line."""
    _reject_header_or_envelope(lines, index)
    if lines[index] == "@@":
        return (), index + 1
    anchors: list[str] = []
    while index < len(lines) and lines[index].startswith("@@"):
        if lines[index] == "@@":
            break
        if not (lines[index].startswith("@@ ") and lines[index][3:].strip()):
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                f"Invalid V4A anchor header: {lines[index]!r}",
            )
        anchors.append(lines[index][3:])
        index += 1
    return tuple(anchors), index


def _read_hunk(lines: tuple[str, ...], index: int) -> tuple[str, str, int]:
    """Collect one non-empty hunk's old and new LF-terminated line blocks up to the next header or EOF."""
    old: list[str] = []
    new: list[str] = []
    while index < len(lines):
        raw = lines[index]
        if raw.startswith("@@") or raw == _END_FILE:
            break
        _reject_header_or_envelope(lines, index)
        line = raw or " "
        if line[0] not in " +-":
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                f"Invalid V4A patch line: {raw!r}",
            )
        if line[0] != "+":
            old.append(line[1:] + "\n")
        if line[0] != "-":
            new.append(line[1:] + "\n")
        index += 1
    if not old and not new:
        raise InputError(InputErrorCode.INVALID_OPERATION, "Empty V4A hunk")
    return "".join(old), "".join(new), index


def parse_v4a(target: VfsPath, patch: str) -> tuple[Update, ...]:
    """Return ordered ALL (document) or BODY (section) updates containing complete LF-terminated lines."""
    patch = patch.replace("\r\n", "\n")
    if not patch.strip("\n") or "\r" in patch:
        raise InputError(
            InputErrorCode.INVALID_OPERATION, "Empty V4A patch or invalid line ending"
        )
    lines = source_lines(patch)
    _, tail = target.split_virtual()
    scope = UpdateScope.BODY if tail else UpdateScope.ALL
    updates: list[Update] = []
    index = 0
    while index < len(lines):
        anchors, content_start = _read_anchors(lines, index)
        if updates and content_start == index:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "Each subsequent V4A hunk requires a header",
            )
        old, new, index = _read_hunk(lines, content_start)
        eof = index < len(lines) and lines[index] == _END_FILE
        if eof:
            index += 1
            if index != len(lines):
                raise InputError(
                    InputErrorCode.INVALID_OPERATION, "V4A hunk follows EOF"
                )
        updates.append(
            Update(
                target=target,
                scope=scope,
                old=old,
                new=new,
                context=UpdateContext(hunk=HunkConstraints(anchors, eof)),
            )
        )
    return tuple(updates)


def _anchor_ends(
    lines: tuple[str, ...], anchors: tuple[str, ...], cursor: LineIndex
) -> list[int]:
    """Return exact anchor gaps reachable from this hunk's source cursor."""
    if not anchors:
        return [cursor]
    first = cursor
    try:
        for anchor in anchors[:-1]:
            first = LineIndex(lines.index(anchor, first) + 1)
    except ValueError as exc:
        raise ConflictError(Reason.MISSING, "V4A anchor sequence not found") from exc
    ends = [i + 1 for i in range(first, len(lines)) if lines[i] == anchors[-1]]
    if not ends:
        raise ConflictError(Reason.MISSING, "V4A anchor not found")
    return ends


def _unique_start(candidates: Iterable[int]) -> LineIndex:
    """Require exactly one matching start line, distinguishing missing from ambiguous matches."""
    return LineIndex(
        one(
            candidates,
            too_short=ConflictError(Reason.MISSING, "V4A hunk has no exact match"),
            too_long=ConflictError(
                Reason.AMBIGUOUS, "V4A hunk has multiple exact matches"
            ),
        )
    )


def _hunk_start(
    lines: tuple[str, ...],
    old: tuple[str, ...],
    cursor: LineIndex,
    constraints: HunkConstraints,
) -> LineIndex:
    """Locate the unique starting line of one hunk from cursor under its anchor and EOF constraints."""
    anchor_ends = _anchor_ends(lines, constraints.anchors, cursor)
    first = anchor_ends[0]
    last = len(lines) - len(old)
    if constraints.eof:
        return _unique_start(i for i in (last,) if i >= first and lines[i:] == old)
    if old:
        return _unique_start(
            i for i in range(first, last + 1) if lines[i : i + len(old)] == old
        )
    if not constraints.anchors:
        raise ConflictError(
            Reason.AMBIGUOUS, "V4A insertion requires context, an anchor or EOF"
        )
    return _unique_start(anchor_ends)


def anchor_context(
    endpoint: TextSlice, anchors: frozenset[str]
) -> tuple[tuple[str, ...], Counter[str], Counter[str]] | None:
    """Locate a hunk relative to named lines without retaining line ordinals."""
    prefix = source_lines(endpoint.source[: endpoint.start])
    anchor = next(rlocate(prefix, anchors.__contains__), None)
    if anchor is None:
        return None
    return (
        prefix[anchor:],
        Counter(line for line in prefix if line in anchors),
        Counter(line for line in source_lines(endpoint.source) if line in anchors),
    )


def _constraints(update: Update) -> HunkConstraints:
    """Validate that update is a line-complete BODY or document ALL V4A hunk and return its constraints."""
    constraints = update.context.hunk if update.context is not None else None
    if constraints is None or update.scope not in (UpdateScope.BODY, UpdateScope.ALL):
        raise ConflictError(Reason.CONSTRAINT, "Expected a V4A hunk")
    if any(value and not value.endswith("\n") for value in (update.old, update.new)):
        raise ConflictError(Reason.CONSTRAINT, "V4A hunk must contain complete lines")
    return constraints


def _at_unterminated_end(new: str, *, append: bool, previous: str) -> str:
    """Keep the original missing LF while separating any appended lines."""
    if not new:
        return ""
    separator = "\n" if append and previous != "\n" else ""
    return separator + new[:-1]


def resolve_hunks(body: str, updates: tuple[Update, ...]) -> Edits:
    """Resolve all hunks in the same LF-normalized body, returning character offsets."""
    lines = source_lines(body)
    offsets = line_offsets(body, lines)

    edits: list[Edit] = []
    cursor = LineIndex(0)
    last_character = "\n"  # An empty prefix needs no separator before an insertion.
    for update in updates:
        constraints = _constraints(update)
        if update.old is None:
            raise ConflictError(Reason.CONSTRAINT, "V4A hunk requires old text")
        old = source_lines(update.old)
        start = _hunk_start(lines, old, cursor, constraints)
        end = LineIndex(start + len(old))
        left, right = CharOffset(offsets[start]), CharOffset(offsets[end])
        if left == right and edits and edits[-1].start == edits[-1].end == left:
            raise ConflictError(Reason.AMBIGUOUS, "V4A hunks insert at the same gap")

        new = update.new
        if start > cursor:
            last_character = body[left - 1]
        if body and right == len(body) and not body.endswith("\n"):
            new = _at_unterminated_end(
                new, append=left == right, previous=last_character
            )
        if new:
            last_character = new[-1]
        edits.append(Edit(start=left, end=right, text=new))
        cursor = end
    return tuple(edits)
