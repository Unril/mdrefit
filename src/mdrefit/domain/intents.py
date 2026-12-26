"""Immutable Markdown refactoring operation intents and validation predicates."""

from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum

from ..errors import ConflictError, Reason
from .paths import (
    ResolvedDestination,
    VacantDestination,
    VfsDestination,
    VfsEntry,
    VfsEntryKind,
    VfsPath,
)

__all__ = [
    "HunkConstraints",
    "Insert",
    "Move",
    "MoveKind",
    "Operation",
    "Remove",
    "ResolvedMove",
    "Update",
    "UpdateContext",
    "UpdateScope",
    "classify_transfer",
    "is_hunk_group",
    "needs_backlinks",
    "operation_targets",
]


class MoveKind(StrEnum):
    """Logical operation kind inferred from move source and destination endpoints."""

    RELOCATE = "relocate"
    MOVE_SECTION = "move_section"
    EXTRACT_SECTION = "extract_section"
    MERGE_DOCUMENT = "merge_document"
    MERGE_DIRECTORY = "merge_directory"
    MOVE_FRONTMATTER = "move_frontmatter"


@dataclass(frozen=True, slots=True, kw_only=True)
class ResolvedMove:
    """Pin a move's final destination and ordered directory donors."""

    kind: MoveKind
    source: VfsPath
    destination: VfsDestination
    donors: tuple[VfsPath, ...] = ()
    # The original bound sibling, or the bound parent if no sibling existed.
    original_anchor: VfsPath | None = None

    def destination_paths(self) -> list[VfsPath]:
        """Collect virtual paths identifying this move's destination parent, sibling, and anchor."""
        parent = self.destination.path
        result = [parent]
        if (sibling := self.destination.before) is not None:
            result.append(parent.child(sibling))
        if self.original_anchor is not None:
            result.append(self.original_anchor)
        return result


def _classify_section_move(destination: ResolvedDestination) -> MoveKind:
    """Classify a move whose source is a section."""
    kind = destination.kind
    if kind in (VfsEntryKind.DOCUMENT, VfsEntryKind.SECTION) and isinstance(
        destination, VfsEntry
    ):
        return MoveKind.MOVE_SECTION
    if (isinstance(destination, VfsEntry) and kind == VfsEntryKind.DIRECTORY) or (
        isinstance(destination, VacantDestination) and kind == VfsEntryKind.DOCUMENT
    ):
        return MoveKind.EXTRACT_SECTION
    raise ConflictError(
        Reason.CONSTRAINT, "Section move requires a Markdown destination"
    )


def _classify_physical_move(
    source: VfsEntry, destination: ResolvedDestination
) -> MoveKind:
    """Classify a move whose source is a document, file, or directory."""
    kind = destination.kind
    if (
        source.path == destination.path
        or kind == VfsEntryKind.DIRECTORY
        or isinstance(destination, VacantDestination)
    ):
        return MoveKind.RELOCATE
    if kind in (VfsEntryKind.DOCUMENT, VfsEntryKind.SECTION):
        if source.kind == VfsEntryKind.DOCUMENT:
            return MoveKind.MERGE_DOCUMENT
        if source.kind == VfsEntryKind.DIRECTORY:
            return MoveKind.MERGE_DIRECTORY
    raise ConflictError(Reason.CONSTRAINT, "Unsupported move endpoints")


def classify_transfer(source: VfsEntry, destination: ResolvedDestination) -> MoveKind:
    """Classify a uniform move or copy transfer from its resolved endpoints."""
    if source.kind == VfsEntryKind.FRONTMATTER:
        if destination.kind == VfsEntryKind.FRONTMATTER:
            return MoveKind.MOVE_FRONTMATTER
        raise ConflictError(
            Reason.CONSTRAINT,
            "Frontmatter transfer requires a frontmatter destination",
        )
    if destination.kind == VfsEntryKind.FRONTMATTER:
        raise ConflictError(
            Reason.CONSTRAINT,
            "Only frontmatter can target a frontmatter destination",
        )
    if source.kind == VfsEntryKind.SECTION:
        return _classify_section_move(destination)
    return _classify_physical_move(source, destination)


@dataclass(frozen=True, slots=True, kw_only=True)
class Move:
    """Relocate, reorder, extract, or merge an addressed entry into a destination."""

    source: VfsPath
    destination: VfsDestination
    drop_donor_frontmatter: bool = False

    def classify(
        self, *, source: VfsEntry, destination: ResolvedDestination
    ) -> MoveKind:
        """Infer the move kind from endpoints, rejecting unsupported pairings."""
        return classify_transfer(source, destination)


@dataclass(frozen=True, slots=True, kw_only=True)
class Insert:
    """Insert inline Markdown text or uniformly copy a staged source entry at a destination."""

    content: str | VfsPath
    destination: VfsDestination
    drop_donor_frontmatter: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class Remove:
    """Delete the addressed file, directory, document, section, or metadata entry."""

    target: VfsPath


class UpdateScope(StrEnum):
    """Content domain restricting where an update matches and repairs text."""

    ALL = "all"
    PROSE = "prose"
    BODY = "body"
    HEADING = "heading"
    FILE_LINK = "file_link"


@dataclass(frozen=True, slots=True)
class HunkConstraints:
    """Ordered anchor strings and end-of-file pin constraining a contextual patch hunk."""

    anchors: tuple[str, ...] = ()
    eof: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class UpdateContext:
    """Surrounding text and optional hunk pins identifying one contextual update site."""

    before: str = ""
    after: str = ""
    hunk: HunkConstraints | None = None

    def matches(self, text: str, start: int, end: int) -> bool:
        """Check whether before/after surround the half-open span [start, end]."""
        return text.endswith(self.before, 0, start) and text.startswith(self.after, end)

    def verify(self, text: str, start: int, end: int) -> None:
        """Raise ConflictError(MODIFIED) unless before/after still surround [start, end]."""
        if not self.matches(text, start, end):
            raise ConflictError(Reason.MODIFIED, "Explicit replacement context changed")


@dataclass(frozen=True, slots=True, kw_only=True)
class Update:
    """Replace matching text (or whole fragment when old is None) within an addressed owner."""

    target: VfsPath
    scope: UpdateScope
    old: str | None = None
    new: str = ""
    context: UpdateContext | None = None

    @property
    def is_trackable(self) -> bool:
        """Report whether target_counts tracks external match-set drift (excludes metadata, hunks, headings, and file-link rewrites)."""
        return (
            self.old is not None
            and not self.target.is_metadata
            and self.scope not in (UpdateScope.HEADING, UpdateScope.FILE_LINK)
            and (self.context is None or self.context.hunk is None)
        )


type Operation = Move | Insert | Remove | Update


def is_hunk_group(operations: tuple[Operation, ...]) -> bool:
    """Report whether operations is a non-empty sequence of V4A patch hunks."""
    return bool(operations) and all(
        isinstance(op, Update)
        and op.context is not None
        and op.context.hunk is not None
        for op in operations
    )


def needs_backlinks(operations: tuple[Operation, ...]) -> bool:
    """Require backlink discovery for moves, removals, and HEADING updates."""
    return any(
        isinstance(op, (Move, Remove))
        or (isinstance(op, Update) and op.scope == UpdateScope.HEADING)
        for op in operations
    )


def operation_targets(operations: tuple[Operation, ...]) -> Iterator[VfsPath]:
    """Yield every virtual target path referenced by an operation group."""
    for op in operations:
        match op:
            case Update(target=target) | Remove(target=target):
                yield target
            case Insert(content=content, destination=slot):
                if isinstance(content, VfsPath):
                    yield content
                yield slot.path
            case Move(source=source, destination=destination):
                yield source
                yield destination.path
