"""Find local Markdown links and preserve source spelling when paths change."""

# PEP 810 lazy imports (__lazy_modules__ stays compatible with pyscn).
__lazy_modules__ = [
    "markdown_it.common.html_re",
    "markdown_it.common.utils",
    "markdown_it.helpers",
    "markdown_it.token",
]

import posixpath
import re
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import cached_property
from heapq import merge
from operator import attrgetter, itemgetter, methodcaller
from urllib.parse import quote, unquote

from attrs import frozen
from markdown_it.common.html_re import HTML_TAG_RE
from markdown_it.common.utils import unescapeAll
from markdown_it.helpers import parseLinkDestination, parseLinkTitle
from markdown_it.token import Token
from more_itertools import rlocate

from ..errors import ConflictError, Reason
from .edits import CharOffset, Edits
from .frontmatter import Frontmatter
from .markdown import LineNumber, ParsedSource
from .paths import has_drive_prefix
from .text import Span, contains_offset, is_escaped, merge_overlapping_spans

__all__ = [
    "Link",
    "LinkKind",
    "LinkScan",
    "inline_link_tokens",
    "is_backslash_relative_spelling",
    "is_relative_spelling",
    "is_safe_relative_posix",
    "may_contain_links",
    "posix_parent",
    "rebase_spelling",
    "relabeled_destinations",
    "scan_links",
    "target_path",
]

_INLINE_TOKEN = re.compile(r"!?\[|\]\(|\]|`+")
_BRACKETS = re.compile(r"!?\[|\]\(?")
_LINK_SPACE = re.compile(r"[ \t]*(?:\r?\n[ \t>]*)?")
_AUTOLINK = re.compile(r"<[A-Za-z][A-Za-z0-9+.\-]{1,31}:[^<>\x00-\x20]*>")
_BACKTICKS = re.compile(r"`+")


class LinkKind(StrEnum):
    """Classify discovered CommonMark link forms."""

    LINK = "link"
    IMAGE = "image"
    DEFINITION = "definition"


@dataclass(frozen=True, slots=True)
class _LinkMatch:
    """Parsed inline link, image, or reference definition span without regex backtracking."""

    start: int
    end: int
    dest_start: int
    dest_end: int
    kind: LinkKind
    label: str


def _skip_link_space(text: str, start: int, end: int) -> int:
    """Skip a gap inside one inline block, including a continuation's quote markers."""
    if start >= end or text[start] not in " \t\r\n":
        return start
    gap = _LINK_SPACE.match(text, start, end)
    return gap.end() if gap else start


def _destination_span(
    text: str, bracket: re.Match[str], stack: list[tuple[int, bool]]
) -> tuple[int, int] | None:
    """Consume one closing bracket and protect the destination and title of a valid link."""
    if not stack:
        return None
    _, image = stack.pop()
    if bracket.group() != "](":
        return None
    end = bracket.endpos
    start = _skip_link_space(text, bracket.end(), end)
    destination = parseLinkDestination(text, start, end)
    if not destination.ok:
        return None
    matched = _match_inline_close(text, destination.pos, end)
    if matched is None:
        return None
    if not image:
        _discard_outer_links(stack)
    return start, matched[0]


def _code_span(
    text: str, run: re.Match[str], end: int, last_end: dict[int, int]
) -> tuple[int, int] | None:
    """Match a backtick run to its closing run of equal length, or return None if unclosed."""
    opening = run.start() + int(is_escaped(text, run.start()))
    length = run.end() - opening
    if last_end.get(length, 0) <= run.end():
        return None
    closer = next(
        tick
        for tick in _BACKTICKS.finditer(text, run.end(), end)
        if tick.end() - tick.start() == length
    )
    return opening, closer.end()


def _inline_markers(
    text: str,
    start: int,
    end: int,
    delimiter: re.Pattern[str],
    *,
    include_brackets: bool = False,
) -> Iterator[re.Match[str]]:
    """Interleave unescaped markup. Link and backtick runs handle partial escapes."""
    patterns = [delimiter]
    if include_brackets:
        patterns.append(_BRACKETS)
    if text.find("<", start, end) >= 0:
        patterns.extend((HTML_TAG_RE, _AUTOLINK))
    if len(patterns) == 1:
        yield from delimiter.finditer(text, start, end)
        return
    for match in merge(
        *(p.finditer(text, start, end) for p in patterns), key=methodcaller("start")
    ):
        if match.re is delimiter or not is_escaped(text, match.start()):
            yield match


def inline_link_tokens(token: Token) -> Iterator[Token]:
    """Include links and images nested in image descriptions."""
    for child in token.children or ():
        if child.type in ("link_open", "image"):
            yield child
        if child.children:
            yield from inline_link_tokens(child)


def _backtick_ends(text: str, start: int, end: int) -> dict[int, int]:
    """Index the last possible code span closer for each backtick run length."""
    return {
        run.end() - run.start(): run.end()
        for run in _BACKTICKS.finditer(text, start, end)
    }


def _inline_exclusions(text: str, start: int, end: int, token: Token) -> Iterator[Span]:
    """Consume markup in source order so delimiters inside it cannot open new spans."""
    # Parsed titles omit list and quote prefixes. Use the source for their exact spans.
    has_title = any(
        child.attrGet("title") is not None for child in inline_link_tokens(token)
    )
    last_end = _backtick_ends(text, start, end)
    cursor = start
    stack: list[tuple[int, bool]] = []
    for match in _inline_markers(
        text, start, end, _BACKTICKS, include_brackets=has_title or bool(last_end)
    ):
        if match.start() < cursor:
            continue
        if match.re is _BACKTICKS:
            span = _code_span(text, match, end, last_end)
        elif match.re is not _BRACKETS:
            span = match.span()
        elif match.group().endswith("["):
            _push_inline_opener(text, match, stack)
            continue
        else:
            span = _destination_span(text, match, stack)
        if span:
            yield (CharOffset(span[0]), CharOffset(span[1]))
            cursor = span[1]


def _excluded_spans(
    text: str, line_starts: Sequence[int], tokens: Sequence[Token]
) -> list[Span]:
    """Protect non-prose blocks and inline markup from prose edits."""
    spans: list[Span] = []
    for token in tokens:
        if token.type not in (
            "fence",
            "code_block",
            "front_matter",
            "html_block",
            "definition",
            "inline",
        ):
            continue
        first, last = token.require_map()
        start = line_starts[first]
        end = line_starts[last] if last < len(line_starts) else len(text)
        if token.type == "inline":
            spans.extend(_inline_exclusions(text, start, end, token))
        else:
            spans.append((CharOffset(start), CharOffset(end)))
    return merge_overlapping_spans(spans)


def _match_inline_close(
    text: str,
    dest_end: int,
    limit: int,
) -> tuple[int, int] | None:
    """Return `(content_end, close_end)` after `)` for an inline destination and optional title."""
    pos = _skip_link_space(text, dest_end, limit)
    if text.startswith(")", pos, limit):
        return dest_end, pos + 1
    if pos == dest_end:
        return None
    title = parseLinkTitle(text, pos, limit)
    if not title.ok:
        return None
    close = _skip_link_space(text, title.pos, limit)
    return (title.pos, close + 1) if text.startswith(")", close, limit) else None


def _parse_inline_destination(
    text: str, start: int, dest_prefix_end: int, limit: int, *, image: bool
) -> tuple[_LinkMatch | None, int | None]:
    """Parse an inline destination after `](`, returning `(match, close_end)`."""
    dest_start = _skip_link_space(text, dest_prefix_end, limit)
    if dest_start >= limit:
        return None, None
    if text[dest_start] == ")":
        return None, dest_start + 1
    dest = parseLinkDestination(text, dest_start, limit)
    if not dest.ok:
        return None, None
    if text.find("\n", dest_start, dest.pos) != -1:
        return None, None
    matched = _match_inline_close(text, dest.pos, limit)
    if matched is None:
        return None, None
    end = matched[1]
    return (
        _LinkMatch(
            start=start,
            end=end,
            dest_start=dest_start,
            dest_end=dest.pos,
            kind=LinkKind.IMAGE if image else LinkKind.LINK,
            label=text[start + 1 + int(image) : dest_prefix_end - 2],
        ),
        end,
    )


def _push_inline_opener(
    text: str, match: re.Match[str], stack: list[tuple[int, bool]]
) -> None:
    """Record an unescaped `[` or `![` opener, preserving `[` when `!` is escaped."""
    start = match.start()
    image = match.group() == "!["
    if is_escaped(text, start):
        if image:
            stack.append((start + 1, False))
        return
    stack.append((start, image))


def _discard_outer_links(stack: list[tuple[int, bool]]) -> None:
    """A link invalidates enclosing links up to the nearest image description."""
    last_image = next(rlocate(stack, itemgetter(1)), -1)
    del stack[last_image + 1 :]


def _resolve_inline_close(
    text: str, match: re.Match[str], stack: list[tuple[int, bool]]
) -> tuple[_LinkMatch | None, int]:
    """Attempt to match `](` against the top bracket opener and return the parsed link and cursor."""
    if is_escaped(text, match.start()) or not stack:
        return None, match.start() + 1
    open_start, is_image = stack.pop()
    parsed, close_end = _parse_inline_destination(
        text, open_start, match.end(), match.endpos, image=is_image
    )
    if close_end is None:
        return None, match.start() + 1
    if not is_image:
        _discard_outer_links(stack)
    return parsed, close_end


def _step_inline_token(
    text: str,
    match: re.Match[str],
    stack: list[tuple[int, bool]],
    last_end: dict[int, int],
) -> tuple[_LinkMatch | None, int]:
    """Advance the inline bracket scanner over one regex match."""
    marker = match.group()
    if marker.startswith("`"):
        span = _code_span(text, match, match.endpos, last_end)
        return None, span[1] if span is not None else match.end()
    if marker.endswith("["):
        _push_inline_opener(text, match, stack)
        return None, match.end()
    if marker == "]":
        if not is_escaped(text, match.start()) and stack:
            stack.pop()
        return None, match.end()
    return _resolve_inline_close(text, match, stack)


def _inline_links(text: str, start: int, end: int) -> Iterator[_LinkMatch]:
    """Scan one inline block in source coordinates. Each match carries the block end in endpos."""
    if text.find("](", start, end) < 0:
        return
    last_end = _backtick_ends(text, start, end)
    stack: list[tuple[int, bool]] = []
    pos = start
    for match in _inline_markers(text, start, end, _INLINE_TOKEN):
        if match.start() < pos:
            continue
        if match.re is HTML_TAG_RE or match.re is _AUTOLINK:
            pos = match.end()
            continue
        parsed, pos = _step_inline_token(text, match, stack, last_end)
        if parsed is not None:
            yield parsed


def _definition_link(source: ParsedSource, token: Token) -> _LinkMatch | None:
    """Locate a parsed definition's original spelling without normalizing its URL or title."""
    first, last = token.require_map()
    text = source.text
    start, end = source.offsets[first], source.offsets[last]
    label: str = token.meta["label"]
    # CommonMark strips continuation indentation. Locate just the final label line
    # so escaped brackets, nested containers and multiline labels retain source offsets.
    final_line = source.offsets[first + label.count("\n")]
    suffix = label.rpartition("\n")[2] + "]:"
    close = text.find(suffix, final_line, end)
    if close == -1:
        return None
    remainder = text[close + len(suffix) : end].lstrip(" \t\r")
    if remainder.startswith("\n"):
        # Container markers are absent from the parser's continuation text.
        remainder = remainder[1:].lstrip(" \t>" if token.level else " \t")
    dest_start = end - len(remainder)
    dest = parseLinkDestination(text, dest_start, end)
    if not dest.ok or dest.pos == dest_start:
        return None
    return _LinkMatch(
        start=start,
        end=end,
        dest_start=dest_start,
        dest_end=dest.pos,
        kind=LinkKind.DEFINITION,
        label=label,
    )


def _block_links(source: ParsedSource) -> Iterator[_LinkMatch]:
    """Scan inline blocks and definitions, including shadowed labels."""
    for token in source.tokens:
        if token.type == "inline":
            first, last = token.require_map()
            start, end = source.offsets[first], source.offsets[last]
            yield from _inline_links(source.text, start, end)
        elif (
            token.type == "definition"
            and (link := _definition_link(source, token)) is not None
        ):
            yield link


def may_contain_links(text: str) -> bool:
    """Recognize possible inline destinations and reference definitions cheaply."""
    start = text.find("](")
    return (start >= 0 and text.find(")", start + 2) >= 0) or "]:" in text


@dataclass(frozen=True, slots=True, kw_only=True)
class Link:
    """Pure syntactic CommonMark link, image, or reference definition owned by Document/Section."""

    kind: LinkKind
    target: str
    spelling: str
    query: str
    fragment: str
    angle: bool
    start: CharOffset
    end: CharOffset
    line: LineNumber
    signature: str
    label: str

    @classmethod
    def from_match(cls, match: _LinkMatch, source: ParsedSource) -> Link:
        """Split a matched destination without changing escapes, wrappers or separators."""
        raw = source.text[match.dest_start : match.dest_end]
        angle = raw.startswith("<") and raw.endswith(">")
        target = raw[1:-1] if angle else raw
        before_fragment, hash_sep, fragment = target.partition("#")
        spelling, query_sep, query = before_fragment.partition("?")
        return cls(
            kind=match.kind,
            target=target,
            spelling=spelling,
            query=query_sep + query,
            fragment=hash_sep + fragment,
            angle=angle,
            start=CharOffset(match.dest_start),
            end=CharOffset(match.dest_end),
            line=source.line_at(match.dest_start),
            signature=source.text[match.start : match.end].rstrip("\r\n"),
            label=match.label,
        )

    @property
    def raw_token(self) -> str:
        """Reconstruct the full destination token including optional angle brackets."""
        return f"<{self.target}>" if self.angle else self.target

    def shifted(self, delta: int) -> Link:
        """Translate the character span between fragment and document coordinates."""
        return replace(
            self, start=CharOffset(self.start + delta), end=CharOffset(self.end + delta)
        )

    def after_edits(self, edits: Edits) -> Link | None:
        """Shift a link span across non-overlapping edits, returning None if modified or inserted into."""
        delta = 0
        for edit in edits:
            if (
                edit.start == edit.end
                and edit.text
                and self.start <= edit.start <= self.end
            ):
                return None
            if edit.end <= self.start:
                delta += edit.delta
            elif edit.start < self.end:
                # A direct edit of a destination authors a new reference.
                return None
        return self.shifted(delta)

    def after_splices(self, splices: Sequence[Edits]) -> Link | None:
        """Apply edit sequences in order to a link span, stopping at None once touched."""
        shifted: Link | None = self
        for edits in splices:
            if shifted is None:
                break
            shifted = shifted.after_edits(edits)
        return shifted

    @property
    def is_inline(self) -> bool:
        """Return True for inline links and images (False for reference definitions)."""
        return self.kind is not LinkKind.DEFINITION


@frozen
class LinkScan:
    """Share syntax for one immutable source without retaining editable owners."""

    source: ParsedSource

    @cached_property
    def _excluded(self) -> list[Span]:
        if not self.source.inline:
            raise ValueError("Link analysis requires inline parsing")
        return _excluded_spans(
            self.source.text, self.source.offsets, self.source.tokens
        )

    @cached_property
    def _candidates(self) -> list[_LinkMatch]:
        text = self.source.text
        if not may_contain_links(text):
            return []
        matches = sorted(
            _block_links(self.source),
            key=attrgetter("dest_start", "dest_end"),
        )
        candidates: list[_LinkMatch] = []
        last_end = 0
        for match in matches:
            inline = match.kind is not LinkKind.DEFINITION
            if match.dest_start < last_end or (
                inline and contains_offset(self._excluded, match.start)
            ):
                continue
            last_end = match.dest_end
            if not text.startswith("<>", match.dest_start, match.dest_end):
                candidates.append(match)
        return candidates

    @cached_property
    def links(self) -> tuple[Link, ...]:
        """Return syntactic destinations in source order without resolving targets."""
        return tuple(Link.from_match(match, self.source) for match in self._candidates)

    def outside_labels(self) -> tuple[str, ...] | None:
        """Keep all syntax except inline link/image labels; return None on nested links."""
        parts: list[str] = []
        cursor = 0
        for match in self._candidates:
            if match.kind is not LinkKind.DEFINITION:
                start = match.start + 1 + int(match.kind is LinkKind.IMAGE)
                if start < cursor:
                    return None
                parts.append(self.source.text[cursor:start])
                cursor = start + len(match.label)
        parts.append(self.source.text[cursor:])
        return tuple(parts)

    @cached_property
    def prose_exclusions(self) -> tuple[Span, ...]:
        """Protect code and destination spelling, including in otherwise link-free text."""
        spans = self._excluded.copy()
        spans.extend(
            (CharOffset(match.dest_start), CharOffset(match.dest_end))
            for match in self._candidates
            if match.kind is not LinkKind.DEFINITION
        )
        return tuple(merge_overlapping_spans(spans))


def relabeled_destinations(before: str, after: str) -> dict[CharOffset, CharOffset]:
    """Rebind unique destinations if only the visible labels of a fragment changed."""
    if before == after:
        return {}
    original = LinkScan(ParsedSource.from_body(before))
    current = LinkScan(ParsedSource.from_body(after))
    original_outside = original.outside_labels()
    current_outside = current.outside_labels()
    if (
        len(original.links) != len(current.links)
        or original_outside is None
        or current_outside is None
        or original_outside != current_outside
    ):
        return {}
    counts = Counter(link.raw_token for link in original.links)
    return {
        old.start: new.start
        for old, new in zip(original.links, current.links, strict=True)
        if old.kind == new.kind
        and old.raw_token == new.raw_token
        and counts[old.raw_token] == 1
    }


def posix_parent(path: str) -> str:
    """Return the POSIX parent directory of a relative path string, or empty at root."""
    parent = posixpath.dirname(path)
    return "" if parent == "." else parent


def is_safe_relative_posix(path: str) -> bool:
    """Reject rooted, backslash-bearing, or control-newline paths (allows colons after normalization)."""
    return (
        not path.startswith("/")
        and "\\" not in path
        and not any(ch in path for ch in ("\x00", "\r", "\n"))
    )


def is_relative_spelling(path: str) -> bool:
    """Allow decoded relative paths, including parent segments before workspace resolution."""
    return is_safe_relative_posix(path) and ":" not in path.partition("/")[0]


def is_backslash_relative_spelling(target: str) -> bool:
    """Report whether a relative-looking link target contains literal or Markdown-unescaped backslashes (excluding percent-encoded %5c)."""
    decoded = unescapeAll(target)
    if (
        not decoded
        or decoded.startswith(("/", "\\"))
        or ":" in decoded.partition("/")[0]
        or re.search(r"%(?:00|2f|5c)", decoded, re.IGNORECASE)
    ):
        return False
    try:
        decoded = unquote(decoded, errors="strict")
    except UnicodeDecodeError:
        return False
    return "\\" in decoded and not any(ch in decoded for ch in ("\x00", "\r", "\n"))


def target_path(target: str, parent: str) -> str | None:
    """Resolve a local relative URL target against parent, returning None for remote or unsafe forms."""
    target = unescapeAll(target)
    if re.search(r"%(?:00|2f|5c)", target, re.IGNORECASE):
        return None
    if ":" in target.partition("/")[0]:
        return None
    try:
        target = unquote(target, errors="strict")
    except UnicodeDecodeError:
        return None
    if not is_safe_relative_posix(target) or has_drive_prefix(target):
        return None
    joined = f"{parent}/{target}" if parent else target
    normalized = posixpath.normpath(joined)
    if normalized == ".":
        return ""
    return (
        normalized
        if is_safe_relative_posix(normalized) and not has_drive_prefix(normalized)
        else None
    )


def _destination_pattern(*, inline: bool, use_angle: bool) -> str:
    """Return the regex validating a rebased Markdown link destination spelling."""
    if use_angle:
        return r"[^\r\n<>\\]+"
    return r"[^()\x00-\x20\x7f#<>\\]+" if inline else r"[^\x00-\x20\x7f#<>\\]+"


def _needs_percent_encoding(target: str, relative: str) -> bool:
    """Report whether a rebased destination requires URL percent-encoding."""
    return (
        "%" in target
        or "%" in relative
        or any(c in relative for c in "?#<>")
        or any(ord(c) < 0x20 or ord(c) == 0x7F for c in relative)
        or unescapeAll(relative) != relative
    )


def rebase_spelling(
    *,
    target: str,
    final: str,
    parent: str,
    inline: bool,
    angle: bool = False,
    preserve_valid: bool = True,
) -> tuple[str, bool]:
    """Compute a valid relative Markdown spelling and angle-bracket flag for final from parent."""
    if preserve_valid and target_path(target, parent) == final:
        return target, angle
    relative = posixpath.relpath(final or ".", parent or ".")
    use_angle = angle or any(c in relative for c in " ()")
    if ":" in relative.partition("/")[0]:
        relative = f"./{relative}"
    if _needs_percent_encoding(target, relative):
        relative = quote(relative, safe="/ ()" if use_angle else "/")
    if target.endswith("/"):
        relative += "/"
    pattern = _destination_pattern(inline=inline, use_angle=use_angle)
    if not re.fullmatch(pattern, relative) or target_path(relative, parent) != final:
        raise ConflictError(
            Reason.CONSTRAINT,
            f"Cannot represent rewritten link target {relative!r} in supported Markdown syntax.",
        )
    return relative, use_angle


def scan_links(text: str) -> tuple[Link, ...]:
    """Scan a standalone Markdown source, including YAML/TOML frontmatter boundaries."""
    frontmatter, body = Frontmatter.extract(text)
    links = LinkScan(ParsedSource.from_body(body)).links
    if frontmatter is None:
        return links
    char_shift = len(frontmatter.render())
    line_shift = frontmatter.line_count
    return tuple(
        replace(link.shifted(char_shift), line=LineNumber(link.line + line_shift))
        for link in links
    )
