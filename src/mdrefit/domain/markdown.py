"""CommonMark H1-H6 Markdown block parser, source snapshots, and heading range index."""

# PEP 810 lazy imports (__lazy_modules__ stays compatible with pyscn).
__lazy_modules__ = [
    "markdown_it",
    "markdown_it.token",
    "mdit_py_plugins.front_matter",
]

import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cache, cached_property
from operator import attrgetter
from typing import NamedTuple, NewType

from attrs import field, frozen
from markdown_it import MarkdownIt
from markdown_it.token import Token
from mdit_py_plugins.front_matter import front_matter_plugin

from ..errors import ConflictError, Reason
from .edits import CharOffset, Edit, Edits, inverse, shift_offset
from .text import Span, line_count, line_offsets

__all__ = [
    "COMMONMARK_DEPTH",
    "Headings",
    "LineIndex",
    "LineNumber",
    "OpenFence",
    "ParsedHeading",
    "ParsedSource",
    "parse_blocks",
    "parse_reference_uses",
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
    inline_index: int
    list_items: tuple[int, ...]
    list_item_end: LineIndex | None
    start: LineIndex
    body_start: LineIndex
    body_end: LineIndex
    end: LineIndex

    @property
    def atx(self) -> str:
        """Render a selector spelling even when the source uses Setext underlines."""
        return f"{'#' * self.level} {self.title}"


type Headings = tuple[ParsedHeading, ...]
# attrs inspects cached property annotations while building slots. Keep Token lazy.
type _Tokens = tuple[Token, ...]


@cache
def _markdown_parser(*, inline: bool, frontmatter: bool) -> MarkdownIt:
    """Keep the block-only configuration separate from the full parser."""
    parser = MarkdownIt(
        "commonmark", {"inline_definitions": True, "store_labels": True}
    )
    if frontmatter:
        parser.use(front_matter_plugin)
    if not inline:
        parser.disable(["inline", "text_join"])
    return parser


def parse_blocks(
    text: str, *, inline: bool = True, frontmatter: bool = True
) -> list[Token]:
    """Parse CommonMark blocks, recognizing frontmatter only on complete inputs."""
    return _markdown_parser(inline=inline, frontmatter=frontmatter).parse(text)


def parse_reference_uses(text: str, labels: set[str]) -> Token:
    """Recheck an affected inline block with the lost labels available for resolution."""
    references = {label: {"href": "", "title": ""} for label in labels}
    parser = _markdown_parser(inline=True, frontmatter=False)
    return parser.parseInline(text, {"references": references})[0]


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
    content_lines = line_count(token.content)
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
        return _terminal_open_fence(
            parse_blocks(text, inline=False, frontmatter=False), text
        )

    def refuse(self) -> None:
        """Reject inserting or moving content after an unclosed code fence."""
        raise ConflictError(
            Reason.CONSTRAINT,
            f"Cannot insert or move content after unclosed code fence (line {self.line})",
        )


def _terminal_open_fence(tokens: Sequence[Token], text: str) -> OpenFence | None:
    """Identify a fence that would absorb content appended to these lines."""
    for token in reversed(tokens):
        if token.type != "fence":
            continue
        start, end = token.require_map()
        if end != line_count(text):
            return None
        last = len(text) - int(text.endswith("\n"))
        if _closed_fence(token, text[text.rfind("\n", 0, last) + 1 : last]):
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
    parts: list[str] = []
    for child in inline.children or ():
        if child.type in ("softbreak", "hardbreak"):
            parts.append(" ")
        elif child.type in ("text", "code_inline", "image"):
            parts.append(child.content)
    return "".join(parts)


def _sections_from_tokens(
    tokens: Sequence[Token],
    *,
    line_count: int,
    list_items: dict[int, tuple[range, ...]],
) -> list[ParsedHeading]:
    """Reuse a block parse without retaining its mutable tokens in the index."""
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
                    inline_index=index + 1,
                    list_items=tuple(item.start for item in owners),
                    list_item_end=LineIndex(owners[-1].stop) if owners else None,
                    start=start,
                    body_start=body_start,
                    body_end=min(next_start),
                    end=end,
                )
            )
            next_start[level - 1] = start
    result.reverse()
    return result


@frozen
class ParsedSource:
    """Keep CommonMark H1-H6 structure and character offsets tied to one source revision."""

    text: str
    inline: bool = True
    frontmatter: bool = field(default=True, kw_only=True)

    @classmethod
    def from_body(cls, text: str, *, inline: bool = True) -> ParsedSource:
        """Keep body coordinates exact even when the first line is a thematic break."""
        return cls(text, inline=inline, frontmatter=False)

    @cached_property
    def tokens(self) -> _Tokens:
        """Parse block tokens once per source revision for outline and code-block spans."""
        return tuple(
            parse_blocks(self.text, inline=self.inline, frontmatter=self.frontmatter)
        )

    @cached_property
    def definition_labels(self) -> frozenset[str]:
        """Return the parser's normalized names, collapsing shadowed definitions."""
        return frozenset(
            token.meta["id"] for token in self.tokens if token.type == "definition"
        )

    def reversed_definitions(self) -> Iterator[Token]:
        """Yield the closing run of top-level definitions from the end of the document."""
        for token in reversed(self.tokens):
            if token.type != "definition" or token.level:
                break
            yield token

    @cached_property
    def references_start(self) -> LineIndex | None:
        """Locate the first closing definition, including intervening blank lines."""
        start = None
        for token in self.reversed_definitions():
            start = LineIndex(token.require_map()[0])
        return start

    @cached_property
    def end(self) -> LineIndex:
        """Return the exclusive final line including an unterminated last line."""
        return LineIndex(line_count(self.text))

    @cached_property
    def content_end(self) -> LineIndex:
        """Stop the preamble and section tree before any closing definitions."""
        return self.end if self.references_start is None else self.references_start

    @cached_property
    def preamble_end(self) -> LineIndex:
        """Stop direct document text at the first heading or the end of ordinary content."""
        return self.headings[0].start if self.headings else self.content_end

    @cached_property
    def _lists(
        self,
    ) -> tuple[dict[int, tuple[range, ...]], dict[LineIndex, tuple[LineIndex, ...]]]:
        return _walk_list_items(self.tokens)

    @cached_property
    def headings(self) -> Headings:
        """Keep heading ranges and list ownership independent of inline processing."""
        return tuple(
            _sections_from_tokens(
                self.tokens,
                line_count=self.content_end,
                list_items=self._lists[0],
            )
        )

    @cached_property
    def _heading_starts(self) -> tuple[LineIndex, ...]:
        return tuple(heading.start for heading in self.headings)

    def heading_index_at(self, line: LineIndex) -> int | None:
        """Return the index of the heading owning zero-based `line`, or None in the preamble."""
        index = bisect_right(self._heading_starts, line) - 1
        return index if index >= 0 else None

    def parent_indices(self) -> Iterator[int | None]:
        """Yield the nearest preceding shallower heading for each heading in order."""
        parents: list[int] = []
        for index, heading in enumerate(self.headings):
            while parents and self.headings[parents[-1]].level >= heading.level:
                parents.pop()
            yield parents[-1] if parents else None
            parents.append(index)

    @property
    def _list_item_openers(self) -> Mapping[LineIndex, tuple[LineIndex, ...]]:
        """Map each list-item start line index to its enclosing opener line indexes."""
        return self._lists[1]

    @cached_property
    def _terminal_fence(self) -> OpenFence | None:
        return _terminal_open_fence(self.tokens, self.text)

    def open_fence_at(self, end: CharOffset) -> OpenFence | None:
        """Reuse terminal fence information only for the exact document end."""
        if end != len(self.text):
            return OpenFence.at_end(self.text[:end])
        return self._terminal_fence

    def heading_at(self, start: LineIndex) -> ParsedHeading | None:
        """Find a heading starting on this exact line."""
        index = bisect_left(self.headings, start, key=attrgetter("start"))
        if index < len(self.headings) and self.headings[index].start == start:
            return self.headings[index]
        return None

    @cached_property
    def slugs(self) -> tuple[str, ...]:
        """Approximate GitHub anchors from visible heading text with unique numeric suffixes."""
        if not self.inline:
            raise ValueError("Heading slugs require inline parsing")
        used: set[str] = set()
        suffixes: Counter[str] = Counter()
        result: list[str] = []
        for heading in self.headings:
            title = _visible_title(self.tokens[heading.inline_index]).lower()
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

    @cached_property
    def offsets(self) -> tuple[int, ...]:
        """Precompute character start offsets for every line plus EOF."""
        return line_offsets(self.text)

    def offset(self, line: LineIndex) -> CharOffset:
        """Convert a zero-based line index to a character offset, including EOF."""
        if not 0 <= line < len(self.offsets):
            raise IndexError(line)
        return CharOffset(self.offsets[line])

    def line_at(self, offset: int) -> LineNumber:
        """Count EOF as a new line only after a final newline."""
        if offset == len(self.text) and offset and not self.text.endswith("\n"):
            return LineNumber(len(self.offsets) - 1)
        return LineNumber(bisect_right(self.offsets, offset))

    def slice(self, start_line: LineIndex, end_line: LineIndex) -> str:
        """Return the half-open line range, preserving its original LF separators."""
        return self.text[self.offset(start_line) : self.offset(end_line)]

    def code_block_spans(self) -> tuple[Span, ...]:
        """Return half-open character ranges for fenced and indented code blocks."""
        spans: list[Span] = []
        for token in self.tokens:
            if token.type in ("fence", "code_block"):
                first, last = token.require_map()
                spans.append(
                    (self.offset(LineIndex(first)), self.offset(LineIndex(last)))
                )
        return tuple(spans)

    def preamble_text(self) -> str:
        """Return direct Markdown before headings and closing definitions."""
        return self.slice(LineIndex(0), self.preamble_end)

    def references_text(self) -> str:
        """Include the entire closing definition run and trailing blank lines."""
        return (
            self.slice(self.content_end, self.end)
            if self.references_start is not None
            else ""
        )

    def heading_regions(self) -> tuple[tuple[int, int], tuple[int, int]]:
        """Return `(title_span, level_marker_span)` for an ATX or Setext heading."""
        text = self.text
        stripped = text.rstrip("\n")
        heading = self.headings[0]
        if "\n" in stripped:
            first_line = heading.title.splitlines()[0] if heading.title else ""
            trimmed_line0 = stripped.splitlines()[0].rstrip(" \t")
            trimmed_first = first_line.rstrip(" \t")
            if trimmed_first and trimmed_line0.endswith(trimmed_first):
                title_start = len(trimmed_line0) - len(trimmed_first)
            else:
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

    def heading_text(self, heading: ParsedHeading) -> str:
        """Preserve the heading's Markdown syntax and final newline, if present."""
        return self.slice(heading.start, heading.body_start)

    def body_text(
        self, heading: ParsedHeading, *, final_end: LineIndex | None = None
    ) -> str:
        """Use the ordinary direct body or a saved subtree's explicit final boundary."""
        end = (
            final_end
            if final_end is not None and heading is self.headings[-1]
            else heading.body_end
        )
        return self.slice(heading.body_start, end)

    def section_text(self, heading: ParsedHeading) -> str:
        """Include the original heading, body and all descendants."""
        return self.slice(heading.start, heading.end)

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

    def preserves_list_context(
        self, heading: ParsedHeading, edits: Edits, body: str, result: str
    ) -> bool:
        """Check list ownership in the full document in both directions."""
        start, end = self.offset(heading.body_start), self.offset(heading.body_end)
        changed = ParsedSource.from_body(self.text[:start] + result + self.text[end:])
        after = changed.heading_at(heading.start)
        return (
            after is not None
            and after.list_items == heading.list_items
            and not self.crosses_list_item(heading, edits)
            and not changed.crosses_list_item(after, inverse(edits, body))
            and self._untouched_list_items_preserved(heading, changed, edits)
        )

    def _untouched_list_items_preserved(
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
        live = after._list_item_openers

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
            for line, parents in self._list_item_openers.items()
            if line >= heading.body_start and untouched(line)
        )
