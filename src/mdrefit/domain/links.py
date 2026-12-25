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
from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from heapq import merge
from operator import attrgetter, itemgetter, methodcaller
from urllib.parse import quote, unquote

from markdown_it.common.html_re import HTML_TAG_RE
from markdown_it.common.utils import unescapeAll
from markdown_it.helpers import parseLinkDestination, parseLinkTitle
from markdown_it.token import Token
from more_itertools import rlocate

from ..errors import ConflictError, Reason
from .edits import CharOffset
from .markdown import LineNumber, parse_blocks
from .text import Span, contains_offset, merge_overlapping_spans

__all__ = [
    "Link",
    "LinkKind",
    "LinkScan",
    "posix_parent",
    "rebase_spelling",
    "scan_links",
    "target_path",
]

_INLINE_TOKEN = re.compile(r"!?\[|\]\(|\]|`+")
_REF_OPEN = re.compile(r"^[ \t]*\[[^\]\n]+\]:[ \t]*", re.MULTILINE)
_BRACKETS = re.compile(r"\[|\](?:\(\s*)?")
_HSPACE = re.compile(r"[ \t]*")
_SPACE = re.compile(r"\s+")
_TITLE_CLOSE = re.compile(r"\s*\)")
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
    target: str
    query: str
    fragment: str
    angle: bool
    inline: bool
    image: bool
    signature: str


def _escaped(text: str, offset: int) -> bool:
    """Return True when an odd run of backslashes precedes offset."""
    start = offset
    while start > 0 and text[start - 1] == "\\":
        start -= 1
    return (offset - start) % 2 == 1


def _split_destination(raw_dest: str) -> tuple[str, str, str, bool]:
    """Split a raw destination token into `(path, query, fragment, angle)`."""
    angle = len(raw_dest) >= 2 and raw_dest[0] == "<" and raw_dest[-1] == ">"
    inner = raw_dest[1:-1] if angle else raw_dest
    before_frag, hash_sep, frag = inner.partition("#")
    target, q_sep, q_rest = before_frag.partition("?")
    return target, q_sep + q_rest, hash_sep + frag, angle


def _destination_span(
    text: str, bracket: re.Match[str], end: int, titles: set[str]
) -> tuple[int, int] | None:
    """Return the protected destination-and-title span after a closing bracket, or None."""
    if not bracket.group().startswith("]("):
        return None
    destination = parseLinkDestination(text, bracket.end(), end)
    if not destination.ok:
        return None
    matched = _match_inline_close(text, destination.pos, end, allowed_titles=titles)
    return (bracket.end(), matched[0]) if matched is not None else None


def _code_span(
    text: str, run: re.Match[str], end: int, last_end: dict[int, int]
) -> tuple[int, int] | None:
    """Match a backtick run to its closing run of equal length, or return None if unclosed."""
    opening = run.start() + int(_escaped(text, run.start()))
    length = run.end() - opening
    if last_end.get(length, 0) <= run.end():
        return None
    closer = next(
        tick
        for tick in _BACKTICKS.finditer(text, run.end(), end)
        if tick.end() - tick.start() == length
    )
    return opening, closer.end()


def _inline_openers(
    text: str, start: int, end: int, *, include_brackets: bool
) -> Iterator[re.Match[str]]:
    """Yield unescaped inline delimiter openers in ascending source offset order."""
    patterns = [HTML_TAG_RE, _AUTOLINK, _BACKTICKS]
    if include_brackets:
        patterns.append(_BRACKETS)
    matches = merge(
        *(p.finditer(text, start, end) for p in patterns), key=methodcaller("start")
    )
    for match in matches:
        if match.re is _BACKTICKS or not _escaped(text, match.start()):
            yield match


def _link_titles(token: Token) -> set[str]:
    """Only accept titles recognized by the Markdown parser."""
    return {
        title
        for child in token.children or ()
        if child.type in ("link_open", "image")
        and isinstance(title := child.attrGet("title"), str)
    }


def _backtick_ends(text: str, start: int, end: int) -> dict[int, int]:
    """Index the last possible code span closer for each backtick run length."""
    return {
        run.end() - run.start(): run.end()
        for run in _BACKTICKS.finditer(text, start, end)
    }


def _inline_exclusions(text: str, start: int, end: int, token: Token) -> Iterator[Span]:
    """Consume markup in source order so delimiters inside it cannot open new spans."""
    titles = _link_titles(token)
    last_end = _backtick_ends(text, start, end)
    cursor = start
    depth = 0
    for match in _inline_openers(
        text, start, end, include_brackets=bool(titles or last_end)
    ):
        if match.start() < cursor:
            continue
        if match.re is _BACKTICKS:
            span = _code_span(text, match, end, last_end)
        elif match.re is not _BRACKETS:
            span = match.span()
        elif match.group() == "[":
            depth += 1
            continue
        elif not depth:
            continue
        else:
            depth -= 1
            span = _destination_span(text, match, end, titles)
        if span:
            yield (CharOffset(span[0]), CharOffset(span[1]))
            cursor = span[1]


def _excluded_spans(text: str, line_starts: list[int]) -> tuple[list[Span], list[Span]]:
    """Separate inline exclusions from whole blocks that cannot define references."""
    spans: list[Span] = []
    reference_spans: list[Span] = []
    for token in parse_blocks(text):
        if token.type not in (
            "fence",
            "code_block",
            "front_matter",
            "html_block",
            "inline",
        ):
            continue
        first, last = token.require_map()
        start = line_starts[first]
        end = line_starts[last] if last < len(line_starts) else len(text)
        reference_spans.append((CharOffset(start), CharOffset(end)))
        if token.type == "inline":
            spans.extend(_inline_exclusions(text, start, end, token))
        else:
            spans.append((CharOffset(start), CharOffset(end)))
    return merge_overlapping_spans(spans), merge_overlapping_spans(reference_spans)


def _match_inline_close(
    text: str,
    dest_end: int,
    limit: int,
    *,
    allowed_titles: set[str] | None = None,
) -> tuple[int, int] | None:
    """Return `(content_end, close_end)` after `)` for an inline destination and optional title."""
    close = _TITLE_CLOSE.match(text, dest_end, limit)
    if close is not None:
        return dest_end, close.end()
    gap = _SPACE.match(text, dest_end, limit)
    if gap is None:
        return None
    title = parseLinkTitle(text, gap.end(), limit)
    if not title.ok or (allowed_titles is not None and title.str not in allowed_titles):
        return None
    close = _TITLE_CLOSE.match(text, title.pos, limit)
    return (title.pos, close.end()) if close is not None else None


def _parse_inline_destination(
    text: str, start: int, dest_prefix_end: int, *, image: bool
) -> tuple[_LinkMatch | None, int | None]:
    """Parse an inline destination after `](`, returning `(match, close_end)`."""
    limit = len(text)
    lead = _HSPACE.match(text, dest_prefix_end, limit)
    dest_start = lead.end() if lead is not None else dest_prefix_end
    if dest_start >= limit:
        return None, None
    if text[dest_start] == ")":
        return None, dest_start + 1
    dest = parseLinkDestination(text, dest_start, limit)
    if not dest.ok:
        return None, None
    raw_dest = text[dest_start : dest.pos]
    if "\n" in raw_dest:
        return None, None
    matched = _match_inline_close(text, dest.pos, limit)
    if matched is None:
        return None, None
    end = matched[1]
    target, query, fragment, angle = _split_destination(raw_dest)
    if not target and not fragment and not query:
        return None, end
    return (
        _LinkMatch(
            start=start,
            end=end,
            dest_start=dest_start,
            dest_end=dest.pos,
            target=target,
            query=query,
            fragment=fragment,
            angle=angle,
            inline=True,
            image=image,
            signature=text[start:end],
        ),
        end,
    )


def _push_inline_opener(
    text: str, match: re.Match[str], stack: list[tuple[int, bool]]
) -> None:
    """Record an unescaped `[` or `![` opener, preserving `[` when `!` is escaped."""
    start = match.start()
    image = match.group() == "!["
    if _escaped(text, start):
        if image:
            stack.append((start + 1, False))
        return
    stack.append((start, image))


def _resolve_inline_close(
    text: str, match: re.Match[str], stack: list[tuple[int, bool]]
) -> tuple[_LinkMatch | None, list[tuple[int, bool]], int]:
    """Attempt to match `](` against the top bracket opener and return updated stack/cursor."""
    if _escaped(text, match.start()) or not stack:
        return None, stack, match.start() + 1
    open_start, is_image = stack.pop()
    if "\n\n" in text[open_start : match.start()]:
        return None, stack, match.start() + 1
    parsed, close_end = _parse_inline_destination(
        text, open_start, match.end(), image=is_image
    )
    if close_end is None:
        return None, stack, match.start() + 1
    if not is_image:
        # CommonMark forbids nested links, but an enclosing image isolates alt text from outer links.
        last_image = next(rlocate(stack, itemgetter(1)), -1)
        stack = stack[: last_image + 1]
    return parsed, stack, close_end


def _step_inline_token(
    text: str,
    match: re.Match[str],
    stack: list[tuple[int, bool]],
    last_end: dict[int, int],
) -> tuple[_LinkMatch | None, list[tuple[int, bool]], int]:
    """Advance the inline bracket scanner over one regex match."""
    marker = match.group()
    if marker.startswith("`"):
        span = _code_span(text, match, len(text), last_end)
        return None, stack, span[1] if span is not None else match.end()
    if marker.endswith("["):
        _push_inline_opener(text, match, stack)
        return None, stack, match.end()
    if marker == "]":
        if not _escaped(text, match.start()) and stack:
            stack.pop()
        return None, stack, match.end()
    return _resolve_inline_close(text, match, stack)


def _inline_links(text: str) -> Iterator[_LinkMatch]:
    """Scan inline link and image candidates in linear time with balanced brackets."""
    last_end = _backtick_ends(text, 0, len(text))
    stack: list[tuple[int, bool]] = []
    pos = 0
    matches = merge(
        *(p.finditer(text) for p in (_INLINE_TOKEN, HTML_TAG_RE, _AUTOLINK)),
        key=methodcaller("start"),
    )
    for match in matches:
        if match.start() < pos:
            continue
        if match.re is HTML_TAG_RE or match.re is _AUTOLINK:
            if not _escaped(text, match.start()):
                pos = match.end()
            continue
        parsed, stack, pos = _step_inline_token(text, match, stack, last_end)
        if parsed is not None:
            yield parsed


def _reference_line_end(text: str, dest_end: int, line_end: int) -> bool:
    """Confirm a reference definition line ends after optional whitespace and a valid title."""
    if not text[dest_end:line_end].strip():
        return True
    gap = _SPACE.match(text, dest_end, line_end)
    if gap is None:
        return False
    title = parseLinkTitle(text, gap.end(), line_end)
    return title.ok and not text[title.pos : line_end].strip()


def _parse_reference_candidate(text: str, match: re.Match[str]) -> _LinkMatch | None:
    """Parse one CommonMark reference definition line if destination and optional title match."""
    if _escaped(text, match.start()):
        return None
    newline = text.find("\n", match.end())
    line_end = len(text) if newline == -1 else newline
    dest_start = match.end()
    dest = parseLinkDestination(text, dest_start, line_end)
    if not dest.ok or dest.pos == dest_start:
        return None
    if not _reference_line_end(text, dest.pos, line_end):
        return None
    raw_dest = text[dest_start : dest.pos]
    target, query, fragment, angle = _split_destination(raw_dest)
    if not target and not fragment and not query:
        return None
    return _LinkMatch(
        start=match.start(),
        end=line_end,
        dest_start=dest_start,
        dest_end=dest.pos,
        target=target,
        query=query,
        fragment=fragment,
        angle=angle,
        inline=False,
        image=False,
        signature=text[match.start() : line_end],
    )


def _reference_links(text: str) -> Iterator[_LinkMatch]:
    """Scan CommonMark reference definitions including angle-bracketed destinations and titles."""
    for match in _REF_OPEN.finditer(text):
        parsed = _parse_reference_candidate(text, match)
        if parsed is not None:
            yield parsed


@dataclass(slots=True)
class LinkScan:
    """Reuse one set of nonoverlapping link matches for rewriting and line diagnostics."""

    candidates: list[_LinkMatch]
    line_starts: list[int]
    inline_excluded: tuple[Span, ...] = ()

    def line_at(self, offset: int) -> LineNumber:
        """Map a character offset to its one-based source line number."""
        return LineNumber(bisect_right(self.line_starts, offset))

    @classmethod
    def parse(cls, text: str, *, compute_exclusions: bool = False) -> LinkScan:
        """Exclude protected Markdown regions before choosing which match owns each span."""
        matches = sorted(
            [*_reference_links(text), *_inline_links(text)],
            key=attrgetter("dest_start", "dest_end"),
        )
        starts = [0, *(m.end() for m in re.finditer("\n", text))]
        if not matches and not compute_exclusions:
            return cls([], starts)
        inline_excluded, reference_excluded = _excluded_spans(text, starts)
        candidates: list[_LinkMatch] = []
        last_dest_end = 0
        for match in matches:
            excluded = inline_excluded if match.inline else reference_excluded
            if match.dest_start < last_dest_end or contains_offset(
                excluded, match.start
            ):
                continue
            candidates.append(match)
            last_dest_end = match.dest_end
        return cls(candidates, starts, tuple(inline_excluded))


def posix_parent(path: str) -> str:
    """Return the POSIX parent directory of a relative path string, or empty at root."""
    parent = posixpath.dirname(path)
    return "" if parent == "." else parent


def target_path(target: str, parent: str) -> str | None:
    """Resolve a local relative URL target against parent, returning None for remote or unsafe forms."""
    target = unescapeAll(target)
    if re.search(r"%(?:00|2f|5c)", target, re.IGNORECASE):
        return None
    try:
        target = unquote(target, errors="strict")
    except UnicodeDecodeError:
        return None
    if (
        any(ch in target for ch in ("\x00", "\r", "\n"))
        or target.startswith(("/", "\\"))
        or ":" in target.split("/", 1)[0]
    ):
        return None
    joined = f"{parent}/{target}" if parent else target
    normalized = posixpath.normpath(joined)
    if normalized == ".":
        return ""
    if normalized.startswith(("/", "\\")) or ":" in normalized.split("/", 1)[0]:
        return None
    return normalized


def _destination_pattern(*, inline: bool, use_angle: bool) -> str:
    """Return the regex validating a rebased Markdown link destination spelling."""
    if use_angle:
        return r"[^\r\n<>\\]+"
    return r"[^()\s#<>\\]+" if inline else r"[^\s#<>\\]+"


def _needs_percent_encoding(target: str, relative: str, *, encode: bool) -> bool:
    """Report whether a rebased destination requires URL percent-encoding."""
    return (
        "%" in target
        or "%" in relative
        or "?" in relative
        or (encode and any(c in relative for c in "#<>"))
    )


def rebase_spelling(
    target: str,
    final: str,
    parent: str,
    *,
    inline: bool,
    angle: bool = False,
    encode: bool = False,
    preserve_valid: bool = True,
) -> tuple[str, bool]:
    """Compute a valid relative Markdown spelling and angle-bracket flag for final from parent."""
    if preserve_valid and target_path(target, parent) == final:
        return target, angle
    relative = posixpath.relpath(final or ".", parent or ".")
    use_angle = angle or any(c in relative for c in " ()")
    if _needs_percent_encoding(target, relative, encode=encode):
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

    @property
    def raw_token(self) -> str:
        """Reconstruct the full destination token including optional angle brackets."""
        return f"<{self.target}>" if self.angle else self.target

    @property
    def is_inline(self) -> bool:
        """Return True for inline links and images (False for reference definitions)."""
        return self.kind is not LinkKind.DEFINITION


def scan_links(text: str) -> tuple[Link, ...]:
    """Scan all syntactic CommonMark links, images, and reference definitions without VFS resolution."""
    scan = LinkScan.parse(text)
    result: list[Link] = []
    for match in scan.candidates:
        if not match.target and not match.query and not match.fragment:
            continue
        kind = (
            LinkKind.DEFINITION
            if not match.inline
            else LinkKind.IMAGE
            if match.image
            else LinkKind.LINK
        )
        raw_target = match.target + match.query + match.fragment
        result.append(
            Link(
                kind=kind,
                target=raw_target,
                spelling=match.target,
                query=match.query,
                fragment=match.fragment,
                angle=match.angle,
                start=CharOffset(match.dest_start),
                end=CharOffset(match.dest_end),
                line=scan.line_at(match.dest_start),
                signature=match.signature,
            )
        )
    return tuple(result)
