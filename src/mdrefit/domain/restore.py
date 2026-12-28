"""Bind restoration gaps and reverse section placements."""

from dataclasses import dataclass

from ..errors import ConflictError, Reason
from .changes import GapEvidence, PlacedSection, SubtreeChange
from .documents import Owner, Section
from .draft import VfsDraft
from .paths import VfsPath

__all__ = [
    "BoundGap",
    "bind_restore_gap",
    "resolve_owned",
    "restore",
    "restore_at",
    "reverse_subtree",
]


@dataclass(frozen=True, slots=True)
class BoundGap:
    """Hold resolved sibling nodes bounding a restoration gap within one parent."""

    parent: Owner
    left: Section | None
    right: Section | None

    def index(self) -> int:
        """Compute the gap's insertion slot, failing if either neighbor moved or was split apart."""
        children = self.parent.children
        try:
            left = 0 if self.left is None else children.index(self.left) + 1
            right = len(children) if self.right is None else children.index(self.right)
        except ValueError as exc:
            raise ConflictError(Reason.MODIFIED, "Original gap neighbor moved") from exc
        if left != right:
            raise ConflictError(Reason.OCCUPIED, "Original insertion gap occupied")
        return left


def resolve_owned(draft: VfsDraft, placed: PlacedSection) -> Section:
    """Resolve a section whose rendered source and subtree checks match snapshot."""
    node = draft.resolve_owner(placed.path)
    if not isinstance(node, Section) or node.render() != placed.source:
        raise ConflictError(Reason.MODIFIED, "Owned subtree changed")
    node.check_subtree()
    return node


def bind_restore_gap(draft: VfsDraft, gap: GapEvidence) -> BoundGap:
    """Resolve a gap's parent and optional boundary siblings against the current draft."""
    parent = draft.resolve_owner(gap.parent)
    children = parent.children
    return BoundGap(
        parent,
        children.select(gap.left) if gap.left is not None else None,
        children.select(gap.right) if gap.right is not None else None,
    )


def restore_at(
    parent: Owner,
    index: int,
    before: PlacedSection,
    node: Section | None,
) -> None:
    """Insert a parsed or rehydrated section at the given slot, preserving node identity."""
    restored = Section.parse(before.source)
    if node is None:
        node = restored
    else:
        for existing, replacement in zip(node.walk(), restored.walk(), strict=True):
            existing.heading = replacement.heading
            existing.body = replacement.body
            existing.in_list = replacement.in_list
    parent.children.insert(index, node)


def restore(
    draft: VfsDraft, gap: GapEvidence, before: PlacedSection, node: Section | None
) -> None:
    """Bind a gap strictly and restore a section into that verified position."""
    bound = bind_restore_gap(draft, gap)
    restore_at(bound.parent, bound.index(), before, node)


def reverse_subtree(
    draft: VfsDraft,
    change: SubtreeChange,
    node: Section | None,
    *,
    created_receivers: frozenset[VfsPath],
    retired_sections: set[Section],
) -> None:
    """Detach a placed section or created document, drop emptied receivers, and restore prior state."""
    if node is not None and isinstance(change.after, PlacedSection):
        moved_to = draft.physical_file(change.after.path)
        draft.documents[moved_to].parent(node).children.remove(node)
        if moved_to in created_receivers and not draft.documents[moved_to].render():
            draft.remove_physical_file(moved_to)
    if isinstance(change.before, PlacedSection):
        restore(draft, change.restore_gap or change.before.gap, change.before, node)
    elif node is not None:
        retired_sections.update(node.walk())
