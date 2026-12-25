"""Ordered Markdown document, section, heading, and fragment tree records."""

import re
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from enum import StrEnum
from operator import itemgetter

from ..errors import ConflictError, Reason
from .edits import CharOffset, Edits, compose, inverse
from .frontmatter import Frontmatter, FrontmatterFormat
from .links import Link, LinkScan, scan_links
from .markdown import (
    COMMONMARK_DEPTH,
    LineNumber,
    OpenFence,
    ParsedHeading,
    ParsedSource,
)
from .paths import VfsPath, VfsPathPart
from .text import (
    Span,
    merge_overlapping_spans,
    missing_blank_separator,
    source_lines,
    split_lines_keepends,
)

__all__ = [
    "Document",
    "Fragment",
    "Heading",
    "MarkdownText",
    "Owner",
    "Section",
    "Sections",
    "TextSplice",
    "end_line",
    "equivalent",
    "markdown_input",
    "occurrences",
    "paths",
    "replace_document",
    "trailing_hash_closer",
    "walk",
]


class Fragment(StrEnum):
    """Named text slot owned by a document or section."""

    PREAMBLE = "preamble"
    BODY = "body"
    HEADING = "heading"
    DOCUMENT = "document"
    FRONTMATTER = "frontmatter"


@dataclass(frozen=True, slots=True, kw_only=True)
class Heading:
    """Parsed heading preserving verbatim source text alongside normalized title and level."""

    source: str
    title: str
    level: int

    @staticmethod
    def _validate_level(title: str, level: int) -> None:
        """Enforce CommonMark H1-H6 heading depth bounds."""
        if level < 1 or level > COMMONMARK_DEPTH:
            raise ConflictError(
                Reason.CONSTRAINT,
                f"Heading {title!r} level H{level} exceeds CommonMark H1-H{COMMONMARK_DEPTH}",
            )

    @classmethod
    def atx(cls, title: str, level: int = 1) -> Heading:
        """Build a validated CommonMark H1-H6 ATX heading with closer for hash-ended titles."""
        if not title.strip():
            raise ConflictError(Reason.CONSTRAINT, "Heading title must be nonempty")
        cls._validate_level(title.strip(), level)
        source = f"{'#' * level} {title}{trailing_hash_closer(title)}\n"
        parsed = ParsedSource.fragment(source)
        if (
            len(parsed.headings) != 1
            or parsed.headings[0].level != level
            or parsed.heading_text(parsed.headings[0]) != source
            or parsed.headings[0].title != title.strip()
        ):
            raise ConflictError(Reason.CONSTRAINT, "Invalid synthetic heading")
        return cls(source=source, title=parsed.headings[0].title, level=level)

    @property
    def name(self) -> str:
        """Return the canonical ATX key form without trailing newline or source styling."""
        return f"{'#' * self.level} {self.title}"

    def with_source(self, source: str, *, allow_level_change: bool = False) -> Heading:
        """Replace raw heading text while enforcing CommonMark H1-H6 and boundary rules."""
        parsed = ParsedSource.fragment(source)
        if len(parsed.headings) != 1:
            raise ConflictError(Reason.CONSTRAINT, "Replacement invalidates heading")
        heading = parsed.headings[0]
        self._validate_level(heading.title, heading.level)
        if not allow_level_change and heading.level != self.level:
            raise ConflictError(Reason.CONSTRAINT, "Replacement invalidates heading")
        if parsed.heading_text(heading) != source:
            raise ConflictError(
                Reason.CONSTRAINT, "Replacement crosses the heading boundary"
            )
        return Heading(source=source, title=heading.title, level=heading.level)

    def format_replacement(self, replacement: str) -> str:
        """Format a whole-heading replacement, preserving Setext or ATX style for plain titles."""
        text = self.source.removesuffix("\n")
        ending = self.source[len(text) :]
        if replacement.lstrip(" ").startswith("#") or "\n" in replacement:
            return (
                replacement + "\n"
                if ending and not replacement.endswith("\n")
                else replacement
            )
        if "\n" in text:
            if not replacement.strip():
                raise ConflictError(Reason.CONSTRAINT, "Heading title must be nonempty")
            _, _, underline = text.rpartition("\n")
            candidate = f"{replacement}\n{underline}{ending}"
            normalized = self.with_source(candidate)
            if normalized.title != replacement.strip():
                raise ConflictError(Reason.CONSTRAINT, "Invalid synthetic heading")
            return candidate
        built = Heading.atx(replacement, self.level).source
        return built if ending else built.removesuffix("\n")

    def at_level(self, level: int) -> Heading:
        """Adjust heading depth within CommonMark H1-H6, keeping Setext at levels 1-2."""
        self._validate_level(self.title, level)
        if self.level == level:
            return self
        text = self.source.removesuffix("\n")
        ending = self.source[len(text) :]
        title = self.title
        if "\n" in text and level <= 2:
            title_source, _, underline = text.rpartition("\n")
            marker = "=" if level == 1 else "-"
            text = (
                title_source
                + "\n"
                + re.sub(r"[=-]+", lambda m: marker * len(m[0]), underline, count=1)
            )
        elif "\n" in text:
            title = " ".join(title.splitlines())
            text = f"{'#' * level} {title}{trailing_hash_closer(title)}"
        else:
            text = re.sub(r"^( {0,3})#+", lambda m: m[1] + "#" * level, text, count=1)
        normalized = replace(self, level=level).with_source(text + ending)
        if normalized.title != title:
            raise ConflictError(
                Reason.CONSTRAINT, "Normalization changes the heading title"
            )
        return normalized


@dataclass(frozen=True, slots=True)
class MarkdownText:
    """Immutable Markdown fragment supporting checked edits, searches, and fence breaks."""

    source: str

    def apply(self, edits: Edits) -> MarkdownText:
        """Compose edits onto this fragment, translating invalid spans into ConflictError."""
        try:
            return MarkdownText(compose(edits, self.source))
        except ValueError as exc:
            raise ConflictError(Reason.CONSTRAINT, str(exc)) from exc

    def matches(self, value: str, *, excluded: tuple[Span, ...] = ()) -> list[int]:
        """Return non-overlapping start offsets that do not intersect any excluded span."""
        return [
            start
            for start in occurrences(self.source, value)
            if not any(
                start < end and start + len(value) > begin for begin, end in excluded
            )
        ]

    def heading_separator(self, fence: OpenFence | None) -> str:
        """Return the newline suffix a following heading needs, refusing unclosed code fences."""
        if fence is not None:
            fence.refuse()
        return "\n" if self.source and not self.source.endswith("\n") else ""


class Sections:
    """One ordered sibling set; occurrences are computed from its current order."""

    def __init__(self) -> None:
        """Initialize an empty ordered list of sibling sections."""
        self._items: list[Section] = []

    def __iter__(self) -> Iterator[Section]:
        """Yield direct child sections in current sibling order."""
        return iter(self._items)

    def __len__(self) -> int:
        """Return the count of direct child sections."""
        return len(self._items)

    def __getitem__(self, index: int) -> Section:
        """Access a direct child section by its current zero-based position."""
        return self._items[index]

    def index(self, section: Section) -> int:
        """Return the zero-based position of an exact child section instance."""
        return self._items.index(section)

    def select(self, part: VfsPathPart) -> Section:
        """Resolve one sibling by heading key and 1-based index, raising if missing or ambiguous."""
        key = part.heading_key
        if key is None:
            raise ConflictError(Reason.MISSING, f"Heading missing: {part.name}")
        matches = [child for child in self if child.heading_key == key]
        if not matches or (
            part.occurrence is not None and not 1 <= part.occurrence <= len(matches)
        ):
            raise ConflictError(Reason.MISSING, f"Heading missing: {key[0]}")
        if part.occurrence is None and len(matches) != 1:
            raise ConflictError(Reason.AMBIGUOUS, f"Repeated heading: {key[0]}")
        return matches[(part.occurrence or 1) - 1]

    def find(self, part: VfsPathPart) -> Section | None:
        """Return the matching sibling or None when missing; propagate ambiguity errors."""
        try:
            return self.select(part)
        except ConflictError as exc:
            if exc.reason != Reason.MISSING:
                raise
            return None

    def addressed(self) -> Iterator[tuple[VfsPathPart, Section]]:
        """Yield siblings paired with path parts, numbering repeated heading keys from 1."""
        totals = Counter(child.heading_key for child in self)
        seen: Counter[tuple[str, int]] = Counter()
        for child in self:
            key = child.heading_key
            seen[key] += 1
            yield (
                VfsPathPart.heading(
                    key[0],
                    key[1],
                    occurrence=seen[key] if totals[key] > 1 else None,
                ),
                child,
            )

    def insert(self, section: Section, *, before: Section | None = None) -> None:
        """Insert a sibling section before `before` (or at the end), rejecting cycles."""
        if any(node.children is self for node in section.walk()):
            raise ConflictError(
                Reason.CONSTRAINT, "Cannot place a section into its subtree"
            )
        index = len(self._items) if before is None else self._items.index(before)
        self._items.insert(index, section)

    def remove(self, section: Section) -> None:
        """Delete an exact child section instance from this sibling list."""
        self._items.remove(section)

    def walk(self) -> Iterator[Section]:
        """Yield all descendant sections in depth-first preorder."""
        pending = list(reversed(self._items))
        while pending:
            node = pending.pop()
            yield node
            pending.extend(reversed(node.children))

    def render(self) -> str:
        """Concatenate heading and body text for every descendant in document order."""
        return "".join(node.heading.source + node.body.source for node in self.walk())


@dataclass(eq=False, slots=True)
class Section:
    """One ordered Markdown record, owning its heading, body and child records."""

    heading: Heading
    body: MarkdownText
    children: Sections = field(default_factory=Sections)
    in_list: bool = False

    def links(self) -> tuple[Link, ...]:
        """Return syntactic CommonMark links directly owned by this section's heading and body."""
        return scan_links(markdown_input(self.heading.source + self.body.source))

    @property
    def heading_key(self) -> tuple[str, int]:
        """Return the `(title, level)` key used to match sibling headings."""
        normalized = (
            self.heading.title.replace("\r\n", " ")
            .replace("\n", " ")
            .replace("\r", " ")
        )
        return normalized, self.heading.level

    def render(self) -> str:
        """Concatenate heading, body, and rendered child subtree verbatim."""
        return self.heading.source + self.body.source + self.children.render()

    def walk(self) -> Iterator[Section]:
        """Yield this section followed by all descendants in preorder."""
        yield self
        yield from self.children.walk()

    def clone(self) -> Section:
        """Copy the subtree hierarchy with fresh sibling lists sharing immutable text."""
        root = replace(self, children=Sections())
        pending: list[tuple[Section, Section]] = [(self, root)]
        while pending:
            original, cloned = pending.pop()
            for child in original.children:
                descendant = replace(child, children=Sections())
                cloned.children.insert(descendant)
                pending.append((child, descendant))
        return root

    def normalize_levels(self, level: int) -> None:
        """Put each child one level below its parent, without changing the tree."""
        pending: list[tuple[Section, int]] = [(self, level)]
        headings: list[tuple[Section, Heading]] = []
        while pending:
            node, depth = pending.pop()
            if node.in_list and node.heading.level != depth:
                raise ConflictError(
                    Reason.CONSTRAINT, "Cannot normalize a heading owned by a list item"
                )
            headings.append((node, node.heading.at_level(depth)))
            pending.extend((child, depth + 1) for child in node.children)
        for node, heading in headings:
            node.heading = heading

    def contains(self, section: Section) -> bool:
        """Check by identity whether a section appears within this subtree."""
        return any(node is section for node in self.walk())

    def direct_tail(self) -> tuple[Section, Fragment]:
        """Return this section's final local fragment, preferring body when nonempty."""
        return self, Fragment.BODY if self.body.source else Fragment.HEADING

    def tail_fragment(self) -> tuple[Section, Fragment]:
        """Return the final local fragment of the last descendant in preorder."""
        last = self
        while last.children:
            last = last.children[-1]
        return last.direct_tail()

    def fragments(self) -> Iterator[tuple[Owner, Fragment, str]]:
        """Yield each descendant's heading and body fragments in preorder with owning node."""
        for node in self.walk():
            yield node, Fragment.HEADING, node.heading.source
            yield node, Fragment.BODY, node.body.source

    def separate_from_next(self) -> None:
        """Append a missing blank line, refusing unclosed code fences before a following heading."""
        source = self.render()
        parsed = ParsedSource.fragment(markdown_input(source))
        fence = parsed.open_fence_at(CharOffset(len(parsed.text)))
        if fence is not None:
            OpenFence(
                fence.markup, fence.nested, LineNumber(max(1, fence.line - 1))
            ).refuse()
        suffix = missing_blank_separator(source)
        if not suffix:
            return
        last, _ = self.tail_fragment()
        if not last.body.source and not last.heading.source.endswith("\n"):
            last.heading = replace(last.heading, source=last.heading.source + "\n")
            suffix = suffix[1:]
        last.body = MarkdownText(last.body.source + suffix)


def markdown_input(source: str) -> str:
    """Prepend a newline after frontmatter extraction so markdown-it-py does not re-parse body text as YAML."""
    return "\n" + source


@dataclass(eq=False, slots=True)
class Document:
    """Parsed Markdown document retaining verbatim frontmatter, preamble, and section tree."""

    body: MarkdownText
    children: Sections
    frontmatter: Frontmatter | None = None
    _parsed_cache: tuple[str, ParsedSource] | None = field(
        default=None, init=False, repr=False
    )
    _links_cache: tuple[str, tuple[Link, ...]] | None = field(
        default=None, init=False, repr=False
    )

    @classmethod
    def parse(cls, source: str) -> Document:
        """Split leading frontmatter from Markdown and build the full section tree."""
        frontmatter, body = Frontmatter.extract(source)
        return cls.from_markdown(body, frontmatter=frontmatter)

    @property
    def metadata_format(self) -> FrontmatterFormat | None:
        """Return the leading frontmatter format, or None when absent."""
        return self.frontmatter.format if self.frontmatter is not None else None

    def metadata_lines(self) -> tuple[str, str, str]:
        """Split frontmatter into opening, interior, and closing chunks, raising if absent."""
        if self.frontmatter is None:
            raise ConflictError(Reason.MISSING, "Document has no metadata")
        return (
            self.frontmatter.opening,
            self.frontmatter.interior,
            self.frontmatter.closing,
        )

    def open_fence(self, prefix_end: CharOffset | None = None) -> OpenFence | None:
        """Return any unclosed code fence active at `prefix_end`, or at end of Markdown."""
        source = self.markdown()
        prefix = source if prefix_end is None else source[:prefix_end]
        parsed = ParsedSource.fragment(markdown_input(prefix))
        fence = parsed.open_fence_at(CharOffset(len(parsed.text)))
        if fence is None:
            return None
        return OpenFence(fence.markup, fence.nested, LineNumber(max(1, fence.line - 1)))

    @classmethod
    def from_markdown(
        cls, source: str, *, frontmatter: Frontmatter | None = None
    ) -> Document:
        """Build a section tree from Markdown, raising if reconstruction alters source text."""
        parsed = ParsedSource.fragment(markdown_input(source))
        document = cls(MarkdownText(source), Sections(), frontmatter)
        stack: list[Section] = []
        if parsed.headings:
            first = parsed.offset(parsed.headings[0].start)
            document.body = MarkdownText(parsed.text[1:first])
        for heading in parsed.headings:
            section = Section(
                Heading(
                    source=parsed.heading_text(heading),
                    title=heading.title,
                    level=heading.level,
                ),
                MarkdownText(parsed.body_text(heading)),
                in_list=bool(heading.list_items),
            )
            while stack and stack[-1].heading.level >= heading.level:
                stack.pop()
            parent = stack[-1] if stack else document
            parent.children.insert(section)
            stack.append(section)
        if source != document.markdown():
            raise ConflictError(
                Reason.CONSTRAINT, "Section ownership does not preserve source"
            )
        return document

    def markdown(self) -> str:
        """Concatenate preamble and rendered sections without leading frontmatter."""
        return self.body.source + self.children.render()

    def render(self) -> str:
        """Concatenate verbatim frontmatter, preamble, and rendered sections."""
        prefix = self.frontmatter.render() if self.frontmatter is not None else ""
        return prefix + self.markdown()

    def parsed_markdown(self) -> ParsedSource:
        """Return cached ParsedSource for padded Markdown, invalidated when markdown changes."""
        source = self.markdown()
        cached = self._parsed_cache
        if cached is None or cached[0] != source:
            cached = (source, ParsedSource.fragment(markdown_input(source)))
            self._parsed_cache = cached
        return cached[1]

    def links(self) -> tuple[Link, ...]:
        """Return cached syntactic CommonMark links for padded Markdown, invalidated on mutation."""
        source = self.markdown()
        cached = self._links_cache
        if cached is None or cached[0] != source:
            cached = (source, scan_links(markdown_input(source)))
            self._links_cache = cached
        return cached[1]

    def heading_at(self, section: Section, parsed: ParsedSource) -> ParsedHeading:
        """Locate a section's parsed heading record by preorder index, raising if absent."""
        index = next(
            (i for i, node in enumerate(self.children.walk()) if node is section),
            None,
        )
        if index is None:
            raise ConflictError(Reason.MISSING, "Section missing from document")
        return parsed.headings[index]

    def section_offset(self, section: Section) -> CharOffset:
        """Return the heading's character offset within `markdown()`, raising if absent."""
        offset = 0
        for owner, fragment, text in self.fragments():
            if owner is section and fragment == Fragment.HEADING:
                return CharOffset(offset)
            offset += len(text)
        raise ConflictError(Reason.MISSING, "Section missing from document")

    def insertion_offset(self, parent: Owner, index: int) -> CharOffset:
        """Return the `markdown()` offset where a child at `index` would be inserted."""
        if index < len(parent.children):
            return self.section_offset(parent.children[index])
        if isinstance(parent, Section):
            return CharOffset(self.section_offset(parent) + len(parent.render()))
        return CharOffset(len(self.markdown()))

    def check_subtree(self, section: Section) -> None:
        """Reject structural operations on list-embedded headings or subtrees."""
        if any(node.in_list for node in section.walk()):
            raise ConflictError(
                Reason.CONSTRAINT, "Cannot structurally modify a list-embedded heading"
            )

    def check_body_edits(self, section: Section, edits: Edits, result: str) -> None:
        """Reject body edits on list-owned sections that alter list ownership or cross item bounds."""
        if not section.in_list:
            return
        parsed = self.parsed_markdown()
        heading = self.heading_at(section, parsed)
        start, end = parsed.offset(heading.body_start), parsed.offset(heading.body_end)
        changed = ParsedSource.fragment(
            parsed.text[:start] + result + parsed.text[end:]
        )
        after = changed.heading_at(heading.start)
        if (
            after is None
            or after.list_items != heading.list_items
            or parsed.crosses_list_item(heading, edits)
            or changed.crosses_list_item(after, inverse(edits, section.body.source))
            or not parsed.untouched_list_items_preserved(heading, changed, edits)
        ):
            fm_lines = (
                len(source_lines(self.frontmatter.render()))
                if self.frontmatter is not None
                else 0
            )
            line = LineNumber(heading.start + fm_lines)
            raise ConflictError(
                Reason.CONSTRAINT,
                f"Edit crosses the list item of {heading.atx} (line {line})",
            )

    def set_heading(self, section: Section, new: Heading) -> None:
        """Replace a heading without changing list-item ownership."""
        had_list = bool(
            ParsedSource.fragment(section.heading.source).headings[0].list_items
        )
        has_list = bool(ParsedSource.fragment(new.source).headings[0].list_items)
        if had_list != has_list:
            raise ConflictError(
                Reason.CONSTRAINT, "Heading update cannot change list marker"
            )
        section.heading = new

    def direct_tail(self) -> tuple[Document, Fragment]:
        """Return the preamble, or unterminated frontmatter when the preamble is empty."""
        if (
            not self.body.source
            and self.frontmatter is not None
            and not self.frontmatter.closing.endswith("\n")
        ):
            return self, Fragment.FRONTMATTER
        return self, Fragment.PREAMBLE

    def fragments(self) -> Iterator[tuple[Owner, Fragment, str]]:
        """Yield preamble and subtree fragment triples in `markdown()` offset order."""
        yield self, Fragment.PREAMBLE, self.body.source
        for child in self.children:
            yield from child.fragments()

    def prose_exclusions(self) -> dict[tuple[Owner, Fragment], tuple[Span, ...]]:
        """Map each fragment to local offsets covering inline exclusions and link targets."""
        source = markdown_input(self.markdown())
        scan = LinkScan.parse(source, compute_exclusions=True)
        excluded = list(scan.inline_excluded)
        excluded.extend(
            (CharOffset(match.dest_start), CharOffset(match.dest_end))
            for match in scan.candidates
        )
        spans = merge_overlapping_spans(excluded)
        result: dict[tuple[Owner, Fragment], tuple[Span, ...]] = {}
        offset = 1
        for owner, fragment, text in self.fragments():
            end = offset + len(text)
            first = bisect_right(spans, offset, key=itemgetter(1))
            last = bisect_left(spans, end, lo=first, key=itemgetter(0))
            result[owner, fragment] = (
                tuple(
                    (
                        CharOffset(max(left, offset) - offset),
                        CharOffset(min(right, end) - offset),
                    )
                    for left, right in spans[first:last]
                )
                if text
                else ()
            )
            offset = end
        return result


type Owner = Document | Section


type TextSplice = tuple[Owner, Fragment, Edits]


def walk(owner: Owner) -> Iterator[Owner]:
    """Yield an owner node followed by all descendant sections in preorder."""
    yield owner
    yield from owner.children.walk()


def paths(owner: Owner, path: VfsPath) -> Iterator[tuple[Owner, VfsPath]]:
    """Yield each owner paired with its disambiguated virtual path in preorder."""
    pending = [(owner, path)]
    while pending:
        owner, path = pending.pop()
        yield owner, path
        pending.extend(
            (child, path.child(part))
            for part, child in reversed(tuple(owner.children.addressed()))
        )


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


def trailing_hash_closer(title: str) -> str:
    """Return an explicit closing hash marker when title ends with literal hashes."""
    return " #" if re.search(r"(?:^|[ \t])#+[ \t]*$", title) else ""


def end_line(text: str) -> str:
    """Append a trailing newline when `text` is nonempty and lacks one."""
    return text + "\n" if text and not text.endswith("\n") else text


def equivalent(first: str, second: str) -> bool:
    """Compare Markdown ignoring single trailing spaces on unindented non-code lines."""

    def normalize(text: str) -> str:
        """Strip single trailing spaces before newlines on unindented non-code lines."""
        parsed = ParsedSource.fragment(text)
        protected = parsed.code_block_spans()
        lines = split_lines_keepends(text)
        index = 0
        result: list[str] = []
        for line in lines:
            if (
                line.endswith(" \n")
                and not line.endswith("  \n")
                and not line.startswith((" ", "\t"))
                and not any(begin <= index < end for begin, end in protected)
            ):
                result.append(line.removesuffix(" \n") + "\n")
            else:
                result.append(line)
            index += len(line)
        return "".join(result)

    return normalize(first) == normalize(second)


def replace_document(owner: Document, result: str) -> None:
    """Apply new Markdown in place if preorder heading keys and list owners match."""
    parsed = Document.from_markdown(result, frontmatter=owner.frontmatter)
    old_nodes = tuple(owner.children.walk())
    new_nodes = tuple(parsed.children.walk())
    if len(old_nodes) != len(new_nodes) or any(
        old.heading_key != new.heading_key or old.in_list != new.in_list
        for old, new in zip(old_nodes, new_nodes, strict=True)
    ):
        raise ConflictError(
            Reason.CONSTRAINT, "Uncertain heading or list ownership in document edit"
        )
    owner.body = parsed.body
    for old, new in zip(old_nodes, new_nodes, strict=True):
        old.heading = new.heading
        old.body = new.body
