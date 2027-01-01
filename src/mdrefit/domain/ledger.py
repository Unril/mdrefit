"""Record one step's evidence and bind deferred placements against its final tree."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import NamedTuple

from .changes import (
    AnchorChange,
    Change,
    ChangeSet,
    ConsumedDocument,
    GapEvidence,
    PlacedSection,
    Relocation,
    SubtreeChange,
    TextChange,
)
from .documents import (
    Document,
    Fragment,
    Owner,
    Section,
    TextSplice,
    collect_addresses,
)
from .edits import Edits
from .intents import ResolvedMove
from .paths import VfsPath

__all__ = ["StepChanges"]


@dataclass(slots=True)
class _ChangeSlot:
    """Keep a stable handle to one staged change without list-index fragility."""

    change: Change
    text_owner: Owner | None = None

    def finalized(self, addresses: Mapping[Owner, VfsPath]) -> Change:
        """Undo uses the splice-time address. Retry sees the final sibling numbering."""
        if self.text_owner is not None and isinstance(self.change, TextChange):
            path = addresses.get(self.text_owner)
            if path is not None and path != self.change.final_owner:
                return replace(self.change, retry_owner=path)
        return self.change


class _Placement(NamedTuple):
    """Reserve ledger order while later donor prose and repairs can still change the section."""

    receiver: VfsPath
    parent: Owner
    section: Section
    before: PlacedSection | GapEvidence
    restore_gap: GapEvidence | None
    donor: Owner | None

    def finalized(self, addresses: Mapping[Owner, VfsPath]) -> SubtreeChange:
        return SubtreeChange(
            before=self.before,
            after=PlacedSection.capture(self.parent, self.section, addresses),
            restore_gap=self.restore_gap,
            final_donor=addresses[self.donor] if self.donor is not None else None,
        )


class StepChanges:
    """Accumulate the evidence for one attempt at a single step."""

    def __init__(self) -> None:
        self._slots: list[_ChangeSlot | _Placement] = []
        self._placed: set[Section] = set()
        self._moves: list[ResolvedMove] = []
        self.relocation_inventories: dict[VfsPath, tuple[VfsPath, ...]] = {}
        self.splices: list[TextSplice] = []
        self.warnings: list[str] = []
        self.replacements: int | None = None

    def record_change(self, change: Change, *, text_owner: Owner | None = None) -> None:
        """Preserve step order even for evidence completed after repair."""
        self._slots.append(_ChangeSlot(change, text_owner))

    def complete_merges(
        self, anchors: Mapping[VfsPath, tuple[AnchorChange, ...]]
    ) -> None:
        """Attach repaired anchors to each consumed document in its original slot."""
        for slot in self._slots:
            if isinstance(slot, _ChangeSlot) and isinstance(
                slot.change, ConsumedDocument
            ):
                slot.change = replace(
                    slot.change, merged_anchors=anchors[slot.change.path]
                )

    def record_placement(
        self,
        receiver: VfsPath,
        parent: Owner,
        section: Section,
        before: PlacedSection | GapEvidence,
        restore_gap: GapEvidence | None,
        donor: Owner | None,
    ) -> None:
        self._slots.append(
            _Placement(receiver, parent, section, before, restore_gap, donor)
        )
        self._placed.update(section.walk())

    def owns_section(self, owner: Owner) -> bool:
        """A placement already captures later edits to its entire subtree."""
        return owner in self._placed

    def record_replacements(self, count: int) -> None:
        self.replacements = (self.replacements or 0) + count

    def record_move(self, move: ResolvedMove) -> None:
        self._moves.append(move)

    def record_splice(self, owner: Owner, fragment: Fragment, edits: Edits) -> None:
        self.splices.append(TextSplice(owner, fragment, edits))

    def warn(self, message: str) -> None:
        self.warnings.append(message)

    def active_relocations(self) -> tuple[Relocation, ...]:
        return tuple(
            slot.change
            for slot in self._slots
            if isinstance(slot, _ChangeSlot) and isinstance(slot.change, Relocation)
        )

    def finalize(self, documents: Mapping[VfsPath, Document]) -> ChangeSet:
        """Bind placements and retry paths against the same final tree."""
        affected: set[VfsPath] = set()
        for slot in self._slots:
            if isinstance(slot, _Placement):
                affected.add(slot.receiver)
                if slot.restore_gap is not None:
                    affected.add(slot.restore_gap.parent)
            elif slot.text_owner is not None and isinstance(slot.change, TextChange):
                affected.add(slot.change.final_owner)
        addresses: dict[Owner, VfsPath] = {}
        if affected:
            known = frozenset(documents)
            files = {path.owning_file(known) for path in affected}
            addresses = collect_addresses(
                {path: documents[path] for path in files if path in documents}
            )
        return ChangeSet(
            write_set=tuple(slot.finalized(addresses) for slot in self._slots),
            warnings=tuple(dict.fromkeys(self.warnings)),
            resolved_moves=tuple(self._moves),
            replacements=self.replacements,
        )
