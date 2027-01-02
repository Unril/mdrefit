"""Immutable logical changeset, replay evidence, and draft output records."""

import hashlib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from itertools import chain, pairwise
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
from .text import FileTextFormat, Span

__all__ = [
    "UNRESOLVED_REFERENCE_PREFIX",
    "AnchorChange",
    "AnchorTarget",
    "BatchPreview",
    "Change",
    "ChangeSet",
    "ConsumedDocument",
    "CreatedFile",
    "DanglingLink",
    "DerivedKind",
    "DraftOutputs",
    "FileChangeStats",
    "FileDigest",
    "FilePreview",
    "FragmentSource",
    "FrontmatterChange",
    "GapEvidence",
    "NormalizedInputs",
    "PhysicalAction",
    "PhysicalChange",
    "PlacedSection",
    "ReferencePhase",
    "Relocation",
    "RemovedFile",
    "ReplayMode",
    "SubtreeChange",
    "TextChange",
    "TextSlice",
    "UndoScope",
    "net_relocations",
    "surviving_restored_files",
]

UNRESOLVED_REFERENCE_PREFIX = "Unresolved reference "


@dataclass(frozen=True, slots=True, kw_only=True)
class FileChangeStats:
    """Count each changed file once, including a move with repairs as one move."""

    modified: int = 0
    added: int = 0
    deleted: int = 0
    moved: int = 0

    @property
    def total(self) -> int:
        """Return the total count of changed files."""
        return self.modified + self.added + self.deleted + self.moved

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

    def __post_init__(self) -> None:
        if self.size < 0:
            raise ValueError("FileDigest.size must be >= 0")

    @classmethod
    def of(cls, raw: bytes) -> FileDigest:
        """Compute size and lowercase hex SHA-256 digest for raw file bytes."""
        return cls(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())


@dataclass(frozen=True, slots=True, kw_only=True)
class FilePreview:
    """Pure virtual diff input for one file transition."""

    path: VfsPath
    before: str | None = field(default=None, hash=False)
    after: str | None = field(default=None, hash=False)
    before_binary_bytes: int | None = None
    after_binary_bytes: int | None = None

    @staticmethod
    def decode_side(raw: bytes | None) -> tuple[str | None, int | None]:
        """Preserve BOM and line endings for patches, or report only a binary size."""
        if raw is None:
            return None, None
        if b"\x00" not in raw:
            try:
                return raw.decode("utf-8"), None
            except UnicodeDecodeError:
                pass
        return None, len(raw)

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
    """Storage-neutral input for a review of physical effects."""

    files: tuple[FilePreview, ...] = ()
    relocations: tuple[Relocation, ...] = ()
    directory_relocations: tuple[Relocation, ...] = ()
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

    def moved_cleanup_dirs(self, owned: tuple[VfsPath, ...]) -> tuple[VfsPath, ...]:
        """Follow only emptied, owned directories carried away from cleanup addresses."""
        if not owned or not self.relocations:
            return ()
        eligible = frozenset(owned)
        moved: list[VfsPath] = []
        for path in self.cleanup_dirs:
            if path not in eligible:
                continue
            target = path
            for move in self.relocations:
                target = move.apply(target)
            if target != path:
                moved.append(target)
        return tuple(moved)


FragmentSource = NewType("FragmentSource", str)


class DerivedKind(StrEnum):
    """Classify automatically derived text splices."""

    LINK_REPAIR = "link_repair"
    SEPARATOR = "separator"


class ReplayMode(StrEnum):
    """Select exact-offset vs. scoped match replay for a TextChange."""

    EXACT = "exact"
    SCOPED = "scoped"


class ReferencePhase(StrEnum):
    """Select which revision's virtual addresses are needed when referencing a change."""

    APPLY = "apply"
    UNDO = "undo"
    RETRY = "retry"


@dataclass(frozen=True, slots=True, kw_only=True)
class FrontmatterChange:
    """Own only the top-level keys changed by one merge in this document."""

    document: VfsPath
    keys: tuple[str, ...]
    before: Frontmatter | None
    after: Frontmatter | None

    def inverse(self) -> FrontmatterChange:
        """Exchange the reviewed images while retaining the same owned keys."""
        return replace(self, before=self.after, after=self.before)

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
        # Verify keys against the expected image (`before`), then restore `after` (`original`).
        result = current.restore_keys(
            reviewed=self.before, original=self.after, keys=self.keys
        )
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


def _validate_fragment_edits(edits: Edits, source_len: int) -> None:
    """Reject out-of-bounds, inverted, or duplicate zero-width edits without allocating."""
    if not edits or any(a.end > b.start for a, b in pairwise(edits)):
        raise ValueError("Expected nonempty, ordered, disjoint edits")
    last_insertion: int | None = None
    for edit in edits:
        if not 0 <= edit.start <= edit.end <= source_len:
            raise ValueError("Overlapping or invalid edit range")
        if edit.start == edit.end:
            if edit.start == last_insertion:
                raise ValueError("Combine insertions at the same position")
            last_insertion = edit.start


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
    replay_mode: ReplayMode
    scope: UpdateScope | None = None
    context: UpdateContext | None = None
    retry_owner: VfsPath | None = None

    def __post_init__(self) -> None:
        """Reject invalid or unordered evidence, including corrupt saved batches."""
        source_len = len(self.source)
        _validate_fragment_edits(self.edits, source_len)
        result_len = source_len + sum(e.delta for e in self.edits)
        for spans, length in (
            (self.excluded, len(self.source)),
            (self.final_excluded, result_len),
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

    def after_slices(
        self, result: str, *, retry: bool = False
    ) -> Iterator[tuple[Edit, TextSlice]]:
        """Locate edits in the materialized result, preserving adjacent deletion gaps."""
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

    def referenced_paths(self, phase: ReferencePhase) -> list[VfsPath]:
        result = [self.owner if phase is ReferencePhase.APPLY else self.final_owner]
        if phase is ReferencePhase.RETRY and self.retry_owner is not None:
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
    """Keep LF text for uniform donors and verbatim UTF-8 text (including BOM) for mixed donors."""

    action: PhysicalAction
    path: VfsPath
    text: str
    receiver: VfsPath
    merged_anchors: tuple[AnchorChange, ...] = ()

    @property
    def mixed_bytes(self) -> bytes | None:
        """Only verbatim mixed donors can contain a carriage return."""
        return self.text.encode() if "\r" in self.text else None

    @property
    def logical_text(self) -> str:
        if (raw := self.mixed_bytes) is not None:
            return FileTextFormat.decode(raw)[0]
        return self.text

    def inverse(self) -> ConsumedDocument:
        """Reverse the donor action while preserving its merge evidence."""
        return replace(self, action=self.action.inverse())

    def undo_bytes(self) -> int:
        """Charge the full donor text retained for restoration."""
        return len(self.text.encode("utf-8"))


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

    def inverse(self) -> SubtreeChange:
        """Swap placements, discarding the original move's retry and restore hints."""
        return SubtreeChange(before=self.after, after=self.before)

    def undo_bytes(self) -> int:
        """Only placed endpoints retain a copy of the subtree."""
        return sum(
            len(endpoint.source.encode("utf-8"))
            for endpoint in (self.before, self.after)
            if isinstance(endpoint, PlacedSection)
        )

    def referenced_paths(self, phase: ReferencePhase) -> list[VfsPath]:
        """Collect virtual paths needed to locate this subtree change for apply, undo, or retry."""
        match phase:
            case ReferencePhase.RETRY:
                result = (
                    list(self.after.paths())
                    if isinstance(self.after, PlacedSection)
                    else []
                )
                if self.final_donor is not None:
                    result.append(self.final_donor)
                elif isinstance(self.after, GapEvidence):
                    result.append(self.after.parent)
                return result
            case ReferencePhase.APPLY:
                return self.before.paths()
            case ReferencePhase.UNDO:
                result = self.after.paths()
                if isinstance(self.before, PlacedSection):
                    result.extend(self.before.gap.paths())
                if self.restore_gap is not None:
                    result.extend(self.restore_gap.paths())
                return result
            case _:
                assert_never(phase)


@dataclass(frozen=True, slots=True, kw_only=True)
class Relocation:
    """Source-to-destination path mapping recorded for a moved file or directory."""

    source: VfsPath
    destination: VfsPath

    def overlaps_subtree(self, other: Relocation) -> bool:
        """A shared endpoint can continue a rename, but nesting either endpoint cannot."""
        return any(
            old.is_descendant_of(new) or new.is_descendant_of(old)
            for old in (self.source, self.destination)
            for new in (other.source, other.destination)
        )

    def apply(self, path: VfsPath) -> VfsPath:
        """Move this source and its descendants, leaving unrelated paths in place."""
        if not path.has_prefix(self.source):
            return path
        return path.rebased(self.source, onto=self.destination)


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


@dataclass(frozen=True, slots=True, kw_only=True)
class CreatedFile:
    """Verify a replayed creation without storing bytes that undo only deletes."""

    path: VfsPath
    digest: FileDigest


class PhysicalAction(StrEnum):
    """Explicitly remove or restore a physical file, document, or directory subtree."""

    REMOVE = "remove"
    RESTORE = "restore"

    def inverse(self) -> PhysicalAction:
        """Return the opposite action for a retained physical entry."""
        return (
            PhysicalAction.RESTORE
            if self is PhysicalAction.REMOVE
            else PhysicalAction.REMOVE
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class PhysicalChange:
    """Record reversible removal or restoration of a physical file, document, or directory subtree."""

    action: PhysicalAction
    path: VfsPath
    is_directory: bool
    files: tuple[RemovedFile | CreatedFile, ...] = ()
    directories: tuple[VfsPath, ...] = ()

    def inverse(self) -> PhysicalChange:
        """Reverse the inventory action while keeping its original contents."""
        return replace(self, action=self.action.inverse())

    def undo_bytes(self) -> int:
        """Charge the saved file contents, including descendants."""
        return sum(
            len(item.raw) for item in self.files if isinstance(item, RemovedFile)
        )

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


def _effect_warnings(effects: tuple[ChangeSet, ...]) -> Iterator[str]:
    """Successive link scans can rediscover the same broken link on every step."""
    seen: set[str] = set()
    for warning in chain.from_iterable(effect.warnings for effect in effects):
        if warning.startswith(UNRESOLVED_REFERENCE_PREFIX):
            if warning in seen:
                continue
            seen.add(warning)
        yield warning


@dataclass(frozen=True, slots=True)
class DanglingLink:
    """One originally unresolved occurrence, counted separately for repeated links."""

    owner: VfsPath
    fragment: Fragment
    signature: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ChangeSet:
    """Immutable logical transition with exact reversal evidence."""

    write_set: tuple[Change, ...]
    warnings: tuple[str, ...] = ()
    resolved_moves: tuple[ResolvedMove, ...] = ()
    target_counts: Mapping[VfsPath, int] = field(default_factory=frozendict)
    exposed_definitions: tuple[tuple[VfsPath, str], ...] = ()
    dangling_links: tuple[DanglingLink, ...] = ()
    working_labels: tuple[str, ...] = ()
    replacements: int | None = None
    anchor_changes: tuple[AnchorChange, ...] = ()

    def __post_init__(self) -> None:
        """Keep reviewed match counts independent of the caller's working map."""
        object.__setattr__(self, "target_counts", freeze(self.target_counts))

    @classmethod
    def summarize(cls, effects: tuple[ChangeSet, ...]) -> ChangeSet:
        """Combine ordered effects while leaving replay match counts on each step."""
        counts = [
            effect.replacements for effect in effects if effect.replacements is not None
        ]
        return cls(
            write_set=tuple(
                chain.from_iterable(effect.write_set for effect in effects)
            ),
            exposed_definitions=tuple(
                chain.from_iterable(effect.exposed_definitions for effect in effects)
            ),
            dangling_links=tuple(
                chain.from_iterable(effect.dangling_links for effect in effects)
            ),
            working_labels=tuple(
                chain.from_iterable(effect.working_labels for effect in effects)
            ),
            warnings=tuple(_effect_warnings(effects)),
            resolved_moves=tuple(
                chain.from_iterable(effect.resolved_moves for effect in effects)
            ),
            replacements=sum(counts) if counts else None,
            anchor_changes=tuple(
                chain.from_iterable(effect.anchor_changes for effect in effects)
            ),
        )

    def file_transfers(
        self, known: frozenset[VfsPath]
    ) -> Iterator[tuple[VfsPath, VfsPath]]:
        """Yield donor and receiver files in transfer order, including inverse merges."""
        for change in self.write_set:
            if isinstance(change, ConsumedDocument):
                donor, receiver = change.path, change.receiver
                if change.action is PhysicalAction.RESTORE:
                    donor, receiver = receiver, donor
            elif (
                isinstance(change, SubtreeChange)
                and isinstance(change.before, PlacedSection)
                and isinstance(change.after, PlacedSection)
            ):
                donor = change.before.path.owning_file(known)
                receiver = change.after.path.owning_file(known)
            else:
                continue
            if donor != receiver:
                yield donor, receiver

    def removed_section(self) -> VfsPath | None:
        """Return the canonical address of a subtree removed by this step."""
        for change in self.write_set:
            if (
                isinstance(change, SubtreeChange)
                and isinstance(change.before, PlacedSection)
                and isinstance(change.after, GapEvidence)
            ):
                return change.before.path
        return None

    def restore_paths(self) -> tuple[VfsPath, ...]:
        """Collect physical restoration destinations once in first-appearance order."""
        return tuple(
            dict.fromkeys(
                path
                for change in self.write_set
                if isinstance(change, PhysicalChange)
                and change.action is PhysicalAction.RESTORE
                for path in change.paths()
            )
        )

    def with_direct_replacements(self) -> ChangeSet:
        """Count individual edits, excluding automatic repairs and separators."""
        count = sum(
            len(change.edits)
            for change in self.text_changes()
            if change.derived_kind is None
        )
        return replace(self, replacements=count)

    def undo_bytes(self) -> int:
        """Count stored payload bytes, charging shared text and metadata only once."""
        total = 0
        sources = {prefix for _, prefix in self.exposed_definitions}
        for change in self.write_set:
            if isinstance(change, TextChange):
                sources.update((change.source, change.result))
            elif isinstance(change, FrontmatterChange):
                sources.update(
                    block.render()
                    for block in (change.before, change.after)
                    if block is not None
                )
            elif isinstance(change, (PhysicalChange, ConsumedDocument, SubtreeChange)):
                total += change.undo_bytes()
        signatures = (link.signature for link in self.dangling_links)
        texts = chain(sources, signatures, self.working_labels)
        return total + sum(len(text.encode("utf-8")) for text in texts)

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

    def referenced_paths(self, phase: ReferencePhase) -> list[VfsPath]:
        """Collect all virtual paths referenced by resolved moves and write-set entries."""
        result: list[VfsPath] = []
        if phase is ReferencePhase.APPLY:
            for move in self.resolved_moves:
                result.extend(move.destination_paths())
        else:
            result.extend(owner for owner, _ in self.exposed_definitions)
        for change in self.write_set:
            match change:
                case TextChange() | SubtreeChange():
                    result.extend(change.referenced_paths(phase))
                case FrontmatterChange():
                    result.append(change.document)
                case ConsumedDocument():
                    result.extend((change.path, change.receiver))
                case Relocation() | PhysicalChange():
                    pass
                case _:
                    assert_never(change)
        return result


class NormalizedInputs:
    """Follow approved mixed inputs through the steps that will run again after undo."""

    def __init__(self, originals: dict[VfsPath, bytes]) -> None:
        self._originals = originals

    @staticmethod
    def _lf(raw: bytes) -> bytes:
        text, fmt = FileTextFormat.decode(raw)
        return fmt.encode(text)

    def digests(
        self, guards: Mapping[VfsPath, FileDigest]
    ) -> dict[VfsPath, FileDigest]:
        """Only change a guard pinned to the original bytes, never a later revision."""
        updated = dict(guards)
        for path in self._originals.keys() & guards.keys():
            raw = self._originals[path]
            if guards[path] == FileDigest.of(raw):
                updated[path] = FileDigest.of(self._lf(raw))
        return updated

    def _file(
        self, item: CreatedFile | RemovedFile, root: VfsPath, source: VfsPath | None
    ) -> CreatedFile | RemovedFile:
        if isinstance(item, RemovedFile):
            if self._originals.pop(item.path, None) == item.raw:
                return replace(item, raw=self._lf(item.raw))
        elif source is not None:
            donor = item.path.rebased(root, onto=source)
            raw = self._originals.get(donor)
            if raw is not None and item.digest == FileDigest.of(raw):
                self._originals[item.path] = raw
                return replace(item, digest=FileDigest.of(self._lf(raw)))
        return item

    def advance(self, effects: ChangeSet, source: VfsPath | None) -> ChangeSet:
        """Carry the changed byte identity across moves, copies and their consumers."""
        changes = list(effects.write_set)
        for i, change in enumerate(changes):
            if isinstance(change, Relocation):
                self._originals = {
                    change.apply(p): raw for p, raw in self._originals.items()
                }
            elif isinstance(change, PhysicalChange):
                files = tuple(
                    self._file(item, change.path, source) for item in change.files
                )
                changes[i] = replace(change, files=files)
            elif (
                isinstance(change, ConsumedDocument)
                and (original := self._originals.pop(change.path, None)) is not None
                and original == change.mixed_bytes
            ):
                changes[i] = replace(change, text=change.logical_text)
        return replace(effects, write_set=tuple(changes))


def _update_physical_creations(restored: set[VfsPath], change: Change) -> set[VfsPath]:
    """Advance the surviving PhysicalChange(RESTORE) set across one write-set change."""
    match change:
        case Relocation():
            return {change.apply(path) for path in restored}
        case PhysicalChange(action=PhysicalAction.RESTORE):
            restored.update(item.path for item in change.files)
        case PhysicalChange():
            restored.difference_update(item.path for item in change.files)
        case ConsumedDocument(action=PhysicalAction.REMOVE):
            restored.discard(change.path)
        case _:
            pass
    return restored


def surviving_restored_files(effects: Iterable[ChangeSet]) -> frozenset[VfsPath]:
    """Project surviving PhysicalChange(RESTORE) files through later moves and removals."""
    restored: set[VfsPath] = set()
    for effect in effects:
        for change in effect.write_set:
            restored = _update_physical_creations(restored, change)
    return frozenset(restored)
