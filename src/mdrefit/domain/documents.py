"""Ordered Markdown document, section, heading, and fragment tree records."""

import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from itertools import zip_longest
from operator import itemgetter
from typing import Literal, NamedTuple, Self

from ..errors import ConflictError, Reason
from .edits import CharOffset, Edits, apply_edits
from .frontmatter import Frontmatter, FrontmatterFormat
from .links import LinkScan
from .markdown import (
    COMMONMARK_DEPTH,
    HeadingStyle,
    LineIndex,
    LineNumber,
    OpenFence,
    ParsedHeading,
    ParsedSource,
    heading_style,
)
from .paths import VfsPath, VfsPathPart, addressed_headings, heading_key
from .text import (
    Span,
    missing_blank_separator,
)

__all__ = [
    "Document",
    "Fragment",
    "Heading",
    "Owner",
    "ProseExclusions",
    "Section",
    "Sections",
    "TextSplice",
    "clone_for_transfer",
    "collect_addresses",
    "heading_separator",
    "paths",
]


class Fragment(StrEnum):
    """Named text slot owned by a document or section."""

    PREAMBLE = "preamble"
    REFERENCES = "references"
    BODY = "body"
    HEADING = "heading"
    DOCUMENT = "document"
    FRONTMATTER = "frontmatter"

    def read(self, owner: Owner) -> str:
        """Return the source for this slot, rejecting mismatched owners."""
        match (owner, self):
            case (Document(), Fragment.DOCUMENT):
                return owner.markdown()
            case (Document(), Fragment.FRONTMATTER):
                return (
                    owner.frontmatter.render() if owner.frontmatter is not None else ""
                )
            case (Document(), Fragment.PREAMBLE) | (Section(), Fragment.BODY):
                return owner.body
            case (Document(), Fragment.REFERENCES):
                return owner.references
            case (Section() as section, Fragment.HEADING):
                return section.heading.source
            case _:
                raise ConflictError(
                    Reason.CONSTRAINT, "Fragment does not belong to selected owner"
                )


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
        if not title.strip(" \t"):
            raise ConflictError(Reason.CONSTRAINT, "Heading title must be nonempty")
        cls._validate_level(title.strip(" \t"), level)
        source = f"{'#' * level} {title}{_trailing_hash_closer(title)}\n"
        parsed = ParsedSource(source)
        if (
            len(parsed.headings) != 1
            or parsed.headings[0].level != level
            or parsed.heading_text(parsed.headings[0]) != source
            or parsed.headings[0].title != title.strip(" \t")
        ):
            raise ConflictError(Reason.CONSTRAINT, "Invalid synthetic heading")
        return cls(source=source, title=parsed.headings[0].title, level=level)

    @property
    def name(self) -> str:
        """Return the canonical ATX key form without trailing newline or source styling."""
        return f"{'#' * self.level} {self.title}"

    @property
    def has_list_marker(self) -> bool:
        """Check the local source, since a list can also begin on a preceding line."""
        return bool(ParsedSource(self.source).headings[0].list_items)

    def with_source(self, source: str, *, allow_level_change: bool = False) -> Heading:
        """Replace raw heading text while enforcing CommonMark H1-H6 and boundary rules."""
        parsed = ParsedSource(source)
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

    def regions(self) -> tuple[tuple[int, int], tuple[int, int]]:
        """Return `(title_span, level_marker_span)` for an ATX or Setext heading."""
        text = self.source
        stripped = text.rstrip("\n")
        if self.style == "setext":
            first_line = self.title.partition("\n")[0]
            trimmed_line0 = stripped.partition("\n")[0].rstrip(" \t")
            trimmed_first = first_line.rstrip(" \t")
            if trimmed_first and trimmed_line0.endswith(trimmed_first):
                title_start = len(trimmed_line0) - len(trimmed_first)
            else:
                title_start = text.find(first_line)
            last_nl = stripped.rfind("\n")
            return (title_start, last_nl), (last_nl + 1, len(stripped))
        marker = re.search(rf"#{{{self.level}}}(?=[ \t]|$)", text)
        assert marker is not None
        title_start = text.find(self.title, marker.end())
        return (title_start, title_start + len(self.title)), (
            marker.start(),
            marker.end(),
        )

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
        title_span, marker_span = self.regions()
        if self.style == "setext":
            if not replacement.strip(" \t"):
                raise ConflictError(Reason.CONSTRAINT, "Heading title must be nonempty")
            prefix = text[: title_span[0]]
            _, _, underline = text.rpartition("\n")
            candidate = f"{prefix}{replacement}\n{underline}{ending}"
        else:
            prefix = text[: marker_span[0]]
            built = Heading.atx(replacement, self.level).source
            candidate = f"{prefix}{built if ending else built.removesuffix('\n')}"
        normalized = self.with_source(candidate)
        if normalized.title != replacement.strip(" \t"):
            raise ConflictError(Reason.CONSTRAINT, "Invalid synthetic heading")
        return candidate

    @property
    def style(self) -> Literal["atx", "setext"]:
        """A Setext underline always occupies its own source line."""
        return "setext" if "\n" in self.source.removesuffix("\n") else "atx"

    def conform(self, style: HeadingStyle | None) -> Heading:
        """Convert only when the original inline Markdown survives verbatim."""
        if self.level > 2 or style in (None, "mixed", self.style) or not self.title:
            return self
        ending = "\n" if self.source.endswith("\n") else ""
        if style == "atx":
            if "\n" in self.title:
                return self
            candidate = f"{'#' * self.level} {self.title}{_trailing_hash_closer(self.title)}{ending}"
        else:
            marker = "=" if self.level == 1 else "-"
            candidate = f"{self.title}\n{marker * max(3, len(self.title))}{ending}"
        parsed = ParsedSource.from_body(candidate)
        if len(parsed.headings) != 1:
            return self
        heading = parsed.headings[0]
        if (
            heading.title != self.title
            or heading.level != self.level
            or heading.list_items
            or parsed.heading_text(heading) != candidate
            or heading.style != style
        ):
            return self
        return replace(self, source=candidate)

    def at_level(self, level: int) -> Heading:
        """Adjust heading depth within CommonMark H1-H6, keeping Setext at levels 1-2."""
        self._validate_level(self.title, level)
        if self.level == level:
            return self
        text = self.source.removesuffix("\n")
        ending = self.source[len(text) :]
        title = self.title
        style = self.style
        if style == "setext" and level <= 2:
            title_source, _, underline = text.rpartition("\n")
            marker = "=" if level == 1 else "-"
            text = (
                title_source
                + "\n"
                + re.sub(r"[=-]+", lambda m: marker * len(m[0]), underline, count=1)
            )
        elif style == "setext":
            title = heading_key(title, level)[0]
            text = f"{'#' * level} {title}{_trailing_hash_closer(title)}"
        else:
            text = re.sub(r"^( {0,3})#+", lambda m: m[1] + "#" * level, text, count=1)
        normalized = replace(self, level=level).with_source(text + ending)
        if normalized.title != title:
            raise ConflictError(
                Reason.CONSTRAINT, "Normalization changes the heading title"
            )
        return normalized


def heading_separator(text: str, fence: OpenFence | None) -> str:
    """Return the newline before a following heading, refusing unclosed code fences."""
    if fence is not None:
        fence.refuse()
    return "\n" if text and not text.endswith("\n") else ""


class Sections:
    """One ordered sibling set; occurrences are computed from its current order."""

    def __init__(self, items: Iterable[Section] = ()) -> None:
        """Collect direct siblings in their supplied order."""
        self._items = list(items)

    def clone(self) -> Sections:
        """Create independent siblings and descendants in document order."""
        return Sections(child.clone() for child in self)

    @classmethod
    def from_source(
        cls, parsed: ParsedSource, *, final_end: LineIndex | None = None
    ) -> Sections:
        """Build sibling trees up to the container's final body boundary."""
        roots = cls()
        sections: list[Section] = []
        for heading, parent_index in zip(
            parsed.headings, parsed.parent_indices(), strict=True
        ):
            end = final_end if len(sections) + 1 == len(parsed.headings) else None
            node = Section(
                Heading(
                    source=parsed.heading_text(heading),
                    title=heading.title,
                    level=heading.level,
                ),
                parsed.body_text(heading, end=end),
                in_list=bool(heading.list_items),
            )
            siblings = (
                roots if parent_index is None else sections[parent_index].children
            )
            siblings._items.append(node)
            sections.append(node)
        return roots

    def check_structure(self, parsed: Sections) -> None:
        """Check preorder and parentage, including untitled branches without paths."""
        for expected, actual in zip_longest(self.walk(), parsed.walk()):
            if (
                expected is None
                or actual is None
                or expected.heading_key != actual.heading_key
                or len(expected.children) != len(actual.children)
            ):
                raise ConflictError(
                    Reason.CONSTRAINT, "Edit changes visible Markdown headings"
                )
            if expected.in_list != actual.in_list:
                raise ConflictError(
                    Reason.CONSTRAINT, "Edit changes Markdown list ownership"
                )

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
        matches = part.matching_indices(child.heading_key for child in self)
        if not matches or (
            part.occurrence is not None and not 1 <= part.occurrence <= len(matches)
        ):
            raise ConflictError(Reason.MISSING, f"Heading missing: {key[0]}")
        if part.occurrence is None and len(matches) != 1:
            raise ConflictError(Reason.AMBIGUOUS, f"Repeated heading: {key[0]}")
        return self[matches[(part.occurrence or 1) - 1]]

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
        for part, index in addressed_headings([child.heading_key for child in self]):
            yield part, self[index]

    def insert(self, index: int, section: Section) -> None:
        """Insert a sibling at a zero-based position, rejecting cycles."""
        if any(node.children is self for node in section.walk()):
            raise ConflictError(
                Reason.CONSTRAINT, "Cannot place a section into its subtree"
            )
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
        return "".join(node.heading.source + node.body for node in self.walk())


@dataclass(eq=False, slots=True)
class Section:
    """One ordered Markdown record, owning its heading, body and child records."""

    heading: Heading
    body: str
    children: Sections = field(default_factory=Sections)
    in_list: bool = False

    @staticmethod
    def parse(source: str) -> Section:
        """Read one saved subtree through EOF, retaining its embedded definitions."""
        parsed = ParsedSource.from_body(source)
        roots = Sections.from_source(parsed, final_end=parsed.end)
        if len(roots) != 1 or roots[0].render() != source:
            raise ConflictError(Reason.CONSTRAINT, "Expected exactly one saved subtree")
        return roots[0]

    @property
    def heading_key(self) -> tuple[str, int]:
        """Return the `(title, level)` key used to match sibling headings."""
        return heading_key(self.heading.title, self.heading.level)

    def check_subtree(self) -> None:
        """Reject structural operations on list-embedded headings or subtrees."""
        if any(node.in_list for node in self.walk()):
            raise ConflictError(
                Reason.CONSTRAINT, "Cannot structurally modify a list-embedded heading"
            )

    def set_heading(self, new: Heading) -> None:
        """Replace a heading without changing list-item ownership."""
        if self.heading.has_list_marker != new.has_list_marker:
            raise ConflictError(
                Reason.CONSTRAINT, "Heading update cannot change list marker"
            )
        self.heading = new

    def render(self) -> str:
        """Concatenate heading, body, and rendered child subtree verbatim."""
        return self.heading.source + self.body + self.children.render()

    def walk(self) -> Iterator[Section]:
        """Yield this section followed by all descendants in preorder."""
        yield self
        yield from self.children.walk()

    def clone(self) -> Self:
        """Copy the subtree hierarchy with fresh sibling lists sharing immutable text."""
        return replace(self, children=self.children.clone())

    def normalize_levels(
        self, level: int, *, style: HeadingStyle | None = None
    ) -> None:
        """Shift a whole subtree uniformly, preserving every skipped level."""
        delta = level - self.heading.level
        headings: list[tuple[Section, Heading]] = []
        preceding_body = ""
        for node in self.walk():
            if node.in_list and delta:
                raise ConflictError(
                    Reason.CONSTRAINT, "Cannot normalize a heading owned by a list item"
                )
            heading = node.heading.at_level(node.heading.level + delta)
            # A Setext marker can turn an adjacent paragraph into part of the title.
            if not node.in_list and not (
                style == "setext"
                and preceding_body
                and not preceding_body.endswith("\n")
            ):
                heading = heading.conform(style)
            headings.append((node, heading))
            preceding_body = node.body.removesuffix("\n").rstrip(" \t")
        for node, heading in headings:
            node.heading = heading

    def contains(self, section: Section) -> bool:
        """Check by identity whether a section appears within this subtree."""
        return any(node is section for node in self.walk())

    def direct_tail(self) -> tuple[Section, Fragment]:
        """Return this section's final local fragment, preferring body when nonempty."""
        return self, Fragment.BODY if self.body else Fragment.HEADING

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
            yield node, Fragment.BODY, node.body

    def separate_from_next(self) -> None:
        """Append a missing blank line, refusing unclosed code fences before a following heading."""
        source = self.render()
        fence = OpenFence.at_end(source)
        if fence is not None:
            fence.refuse()
        suffix = missing_blank_separator(source)
        if not suffix:
            return
        last, _ = self.tail_fragment()
        if not last.body and not last.heading.source.endswith("\n"):
            last.heading = replace(last.heading, source=last.heading.source + "\n")
            suffix = suffix[1:]
        last.body += suffix


@dataclass(eq=False, slots=True)
class Document:
    """Parsed Markdown document retaining verbatim frontmatter, preamble, and section tree."""

    body: str
    children: Sections
    frontmatter: Frontmatter | None = None
    references: str = ""
    _analysis: LinkScan | None = field(default=None, init=False, repr=False)

    @property
    def heading_style(self) -> HeadingStyle | None:
        """Inspect the live receiver before adding incoming headings."""
        return heading_style(
            node.heading.style
            for node in self.children.walk()
            if node.heading.level <= 2
        )

    def walk(self) -> Iterator[Owner]:
        """Yield this document followed by all sections in preorder."""
        yield self
        yield from self.children.walk()

    def parent(self, section: Section) -> Owner:
        """Find the current parent by identity when an earlier address may have shifted."""
        for owner in self.walk():
            if section in owner.children:
                return owner
        raise LookupError("Section is not attached to its document")

    def apply_splice(
        self,
        owner: Owner,
        fragment: Fragment,
        edits: Edits,
        *,
        allow_level_change: bool = False,
    ) -> str | None:
        """Install a checked splice and return the input text if it changed."""
        source = fragment.read(owner)
        result = apply_edits(source, edits)
        if source == result:
            return None
        match (owner, fragment):
            case (Document(), Fragment.DOCUMENT):
                self.replace_markdown(result)
            case (Document(), Fragment.FRONTMATTER):
                self.frontmatter = Frontmatter.parse(result) if result else None
            case (Document(), Fragment.PREAMBLE):
                self.body = result
            case (Document(), Fragment.REFERENCES):
                self.references = result
            case (Section() as section, Fragment.BODY):
                self.check_body_edits(section, edits, result)
                section.body = result
            case (Section() as section, Fragment.HEADING):
                self.apply_heading_fragment(
                    section, result, allow_level_change=allow_level_change
                )
            case _:
                raise ConflictError(Reason.CONSTRAINT, "Unsupported fragment splice")
        return source

    def apply_heading_fragment(
        self, section: Section, result: str, *, allow_level_change: bool
    ) -> None:
        """Install a heading edit only when it preserves the parent and child hierarchy."""
        heading = section.heading.with_source(
            result, allow_level_change=allow_level_change
        )
        if heading.level != section.heading.level:
            parent = self.parent(section)
            parent_level = parent.heading.level if isinstance(parent, Section) else 0
            min_child = min(
                (child.heading.level for child in section.children),
                default=COMMONMARK_DEPTH + 1,
            )
            if not (parent_level < heading.level < min_child):
                raise ConflictError(
                    Reason.CONSTRAINT,
                    f"Heading level H{heading.level} breaks hierarchy (parent H{parent_level}, min child H{min_child})",
                )
        section.set_heading(heading)

    def clone(self) -> Self:
        """Copy editable owners while sharing immutable metadata and revision syntax."""
        cloned = replace(self, children=self.children.clone())
        cloned._analysis = self._analysis
        return cloned

    @classmethod
    def parse(cls, source: str) -> Document:
        """Split leading frontmatter from Markdown and build the full section tree."""
        frontmatter, body = Frontmatter.extract(source)
        return cls.from_markdown(body, frontmatter=frontmatter)

    def reparse(self, rendered: str) -> Document:
        """Recheck the frontmatter boundary and build fresh owners from the exact body revision."""
        if rendered.startswith("\ufeff"):
            raise ConflictError(
                Reason.CONSTRAINT,
                "The edit would expose U+FEFF at the start of the file. "
                "Include it in the replacement range to remove it explicitly.",
            )
        frontmatter, body = Frontmatter.extract(rendered)
        return self._from_analysis(self._scan_for(body), frontmatter)

    def validate_reparse(self, reparsed: Document, *, structural: bool) -> str:
        """Check ownership and return any newly terminal definitions needed for undo."""
        if self.frontmatter != reparsed.frontmatter:
            raise ConflictError(
                Reason.CONSTRAINT, "Edit changes the frontmatter boundary"
            )
        self.children.check_structure(reparsed.children)
        if self.references == reparsed.references:
            return ""
        prefix = reparsed.references.removesuffix(self.references)
        if (
            not structural
            or not reparsed.references.endswith(self.references)
            or not self.last_body().body.endswith(prefix)
        ):
            raise ConflictError(
                Reason.CONSTRAINT, "Edit changes the closing definitions boundary"
            )
        return prefix

    @property
    def metadata_format(self) -> FrontmatterFormat | None:
        """Return the leading frontmatter format, or None when absent."""
        return self.frontmatter.format if self.frontmatter is not None else None

    def open_fence(self, prefix_end: CharOffset | None = None) -> OpenFence | None:
        """Use Markdown offsets for the prefix and file lines for diagnostics."""
        parsed = self.analysis().source
        end = CharOffset(len(parsed.text)) if prefix_end is None else prefix_end
        fence = parsed.open_fence_at(end)
        if fence is not None and self.frontmatter is not None:
            return fence._replace(
                line=LineNumber(fence.line + self.frontmatter.line_count)
            )
        return fence

    @classmethod
    def from_markdown(
        cls, source: str, *, frontmatter: Frontmatter | None = None
    ) -> Document:
        """Build a section tree from Markdown, raising if reconstruction alters source text."""
        return cls._from_analysis(LinkScan(ParsedSource.from_body(source)), frontmatter)

    @classmethod
    def _from_analysis(
        cls, scan: LinkScan, frontmatter: Frontmatter | None
    ) -> Document:
        """Construct independent editable owners over one immutable Markdown revision."""
        parsed = scan.source
        document = cls(
            parsed.preamble_text(),
            Sections.from_source(parsed),
            frontmatter,
            references=parsed.references_text(),
        )
        if parsed.text != document.markdown():
            raise ConflictError(
                Reason.CONSTRAINT, "Section ownership does not preserve source"
            )
        document._analysis = scan
        return document

    def replace_markdown(self, result: str) -> None:
        """Check structure before adopting a replacement body, preserving editable owner identity."""
        parsed = self._from_analysis(self._scan_for(result), self.frontmatter)
        self.children.check_structure(parsed.children)
        self.body = parsed.body
        self.references = parsed.references
        self._analysis = parsed._analysis
        for old, new in zip(self.children.walk(), parsed.children.walk(), strict=True):
            old.heading = new.heading
            old.body = new.body

    def following_heading(self, owner: Owner) -> Heading | None:
        """Return the heading directly following this body, including ancestor siblings."""
        if owner.children:
            return owner.children[0].heading
        while isinstance(owner, Section):
            parent = self.parent(owner)
            index = parent.children.index(owner) + 1
            if index < len(parent.children):
                return parent.children[index].heading
            owner = parent
        return None

    def last_body(self) -> Owner:
        """Return the owner immediately before the closing definitions."""
        return self.children[-1].tail_fragment()[0] if self.children else self

    def starts_file(self, owner: Owner, fragment: Fragment) -> bool:
        """Check the file boundary without rendering the document or walking its tree."""
        if self.frontmatter is not None:
            return owner is self and fragment == Fragment.FRONTMATTER
        if fragment in (Fragment.DOCUMENT, Fragment.PREAMBLE):
            return True
        if self.body:
            return False
        if self.children:
            return fragment == Fragment.HEADING and owner is self.children[0]
        return fragment == Fragment.REFERENCES

    def markdown(self) -> str:
        """Concatenate preamble and rendered sections without leading frontmatter."""
        return self.body + self.children.render() + self.references

    def render(self) -> str:
        """Concatenate verbatim frontmatter, preamble, and rendered sections."""
        prefix = self.frontmatter.render() if self.frontmatter is not None else ""
        return prefix + self.markdown()

    def _scan_for(self, text: str) -> LinkScan:
        """Only reuse the full scan for an exact match of the Markdown body."""
        if self._analysis is not None and self._analysis.source.text == text:
            return self._analysis
        return LinkScan(ParsedSource.from_body(text))

    def analysis(self) -> LinkScan:
        """Share parsed syntax until the Markdown changes, even across tree rebuilds."""
        self._analysis = self._scan_for(self.markdown())
        return self._analysis

    def _heading_at(self, section: Section, parsed: ParsedSource) -> ParsedHeading:
        """Locate a section's parsed heading record by preorder index, raising if absent."""
        index = next(
            (i for i, node in enumerate(self.children.walk()) if node is section),
            None,
        )
        if index is None:
            raise ConflictError(Reason.MISSING, "Section missing from document")
        return parsed.headings[index]

    def has_content_after(self, owner: Owner) -> bool:
        """Include later headings at any depth and closing definitions."""
        return bool(self.references) or self.last_body() is not owner

    def open_fence_after(self, owner: Owner) -> OpenFence | None:
        """Check the body before an insertion, preserving document-relative diagnostics."""
        if isinstance(owner, Document):
            return self.open_fence(CharOffset(len(owner.body)))
        # A heading starts a fresh block. Only list indentation or an open
        # fence needing a line number requires the preceding Markdown.
        if not owner.in_list and OpenFence.at_end(owner.body) is None:
            return None
        for node, fragment, text, offset in self.fragment_offsets():
            if node is owner and fragment == Fragment.BODY:
                return self.open_fence(CharOffset(offset + len(text)))
        raise ConflictError(Reason.MISSING, "Section missing from document")

    def check_body_edits(self, section: Section, edits: Edits, result: str) -> None:
        """Reject body edits on list-owned sections that alter list ownership or cross item bounds."""
        if not section.in_list:
            return
        parsed = self.analysis().source
        heading = self._heading_at(section, parsed)
        if not parsed.preserves_list_context(heading, edits, section.body, result):
            fm_lines = (
                self.frontmatter.line_count if self.frontmatter is not None else 0
            )
            line = LineNumber(heading.start + fm_lines + 1)
            raise ConflictError(
                Reason.CONSTRAINT,
                f"Edit crosses the list item of {heading.atx} (line {line})",
            )

    def direct_tail(self) -> tuple[Document, Fragment]:
        """Return the preamble, or unterminated frontmatter when the preamble is empty."""
        if (
            not self.body
            and self.frontmatter is not None
            and not self.frontmatter.closing.endswith("\n")
        ):
            return self, Fragment.FRONTMATTER
        return self, Fragment.PREAMBLE

    def fragments(self) -> Iterator[tuple[Owner, Fragment, str]]:
        """Yield preamble and subtree fragment triples in `markdown()` offset order."""
        yield self, Fragment.PREAMBLE, self.body
        for child in self.children:
            yield from child.fragments()
        if self.references:
            yield self, Fragment.REFERENCES, self.references

    def fragment_offsets(self) -> Iterator[tuple[Owner, Fragment, str, CharOffset]]:
        """Yield fragments with their starting character offsets in the Markdown without frontmatter."""
        offset = 0
        for owner, fragment, text in self.fragments():
            yield owner, fragment, text, CharOffset(offset)
            offset += len(text)

    def prose_exclusions(self) -> ProseExclusions:
        """Map each fragment to local offsets covering inline exclusions and link targets."""
        spans = self.analysis().prose_exclusions
        result: ProseExclusions = {}
        for owner, fragment, text, offset in self.fragment_offsets():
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
        return result


type Owner = Document | Section


class TextSplice(NamedTuple):
    """Describe edits in the original coordinates of a single owned fragment."""

    owner: Owner
    fragment: Fragment
    edits: Edits


type ProseExclusions = dict[tuple[Owner, Fragment], tuple[Span, ...]]


def clone_for_transfer[T: Owner](source: T, clones: dict[Owner, Owner]) -> T:
    """Keep every copied link owner paired with its source before placement."""
    cloned = source.clone()
    clones.update(zip(cloned.walk(), source.walk(), strict=True))
    return cloned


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


class _OwnerAddresses(dict[Owner, VfsPath]):
    """An edit requiring a path must be able to identify the owner again on replay."""

    def __missing__(self, owner: Owner) -> VfsPath:
        raise ConflictError(
            Reason.CONSTRAINT,
            "Cannot record an edit inside an untitled section. Give the heading a title first.",
        )


def collect_addresses(documents: Mapping[VfsPath, Document]) -> dict[Owner, VfsPath]:
    """Map addressable owners, excluding branches below an untitled heading."""
    return _OwnerAddresses(
        pair for path, doc in documents.items() for pair in paths(doc, path)
    )


def _trailing_hash_closer(title: str) -> str:
    """Return an explicit closing hash marker when title ends with literal hashes."""
    return " #" if re.search(r"(?:^|[ \t])#+[ \t]*$", title) else ""
