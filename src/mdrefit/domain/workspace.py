"""Physical-entry lookup, listing and visibility contracts for virtual addresses."""

from collections.abc import Callable, Container, Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Literal, Protocol

from ..errors import ConflictError, Reason, StorageError
from .paths import (
    VfsPath,
    VirtualTail,
    filename_key,
    glob_matches_parts,
    glob_may_match_under_parts,
    validate_glob,
)

__all__ = [
    "DEFAULT_LISTING",
    "EditWorkspace",
    "LinkPolicy",
    "ListingOptions",
    "ResolvedDestination",
    "VacantDestination",
    "VfsEntry",
    "VfsEntryKind",
    "VirtualWorkspace",
    "bypass_matches",
    "explicit_root",
    "missing_path_error",
    "projected_children",
    "projected_is_ignored",
    "resolve_virtual_path",
    "walk_tree",
]


class VfsEntryKind(StrEnum):
    """Concrete entry category exposed by the virtual workspace view."""

    DIRECTORY = "directory"
    DOCUMENT = "document"
    SECTION = "section"
    FRONTMATTER = "frontmatter"
    REFERENCES = "references"
    FILE = "file"

    @property
    def is_physical(self) -> bool:
        return self in (self.DIRECTORY, self.DOCUMENT, self.FILE)

    @classmethod
    def for_file(cls, path: VfsPath) -> VfsEntryKind:
        """Classify a regular file by its current address."""
        return cls.DOCUMENT if path.is_markdown else cls.FILE


@dataclass(frozen=True, slots=True)
class VfsEntry:
    """Existing virtual workspace entry paired with its resolved kind and optional byte size."""

    path: VfsPath
    kind: VfsEntryKind
    size: int | None = None

    def with_staged_size(self, raw: bytes | None) -> VfsEntry:
        """Keep the live size unless a staged replacement supplies new bytes."""
        return self if raw is None else VfsEntry(self.path, self.kind, len(raw))


@dataclass(frozen=True, slots=True)
class VacantDestination:
    """Not-yet-existing destination paired with its deepest live ancestor and kind."""

    path: VfsPath
    ancestor: VfsEntry
    kind: VfsEntryKind


type ResolvedDestination = VfsEntry | VacantDestination
type LinkPolicy = Literal["read", "skip", "reject"]


class _IgnoreLookup(Protocol):
    """Visibility needs the projected entry kind and the workspace's glob rules."""

    @property
    def case_insensitive(self) -> bool: ...

    def is_ignored(
        self,
        path: VfsPath,
        *,
        is_dir: bool | None = None,
        opt_in: VfsPath | None = None,
    ) -> bool: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class ListingOptions:
    """Keep visibility rules and diagnostics local to a single traversal."""

    include_ignored: bool = False
    links: LinkPolicy = "read"
    opt_in: VfsPath | None = None
    include_ignored_glob: str | None = None
    exclude_globs: tuple[str, ...] = ()
    on_skipped: Callable[[VfsPath, str], None] | None = None
    on_excluded: Callable[[VfsPath], None] | None = None
    shadowed: Callable[[VfsPath], bool] | None = None

    def __post_init__(self) -> None:
        validate_glob(self.include_ignored_glob)
        for pattern in self.exclude_globs:
            validate_glob(pattern)

    def for_base(
        self,
        staged: Container[VfsPath],
        removed: Container[VfsPath],
        *,
        origin_of: Callable[[VfsPath], VfsPath | None] | None = None,
    ) -> ListingOptions:
        """Filter shadowed live entries before probing them, preserving caller filters."""

        def shadowed(child: VfsPath) -> bool:
            return (
                (self.shadowed is not None and self.shadowed(child))
                or child in staged
                or child in removed
                or (origin_of is not None and origin_of(child) != child)
            )

        return replace(self, shadowed=shadowed)

    def includes(
        self, base: _IgnoreLookup, path: VfsPath, *, is_dir: Callable[[], bool]
    ) -> bool:
        """Only inspect the entry kind when ignore rules need it, before probing links."""
        if self.shadowed is not None and self.shadowed(path):
            return False
        fold = base.case_insensitive
        excluded = any(
            path.matches_glob(p, case_insensitive=fold) for p in self.exclude_globs
        )
        if not excluded and not self.include_ignored:
            directory = is_dir()
            excluded = base.is_ignored(
                path, is_dir=directory, opt_in=self.opt_in
            ) and not bypass_matches(
                path.physical_parts(),
                directory,
                self.include_ignored_glob,
                case_insensitive=fold,
            )
        if excluded and self.on_excluded is not None:
            self.on_excluded(path)
        return not excluded


DEFAULT_LISTING = ListingOptions()


class VirtualWorkspace(Protocol):
    """Read-only physical-entry seam (DIRECTORY/DOCUMENT/FILE only; zero Markdown parsing)."""

    def relative_input(self, path: VfsPath) -> VfsPath | None:
        """Return a lexical read path relative to the workspace, or None across drives."""
        ...

    def resolve(
        self,
        path: VfsPath,
        *,
        on_skipped: Callable[[VfsPath, str], None] | None = None,
    ) -> VfsEntry | None:
        """Resolve a physical entry, returning None when absent or skipped."""
        ...

    def list_children(
        self, path: VfsPath, options: ListingOptions = DEFAULT_LISTING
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


def resolve_virtual_path(
    path: VfsPath,
    resolve: Callable[[VfsPath], VfsEntry | None],
    *,
    start: int = 1,
) -> tuple[VfsPath, VfsEntry | None, VirtualTail]:
    """Stop at a file or missing prefix. Queries can skip unambiguous ancestors."""
    for length in range(start, len(path.parts) + 1):
        if not path.parts[length - 1].is_physical:
            raise ConflictError(Reason.CONSTRAINT, f"Invalid virtual path: {path}")
        candidate = VfsPath(path.parts[:length])
        entry = resolve(candidate)
        if entry is None:
            physical, tail = path.split_virtual(start=length)
            return physical, None, tail
        if entry.kind != VfsEntryKind.DIRECTORY or length == len(path.parts):
            return candidate, entry, VirtualTail(path.parts[length:])
    return path, resolve(path), VirtualTail()


def missing_path_error(
    workspace: VirtualWorkspace, path: VfsPath, detail: str
) -> ConflictError:
    """Suggest only an unambiguous spelling in the current view, without reading files."""
    try:
        suggestion = _correct_spelling(workspace, path)
    except OSError, StorageError, ConflictError:
        suggestion = None
    if suggestion and suggestion != path:
        detail += f". Did you mean: {suggestion}?"
    return ConflictError(Reason.MISSING, detail)


def _correct_spelling(workspace: VirtualWorkspace, path: VfsPath) -> VfsPath | None:
    parent = VfsPath()
    for part in path.parts:
        entry = workspace.resolve(parent.child(part))
        if entry is None:
            options = ListingOptions(
                include_ignored=True,
                shadowed=lambda child, name=part.name: (
                    filename_key(child.name) != filename_key(name)
                ),
            )
            matches = workspace.list_children(parent, options)
            if len(matches) != 1:
                return None
            entry = matches[0]
        parent = entry.path
        if entry.kind != VfsEntryKind.DIRECTORY and len(parent.parts) < len(path.parts):
            return None
    return parent


class EditWorkspace(_IgnoreLookup, VirtualWorkspace, Protocol):
    """Staging predicate seam extending VirtualWorkspace for mutation checks."""

    def for_projection(self, view: VirtualWorkspace) -> EditWorkspace:
        """Share observations but read ignore rules in the projected namespace."""
        ...

    def is_read_only_input(self, path: VfsPath) -> bool:
        """Return whether a loaded document can supply content but cannot receive repairs."""
        ...

    def encode_text(self, text: str, *, format_source: VfsPath | None) -> bytes:
        """Use the donor's byte format to measure or fingerprint staged text."""
        ...

    def path_key(self, path: VfsPath) -> tuple[str, ...]:
        """Compare planned names using each parent directory's spelling rules."""
        ...

    def is_same_entry(self, first: VfsPath, second: VfsPath) -> bool:
        """Report whether two existing physical paths refer to the same tracked entry."""
        ...

    def occupied_entry(self, path: VfsPath) -> VfsEntry | None:
        """Return any existing entry occupying path, including case aliases on case-insensitive hosts."""
        ...


def bypass_matches(
    parts: tuple[str, ...], is_dir: bool, pattern: str | None, *, case_insensitive: bool
) -> bool:
    """Include a matching ignored entry or a directory needed to reach one."""
    if pattern is None:
        return False
    return glob_matches_parts(parts, pattern, case_insensitive=case_insensitive) or (
        is_dir
        and glob_may_match_under_parts(
            parts, pattern, case_insensitive=case_insensitive
        )
    )


def explicit_root(workspace: VirtualWorkspace, path: VfsPath) -> VfsPath | None:
    """Opt in to a named ignored path (folder or file), preserving rules inside it."""
    return path if path.parts and workspace.is_ignored(path) else None


def projected_is_ignored(base: _IgnoreLookup, entry: VfsEntry | None) -> bool:
    """Apply ignore rules to the projected entry's current path and kind."""
    return entry is not None and base.is_ignored(
        entry.path, is_dir=entry.kind is VfsEntryKind.DIRECTORY
    )


def projected_children(
    base: _IgnoreLookup,
    resolve: Callable[[VfsPath], VfsEntry | None],
    children: list[VfsEntry],
    staged: Iterable[VfsPath],
    options: ListingOptions,
) -> tuple[VfsEntry, ...]:
    """Merge filtered live children and staged entries using destination names."""
    fold = base.case_insensitive

    def visible(entry: VfsEntry) -> bool:
        return options.includes(
            base, entry.path, is_dir=lambda: entry.kind is VfsEntryKind.DIRECTORY
        )

    def order(path: VfsPath) -> str:
        return filename_key(path.name) if fold else path.name

    # Filtering reports exclusions immediately, before the final listing is sorted.
    for child in sorted(staged, key=order):
        entry = resolve(child)
        if entry is not None and visible(entry):
            children.append(entry)

    children.sort(key=lambda entry: order(entry.path))
    return tuple(children)


def walk_tree[E](root: E | None, children: Callable[[E], Sequence[E]]) -> Iterator[E]:
    """Visit entries depth first in listing order. The caller selects visible children."""
    if root is None:
        return
    pending = [root]
    while pending:
        current = pending.pop()
        yield current
        pending.extend(reversed(children(current)))
