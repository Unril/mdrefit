"""Virtual address syntax, destinations and glob matching."""

import glob
import posixpath
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from difflib import get_close_matches
from functools import lru_cache
from ntpath import isreserved

from ..errors import ConflictError, InputError, InputErrorCode, Reason
from .frontmatter import FrontmatterFormat
from .text import is_escaped

__all__ = [
    "REFERENCES_NAME",
    "VfsDestination",
    "VfsPath",
    "VfsPathPart",
    "VirtualTail",
    "address_parts",
    "addressed_headings",
    "escape_part",
    "filename_key",
    "glob_matches_parts",
    "glob_may_match_under_parts",
    "has_drive_prefix",
    "heading_key",
    "missing_heading_error",
    "reserved_disk_part",
    "valid_disk_part",
    "validate_glob",
]

REFERENCES_NAME = "@references"
_ADDRESS_PART = re.compile(
    r"((?:\\[/\\\[\]]|[^/\\\[\]\x00\r\n])+)(?:\[([1-9][0-9]*)\])?(?=/|$)"
)
_SIBLING_PART = re.compile(
    r"((?:\\[/\\\[\]]|\\(?![/\\\[\]\x00\r\n])|[^/\\\[\]\x00\r\n])+)(?:\[([1-9][0-9]*)\])?$"
)
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_DOCUMENT_FRAGMENT = re.compile(r"(.+\.md)(#.*)", re.IGNORECASE)
_METADATA_NAMES = {fmt.name_in_document: fmt for fmt in FrontmatterFormat}


def heading_key(title: str, level: int) -> tuple[str, int]:
    """Keep multiline Setext titles on one virtual path component."""
    if "\n" in title or "\r" in title:
        lines = re.split(r"\r\n|\n|\r", title)
        for index, line in enumerate(lines[:-1]):
            # A final unescaped backslash or trailing spaces mark a hard break.
            lines[index] = (
                line[:-1] if is_escaped(line, len(line)) else line.rstrip(" ")
            )
        title = " ".join(lines)
    return title, level


def addressed_headings(
    keys: Sequence[tuple[str, int]],
) -> Iterator[tuple[VfsPathPart, int]]:
    """Pair named siblings with original positions, keeping duplicate numbering local."""
    totals = Counter(keys)
    seen: Counter[tuple[str, int]] = Counter()
    for index, key in enumerate(keys):
        if not key[0]:
            continue
        seen[key] += 1
        yield (
            VfsPathPart.heading(
                *key, occurrence=seen[key] if totals[key] > 1 else None
            ),
            index,
        )


def filename_key(name: str) -> str:
    """Compare prospective names without expanding ligatures or ß into letters."""
    if name.isascii():
        return name.lower()
    return "".join(lower if len(lower := char.lower()) == 1 else char for char in name)


def has_drive_prefix(text: str) -> bool:
    """Report whether text starts with a Windows drive prefix such as `C:`."""
    return _DRIVE_PREFIX_RE.match(text) is not None


def _unescape_part(name: str) -> str:
    """Decode backslash escapes produced for virtual path segments."""
    return re.sub(r"\\([/\\\[\]])", r"\1", name)


def _has_unescaped_trailing_slash(text: str) -> bool:
    """Report whether text ends with a single unescaped trailing `/` after a nonempty prefix."""
    return len(text) > 1 and text.endswith("/") and not is_escaped(text, len(text) - 1)


def address_parts(text: str) -> Iterator[tuple[str, int | None]]:
    """Yield unescaped names and optional 1-based indexes, rejecting trailing `/`."""
    start = 0
    while start < len(text):
        match = _ADDRESS_PART.match(text, start)
        if match is None:
            detail = f"Invalid virtual address: {text}"
            if "\\" in text:
                detail += ". Use '/' between path segments, even on Windows."
            raise InputError(InputErrorCode.INVALID_PATH, detail)
        name, occurrence = match.groups()
        try:
            index = int(occurrence) if occurrence else None
        except ValueError as exc:
            raise InputError(
                InputErrorCode.INVALID_PATH, f"Invalid occurrence in {match.group()!r}"
            ) from exc
        yield _unescape_part(name), index
        if match.end() == len(text):
            return
        start = match.end() + 1
    if text:  # Catches a trailing slash such as "docs/".
        raise InputError(
            InputErrorCode.INVALID_PATH, f"Invalid virtual address: {text}"
        )


def _parse_sibling_part(text: str) -> tuple[str, int | None]:
    """Parse one sibling name, recognizing `\\/`, `\\\\`, `\\[`, `\\]` and keeping other backslashes literal."""
    match = _SIBLING_PART.fullmatch(text)
    if match is None:
        raise InputError(
            InputErrorCode.INVALID_PATH,
            f"before anchor must be a single path segment, got {text!r}",
        )
    name, occurrence = match.groups()
    try:
        index = int(occurrence) if occurrence else None
    except ValueError as exc:
        raise InputError(
            InputErrorCode.INVALID_PATH, f"Invalid occurrence in {match.group()!r}"
        ) from exc
    return _unescape_part(name), index


def valid_disk_part(name: str) -> bool:
    """Report whether a name is a single relative path component without newlines or separators."""
    if (
        not name
        or name in (".", "..")
        or "\n" in name
        or "\r" in name
        or "\x00" in name
    ):
        return False
    return "/" not in name and "\\" not in name and not has_drive_prefix(name)


def reserved_disk_part(name: str) -> bool:
    """Keep generated and supplied filenames portable to Windows."""
    return name.endswith((".", " ")) or isreserved(name)


def validate_glob(pattern: str | None) -> str | None:
    """Validate an optional workspace-relative glob pattern (POSIX `/` separators)."""
    if pattern is None:
        return None
    if not pattern.strip():
        raise InputError(InputErrorCode.INVALID_GLOB, "Glob pattern cannot be blank")
    if (
        pattern.startswith("/")
        or "\\" in pattern
        or "\x00" in pattern
        or "\r" in pattern
        or "\n" in pattern
        or has_drive_prefix(pattern)
        or ".." in pattern.split("/")
    ):
        raise InputError(
            InputErrorCode.INVALID_GLOB,
            f"Glob must be workspace-relative with POSIX '/' separators: {pattern}",
        )
    try:
        _compile_glob(pattern, case_insensitive=False)
    except re.error as exc:
        raise InputError(
            InputErrorCode.INVALID_GLOB, f"Malformed glob pattern {pattern!r}: {exc}"
        ) from exc
    return pattern


def escape_part(name: str) -> str:
    """Escape slashes, backslashes, and brackets for virtual path syntax."""
    return re.sub(r"([/\\\[\]])", r"\\\1", name)


def _glob_pattern_parts(pattern: str) -> tuple[str, ...]:
    """Normalize slash-separated glob segments, collapsing consecutive `**` wildcards."""
    parts: list[str] = []
    for part in pattern.split("/"):
        if not part or part == ".":
            continue
        if part == "**" and parts and parts[-1] == "**":
            continue
        parts.append(part)
    return tuple(parts)


@lru_cache(maxsize=64)
def _compile_glob(pattern: str, *, case_insensitive: bool = False) -> re.Pattern[str]:
    """Compile a normalized workspace-relative glob into a cached regex."""
    normalized = "/".join(_glob_pattern_parts(pattern))
    regex = glob.translate(normalized, recursive=True, include_hidden=True, seps="/")
    return re.compile(regex, re.IGNORECASE if case_insensitive else 0)


@lru_cache(maxsize=128)
def _compile_glob_segment(
    segment: str, *, case_insensitive: bool = False
) -> re.Pattern[str]:
    """Compile one path-segment glob pattern into a cached regex."""
    regex = glob.translate(segment, recursive=False, include_hidden=True, seps="/")
    return re.compile(regex, re.IGNORECASE if case_insensitive else 0)


def glob_matches_parts(
    parts: tuple[str, ...], pattern: str, *, case_insensitive: bool = False
) -> bool:
    """Report whether relative path segments match a workspace-relative glob pattern."""
    return (
        _compile_glob(pattern, case_insensitive=case_insensitive).fullmatch(
            "/".join(parts)
        )
        is not None
    )


def glob_may_match_under_parts(
    parts: tuple[str, ...], pattern: str, *, case_insensitive: bool = False
) -> bool:
    """Return True when a descendant under `parts` could match a workspace-relative glob."""
    glob_parts = _glob_pattern_parts(pattern)
    recursive = "**" in glob_parts
    prefix_len = glob_parts.index("**") if recursive else len(glob_parts)
    if not recursive and len(parts) >= len(glob_parts):
        return False
    return all(
        _compile_glob_segment(segment, case_insensitive=case_insensitive).fullmatch(
            part
        )
        is not None
        for part, segment in zip(
            parts[:prefix_len], glob_parts[:prefix_len], strict=False
        )
    )


@dataclass(frozen=True, slots=True)
class VfsPathPart:
    """Select a child by name and disambiguate repeated sibling headings."""

    name: str
    occurrence: int | None = None

    def __post_init__(self) -> None:
        """Only headings accept a positive occurrence index."""
        if (
            not self.name
            or "\x00" in self.name
            or "\r" in self.name
            or "\n" in self.name
        ):
            raise InputError(
                InputErrorCode.INVALID_PATH, f"Invalid path part: {self.name!r}"
            )
        if self.occurrence is not None and (
            self.occurrence < 1 or self.heading_key is None
        ):
            raise InputError(
                InputErrorCode.INVALID_PATH, f"Invalid occurrence: {self.occurrence}"
            )

    @classmethod
    def heading(
        cls, title: str, level: int, *, occurrence: int | None = None
    ) -> VfsPathPart:
        """Build a CommonMark H1-H6 ATX heading segment, rejecting invalid levels or empty titles."""
        if not 1 <= level <= 6 or not title:
            raise InputError(
                InputErrorCode.INVALID_PATH,
                f"Invalid heading part: level={level}, title={title!r}",
            )
        return cls(f"{'#' * level} {title}", occurrence)

    @property
    def heading_key(self) -> tuple[str, int] | None:
        """Parse a CommonMark H1-H6 ATX-style segment into title and depth, or None otherwise."""
        markers, sep, title = self.name.partition(" ")
        if sep and 1 <= len(markers) <= 6 and not markers.strip("#") and title:
            return title, len(markers)
        return None

    def matching_indices(self, keys: Iterable[tuple[str, int]]) -> list[int]:
        """Locate all siblings with this heading's normalized title and level."""
        target = self.heading_key
        return [i for i, key in enumerate(keys) if key == target]

    @property
    def metadata_format(self) -> FrontmatterFormat | None:
        """Return the frontmatter format for an unindexed metadata selector, or None."""
        if self.occurrence is None:
            return _METADATA_NAMES.get(self.name)
        return None

    @property
    def is_references(self) -> bool:
        """Select the unindexed document-level definitions block."""
        return self.name == REFERENCES_NAME and self.occurrence is None

    @property
    def is_virtual(self) -> bool:
        """Report whether this segment selects a heading, metadata block or references."""
        return (
            self.heading_key is not None
            or self.metadata_format is not None
            or self.is_references
        )

    @property
    def is_physical(self) -> bool:
        """Include read prefixes, whose placement the full path validates."""
        return self.occurrence is None and (
            valid_disk_part(self.name) or self.name == ".." or self.is_anchor
        )

    @property
    def is_anchor(self) -> bool:
        """Recognize a filesystem root or a drive root in forward-slash form."""
        return self.name == "/" or (
            len(self.name) == 3
            and has_drive_prefix(self.name)
            and self.name.endswith("/")
        )

    def __str__(self) -> str:
        """Format the segment with path escapes and any occurrence suffix."""
        escaped = escape_part(self.name)
        return escaped if self.occurrence is None else f"{escaped}[{self.occurrence}]"


@dataclass(frozen=True, slots=True)
class VirtualTail:
    """Document-relative virtual path tail selecting frontmatter or a heading chain."""

    parts: tuple[VfsPathPart, ...] = ()

    @property
    def metadata_format(self) -> FrontmatterFormat | None:
        """Return the selected FrontmatterFormat when this tail targets exactly one metadata block."""
        if len(self.parts) == 1:
            return self.parts[0].metadata_format
        return None

    @property
    def is_metadata(self) -> bool:
        """Report whether this tail designates a single frontmatter block."""
        return self.metadata_format is not None

    @property
    def is_references(self) -> bool:
        """Select exactly the unindexed document-level definitions block."""
        return len(self.parts) == 1 and self.parts[0].is_references

    def __bool__(self) -> bool:
        """Return True when the tail contains at least one virtual segment."""
        return bool(self.parts)


@dataclass(frozen=True, slots=True)
class VfsPath:
    """Address any workspace entry without requiring callers to know its kind."""

    parts: tuple[VfsPathPart, ...] = ()

    def fragment_candidates(self) -> Iterator[tuple[VfsPath, VfsPath, str]]:
        """Find potential document fragments in path order, before any workspace I/O."""
        for index, part in enumerate(self.parts):
            if not part.is_physical:
                break
            if "#" not in part.name:
                continue
            match = _DOCUMENT_FRAGMENT.fullmatch(part.name)
            if match:
                prefix = VfsPath(self.parts[: index + 1])
                yield prefix, prefix.parent.child(match[1]), match[2]

    @classmethod
    def from_posix(cls, text: str) -> VfsPath:
        """Convert a relative POSIX path string, stripping '.' and empty segments while rejecting roots and '..'."""
        if not text or text == ".":
            return cls()
        if (
            text.startswith(("/", "\\"))
            or "\\" in text
            or "\x00" in text
            or "\r" in text
            or "\n" in text
            or has_drive_prefix(text)
        ):
            raise InputError(
                InputErrorCode.INVALID_PATH, f"Unsafe workspace path: {text}"
            )
        raw_parts = text.split("/")
        if ".." in raw_parts:
            raise InputError(
                InputErrorCode.INVALID_PATH, f"Unsafe workspace path: {text}"
            )
        return cls(
            tuple(VfsPathPart(part) for part in raw_parts if part and part != ".")
        )

    @property
    def is_external(self) -> bool:
        """Distinguish rooted and parent-relative addresses from workspace paths."""
        return bool(self.parts) and (
            self.parts[0].name == ".." or self.parts[0].is_anchor
        )

    @property
    def has_physical_spelling(self) -> bool:
        """Every part can name a filesystem entry, even if it also looks like a selector."""
        return all(part.is_physical for part in self.parts)

    def physical_parts(self) -> tuple[str, ...]:
        """Allow one absolute anchor or leading parents before ordinary names."""
        parents_allowed = True
        for index, part in enumerate(self.parts):
            if not part.is_physical or (index and part.is_anchor):
                raise ConflictError(Reason.CONSTRAINT, f"Not a physical path: {self}")
            if part.name == ".." and not parents_allowed:
                raise ConflictError(Reason.CONSTRAINT, f"Not a physical path: {self}")
            parents_allowed = part.name == ".."
        return tuple(part.name for part in self.parts)

    def as_posix(self) -> str:
        """Return the physical address with unescaped filenames and POSIX separators."""
        return posixpath.join(*self.physical_parts()) if self.parts else ""

    @property
    def name(self) -> str:
        """Return the final segment name, or empty string for the workspace root."""
        return self.parts[-1].name if self.parts else ""

    @property
    def stem(self) -> str:
        """Return the final segment stem matching POSIX path rules."""
        return posixpath.splitext(self.name)[0]

    @property
    def suffix(self) -> str:
        """Return the final segment suffix matching POSIX path rules."""
        return posixpath.splitext(self.name)[1]

    @property
    def is_markdown(self) -> bool:
        """Report whether the final segment has a Markdown `.md` suffix."""
        return self.suffix.lower() == ".md"

    def child(self, part: VfsPathPart | str) -> VfsPath:
        """Return a new address with one segment appended."""
        return VfsPath(
            (*self.parts, part if isinstance(part, VfsPathPart) else VfsPathPart(part))
        )

    @property
    def parent(self) -> VfsPath:
        """Drop the final segment, returning the root address when already empty."""
        return VfsPath(self.parts[:-1])

    @property
    def is_metadata(self) -> bool:
        """Report whether the final segment selects document frontmatter."""
        return bool(self.parts) and self.parts[-1].metadata_format is not None

    @property
    def is_references(self) -> bool:
        """Report whether the final component selects closing definitions."""
        return bool(self.parts) and self.parts[-1].is_references

    @property
    def has_occurrence(self) -> bool:
        """Report whether any segment carries an occurrence disambiguation index."""
        return any(part.occurrence is not None for part in self.parts)

    def has_prefix(self, prefix: VfsPath) -> bool:
        """Report whether leading segments match `prefix` at whole-segment boundaries."""
        return self.parts[: len(prefix.parts)] == prefix.parts

    def is_descendant_of(self, parent: VfsPath) -> bool:
        """Match a strict descendant at segment boundaries."""
        return len(self.parts) > len(parent.parts) and self.has_prefix(parent)

    def rebased(self, root: VfsPath, *, onto: VfsPath) -> VfsPath:
        """Replace an already matched root by depth, keeping the observed suffix spelling."""
        return VfsPath((*onto.parts, *self.parts[len(root.parts) :]))

    def relocated(self, mapping: Mapping[VfsPath, VfsPath]) -> VfsPath:
        """Remap via the longest matching source prefix, leaving unmatched paths unchanged."""
        root = max(
            (root for root in mapping if self.has_prefix(root)),
            key=lambda address: len(address.parts),
            default=None,
        )
        if root is None:
            return self
        return self.rebased(root, onto=mapping[root])

    def _after_first_filename(self) -> int:
        for index, part in enumerate(self.parts):
            if not part.is_anchor and part.name != "..":
                return index + 1
        return len(self.parts)

    @property
    def physical_prefix(self) -> VfsPath:
        """Return leading non-virtual segments before any heading or frontmatter part."""
        start = self._after_first_filename()
        for index, part in enumerate(self.parts):
            if index >= start and part.is_virtual:
                return VfsPath(self.parts[:index])
        return self

    def owning_file(self, known: frozenset[VfsPath]) -> VfsPath:
        """Prefer the longest known file prefix, even inside selector-shaped directories."""
        for prefix in self.prefixes():
            if prefix in known:
                return prefix
        return self.physical_prefix

    def prefixes(self) -> Iterator[VfsPath]:
        """Yield non-empty prefixes from longest (self) to shortest."""
        for length in range(len(self.parts), 0, -1):
            yield VfsPath(self.parts[:length])

    def split_virtual(self, *, start: int | None = None) -> tuple[VfsPath, VirtualTail]:
        """Split at the first virtual segment at or after `start`, validating disk parts before it."""
        if start is None:
            start = self._after_first_filename()
        for index, part in enumerate(self.parts):
            if index >= start and part.is_virtual:
                return VfsPath(self.parts[:index]), VirtualTail(self.parts[index:])
            if not part.is_physical:
                raise ConflictError(Reason.CONSTRAINT, f"Invalid virtual path: {self}")
        return self, VirtualTail()

    def matches_glob(self, pattern: str, *, case_insensitive: bool = False) -> bool:
        """Report whether this path's segments match a workspace-relative glob pattern."""
        return glob_matches_parts(
            tuple(part.name for part in self.parts),
            pattern,
            case_insensitive=case_insensitive,
        )

    def glob_may_match_under(
        self, pattern: str, *, case_insensitive: bool = False
    ) -> bool:
        """Return True when a descendant under this path could match a glob pattern."""
        return glob_may_match_under_parts(
            tuple(part.name for part in self.parts),
            pattern,
            case_insensitive=case_insensitive,
        )

    @classmethod
    def parse(cls, text: str) -> VfsPath:
        """Parse a virtual address, normalizing a single unescaped trailing `/`."""
        trailing = _has_unescaped_trailing_slash(text)
        source = text[:-1] if trailing else text
        parts = tuple(VfsPathPart(name, occ) for name, occ in address_parts(source))
        if parts and parts[0].occurrence is not None:
            raise InputError(
                InputErrorCode.INVALID_PATH, f"Invalid virtual address: {text}"
            )
        for part in parts:
            if (
                part.is_anchor
                or part.name in (".", "..")
                or (not part.is_physical and not part.is_virtual)
            ):
                raise InputError(
                    InputErrorCode.INVALID_PATH, f"Invalid virtual address: {text}"
                )
        return cls(parts)

    @classmethod
    def parse_operation(cls, text: str, *, read_only: bool = False) -> VfsPath:
        """Allow explicit workspace paths in edit and query inputs."""
        normalized = text.removeprefix("./")
        if normalized == ".":
            return cls()
        if normalized != text and (
            normalized.startswith("/") or has_drive_prefix(normalized)
        ):
            raise InputError(
                InputErrorCode.INVALID_PATH, f"Invalid virtual address: {text}"
            )
        return cls.parse_read(normalized) if read_only else cls.parse(normalized)

    @classmethod
    def parse_read(cls, text: str) -> VfsPath:
        """Allow an absolute anchor or leading parents before a read address."""
        prefix: list[VfsPathPart] = []
        if text.startswith("/"):
            prefix.append(VfsPathPart("/"))
            text = text[1:]
        elif has_drive_prefix(text) and text[2:3] == "/":
            prefix.append(VfsPathPart(text[:3]))
            text = text[3:]
        else:
            while text == ".." or text.startswith("../"):
                prefix.append(VfsPathPart(".."))
                text = text[3:]
        path = cls.parse(text)
        return cls((*prefix, *path.parts)) if prefix else path

    def __str__(self) -> str:
        """Join escaped segments with `/` to produce a parseable virtual address."""
        if self.parts and self.parts[0].is_anchor:
            return self.parts[0].name + "/".join(str(part) for part in self.parts[1:])
        return "/".join(str(part) for part in self.parts)


def missing_heading_error(
    detail: str, part: VfsPathPart, candidates: Iterable[VfsPath]
) -> ConflictError:
    """Rank titles independently of ancestors and preserve indexed sibling paths."""
    title = (part.heading_key or (part.name, 0))[0].casefold()
    by_title: defaultdict[str, list[VfsPath]] = defaultdict(list)
    for path in candidates:
        if key := path.parts[-1].heading_key:
            by_title[key[0].casefold()].append(path)
    matches = [title] if title in by_title else get_close_matches(title, by_title, n=5)
    close = [path for name in matches for path in by_title[name]][:5]
    if close:
        detail += f". Did you mean: {', '.join(map(str, close))}?"
    return ConflictError(Reason.MISSING, detail)


@dataclass(frozen=True, slots=True)
class VfsDestination:
    """Target container path with an optional sibling anchor for ordered placement."""

    path: VfsPath
    before: VfsPathPart | None = None
    before_fragment: VfsPath | None = None

    @classmethod
    def parse_fragment_anchor(cls, text: str) -> VfsPath | None:
        """Return a fragment anchor path unless `text` is a single virtual segment or invalid."""
        try:
            candidate = VfsPath.parse_operation(text)
        except InputError:
            return None
        if len(candidate.parts) == 1 and candidate.parts[0].is_virtual:
            return None
        if any(candidate.fragment_candidates()):
            return candidate
        return None

    @classmethod
    def parse(cls, path: str, *, before: str | None = None) -> VfsDestination:
        """Parse a writable target and an optional sibling name relative to it."""
        target = VfsPath.parse_operation(path)
        if before is None:
            return cls(target)
        if (fragment := cls.parse_fragment_anchor(before)) is not None:
            return cls(target, before_fragment=fragment)
        name, occ = _parse_sibling_part(before)
        if name in (".", ".."):
            raise InputError(
                InputErrorCode.INVALID_PATH,
                f"before anchor must be a single path segment, got {before!r}",
            )
        anchor = VfsPathPart(name, occ)
        if not anchor.is_virtual and not valid_disk_part(anchor.name):
            raise InputError(
                InputErrorCode.INVALID_PATH, f"Invalid sibling: {before!r}"
            )
        return cls(target, anchor)
