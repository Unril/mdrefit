"""Immutable logical changeset, replay evidence, and draft output records."""

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import assert_never

from .._compat import freeze
from ..errors import ConflictError, Reason
from .documents import Fragment
from .edits import CharOffset
from .intents import (
    ResolvedMove,
    UpdateContext,
    UpdateScope,
)
from .paths import VfsPath, VfsPathPart
from .text import Span

__all__ = [
    "AnchorChange",
    "AnchorTarget",
    "BatchPreview",
    "Change",
    "ChangeOrigin",
    "ChangeSet",
    "ConsumedDocument",
    "DerivedKind",
    "DraftOutputs",
    "FileDigest",
    "FilePreview",
    "GapEvidence",
    "PhysicalAction",
    "PhysicalChange",
    "PlacedSection",
    "Relocation",
    "RemovedFile",
    "ReplayMode",
    "SubtreeChange",
    "TextChange",
    "TextSlice",
    "UndoScope",
    "WrapperAction",
    "WrapperChange",
    "reverse_endpoints",
]


@dataclass(frozen=True, slots=True, kw_only=True)
class FileDigest:
    """Compact byte-size and SHA-256 digest replacing raw bytes in guards and DTOs."""

    size: int
    sha256: str

    @classmethod
    def of(cls, raw: bytes) -> FileDigest:
        """Compute size and lowercase hex SHA-256 digest for raw file bytes."""
        return cls(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())


@dataclass(frozen=True, slots=True, kw_only=True)
class FilePreview:
    """Pure virtual diff input for one file transition."""

    path: VfsPath
    before: str | None = None
    after: str | None = None
    before_binary_bytes: int | None = None
    after_binary_bytes: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class BatchPreview:
    """Pure virtual summary input produced by CommitCandidate.batch_preview()."""

    files: tuple[FilePreview, ...] = ()
    relocations: tuple[tuple[VfsPath, VfsPath], ...] = ()
    directory_relocations: tuple[tuple[VfsPath, VfsPath], ...] = ()
    created_directories: tuple[VfsPath, ...] = ()
    removed_directories: tuple[VfsPath, ...] = ()
    cleanup_directories: tuple[VfsPath, ...] = ()

    def is_empty(self) -> bool:
        """Return True when the preview contains no files, relocations, or directory actions."""
        return not (
            self.files
            or self.relocations
            or self.directory_relocations
            or self.created_directories
            or self.removed_directories
            or self.cleanup_directories
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class UndoScope:
    """Pure virtual operands, created receivers, absent paths, and cleanup dirs from StorageSession.undo_scope()."""

    operands: tuple[VfsPath, ...]
    created_receivers: frozenset[VfsPath]
    absent_paths: tuple[VfsPath, ...]
    cleanup_dirs: tuple[VfsPath, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class DraftOutputs:
    """Pure virtual outputs emitted by VfsDraft for StorageSession compilation."""

    documents: Mapping[VfsPath, str]
    raw_files: Mapping[VfsPath, bytes]
    removed_files: frozenset[VfsPath]
    created_directories: tuple[VfsPath, ...]
    removed_directories: tuple[VfsPath, ...]
    relocations: tuple[Relocation, ...]
    cleanup_dirs: tuple[VfsPath, ...] = ()
    format_sources: Mapping[VfsPath, VfsPath] = field(
        default_factory=lambda: freeze({})
    )


class ChangeOrigin(StrEnum):
    """Distinguish user-requested edits from derived link or structural repairs."""

    DIRECT = "direct"
    DERIVED = "derived"


class DerivedKind(StrEnum):
    """Classify automatically derived text splices."""

    LINK_REPAIR = "link_repair"
    SEPARATOR = "separator"


class ReplayMode(StrEnum):
    """Select exact-offset vs. scoped match replay for a TextChange."""

    EXACT = "exact"
    SCOPED = "scoped"


class WrapperAction(StrEnum):
    """Explicit creation or removal action for a derived merge H1 wrapper."""

    CREATE = "create"
    REMOVE = "remove"


@dataclass(frozen=True, slots=True, kw_only=True)
class WrapperChange:
    """Record creation or removal of a derived H1 wrapper heading in an empty receiver."""

    document: VfsPath
    heading_text: str
    action: WrapperAction


@dataclass(frozen=True, slots=True, kw_only=True)
class TextSlice:
    """Verified substring occurrence bound to its owner, fragment, and excluded spans."""

    owner: VfsPath
    fragment: Fragment
    source: str
    start: CharOffset
    value: str
    excluded: tuple[Span, ...] = ()

    def __post_init__(self) -> None:
        """Verify slice bounds stay within `source` and match `value` verbatim."""
        if not (0 <= self.start <= self.end <= len(self.source)):
            raise ConflictError(Reason.CONSTRAINT, "TextSlice bounds out of range")
        if self.source[self.start : self.end] != self.value:
            raise ConflictError(
                Reason.CONSTRAINT, "TextSlice value does not match source"
            )

    @property
    def end(self) -> CharOffset:
        """Return the exclusive character offset immediately after `value` in `source`."""
        return CharOffset(self.start + len(self.value))

    def overlaps_at(self, text: str, start: int, other: str) -> bool:
        """Look for an occurrence of the other value intersecting this span."""
        if not self.value or not other:
            return False
        left = max(0, start - len(other) + 1)
        right = start + len(self.value) + len(other) - 1
        return text.find(other, left, right) != -1

    def protection_at(self, start: int, excluded: tuple[Span, ...]) -> tuple[Span, ...]:
        """Retain the boundaries of protected spans relative to this occurrence."""
        end = start + len(self.value)
        return tuple(
            (CharOffset(left - start), CharOffset(right - start))
            for left, right in excluded
            if left < end and start < right
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class TextChange:
    """Keep exact committed evidence to verify and reverse one text replacement."""

    before: TextSlice
    after: TextSlice
    derived_kind: DerivedKind | None = None
    replay_mode: ReplayMode = ReplayMode.SCOPED
    scope: UpdateScope | None = None
    context: UpdateContext | None = None
    retry_owner: VfsPath | None = None

    @property
    def origin(self) -> ChangeOrigin:
        """Derive DIRECT vs. DERIVED strictly from whether derived_kind is set."""
        return (
            ChangeOrigin.DERIVED
            if self.derived_kind is not None
            else ChangeOrigin.DIRECT
        )

    @property
    def committed_after(self) -> TextSlice:
        """Return the final postimage TextSlice with retry_owner substituted when present."""
        return (
            replace(self.after, owner=self.retry_owner)
            if self.retry_owner is not None
            else self.after
        )

    def signature(self) -> tuple[object, ...]:
        """Project this text change to an offset-independent tuple for structural comparison."""
        return (
            self.before.owner,
            self.before.fragment,
            self.before.value,
            self.after.owner,
            self.after.fragment,
            self.after.value,
            self.retry_owner,
            self.origin,
            self.derived_kind,
            self.replay_mode,
        )

    def referenced_paths(self, *, inverse: bool, retry: bool) -> list[VfsPath]:
        """Collect virtual owner paths referenced during apply, undo, or retry checks."""
        result = [(self.after if inverse else self.before).owner]
        if retry and self.retry_owner is not None:
            result.append(self.retry_owner)
        return result


@dataclass(frozen=True, slots=True, kw_only=True)
class GapEvidence:
    """Reviewed sibling boundary identifying a section slot."""

    parent: VfsPath
    left: VfsPathPart | None
    right: VfsPathPart | None

    def paths(self) -> list[VfsPath]:
        """Collect parent and sibling virtual paths identifying this gap."""
        return [
            self.parent,
            *(
                self.parent.child(part)
                for part in (self.left, self.right)
                if part is not None
            ),
        ]


@dataclass(frozen=True, slots=True, kw_only=True)
class PlacedSection:
    """Snapshot of a section's verbatim source and sibling slot."""

    part: VfsPathPart
    source: str
    gap: GapEvidence

    @property
    def path(self) -> VfsPath:
        """Derive the section's virtual address from its gap parent and path part."""
        return self.gap.parent.child(self.part)

    def paths(self) -> list[VfsPath]:
        """Collect this section's virtual path plus its surrounding gap paths."""
        return [self.path, *self.gap.paths()]


@dataclass(frozen=True, slots=True, kw_only=True)
class ConsumedDocument:
    """Snapshot of a document's path and rendered text before a merge consumes it."""

    path: VfsPath
    text: str

    def paths(self) -> list[VfsPath]:
        """Collect the consumed document's virtual path."""
        return [self.path]


@dataclass(frozen=True, slots=True, kw_only=True)
class AnchorTarget:
    """One document path paired with its CommonMark heading anchor slug."""

    path: VfsPath
    slug: str


@dataclass(frozen=True, slots=True, kw_only=True)
class AnchorChange:
    """Before-and-after anchor pair for a shifted heading."""

    before: AnchorTarget
    after: AnchorTarget


@dataclass(frozen=True, slots=True, kw_only=True)
class SubtreeChange:
    """Before and after placement of a moved, extracted, removed, or merged subtree."""

    before: PlacedSection | GapEvidence | ConsumedDocument
    after: PlacedSection | GapEvidence | ConsumedDocument
    origin: ChangeOrigin = ChangeOrigin.DIRECT
    restore_gap: GapEvidence | None = None
    final_donor: VfsPath | None = None
    merged_anchors: tuple[AnchorTarget, ...] = ()

    def referenced_paths(self, *, inverse: bool, retry: bool) -> list[VfsPath]:
        """Collect virtual paths needed to locate this subtree change for apply, undo, or retry."""
        if retry:
            result = [self.after.path] if isinstance(self.after, PlacedSection) else []
            if self.final_donor is not None:
                result.append(self.final_donor)
            elif isinstance(self.after, GapEvidence):
                result.append(self.after.parent)
            return result
        if not inverse:
            return self.before.paths()
        result = self.after.paths()
        if isinstance(self.before, PlacedSection):
            result.extend(self.before.gap.paths())
        if self.restore_gap is not None:
            result.extend(self.restore_gap.paths())
        return result


@dataclass(frozen=True, slots=True, kw_only=True)
class Relocation:
    """Source-to-destination path mapping recorded for a moved file or directory."""

    source: VfsPath
    destination: VfsPath


@dataclass(frozen=True, slots=True, kw_only=True)
class RemovedFile:
    """Capture exact raw file bytes for reversible physical removal."""

    path: VfsPath
    raw: bytes


class PhysicalAction(StrEnum):
    """Explicitly remove or restore a physical file, document, or directory subtree."""

    REMOVE = "remove"
    RESTORE = "restore"


@dataclass(frozen=True, slots=True, kw_only=True)
class PhysicalChange:
    """Record reversible removal or restoration of a physical file, document, or directory subtree."""

    action: PhysicalAction
    path: VfsPath
    is_directory: bool
    files: tuple[RemovedFile, ...] = ()
    directories: tuple[VfsPath, ...] = ()
    origin: ChangeOrigin = ChangeOrigin.DIRECT


type Change = TextChange | WrapperChange | SubtreeChange | Relocation | PhysicalChange


@dataclass(frozen=True, slots=True, kw_only=True)
class ChangeSet:
    """Immutable logical transition with exact reversal evidence."""

    write_set: tuple[Change, ...]
    warnings: tuple[str, ...] = ()
    resolved_moves: tuple[ResolvedMove, ...] = ()
    target_counts: Mapping[VfsPath, int] = field(default_factory=dict[VfsPath, int])
    replacements: int | None = None
    anchor_changes: tuple[AnchorChange, ...] = ()

    def __post_init__(self) -> None:
        """Keep reviewed match counts independent of the caller's working map."""
        object.__setattr__(self, "target_counts", freeze(dict(self.target_counts)))

    @property
    def edits_heading(self) -> bool:
        """Report whether the write set contains any text change targeting a heading fragment."""
        return any(
            isinstance(change, TextChange)
            and change.before.fragment == Fragment.HEADING
            for change in self.write_set
        )

    def effect_signatures(self) -> tuple[object, ...]:
        """Project write-set entries to offset-independent tuples for structural equivalence checks."""
        return tuple(
            change.signature() if isinstance(change, TextChange) else change
            for change in self.write_set
        )

    def referenced_paths(self, *, inverse: bool, retry: bool = False) -> list[VfsPath]:
        """Collect all virtual paths referenced by resolved moves and write-set entries."""
        result: list[VfsPath] = []
        if not inverse:
            for move in self.resolved_moves:
                result.extend(move.destination_paths())
        for change in self.write_set:
            if isinstance(change, (TextChange, SubtreeChange)):
                result.extend(change.referenced_paths(inverse=inverse, retry=retry))
        return result

    def inverse_targets(self) -> tuple[Change, ...]:
        """Return reversed write-set entries with swapped endpoints for undo checks."""
        return tuple(reverse_endpoints(change) for change in reversed(self.write_set))


def reverse_endpoints(change: Change) -> Change:
    """Invert any Change variant for undo, clearing retry_owner and SubtreeChange restoration metadata."""
    match change:
        case Relocation():
            return Relocation(source=change.destination, destination=change.source)
        case WrapperChange():
            return replace(
                change,
                action=(
                    WrapperAction.REMOVE
                    if change.action is WrapperAction.CREATE
                    else WrapperAction.CREATE
                ),
            )
        case PhysicalChange():
            return replace(
                change,
                action=(
                    PhysicalAction.RESTORE
                    if change.action is PhysicalAction.REMOVE
                    else PhysicalAction.REMOVE
                ),
            )
        case SubtreeChange():
            return SubtreeChange(
                before=change.after, after=change.before, origin=change.origin
            )
        case TextChange():
            return replace(
                change, before=change.after, after=change.before, retry_owner=None
            )
        case _ as unreachable:  # pyright: ignore[reportUnnecessaryComparison]
            assert_never(unreachable)
