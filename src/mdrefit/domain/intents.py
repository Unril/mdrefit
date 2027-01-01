"""Immutable Markdown refactoring operation intents and validation predicates."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from enum import StrEnum

from ..errors import ConflictError, InputError, InputErrorCode, Reason
from .paths import VfsDestination, VfsPath, validate_glob
from .text import normalize_input
from .workspace import ResolvedDestination, VacantDestination, VfsEntry, VfsEntryKind

__all__ = [
    "Insert",
    "Move",
    "MoveKind",
    "Operation",
    "Patch",
    "PatchHunk",
    "QuerySource",
    "Remove",
    "ResolvedMove",
    "Step",
    "Update",
    "UpdateContext",
    "UpdateScope",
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

    def destination_paths(self) -> list[VfsPath]:
        """Return the reviewed parent and the original sibling, when selected."""
        parent = self.destination.path
        result = [parent]
        if (sibling := self.destination.before) is not None:
            result.append(parent.child(sibling))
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

    def __post_init__(self) -> None:
        if isinstance(self.content, str):
            object.__setattr__(
                self, "content", normalize_input(self.content.removeprefix("\ufeff"))
            )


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


@dataclass(frozen=True, slots=True, kw_only=True)
class UpdateContext:
    """Surrounding text identifying one contextual update site."""

    before: str = ""
    after: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "before", normalize_input(self.before))
        object.__setattr__(self, "after", normalize_input(self.after))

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

    def __post_init__(self) -> None:
        if isinstance(self.new, str):
            object.__setattr__(self, "new", normalize_input(self.new))
        if self.old is not None:
            object.__setattr__(self, "old", normalize_input(self.old))
        self._validate_scope()
        self._validate_selector()
        if self.scope is UpdateScope.FILE_LINK:
            assert self.old
            _validate_file_link_endpoint(self.old)
            if isinstance(self.new, str):
                _validate_file_link_endpoint(self.new)

    def _validate_scope(self) -> None:
        """Check target spelling before staging resolves ambiguous document and section names."""
        target = self.target
        if (
            self.scope is UpdateScope.HEADING
            and (len(target.parts) < 2 or target.parts[-1].heading_key is None)
            and not any(target.fragment_candidates())
        ):
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                f"A heading update requires a section: {target}",
            )
        if target.is_metadata or target.is_references:
            if self.scope is UpdateScope.PROSE or (
                target.is_metadata and self.scope is UpdateScope.FILE_LINK
            ):
                raise InputError(
                    InputErrorCode.INVALID_OPERATION,
                    f"Scope {self.scope.value!r} cannot target {target.name}. Use body or all.",
                )
            return
        if (
            self.scope is UpdateScope.ALL
            and self.old is None
            and not (target.is_markdown and target.has_physical_spelling)
        ):
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "Omitting 'old' with scope='all' requires a document target",
            )

    def _validate_selector(self) -> None:
        """Distinguish whole-fragment replacements, literal matches and anchored insertions."""
        context = self.context
        if self.scope is UpdateScope.FILE_LINK and context is not None:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "Contextual selectors are not supported for scope='file_link'.",
            )
        if self.old is None:
            if self.scope in {UpdateScope.PROSE, UpdateScope.FILE_LINK}:
                raise InputError(
                    InputErrorCode.INVALID_OPERATION,
                    f"old is required for scope={self.scope.value!r}.",
                )
            if context is not None:
                raise InputError(
                    InputErrorCode.INVALID_OPERATION,
                    "Contextual selectors cannot be used when old is omitted.",
                )
            return
        if self.old:
            return
        if self.scope is UpdateScope.FILE_LINK:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "old cannot be empty for scope='file_link'.",
            )
        if context is None or not (context.before or context.after):
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "old='' requires non-empty before_context or after_context.",
            )

    @property
    def replacement(self) -> str:
        """Staging and replay receive the reviewed Markdown for a generated update."""
        assert isinstance(self.new, str)
        return self.new

    @property
    def is_trackable(self) -> bool:
        """Report whether target_counts tracks external match-set drift (excludes metadata, headings, and file-link rewrites)."""
        return (
            self.old is not None
            and not self.target.is_metadata
            and not self.target.is_references
            and self.scope not in (UpdateScope.HEADING, UpdateScope.FILE_LINK)
        )


def _validate_file_link_endpoint(text: str) -> None:
    """Validate a literal endpoint before resolving links in the workspace."""
    path = VfsPath.parse(text)
    if not path.parts:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            "FILE_LINK needs workspace-relative file paths",
        )
    if not path.has_physical_spelling:
        raise InputError(InputErrorCode.INVALID_PATH, f"Not a physical path: {path}")


@dataclass(frozen=True, slots=True)
class PatchHunk:
    """One line-oriented V4A patch hunk with optional anchors and EOF pin."""

    old: str
    new: str
    anchors: tuple[str, ...] = ()
    eof: bool = False

    def __post_init__(self) -> None:
        """Validate that the hunk is nonempty and contains complete LF-terminated lines."""
        if not self.old and not self.new:
            raise InputError(InputErrorCode.INVALID_OPERATION, "Empty V4A hunk")
        if any(value and not value.endswith("\n") for value in (self.old, self.new)):
            raise InputError(
                InputErrorCode.INVALID_OPERATION, "V4A hunk must contain complete lines"
            )


@dataclass(frozen=True, slots=True, kw_only=True)
class Patch:
    """Atomic sequence of V4A patch hunks sharing one target."""

    target: VfsPath
    hunks: tuple[PatchHunk, ...]

    def __post_init__(self) -> None:
        """Require a nonempty hunk sequence with EOF only at the end."""
        if not self.hunks:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "A patch requires a nonempty sequence of hunks",
            )
        if self.target.is_metadata:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "Patch the body or @references, not frontmatter",
            )
        if any(hunk.eof for hunk in self.hunks[:-1]):
            raise InputError(InputErrorCode.INVALID_OPERATION, "V4A hunk follows EOF")


type Operation = Move | Insert | Remove | Update | Patch


@dataclass(frozen=True, slots=True, kw_only=True)
class Step:
    """Pair one operation with its step options."""

    operation: Operation
    include_ignored_glob: str | None = None
    repair_links: bool = True

    def __post_init__(self) -> None:
        """Validate requests and restored history before either can reach staging."""
        validate_glob(self.include_ignored_glob)
        match self.operation:
            case (
                Remove(target=VfsPath(parts=()))
                | Move(source=VfsPath(parts=()))
                | Insert(content=VfsPath(parts=()))
            ):
                raise InputError(
                    InputErrorCode.INVALID_OPERATION,
                    "Cannot move, copy or remove the workspace root",
                )
            case _:
                pass
        for target in operation_targets(self.operation, writes_only=True):
            if target.is_external:
                raise InputError(
                    InputErrorCode.INVALID_OPERATION,
                    f"Write outside workspace: {target}",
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

    def bind_paths(
        self,
        resolve: Callable[[VfsPath], VfsPath],
        destination: Callable[[VfsDestination], VfsDestination],
    ) -> Step:
        """Pin each existing operand to its canonical address before staging and replay."""
        op = self.operation
        if not isinstance(op, (Insert, Move)):
            target = resolve(op.target)
            if target == op.target:
                if (
                    isinstance(op, Update)
                    and op.scope == UpdateScope.HEADING
                    and target.parts[-1].heading_key is None
                ):
                    raise ConflictError(Reason.CONSTRAINT, f"Not a heading: {target}")
                return self
            return replace(self, operation=replace(op, target=target))
        slot = destination(op.destination)
        if isinstance(op, Move):
            return replace(
                self, operation=Move(source=resolve(op.source), destination=slot)
            )
        content = resolve(op.content) if isinstance(op.content, VfsPath) else op.content
        if slot == op.destination and content == op.content:
            return self
        return replace(self, operation=Insert(content=content, destination=slot))

    def with_generated_text(self, text: str) -> Step:
        """Bind generated Markdown to the operation reviewed for this step.

        After generation resolves `QuerySource` to `str`, staged and persisted steps
        always carry literal strings.
        """
        op = self.operation
        if isinstance(op, Insert):
            return replace(self, operation=replace(op, content=text))
        if isinstance(op, Update):
            return replace(self, operation=replace(op, new=text))
        raise ConflictError(
            Reason.CONSTRAINT, "Only insert and update accept generated text"
        )

    def payload_bytes(self) -> int:
        """Count UTF-8 bytes of literal or generated Markdown payloads carried by this step."""
        match self.operation:
            case Insert(content=str() as content):
                return _utf8_bytes(content)
            case Update() as update:
                context = update.context
                return _utf8_bytes(
                    update.old,
                    update.new if isinstance(update.new, str) else None,
                    context.before if context is not None else None,
                    context.after if context is not None else None,
                )
            case Patch(hunks=hunks):
                return sum(_utf8_bytes(h.old, h.new, *h.anchors) for h in hunks)
            case _:
                return 0


def _utf8_bytes(*texts: str | None) -> int:
    """Sum UTF-8 encoded lengths of non-empty text inputs."""
    return sum(len(text.encode("utf-8")) for text in texts if text)


def needs_backlinks(operation: Operation) -> bool:
    """Require backlink discovery for moves, removals, and HEADING updates."""
    return isinstance(operation, (Move, Remove)) or (
        isinstance(operation, Update) and operation.scope == UpdateScope.HEADING
    )


def operation_targets(
    operation: Operation, *, writes_only: bool = False
) -> Iterator[VfsPath]:
    """Yield operation addresses in order, optionally omitting read-only donors."""
    match operation:
        case Update(target=target) | Remove(target=target) | Patch(target=target):
            yield target
        case Insert(content=content, destination=slot):
            if not writes_only and isinstance(content, VfsPath):
                yield content
            yield slot.path
        case Move(source=source, destination=destination):
            yield source
            yield destination.path
