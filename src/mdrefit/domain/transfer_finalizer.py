"""Track staged placements, donor tails, extraction runs, and separators."""

from collections.abc import Iterable, Mapping
from dataclasses import replace
from itertools import groupby

from .changes import (
    AnchorTarget,
    ConsumedDocument,
    DerivedKind,
    GapEvidence,
    PlacedSection,
    ReplayMode,
    SubtreeChange,
    TextChange,
)
from .documents import Fragment, Owner, Section
from .edits import CharOffset, Edit
from .paths import VfsPath
from .restore import separate_section, verify_separator_postimage
from .vfs import ChangeSlot, VfsDraft

__all__ = [
    "TransferFinalizer",
]


class TransferFinalizer:
    """Track placed subtrees, donor cleanups, extraction runs and separator finalization."""

    def __init__(self, draft: VfsDraft) -> None:
        """Initialize empty placement, donor, extraction and separator tracking registries."""
        self._draft = draft
        self._placed: list[tuple[ChangeSlot, Section]] = []
        self._move_donors: dict[Section, Owner] = {}
        self._move_separators: list[tuple[ChangeSlot, Owner, int]] = []
        self._donor_order: dict[Owner, tuple[Section, ...]] = {}
        self._donor_tails: dict[Owner, tuple[VfsPath, Section, Fragment]] = {}
        self._extractions: dict[Section, ChangeSlot] = {}

    def register_placed(self, slot: ChangeSlot, node: Section) -> None:
        """Record a staged subtree slot locally and in the draft's live placement registry."""
        self._placed.append((slot, node))
        self._draft.register_placed(slot, node)

    def record_move_donor(self, node: Section, old_parent: Owner) -> None:
        """Associate a moved section with its original donor parent for finalization."""
        self._move_donors[node] = old_parent

    def record_extraction(self, node: Section, slot: ChangeSlot) -> None:
        """Record a section's extraction or removal slot for shared-gap run grouping."""
        self._extractions[node] = slot

    def record_extraction_if_ordered(
        self, parent: Owner, node: Section, slot: ChangeSlot
    ) -> None:
        """Record a removed section's slot when its parent participates in grouped order tracking."""
        if parent in self._donor_order:
            self._extractions[node] = slot

    def register_separators(
        self, separated: tuple[tuple[ChangeSlot, ...], Owner] | None
    ) -> None:
        """Track derived separator slots so final post-mutation owner addresses propagate."""
        if separated is None:
            return
        sep_slots, sep_owner = separated
        first_splice = len(self._draft.splices)
        self._move_separators.extend(
            (sep_slot, sep_owner, first_splice) for sep_slot in sep_slots
        )

    def record_donor_tail(
        self, parent: Owner, file: VfsPath, owner: Section, fragment: Fragment
    ) -> None:
        """Track a donor tail fragment whose excess trailing newlines may need trimming."""
        self._donor_tails[parent] = (file, owner, fragment)

    def place_transfer(
        self,
        parent: Owner,
        index: int,
        node: Section,
        before: PlacedSection | GapEvidence | None = None,
        *,
        consumed: ConsumedDocument | None = None,
        restore_gap: GapEvidence | None = None,
        blank_before: bool = False,
        leading: str = "",
    ) -> ChangeSlot:
        """Separate, insert and register a moved or merged section with its undo origin."""
        separated = separate_section(
            self._draft, parent, index, node, blank_before=blank_before, leading=leading
        )
        self.register_separators(separated)
        parent.children.insert(
            node,
            before=parent.children[index] if index < len(parent.children) else None,
        )
        origin_before = consumed if consumed is not None else before
        assert origin_before is not None
        change_slot = self._draft.record_change(
            SubtreeChange(
                before=origin_before,
                after=self._draft.placed(node),
                restore_gap=restore_gap,
            )
        )
        self.register_placed(change_slot, node)
        return change_slot

    def trim_donor_tails(self) -> None:
        """Trim excess trailing newlines left on donor tails after cross-file moves."""
        if not self._donor_tails:
            return
        addresses = self._draft.addresses()
        # The cleanup owns the final boundary, including any repaired link on its last line.
        for parent, (file, owner, fragment) in self._donor_tails.items():
            path = addresses.get(owner)
            if (
                path is None
                or self._draft.physical_file(path) != file
                or not parent.children
                or parent.children[-1].tail_fragment() != (owner, fragment)
            ):
                continue
            text = self._draft.text(path, fragment)
            if not text.endswith("\n\n"):
                continue
            doc = self._draft.documents[file]
            if (
                doc.open_fence(doc.insertion_offset(parent, len(parent.children)))
                is not None
            ):
                continue
            end = CharOffset(len(text))
            start = CharOffset(len(text.rstrip("\n")) + 1)
            self._draft.splice(
                path,
                fragment,
                (Edit(start=start, end=end, text=""),),
                replay_mode=ReplayMode.EXACT,
                derived_kind=DerivedKind.SEPARATOR,
            )

    def remember_donor_order(self, donors: Iterable[Section]) -> None:
        """Snapshot each donor parent's initial child order once before multi-section extraction."""
        for node in donors:
            parent = self._draft.parent(node)
            if parent not in self._donor_order:
                self._donor_order[parent] = tuple(parent.children)

    def finalize_extraction_runs(self) -> None:
        """Group contiguous same-owner extractions so undo restores them into one shared gap."""
        for parent, siblings in self._donor_order.items():
            indexed = enumerate(siblings)
            for (extracted, _owners), items in groupby(
                indexed,
                lambda entry: (entry[1] in self._extractions, entry[1].in_list),
            ):
                if not extracted:
                    continue
                run = tuple(items)
                if len(run) > 1:
                    self._record_extraction_run(parent, siblings, run)

    def _record_extraction_run(
        self,
        parent: Owner,
        siblings: tuple[Section, ...],
        run: tuple[tuple[int, Section], ...],
    ) -> None:
        """Assign shared gap evidence and ranks when surrounding neighbors still bound the run."""
        first, last = run[0][0], run[-1][0]
        left = siblings[first - 1] if first else None
        right = siblings[last + 1] if last + 1 < len(siblings) else None
        children = tuple(parent.children)
        if (left is not None and left not in children) or (
            right is not None and right not in children
        ):
            return  # A mixed group may need its existing per-step inverse.
        index = children.index(left) + 1 if left is not None else 0
        if index != (children.index(right) if right is not None else len(children)):
            return
        first_slot = self._extractions[run[0][1]]
        assert isinstance(first_slot.change, SubtreeChange)
        gap = self._draft.gap(parent, index)
        for _rank, node in run:
            slot = self._extractions[node]
            assert isinstance(slot.change, SubtreeChange)
            slot.change = replace(slot.change, restore_gap=gap)

    def _finalize_placed_slot(
        self,
        slot: ChangeSlot,
        node: Section,
        addresses: Mapping[Owner, VfsPath],
        merged_anchors: Mapping[VfsPath, tuple[AnchorTarget, ...]],
    ) -> None:
        """Refresh a placed change's postimage, final donor address and merged anchors."""
        change = slot.change
        if not isinstance(change, SubtreeChange) or not isinstance(
            change.after, PlacedSection
        ):
            return
        donor = self._move_donors.get(node)
        anchors = (
            merged_anchors.get(change.before.path, ())
            if isinstance(change.before, ConsumedDocument)
            else ()
        )
        slot.change = replace(
            change,
            after=self._draft.placed(node, addresses=addresses),
            final_donor=addresses[donor] if donor is not None else None,
            merged_anchors=anchors,
        )

    def _finalize_separators(self, addresses: Mapping[Owner, VfsPath]) -> None:
        """Recompute non-cancelled derived separator postimages against final draft offsets."""
        for slot, owner, first_splice in self._move_separators:
            if slot.cancelled:
                continue
            change = slot.change
            assert isinstance(change, TextChange)
            final_owner = addresses[owner]
            verify_separator_postimage(
                self._draft, change.after, owner, final_owner, first_splice
            )
            if final_owner != change.after.owner:
                slot.change = replace(change, retry_owner=final_owner)

    def finalize(
        self, merged_anchors: Mapping[VfsPath, tuple[AnchorTarget, ...]]
    ) -> None:
        """Finalize placed subtree postimages and separators."""
        addresses = (
            self._draft.addresses()
            if self._placed or self._move_donors or self._move_separators
            else {}
        )
        for slot, node in self._placed:
            if not slot.cancelled:
                self._finalize_placed_slot(slot, node, addresses, merged_anchors)
        self._finalize_separators(addresses)
