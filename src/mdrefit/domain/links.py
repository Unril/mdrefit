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
from dataclasses import dataclass, field, replace
from enum import StrEnum
from functools import cached_property
from heapq import merge
from operator import attrgetter, itemgetter, methodcaller
from typing import Literal
from urllib.parse import quote, unquote

from attrs import frozen
from markdown_it.common.html_re import HTML_TAG_RE
from markdown_it.common.utils import unescapeAll
from markdown_it.helpers import parseLinkDestination, parseLinkTitle
from markdown_it.token import Token
from more_itertools import rlocate

from ..errors import ConflictError, Reason
from .edits import CharOffset, Edits
from .markdown import LineNumber, ParsedSource
from .paths import has_drive_prefix
from .text import Span, is_escaped, merge_overlapping_spans

__all__ = [
    "Link",
    "LinkKind",
    "LinkOrigin",
    "LinkScan",
    "format_markdown_link",
    "inline_link_tokens",
    "is_backslash_relative_spelling",
    "is_safe_relative_posix",
    "may_contain_links",
    "parse_link_origin",
    "posix_parent",
    "rebase_spelling",
    "relabeled_destinations",
    "split_link_path",
    "target_path",
]

_INLINE_TOKEN = re.compile(r"!?\[|\]\(?|`+")
_LINK_SPACE = re.compile(r"[ \t]*(?:\r?\n[ \t>]*)?")
_AUTOLINK = re.compile(r"<[A-Za-z][A-Za-z0-9+.\-]{1,31}:[^<>\x00-\x20]*>")
_BACKTICKS = re.compile(r"`+")
_ONE_LINE_RE = re.compile(r"[ \t]*\r?\n+[ \t]*")
_LABEL_ESCAPE_RE = re.compile(r"([\\\[\]*_~<>&`])")
_ORIGIN_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


class LinkKind(StrEnum):
    """Classify discovered CommonMark link forms."""

    LINK = "link"
    IMAGE = "image"
    DEFINITION = "definition"


@dataclass(frozen=True, slots=True, kw_only=True)
class _LinkMatch:
    """Parsed inline link, image, or reference definition span without regex backtracking."""

    start: int
    end: int
    dest_start: int
    dest_end: int
    kind: LinkKind
    label: str
    binding: str | None = None


def _skip_link_space(text: str, start: int, end: int) -> int:
    """Skip a gap inside one inline block, including a continuation's quote markers."""
    if start >= end or text[start] not in " \t\r\n":
        return start
    gap = _LINK_SPACE.match(text, start, end)
    return gap.end() if gap else start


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
) -> Iterator[re.Match[str]]:
    """Interleave unescaped markup. Link and backtick runs handle partial escapes."""
    patterns = [delimiter]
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
) -> tuple[_LinkMatch, int] | None:
    """Consume a closing bracket. Even an empty link invalidates enclosing links."""
    if not stack or is_escaped(text, match.start()):
        return None
    start, image = stack.pop()
    if match.group() == "]":
        return None
    limit = match.endpos
    dest_start = _skip_link_space(text, match.end(), limit)
    if text.startswith(")", dest_start, limit):
        if not image:
            _discard_outer_links(stack)
        return None
    dest = parseLinkDestination(text, dest_start, limit)
    if not dest.ok or text.find("\n", dest_start, dest.pos) >= 0:
        return None
    close = _match_inline_close(text, dest.pos, limit)
    if close is None:
        return None
    if not image:
        _discard_outer_links(stack)
    content_end, close_end = close
    link = _LinkMatch(
        start=start,
        end=close_end,
        dest_start=dest_start,
        dest_end=dest.pos,
        kind=LinkKind.IMAGE if image else LinkKind.LINK,
        label=text[start + 1 + int(image) : match.start()],
    )
    return link, content_end


def _definition_link(
    source: ParsedSource, token: Token, seen: set[str]
) -> _LinkMatch | None:
    """Locate a parsed definition's original spelling without normalizing its URL or title."""
    # Only the first definition binds uses, even if its URL is external or empty.
    identifier = token.meta["id"]
    binding = None if identifier in seen else identifier
    seen.add(identifier)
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
        binding=binding,
    )


@dataclass(slots=True)
class _Markup:
    """Keep source ranges for both link repair and prose editing."""

    links: list[_LinkMatch] = field(default_factory=list)
    exclusions: list[Span] = field(default_factory=list)
    literal_blocks: list[tuple[int, int]] = field(default_factory=list)

    def scan_inline(
        self, text: str, start: int, end: int, delimiter: re.Pattern[str]
    ) -> None:
        """Consume source markup once so its contents cannot open another span."""
        last_end = _backtick_ends(text, start, end)
        stack: list[tuple[int, bool]] = []
        cursor = start
        for match in _inline_markers(text, start, end, delimiter):
            if match.start() < cursor:
                continue
            if match.re is not delimiter:
                span = match.span()
            elif match.group().startswith("`"):
                span = _code_span(text, match, end, last_end)
            elif match.group().endswith("["):
                _push_inline_opener(text, match, stack)
                continue
            else:
                if close := _resolve_inline_close(text, match, stack):
                    link, content_end = close
                    self.links.append(link)
                    cursor = link.end
                    self.exclusions.append(
                        (CharOffset(link.dest_start), CharOffset(content_end))
                    )
                continue
            if span:
                left, cursor = span
                self.exclusions.append((CharOffset(left), CharOffset(cursor)))


def _scan_blocks(source: ParsedSource) -> _Markup:
    """Read candidate links now, deferring link-free literals until prose is requested."""
    markup = _Markup()
    seen: set[str] = set()
    for token in source.tokens:
        if token.type not in (
            "inline",
            "definition",
            "fence",
            "code_block",
            "html_block",
        ):
            continue
        first, last = token.require_map()
        start, end = source.offsets[first], source.offsets[last]
        if token.type == "inline":
            if source.text.find("](", start, end) >= 0:
                markup.scan_inline(source.text, start, end, _INLINE_TOKEN)
            else:
                markup.literal_blocks.append((start, end))
            continue
        markup.exclusions.append((CharOffset(start), CharOffset(end)))
        if token.type == "definition" and (
            link := _definition_link(source, token, seen)
        ):
            markup.links.append(link)
    return markup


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
    binding: str | None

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
            binding=match.binding,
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
    def _markup(self) -> _Markup:
        return _scan_blocks(self.source)

    @cached_property
    def _candidates(self) -> list[_LinkMatch]:
        text = self.source.text
        if not may_contain_links(text):
            return []
        matches = sorted(
            self._markup.links,
            key=attrgetter("dest_start", "dest_end"),
        )
        candidates: list[_LinkMatch] = []
        last_end = 0
        for match in matches:
            if match.dest_start < last_end:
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
        if not self.source.inline:
            raise ValueError("Link analysis requires inline parsing")
        for start, end in self._markup.literal_blocks:
            self._markup.scan_inline(self.source.text, start, end, _BACKTICKS)
        return tuple(merge_overlapping_spans(self._markup.exclusions))


def relabeled_destinations(before: str, after: str) -> dict[CharOffset, CharOffset]:
    """Rebind unique destinations if only the visible labels of a fragment changed."""
    if before == after:
        return {}
    original = LinkScan(ParsedSource(before))
    current = LinkScan(ParsedSource(after))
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


def _decode_relative_target(target: str) -> str | None:
    """Keep literal backslashes for audit, but reject encoded separators before decoding."""
    target = unescapeAll(target)
    if (
        target.startswith(("/", "\\"))
        or ":" in target.partition("/")[0]
        or re.search(r"%(?:00|2f|5c)", target, re.IGNORECASE)
    ):
        return None
    try:
        return unquote(target, errors="strict")
    except UnicodeDecodeError:
        return None


def is_backslash_relative_spelling(target: str) -> bool:
    """Report relative-looking backslash paths separately from external links."""
    decoded = _decode_relative_target(target)
    return (
        decoded is not None
        and "\\" in decoded
        and not any(ch in decoded for ch in ("\x00", "\r", "\n"))
    )


def target_path(target: str, parent: str) -> str | None:
    """Resolve a local relative URL target against parent, returning None for remote or unsafe forms."""
    decoded = _decode_relative_target(target)
    if (
        decoded is None
        or not is_safe_relative_posix(decoded)
        or has_drive_prefix(decoded)
    ):
        return None
    joined = f"{parent}/{decoded}" if parent else decoded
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


type LinkOrigin = Literal["/"] | tuple[str, ...] | None


def split_link_path(raw: str) -> tuple[str, ...]:
    """Decode virtual-path escapes and split a slash-delimited link path."""
    if "\\" in raw:
        unescaped = raw.replace("\\\\", "\x00").replace("\\[", "[").replace("\\]", "]")
        if "\\" in unescaped:
            raise ValueError(
                f"Use '/' between path segments in md_link_from: {unescaped}"
            )
        raw = unescaped.replace("\x00", "\\")
    return tuple(part for part in raw.split("/") if part and part != ".")


def parse_link_origin(origin: str) -> Literal["/"] | tuple[str, ...]:
    """Validate and split a workspace-relative md_link_from origin or '/'."""
    if origin == "/":
        return "/"
    if "\\\\" in origin:
        raise ValueError(f"Use '/' between path segments in md_link_from: {origin}")
    parts = split_link_path(origin)
    if (
        origin.startswith("/")
        or ".." in parts
        or _ORIGIN_SCHEME_RE.match(origin) is not None
    ):
        raise ValueError("md_link_from expects a workspace-relative path or '/'")
    # Keep an empty filename so dropping the last part gives the whole directory.
    return (*parts, "") if origin.endswith("/") else parts


def _rebase_external_target(
    target: str, source_root: str | None, relative_root: str | None
) -> str:
    """Map an external query root back to its workspace-relative spelling."""
    if source_root is None:
        return target
    if target != source_root and not target.startswith(source_root + "/"):
        return target
    if relative_root is None:
        raise ValueError("Cannot link across drives")
    return relative_root + target.removeprefix(source_root)


def _encode_uri_parts(parts: Sequence[str]) -> str:
    return "/".join(quote(part, safe="-_.~") for part in parts)


def _relative_href(target: tuple[str, ...], base: tuple[str, ...]) -> str:
    shared = 0
    for left, right in zip(base, target, strict=False):
        if left != right:
            break
        shared += 1
    prefix = "../" * (len(base) - shared)
    return prefix + _encode_uri_parts(target[shared:])


def _cross_drive_target_parts(
    target: str,
    origin: LinkOrigin,
    source_root: str | None,
    relative_root: str | None,
) -> tuple[str, ...] | None:
    """Resolve target parts directly for an external directory origin when no workspace path exists."""
    if (
        source_root is None
        or relative_root is not None
        or not isinstance(origin, tuple)
    ):
        return None
    source_parts = split_link_path(source_root)
    if (
        not source_parts
        or len(origin) < len(source_parts)
        or origin[: len(source_parts)] != source_parts
    ):
        return None
    target_parts = split_link_path(target)
    if target_parts[:1] != source_parts[:1]:
        raise ValueError("Cannot link across drives")
    return target_parts


def _site_href(target_parts: tuple[str, ...]) -> str:
    if target_parts and target_parts[0] == "..":
        raise ValueError("Site link target is outside the workspace")
    return "/" + _encode_uri_parts(target_parts)


def _link_href(
    *,
    kind: str,
    target: str | None,
    origin: LinkOrigin,
    source_root: str | None,
    relative_root: str | None,
) -> str:
    if kind == "section" and origin is None:
        return ""
    target_parts = _cross_drive_target_parts(
        target or "", origin, source_root, relative_root
    )
    if target_parts is None:
        rebased = _rebase_external_target(target or "", source_root, relative_root)
        target_parts = split_link_path(rebased)
        if origin == "/":
            return _site_href(target_parts)
    if kind == "section" and origin == target_parts:
        return ""
    base = origin[:-1] if isinstance(origin, tuple) else ()
    return _relative_href(target_parts, base)


def format_markdown_link(
    *,
    kind: str,
    label: str,
    target: str | None = None,
    slug: str | None = None,
    origin: LinkOrigin = None,
    source_root: str | None = None,
    relative_root: str | None = None,
) -> str:
    """Format a Markdown link for a document, file, or section from an explicit origin."""
    single_line = _ONE_LINE_RE.sub(" ", label)
    escaped_label = _LABEL_ESCAPE_RE.sub(r"\\\1", single_line)
    href = _link_href(
        kind=kind,
        target=target,
        origin=origin,
        source_root=source_root,
        relative_root=relative_root,
    )
    fragment = f"#{slug}" if slug else ""
    return f"[{escaped_label}]({href}{fragment})"
