"""Pure virtual workspace addressing, virtual tails, glob matching, and workspace read views."""

import glob
import posixpath
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from typing import Protocol, overload

from ..errors import ConflictError, InputError, InputErrorCode, Reason
from .frontmatter import FrontmatterFormat

__all__ = [
    "EditWorkspace",
    "ResolvedDestination",
    "VacantDestination",
    "VfsDestination",
    "VfsEntry",
    "VfsEntryKind",
    "VfsPath",
    "VfsPathPart",
    "VfsView",
    "VirtualTail",
    "VirtualWorkspace",
    "address_parts",
    "escape_part",
    "glob_matches_parts",
    "glob_may_match_under_parts",
    "has_drive_prefix",
    "valid_disk_part",
    "validate_glob",
    "walk_filtered_tree",
]

_ADDRESS_PART = re.compile(
    r"((?:\\[/\\\[\]]|[^/\\\[\]\x00\r\n])+)(?:\[([1-9][0-9]*)\])?(?=/|$)"
)
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_METADATA_NAMES = {fmt.name_in_document: fmt for fmt in FrontmatterFormat}


def has_drive_prefix(text: str) -> bool:
    """Report whether text starts with a Windows drive prefix such as `C:`."""
    return _DRIVE_PREFIX_RE.match(text) is not None


def _unescape_part(name: str) -> str:
    """Decode backslash escapes produced for virtual path segments."""
    return re.sub(r"\\([/\\\[\]])", r"\1", name)


def _has_unescaped_trailing_slash(text: str) -> bool:
    """Report whether text ends with a single unescaped trailing `/` after a nonempty prefix."""
    if len(text) <= 1 or not text.endswith("/"):
        return False
    backslashes = 0
    idx = len(text) - 2
    while idx >= 0 and text[idx] == "\\":
        backslashes += 1
        idx -= 1
    return backslashes % 2 == 0


def address_parts(text: str) -> Iterator[tuple[str, int | None]]:
    """Yield unescaped names and optional 1-based indexes, rejecting trailing `/`."""
    start = 0
    while start < len(text):
        match = _ADDRESS_PART.match(text, start)
        if match is None:
            raise InputError(
                InputErrorCode.INVALID_PATH, f"Invalid virtual address: {text}"
            )
        name, occurrence = match.groups()
        yield _unescape_part(name), int(occurrence) if occurrence else None
        if match.end() == len(text):
            return
        start = match.end() + 1
    if text:  # Catches a trailing slash such as "docs/".
        raise InputError(
            InputErrorCode.INVALID_PATH, f"Invalid virtual address: {text}"
        )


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


def validate_glob(pattern: str | None) -> str | None:
    """Validate an optional workspace-relative glob pattern (POSIX `/` separators)."""
    if pattern is None:
        return None
    if not pattern.strip():
        raise InputError(InputErrorCode.INVALID_GLOB, "Glob pattern cannot be blank")
    if (
        pattern.startswith(("/", "\\"))
        or "\\" in pattern
        or "\x00" in pattern
        or has_drive_prefix(pattern)
        or ".." in pattern.split("/")
    ):
        raise InputError(
            InputErrorCode.INVALID_GLOB,
            f"Glob must be workspace-relative with POSIX '/' separators: {pattern}",
        )
    try:
        glob.translate(pattern, recursive=True, include_hidden=True, seps="/")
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
    for part in pattern.replace("\\", "/").split("/"):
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


class VfsEntryKind(StrEnum):
    """Concrete entry category exposed by the virtual workspace view."""

    DIRECTORY = "directory"
    DOCUMENT = "document"
    SECTION = "section"
    FRONTMATTER = "frontmatter"
    FILE = "file"


@dataclass(frozen=True, slots=True)
class VfsPathPart:
    """Select a child by name and disambiguate repeated sibling headings."""

    name: str
    occurrence: int | None = None

    def __post_init__(self) -> None:
        """Reject empty names, control newlines, NUL characters, and non-positive occurrences."""
        if (
            not self.name
            or "\x00" in self.name
            or "\r" in self.name
            or "\n" in self.name
        ):
            raise InputError(
                InputErrorCode.INVALID_PATH, f"Invalid path part: {self.name!r}"
            )
        if self.occurrence is not None and self.occurrence < 1:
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

    @property
    def metadata_format(self) -> FrontmatterFormat | None:
        """Return the frontmatter format for an unindexed metadata selector, or None."""
        if self.occurrence is None:
            return _METADATA_NAMES.get(self.name)
        return None

    @property
    def is_virtual(self) -> bool:
        """Report whether this segment selects a heading, metadata block, or indexed sibling."""
        return (
            self.occurrence is not None
            or self.heading_key is not None
            or self.metadata_format is not None
        )

    @property
    def is_physical(self) -> bool:
        """Report whether this segment is a legal unindexed filesystem component."""
        return self.occurrence is None and valid_disk_part(self.name)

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
    def is_valid(self) -> bool:
        """Report whether this tail is empty, a single metadata block, or a pure heading chain."""
        return (
            not self.parts
            or self.is_metadata
            or all(part.heading_key is not None for part in self.parts)
        )

    def has_prefix(self, prefix: VirtualTail) -> bool:
        """Report whether this tail starts with all segments of `prefix`."""
        return self.parts[: len(prefix.parts)] == prefix.parts

    def overlaps(self, other: VirtualTail) -> bool:
        """Report whether either tail is equal to or a prefix of the other."""
        return self.has_prefix(other) or other.has_prefix(self)

    def __bool__(self) -> bool:
        """Return True when the tail contains at least one virtual segment."""
        return bool(self.parts)

    def __len__(self) -> int:
        """Return the number of virtual segments in this tail."""
        return len(self.parts)

    def __iter__(self) -> Iterator[VfsPathPart]:
        """Yield each virtual segment in order."""
        return iter(self.parts)

    @overload
    def __getitem__(self, index: int) -> VfsPathPart:
        """Return one virtual segment by integer position."""

    @overload
    def __getitem__(self, index: slice) -> VirtualTail:
        """Return a sliced sub-tail of virtual segments."""

    def __getitem__(self, index: int | slice) -> VfsPathPart | VirtualTail:
        """Index one segment or slice into a sub-tail."""
        if isinstance(index, slice):
            return VirtualTail(self.parts[index])
        return self.parts[index]

    def __str__(self) -> str:
        """Format the virtual tail segments separated by `/`."""
        return "/".join(str(part) for part in self.parts)


@dataclass(frozen=True, slots=True)
class VfsPath:
    """Address any workspace entry without requiring callers to know its kind."""

    parts: tuple[VfsPathPart, ...] = ()

    @classmethod
    def from_posix(cls, text: str) -> VfsPath:
        """Convert a relative POSIX path string, stripping '.' and empty segments while rejecting roots and '..'."""
        if not text or text == ".":
            return cls()
        if text.startswith(("/", "\\")) or "\x00" in text or has_drive_prefix(text):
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

    def physical_parts(self) -> tuple[str, ...]:
        """Validate every segment as a physical disk name and return raw path components."""
        for part in self.parts:
            if not part.is_physical:
                raise ConflictError(Reason.CONSTRAINT, f"Not a physical path: {self}")
        return tuple(part.name for part in self.parts)

    def as_posix(self) -> str:
        """Return an unescaped relative POSIX path string, rejecting indexed or unsafe segments."""
        return "/".join(self.physical_parts())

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

    @property
    def file_kind(self) -> VfsEntryKind:
        """Classify a non-directory file path as DOCUMENT for Markdown or opaque FILE."""
        return VfsEntryKind.DOCUMENT if self.is_markdown else VfsEntryKind.FILE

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
    def has_occurrence(self) -> bool:
        """Report whether any segment carries an occurrence disambiguation index."""
        return any(part.occurrence is not None for part in self.parts)

    def has_prefix(self, prefix: VfsPath) -> bool:
        """Report whether leading segments match `prefix` at whole-segment boundaries."""
        return self.parts[: len(prefix.parts)] == prefix.parts

    def relocated(self, mapping: Mapping[VfsPath, VfsPath]) -> VfsPath:
        """Remap via the longest matching source prefix, leaving unmatched paths unchanged."""
        root = max(
            (root for root in mapping if self.has_prefix(root)),
            key=lambda address: len(address.parts),
            default=None,
        )
        if root is None:
            return self
        return VfsPath((*mapping[root].parts, *self.parts[len(root.parts) :]))

    @property
    def physical_prefix(self) -> VfsPath:
        """Return leading non-virtual segments before any heading or frontmatter part."""
        for index, part in enumerate(self.parts):
            if part.is_virtual:
                return VfsPath(self.parts[:index])
        return self

    def prefixes(self) -> Iterator[VfsPath]:
        """Yield non-empty prefixes from longest (self) to shortest."""
        for length in range(len(self.parts), 0, -1):
            yield VfsPath(self.parts[:length])

    def split_virtual(self, *, start: int = 1) -> tuple[VfsPath, VirtualTail]:
        """Split at the first virtual segment at or after `start`, validating disk parts before it."""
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
        """Parse a virtual address, normalizing a trailing `/` on physical paths only."""
        trailing = _has_unescaped_trailing_slash(text)
        source = text[:-1] if trailing else text
        parts = tuple(VfsPathPart(name, occ) for name, occ in address_parts(source))
        if parts and parts[0].occurrence is not None:
            raise InputError(
                InputErrorCode.INVALID_PATH, f"Invalid virtual address: {text}"
            )
        for part in parts:
            if part.name in (".", "..") or (
                not part.is_virtual and has_drive_prefix(part.name)
            ):
                raise InputError(
                    InputErrorCode.INVALID_PATH, f"Invalid virtual address: {text}"
                )
        if trailing and any(part.is_virtual or not part.is_physical for part in parts):
            raise InputError(
                InputErrorCode.INVALID_PATH, f"Invalid virtual address: {text}"
            )
        return cls(parts)

    def __str__(self) -> str:
        """Join escaped segments with `/` to produce a parseable virtual address."""
        return "/".join(str(part) for part in self.parts)


@dataclass(frozen=True, slots=True)
class VfsDestination:
    """Target container path with an optional sibling anchor for ordered placement."""

    path: VfsPath
    before: VfsPathPart | None = None


@dataclass(frozen=True, slots=True)
class VfsEntry:
    """Existing virtual workspace entry paired with its resolved kind and optional byte size."""

    path: VfsPath
    kind: VfsEntryKind
    size: int | None = None


@dataclass(frozen=True, slots=True)
class VacantDestination:
    """Not-yet-existing destination paired with its deepest live ancestor and kind."""

    path: VfsPath
    ancestor: VfsEntry
    kind: VfsEntryKind


type ResolvedDestination = VfsEntry | VacantDestination


class VirtualWorkspace(Protocol):
    """Read-only physical-entry seam (DIRECTORY/DOCUMENT/FILE only; zero Markdown parsing)."""

    def resolve(
        self,
        path: VfsPath,
        *,
        on_skipped: Callable[[VfsPath, str], None] | None = None,
    ) -> VfsEntry | None:
        """Resolve a physical entry, returning None when absent or skipped."""
        ...

    def list_children(
        self,
        path: VfsPath,
        *,
        include_ignored: bool = False,
        include_ignored_glob: str | None = None,
        exclude_globs: tuple[str, ...] = (),
        on_skipped: Callable[[VfsPath, str], None] | None = None,
        on_excluded: Callable[[VfsPath], None] | None = None,
    ) -> tuple[VfsEntry, ...]:
        """List direct physical children of a directory, respecting ignore, exclude, and bypass rules."""
        ...

    def is_ignored(self, path: VfsPath) -> bool:
        """Report whether repository ignore rules exclude the path."""
        ...

    def read_text(self, path: VfsPath) -> str:
        """Read LF-normalized UTF-8 text for a regular document file."""
        ...

    def read_bytes(self, path: VfsPath) -> bytes:
        """Read raw bytes for a regular file within MAX_FILE_BYTES."""
        ...


class EditWorkspace(VirtualWorkspace, Protocol):
    """Staging predicate seam extending VirtualWorkspace for mutation checks."""

    @property
    def case_insensitive(self) -> bool:
        """Report whether workspace path and glob matching folds ASCII case."""
        ...

    def is_same_entry(self, first: VfsPath, second: VfsPath) -> bool:
        """Report whether two existing physical paths refer to the same tracked entry."""
        ...

    def occupied_entry(self, path: VfsPath) -> VfsEntry | None:
        """Return any existing entry occupying path, including case aliases on case-insensitive hosts."""
        ...

    def paths_overlap(self, first: VfsPath, second: VfsPath) -> bool:
        """Report whether two physical paths are identical, nested, or case-folded aliases."""
        ...

    def validate_relocations(self, pairs: tuple[tuple[VfsPath, VfsPath], ...]) -> None:
        """Validate grouped relocations for overlaps, chains, cycles, aliases, and missing/blocked endpoints."""
        ...


class VfsView(Protocol):
    """Read-only full virtual tree (including FRONTMATTER and SECTION nodes) implemented by VfsDraft."""

    def resolve(self, path: VfsPath) -> VfsEntry | None:
        """Resolve an entry, returning None when absent or raising on missing parents or ambiguity."""
        ...

    def resolve_physical(self, path: VfsPath) -> VfsEntry | None:
        """Resolve a physical file or directory without traversing virtual nodes; None on invalid/absent."""
        ...

    def list_children(
        self, path: VfsPath, *, include_ignored: bool = False
    ) -> tuple[VfsEntry, ...]:
        """List direct children of a directory, document, or section, raising if absent or leaf."""
        ...

    def read_text(self, path: VfsPath) -> str:
        """Read document text, rendered section Markdown, or frontmatter body without fences."""
        ...


def walk_filtered_tree[E, P](
    root: P,
    *,
    resolve: Callable[[P], E | None],
    path_of: Callable[[E], P],
    is_dir: Callable[[E], bool],
    children: Callable[[P], Sequence[E]],
    is_ignored: Callable[[P], bool],
    include_ignored: bool = True,
    match_ignored: Callable[[P], bool] | None = None,
    descend_ignored: Callable[[P], bool] | None = None,
) -> Iterator[E]:
    """Walk tree entries under root in depth-first order with ignore-bypass filtering, preserving children order."""
    if (entry := resolve(root)) is None:
        return
    pending = [entry]
    while pending:
        current = pending.pop()
        current_path = path_of(current)
        ignored = not include_ignored and is_ignored(current_path)
        if not ignored or (match_ignored is not None and match_ignored(current_path)):
            yield current
        if is_dir(current) and (
            not ignored
            or (descend_ignored is not None and descend_ignored(current_path))
        ):
            pending.extend(reversed(children(current_path)))
