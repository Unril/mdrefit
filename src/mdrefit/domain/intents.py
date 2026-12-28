"""Immutable Markdown refactoring operation intents and validation predicates."""

from collections.abc import Iterator
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TypeGuard

from ..errors import ConflictError, Reason
from .paths import VfsDestination, VfsPath, validate_glob
from .workspace import ResolvedDestination, VacantDestination, VfsEntry, VfsEntryKind

__all__ = [
    "HunkConstraints",
    "Insert",
    "Move",
    "MoveKind",
    "Operation",
    "QuerySource",
    "Remove",
    "ResolvedMove",
    "Step",
    "Update",
    "UpdateContext",
    "UpdateScope",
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
    MOVE_REFERENCES = "move_references"

    @classmethod
    def for_endpoints(
        cls, source: VfsEntry, destination: ResolvedDestination
    ) -> MoveKind:
        """Classify a uniform move or copy transfer from its resolved endpoints."""
        if source.kind == VfsEntryKind.REFERENCES and destination.kind in (
            VfsEntryKind.DOCUMENT,
            VfsEntryKind.REFERENCES,
        ):
            return cls.MOVE_REFERENCES
        if VfsEntryKind.REFERENCES in (source.kind, destination.kind):
            raise ConflictError(
                Reason.CONSTRAINT,
                "Transfer @references to a document or its @references block",
            )
        if source.kind == VfsEntryKind.FRONTMATTER:
            if destination.kind == VfsEntryKind.FRONTMATTER:
                return cls.MOVE_FRONTMATTER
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


@dataclass(frozen=True, slots=True, kw_only=True)
class Move:
    """Relocate, reorder, extract, or merge an addressed entry into a destination."""

    source: VfsPath
    destination: VfsDestination


@dataclass(frozen=True, slots=True, kw_only=True)
class QuerySource:
    """Select text from the staged workspace immediately before a step."""

    root: VfsPath
    select: str


@dataclass(frozen=True, slots=True, kw_only=True)
class Insert:
    """Insert inline Markdown text or uniformly copy a staged source entry at a destination."""

    content: str | VfsPath | QuerySource
    destination: VfsDestination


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

    @classmethod
    def for_patch(cls, target: VfsPath) -> UpdateScope:
        """Address the whole document or only the selected virtual fragment."""
        _, tail = target.split_virtual()
        return cls.BODY if tail else cls.ALL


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
    new: str | QuerySource = ""
    context: UpdateContext | None = None

    def validate_hunk(self, scope: UpdateScope) -> None:
        """A V4A hunk replaces whole lines with literal text, including insertions and deletions."""
        if self.scope != scope or self.old is None or not isinstance(self.new, str):
            raise ConflictError(
                Reason.CONSTRAINT, "Expected a literal V4A hunk for this target"
            )
        if not self.old and not self.new:
            raise ConflictError(Reason.CONSTRAINT, "Empty V4A hunk")
        if any(value and not value.endswith("\n") for value in (self.old, self.new)):
            raise ConflictError(
                Reason.CONSTRAINT, "V4A hunk must contain complete lines"
            )

    @property
    def replacement(self) -> str:
        """Staging and replay receive the reviewed Markdown for a generated update."""
        assert isinstance(self.new, str)
        return self.new

    @property
    def is_trackable(self) -> bool:
        """Report whether target_counts tracks external match-set drift (excludes metadata, hunks, headings, and file-link rewrites)."""
        return (
            self.old is not None
            and not self.target.is_metadata
            and not self.target.is_references
            and self.scope not in (UpdateScope.HEADING, UpdateScope.FILE_LINK)
            and (self.context is None or self.context.hunk is None)
        )


type Operation = Move | Insert | Remove | Update


@dataclass(frozen=True, slots=True, kw_only=True)
class Step:
    """Pair a single operation or a parsed V4A hunk sequence with its options."""

    operation: Operation | tuple[Update, ...]
    include_ignored_glob: str | None = None
    repair_links: bool = True

    def __post_init__(self) -> None:
        """Validate requests and restored history before either can reach staging."""
        validate_glob(self.include_ignored_glob)
        if isinstance(self.operation, tuple):
            _validate_patch(self.operation)
        for target in operation_targets(self.operations, writes_only=True):
            if target.is_external:
                raise ConflictError(
                    Reason.CONSTRAINT, f"Write outside workspace: {target}"
                )

    @property
    def query_source(self) -> QuerySource | None:
        """Return the input expression before generation replaces it with reviewed text."""
        match self.operation:
            case (
                Insert(content=QuerySource() as source)
                | Update(new=QuerySource() as source)
            ):
                return source
            case _:
                return None

    def with_generated_text(self, text: str) -> Step:
        """Bind generated Markdown to the operation reviewed for this step."""
        op = self.operation
        if isinstance(op, Insert):
            return replace(self, operation=replace(op, content=text))
        if isinstance(op, Update):
            return replace(self, operation=replace(op, new=text))
        raise ConflictError(
            Reason.CONSTRAINT, "Only insert and update accept generated text"
        )

    @property
    def operations(self) -> tuple[Operation, ...]:
        """Expose the operations in execution order without splitting a patch step."""
        return (
            self.operation if isinstance(self.operation, tuple) else (self.operation,)
        )


def is_hunk_group(operations: tuple[Operation, ...]) -> TypeGuard[tuple[Update, ...]]:
    """Report whether operations is a non-empty sequence of V4A patch hunks."""
    return bool(operations) and all(
        isinstance(op, Update)
        and op.context is not None
        and op.context.hunk is not None
        for op in operations
    )


def _validate_patch(updates: tuple[Update, ...]) -> None:
    if not is_hunk_group(updates):
        raise ConflictError(
            Reason.CONSTRAINT, "A patch requires a nonempty sequence of hunks"
        )
    target = updates[0].target
    scope = UpdateScope.for_patch(target)
    for index, update in enumerate(updates):
        if update.target != target:
            raise ConflictError(Reason.CONSTRAINT, "Patch hunks must share one target")
        update.validate_hunk(scope)
        assert update.context is not None
        assert update.context.hunk is not None
        if update.context.hunk.eof and index != len(updates) - 1:
            raise ConflictError(Reason.CONSTRAINT, "V4A hunk follows EOF")


def needs_backlinks(operations: tuple[Operation, ...]) -> bool:
    """Require backlink discovery for moves, removals, and HEADING updates."""
    return any(
        isinstance(op, (Move, Remove))
        or (isinstance(op, Update) and op.scope == UpdateScope.HEADING)
        for op in operations
    )


def operation_targets(
    operations: tuple[Operation, ...], *, writes_only: bool = False
) -> Iterator[VfsPath]:
    """Yield operation addresses in order, optionally omitting read-only donors."""
    for op in operations:
        match op:
            case Update(target=target) | Remove(target=target):
                yield target
            case Insert(content=content, destination=slot):
                if not writes_only and isinstance(content, VfsPath):
                    yield content
                yield slot.path
            case Move(source=source, destination=destination):
                yield source
                yield destination.path
