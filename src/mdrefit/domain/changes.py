"""Immutable logical changeset, replay evidence, and draft output records."""

import hashlib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from itertools import pairwise
from typing import NewType, assert_never

from .._compat import freeze
from ..errors import ConflictError, Reason
from .documents import Fragment, Owner, Section
from .edits import CharOffset, Edit, Edits, apply_edits
from .frontmatter import Frontmatter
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
    "ChangeSet",
    "ConsumedDocument",
    "DerivedKind",
    "DraftOutputs",
    "FileChangeStats",
    "FileDigest",
    "FilePreview",
    "FragmentSource",
    "FrontmatterChange",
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
    "net_relocations",
    "reverse_endpoints",
]


@dataclass(frozen=True, slots=True, kw_only=True)
class FileChangeStats:
    """Count each changed file once, including a move with repairs as one move."""

    modified: int = 0
    added: int = 0
    deleted: int = 0
    moved: int = 0

    def to_dict(self) -> dict[str, int]:
        """Return the public file totals shared by CLI and MCP."""
        return {
            "modified": self.modified,
            "added": self.added,
            "deleted": self.deleted,
            "moved": self.moved,
        }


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

    @property
    def is_creation(self) -> bool:
        return self.before is None and self.before_binary_bytes is None

    @property
    def is_deletion(self) -> bool:
        return self.after is None and self.after_binary_bytes is None

    @property
    def is_binary(self) -> bool:
        return (
            self.before_binary_bytes is not None or self.after_binary_bytes is not None
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class BatchPreview:
    """Pure virtual summary input produced by CommitCandidate.batch_preview()."""

    files: tuple[FilePreview, ...] = ()
    relocations: tuple[tuple[VfsPath, VfsPath], ...] = ()
    directory_relocations: tuple[tuple[VfsPath, VfsPath], ...] = ()
    created_directories: tuple[VfsPath, ...] = ()
    removed_directories: tuple[VfsPath, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class UndoScope:
    """Absence guards and owned directories for the entire inverse batch."""

    absent_paths: tuple[VfsPath, ...]
    cleanup_dirs: tuple[VfsPath, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class DraftOutputs:
    """Virtual writes and origins ready for physical compilation."""

    documents: frozendict[VfsPath, str]
    raw_files: frozendict[VfsPath, bytes]
    removed_files: frozenset[VfsPath]
    created_directories: tuple[VfsPath, ...]
    removed_directories: tuple[VfsPath, ...]
    relocations: tuple[Relocation, ...]
    cleanup_dirs: tuple[VfsPath, ...] = ()
    format_sources: frozendict[VfsPath, VfsPath] = field(default_factory=frozendict)


FragmentSource = NewType("FragmentSource", str)


class DerivedKind(StrEnum):
    """Classify automatically derived text splices."""

    LINK_REPAIR = "link_repair"
    SEPARATOR = "separator"


class ReplayMode(StrEnum):
    """Select exact-offset vs. scoped match replay for a TextChange."""

    EXACT = "exact"
    SCOPED = "scoped"


@dataclass(frozen=True, slots=True, kw_only=True)
class FrontmatterChange:
    """Own only the top-level keys changed by one merge in this document."""

    document: VfsPath
    keys: tuple[str, ...]
    before: Frontmatter | None
    after: Frontmatter | None

    def apply(self, current: Frontmatter | None) -> Frontmatter | None:
        """Verify affected keys and replay the recorded edit over independent metadata."""
        if current == self.before:
            return self.after
        if (
            current is None
            or self.before is None
            or current.format != self.before.format
        ):
            raise ConflictError(
                Reason.MODIFIED, f"Frontmatter changed in {self.document}"
            )
        result = current.restore_keys(self.before, self.after, self.keys)
        return None if self.after is None and not result.interior.strip() else result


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
    """One ordered splice against the input revision of a single fragment."""

    owner: VfsPath
    final_owner: VfsPath
    fragment: Fragment
    source: FragmentSource
    edits: Edits
    excluded: tuple[Span, ...] = ()
    final_excluded: tuple[Span, ...] = ()
    derived_kind: DerivedKind | None = None
    replay_mode: ReplayMode = ReplayMode.SCOPED
    scope: UpdateScope | None = None
    context: UpdateContext | None = None
    retry_owner: VfsPath | None = None

    def __post_init__(self) -> None:
        """Reject invalid or unordered evidence, including corrupt saved batches."""
        if not self.edits or any(a.end > b.start for a, b in pairwise(self.edits)):
            raise ValueError("Expected nonempty, ordered, disjoint edits")
        for spans, length in (
            (self.excluded, len(self.source)),
            (self.final_excluded, len(self.result)),
        ):
            if any(not 0 <= left <= right <= length for left, right in spans):
                raise ValueError("Protection span outside its fragment")

    @property
    def result(self) -> str:
        return apply_edits(self.source, self.edits)

    def before_slice(self, edit: Edit) -> TextSlice:
        """Read a reviewed site without materializing the edited fragment."""
        return TextSlice(
            owner=self.owner,
            fragment=self.fragment,
            source=self.source,
            start=edit.start,
            value=self.source[edit.start : edit.end],
            excluded=self.excluded,
        )

    def after_slices(self, *, retry: bool = False) -> Iterator[tuple[Edit, TextSlice]]:
        """Pair each edit with its resulting site, preserving adjacent deletion gaps."""
        result = self.result
        owner = (
            self.retry_owner
            if retry and self.retry_owner is not None
            else self.final_owner
        )
        delta = 0
        for edit in self.edits:
            yield (
                edit,
                TextSlice(
                    owner=owner,
                    fragment=self.fragment,
                    source=result,
                    start=CharOffset(edit.start + delta),
                    value=edit.text,
                    excluded=self.final_excluded,
                ),
            )
            delta += edit.delta

    def signature(self) -> tuple[object, ...]:
        """Compare reviewed effects independently of offsets in unrelated text."""
        return (
            self.owner,
            self.final_owner,
            self.fragment,
            tuple((self.source[e.start : e.end], e.text) for e in self.edits),
            self.retry_owner,
            self.derived_kind,
            self.replay_mode,
        )

    def referenced_paths(self, *, inverse: bool, retry: bool) -> list[VfsPath]:
        result = [self.final_owner if inverse else self.owner]
        if retry and self.retry_owner is not None:
            result.append(self.retry_owner)
        return result


@dataclass(frozen=True, slots=True, kw_only=True)
class GapEvidence:
    """Reviewed sibling boundary identifying a section slot."""

    parent: VfsPath
    left: VfsPathPart | None
    right: VfsPathPart | None

    @classmethod
    def capture(
        cls,
        parent: Owner,
        index: int,
        addresses: Mapping[Owner, VfsPath],
        *,
        occupied: bool = False,
    ) -> GapEvidence:
        """Record both neighbors of a vacant gap or an occupied section slot."""
        children = parent.children
        right = index + int(occupied)
        return cls(
            parent=addresses[parent],
            left=addresses[children[index - 1]].parts[-1] if index else None,
            right=addresses[children[right]].parts[-1]
            if right < len(children)
            else None,
        )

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

    @classmethod
    def capture(
        cls, parent: Owner, section: Section, addresses: Mapping[Owner, VfsPath]
    ) -> PlacedSection:
        """Snapshot a section and its neighbors in the same revision."""
        return cls(
            part=addresses[section].parts[-1],
            source=section.render(),
            gap=GapEvidence.capture(
                parent, parent.children.index(section), addresses, occupied=True
            ),
        )

    @property
    def path(self) -> VfsPath:
        """Derive the section's virtual address from its gap parent and path part."""
        return self.gap.parent.child(self.part)

    def paths(self) -> list[VfsPath]:
        """Collect this section's virtual path plus its surrounding gap paths."""
        return [self.path, *self.gap.paths()]


@dataclass(frozen=True, slots=True, kw_only=True)
class ConsumedDocument:
    """Remove or restore a donor independently of the shape of the appended text."""

    action: PhysicalAction
    path: VfsPath
    text: str
    receiver: VfsPath
    merged_anchors: tuple[AnchorChange, ...] = ()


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

    before: PlacedSection | GapEvidence
    after: PlacedSection | GapEvidence
    restore_gap: GapEvidence | None = None
    final_donor: VfsPath | None = None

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


def net_relocations(moves: Iterable[Relocation]) -> tuple[Relocation, ...]:
    """Keep the original source through consecutive renames, omitting round trips."""
    origins: dict[VfsPath, VfsPath] = {}
    for move in moves:
        if move.destination in origins:
            raise ConflictError(
                Reason.CONSTRAINT,
                f"Move destination {move.destination} is already claimed by a previous move. Use separate edits.",
            )
        source = origins.pop(move.source, move.source)
        if source != move.destination:
            origins[move.destination] = source
    return tuple(
        Relocation(source=src, destination=dst) for dst, src in origins.items()
    )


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

    def paths(self) -> Iterator[VfsPath]:
        """Yield the root once, then descendant directories and files for vacancy checks."""
        yield self.path
        yield from (path for path in self.directories if path != self.path)
        yield from (item.path for item in self.files if item.path != self.path)


type Change = (
    TextChange
    | FrontmatterChange
    | ConsumedDocument
    | SubtreeChange
    | Relocation
    | PhysicalChange
)


@dataclass(frozen=True, slots=True, kw_only=True)
class ChangeSet:
    """Immutable logical transition with exact reversal evidence."""

    write_set: tuple[Change, ...]
    warnings: tuple[str, ...] = ()
    resolved_moves: tuple[ResolvedMove, ...] = ()
    target_counts: Mapping[VfsPath, int] = field(default_factory=dict[VfsPath, int])
    exposed_definitions: tuple[tuple[VfsPath, str], ...] = ()
    prior_links: tuple[tuple[VfsPath, Fragment, str], ...] = ()
    replacements: int | None = None
    anchor_changes: tuple[AnchorChange, ...] = ()

    def __post_init__(self) -> None:
        """Keep reviewed match counts independent of the caller's working map."""
        object.__setattr__(self, "target_counts", freeze(self.target_counts))

    def text_changes(self) -> Iterator[TextChange]:
        """Yield direct and derived splices in their recorded order."""
        return (change for change in self.write_set if isinstance(change, TextChange))

    @property
    def edits_heading(self) -> bool:
        """Report whether the write set contains any text change targeting a heading fragment."""
        return any(
            change.fragment == Fragment.HEADING for change in self.text_changes()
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
        if inverse:
            result.extend(owner for owner, _ in self.exposed_definitions)
        else:
            for move in self.resolved_moves:
                result.extend(move.destination_paths())
        for change in self.write_set:
            if isinstance(change, (TextChange, SubtreeChange)):
                result.extend(change.referenced_paths(inverse=inverse, retry=retry))
            elif isinstance(change, FrontmatterChange):
                result.append(change.document)
            elif isinstance(change, ConsumedDocument):
                result.extend((change.path, change.receiver))
        return result


def reverse_endpoints(
    change: FrontmatterChange | PhysicalChange | ConsumedDocument | SubtreeChange,
) -> FrontmatterChange | PhysicalChange | ConsumedDocument | SubtreeChange:
    """Reverse structural evidence after the change has been verified."""
    match change:
        case FrontmatterChange():
            return replace(change, before=change.after, after=change.before)
        case PhysicalChange() | ConsumedDocument():
            return replace(
                change,
                action=(
                    PhysicalAction.RESTORE
                    if change.action is PhysicalAction.REMOVE
                    else PhysicalAction.REMOVE
                ),
            )
        case SubtreeChange():
            return SubtreeChange(before=change.after, after=change.before)
        case _ as unreachable:  # pyright: ignore[reportUnnecessaryComparison]
            assert_never(unreachable)
