"""CommonMark H1--H6 Markdown block parser, source snapshots, and heading range index."""

# PEP 810 lazy imports (__lazy_modules__ stays compatible with pyscn).
__lazy_modules__ = [
    "markdown_it",
    "markdown_it.token",
    "mdit_py_plugins.front_matter",
]

import re
import unicodedata
from bisect import bisect_left
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache, cached_property
from operator import attrgetter
from typing import NamedTuple, NewType

from markdown_it import MarkdownIt
from markdown_it.token import Token
from mdit_py_plugins.front_matter import front_matter_plugin

from ..errors import ConflictError, Reason
from .edits import CharOffset, Edit, Edits, shift_offset
from .text import Span, line_offsets, source_lines

__all__ = [
    "COMMONMARK_DEPTH",
    "Headings",
    "LineIndex",
    "LineNumber",
    "OpenFence",
    "ParsedHeading",
    "ParsedSource",
    "parse_blocks",
]

COMMONMARK_DEPTH = 6
LineIndex = NewType("LineIndex", int)
LineNumber = NewType("LineNumber", int)


@dataclass(frozen=True, slots=True, kw_only=True)
class ParsedHeading:
    """Separate the direct body from the subtree so edits can preserve children.

    All ranges use zero-based line indices with exclusive ends.
    """

    level: int
    title: str
    visible_title: str
    list_items: tuple[int, ...]
    list_item_end: LineIndex | None
    start: LineIndex
    body_start: LineIndex
    body_end: LineIndex
    end: LineIndex
    ends_in_fence: bool

    @property
    def atx(self) -> str:
        """Render a selector spelling even when the source uses Setext underlines."""
        return f"{'#' * self.level} {self.title}"


type Headings = tuple[ParsedHeading, ...]


@cache
def _markdown_parser() -> MarkdownIt:
    """Build and cache the CommonMark H1-H6 and frontmatter block parser."""
    return MarkdownIt("commonmark", {"inline_definitions": True}).use(
        front_matter_plugin
    )


def parse_blocks(text: str) -> list[Token]:
    """Parse Markdown blocks with CommonMark H1-H6 and frontmatter rules."""
    return _markdown_parser().parse(text)


def _closed_fence(token: Token, last_line: str) -> bool:
    """Check whether a terminal fence token has an explicit closing marker line."""
    start, end = token.require_map()
    if end <= start + 1:
        return False
    marker = token.markup
    pattern = rf"{re.escape(marker[0])}{{{len(marker)},}}[ \t]*"
    if not token.level:
        return bool(re.fullmatch(r" {0,3}" + pattern, last_line))
    # A nested closed fence can have a blockquote or list prefix.
    content_lines = token.content.count("\n") + int(
        bool(token.content) and not token.content.endswith("\n")
    )
    return content_lines < end - start - 1 and bool(
        re.fullmatch(r"[ \t>]*" + pattern, last_line)
    )


class OpenFence(NamedTuple):
    """Remember the start line and container depth of a trailing unclosed code fence."""

    markup: str
    nested: bool
    line: LineNumber

    @classmethod
    def at_end(cls, text: str) -> OpenFence | None:
        """Parse a detached fragment when no document outline is available."""
        return _terminal_open_fence(parse_blocks(text), source_lines(text))

    def refuse(self) -> None:
        """Reject inserting or moving content after an unclosed code fence."""
        raise ConflictError(
            Reason.CONSTRAINT,
            f"Cannot insert or move content after unclosed code fence (line {self.line})",
        )


def _terminal_open_fence(
    tokens: Sequence[Token], lines: Sequence[str]
) -> OpenFence | None:
    """Identify a fence that would absorb content appended to these lines."""
    for token in reversed(tokens):
        if token.type != "fence":
            continue
        start, end = token.require_map()
        if end != len(lines):
            continue
        if _closed_fence(token, lines[end - 1]):
            return None
        return OpenFence(token.markup, bool(token.level), LineNumber(start + 1))
    return None


def _walk_list_items(
    tokens: Sequence[Token],
) -> tuple[dict[int, tuple[range, ...]], dict[LineIndex, tuple[LineIndex, ...]]]:
    """Collect enclosing list-item ranges for headings and opener chains for each list item."""
    items: list[range] = []
    heading_owners: dict[int, tuple[range, ...]] = {}
    item_openers: dict[LineIndex, tuple[LineIndex, ...]] = {}
    for token in tokens:
        if token.type == "list_item_open":
            span = range(*token.require_map())
            item_openers[LineIndex(span.start)] = tuple(
                LineIndex(item.start) for item in items
            )
            items.append(span)
        elif token.type == "list_item_close":
            items.pop()
        elif token.type == "heading_open" and items:
            heading_owners[token.require_map()[0]] = tuple(items)
    return heading_owners, item_openers


def _visible_title(inline: Token) -> str:
    """Keep heading text, inline code and image alt text without formatting markers."""
    return "".join(
        child.content
        for child in inline.children or ()
        if child.type in ("text", "code_inline", "image")
    )


def _sections_from_tokens(
    tokens: Sequence[Token],
    *,
    line_count: int,
    list_items: dict[int, tuple[range, ...]] | None = None,
) -> list[ParsedHeading]:
    """Reuse a block parse without retaining its mutable tokens in the index."""
    if list_items is None:
        list_items, _ = _walk_list_items(tokens)
    fence_ends = {t.require_map()[1] for t in tokens if t.type == "fence"}
    result: list[ParsedHeading] = []
    # Walking backwards makes the next heading at each level known. The nearest
    # heading ends the body, while only a peer or ancestor ends the section.
    next_start = [LineIndex(line_count)] * COMMONMARK_DEPTH
    quote_depth = 0
    for index in reversed(range(len(tokens))):
        token = tokens[index]
        if token.type == "blockquote_close":
            quote_depth += 1
        elif token.type == "blockquote_open":
            quote_depth -= 1
        elif token.type == "heading_open" and not quote_depth:
            start, body_start = map(LineIndex, token.require_map())
            level = int(token.tag[1:])
            end = min(next_start[:level])
            owners = list_items.get(start, ())
            inline = tokens[index + 1]
            result.append(
                ParsedHeading(
                    level=level,
                    title=inline.content,
                    visible_title=_visible_title(inline),
                    list_items=tuple(item.start for item in owners),
                    list_item_end=LineIndex(owners[-1].stop) if owners else None,
                    start=start,
                    body_start=body_start,
                    body_end=min(next_start),
                    end=end,
                    ends_in_fence=end in fence_ends,
                )
            )
            next_start[level - 1] = start
    result.reverse()
    return result


@dataclass(frozen=True)
class ParsedSource:
    """Keep CommonMark H1-H6 structure and character offsets tied to one source revision."""

    text: str
    lines: tuple[str, ...]

    @cached_property
    def _tokens(self) -> tuple[Token, ...]:
        """Parse block tokens once per source revision for outline and code-block spans."""
        return tuple(parse_blocks(self.text))

    @cached_property
    def _outline(
        self,
    ) -> tuple[Headings, OpenFence | None, dict[LineIndex, tuple[LineIndex, ...]]]:
        """Derive headings, open fence, and list-item opener chains from cached tokens."""
        tokens = list(self._tokens)
        list_items, item_openers = _walk_list_items(tokens)
        parsed = _sections_from_tokens(
            tokens, line_count=len(self.lines), list_items=list_items
        )
        return tuple(parsed), _terminal_open_fence(tokens, self.lines), item_openers

    @property
    def headings(self) -> Headings:
        """Only section operations need a heading index."""
        return self._outline[0]

    @property
    def list_item_openers(self) -> dict[LineIndex, tuple[LineIndex, ...]]:
        """Map each list-item start line index to its enclosing opener line indexes."""
        return self._outline[2]

    def open_fence_at(self, end: CharOffset) -> OpenFence | None:
        """Reuse terminal fence information only for the exact document end."""
        if end != len(self.text):
            return OpenFence.at_end(self.text[:end])
        return self._outline[1]

    def _heading_index(self, line: LineIndex) -> int:
        """Locate the insertion index of a heading starting at or after line."""
        return bisect_left(self.headings, line, key=attrgetter("start"))

    def heading_at(self, start: LineIndex) -> ParsedHeading | None:
        """Find a heading starting on this exact line."""
        index = self._heading_index(start)
        if index < len(self.headings) and self.headings[index].start == start:
            return self.headings[index]
        return None

    @cached_property
    def slugs(self) -> tuple[str, ...]:
        """Approximate GitHub anchors from visible heading text with unique numeric suffixes."""
        used: set[str] = set()
        suffixes: Counter[str] = Counter()
        result: list[str] = []
        for heading in self.headings:
            title = heading.visible_title.lower()
            base = "".join(
                "-" if c == " " else c
                for c in title
                if c in " -_" or unicodedata.category(c)[0] in "LMN"
            )
            slug = base
            while slug in used:
                suffixes[base] += 1
                slug = f"{base}-{suffixes[base]}"
            used.add(slug)
            result.append(slug)
        return tuple(result)

    @classmethod
    def fragment(cls, text: str) -> ParsedSource:
        """Bind LF-normalized text and derived source lines into one parsed source."""
        return cls(text, source_lines(text))

    @cached_property
    def _starts(self) -> tuple[int, ...]:
        """Precompute character start offsets for every line plus EOF."""
        return line_offsets(self.text, self.lines)

    def offset(self, line: LineIndex) -> CharOffset:
        """Convert a zero-based line index to a character offset, including EOF."""
        if not 0 <= line <= len(self.lines):
            raise IndexError(line)
        return CharOffset(self._starts[line])

    def slice(self, start_line: LineIndex, end_line: LineIndex) -> str:
        """Return the half-open line range, preserving its original LF separators."""
        return self.text[self.offset(start_line) : self.offset(end_line)]

    def code_block_spans(self) -> tuple[Span, ...]:
        """Return half-open character ranges for fenced and indented code blocks."""
        spans: list[Span] = []
        for token in self._tokens:
            if token.type in ("fence", "code_block"):
                first, last = token.require_map()
                spans.append(
                    (self.offset(LineIndex(first)), self.offset(LineIndex(last)))
                )
        return tuple(spans)

    def heading_text(self, heading: ParsedHeading) -> str:
        """Preserve the heading's Markdown syntax and final newline, if present."""
        return self.slice(heading.start, heading.body_start)

    def body_text(self, heading: ParsedHeading) -> str:
        """Return the direct body with its separators, excluding child sections."""
        return self.slice(heading.body_start, heading.body_end)

    def crosses_list_item(self, heading: ParsedHeading, edits: Edits) -> bool:
        """Check whether any edit alters non-whitespace text past the owning list item end."""
        if heading.list_item_end is None:
            return False
        limit = self.offset(heading.list_item_end) - self.offset(heading.body_start)
        source = self.body_text(heading)
        return any(
            source[max(edit.start, limit) : edit.end].strip(" \t\n")
            for edit in edits
            if edit.end > limit
        )

    def untouched_list_items_preserved(
        self, heading: ParsedHeading, after: ParsedSource, edits: Edits
    ) -> bool:
        """Check whether unedited list items in the section keep their enclosing list nesting."""
        start = self.offset(heading.body_start)
        absolute = tuple(
            Edit(
                start=CharOffset(start + edit.start),
                end=CharOffset(start + edit.end),
                text=edit.text,
            )
            for edit in edits
        )
        live = after.list_item_openers

        def project(line: LineIndex) -> LineIndex:
            """Map a pre-edit line index to its shifted post-edit line index."""
            offset = shift_offset(absolute, self.offset(line))
            return LineIndex(after.text.count("\n", 0, offset))

        def untouched(line: LineIndex) -> bool:
            """Check whether a line's character span does not overlap any applied edit."""
            left = self.offset(line)
            right = self.offset(LineIndex(line + 1))
            return not any(edit.start < right and left < edit.end for edit in absolute)

        return all(
            live.get(project(line)) == tuple(map(project, parents))
            for line, parents in self.list_item_openers.items()
            if line >= heading.body_start and untouched(line)
        )
