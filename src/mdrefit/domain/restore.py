"""Bind restoration gaps and reverse section placements."""

from ..errors import ConflictError, Reason
from .changes import GapEvidence, PlacedSection, SubtreeChange
from .documents import Section
from .draft import VfsDraft
from .paths import VfsPath

__all__ = [
    "resolve_owned",
    "reverse_subtree",
]


def resolve_owned(draft: VfsDraft, placed: PlacedSection) -> Section:
    """Resolve a section whose rendered source and subtree checks match snapshot."""
    node = draft.bindings.resolve_owner(placed.path)
    if not isinstance(node, Section) or node.render() != placed.source:
        raise ConflictError(Reason.MODIFIED, "Owned subtree changed")
    node.check_subtree()
    return node


def _restore(
    draft: VfsDraft, gap: GapEvidence, before: PlacedSection, node: Section | None
) -> Section:
    """Restore the section between its original neighbors, preserving node identity."""
    parent = draft.bindings.resolve_owner(gap.parent)
    children = parent.children
    left = children.select(gap.left) if gap.left is not None else None
    right = children.select(gap.right) if gap.right is not None else None
    index = 0 if left is None else children.index(left) + 1
    end = len(children) if right is None else children.index(right)
    if index != end:
        raise ConflictError(
            Reason.OCCUPIED, f"Original insertion gap occupied in {gap.parent}"
        )

    restored = Section.parse(before.source)
    if node is None:
        node = restored
    else:
        for existing, replacement in zip(node.walk(), restored.walk(), strict=True):
            existing.heading = replacement.heading
            existing.body = replacement.body
            existing.in_list = replacement.in_list
    children.insert(index, node)
    return node


def reverse_subtree(
    draft: VfsDraft,
    change: SubtreeChange,
    node: Section | None,
    *,
    created_receivers: frozenset[VfsPath],
    retired_sections: set[Section],
) -> Section | None:
    """Reverse placement and return the new node when undoing a section removal."""
    if node is not None and isinstance(change.after, PlacedSection):
        moved_to = draft.bindings.physical_file(change.after.path)
        draft.documents[moved_to].parent(node).children.remove(node)
        if moved_to in created_receivers and not draft.documents[moved_to].render():
            draft.remove_physical_file(moved_to)
            draft.namespace.cancel_removed_move(moved_to)
    if isinstance(change.before, PlacedSection):
        restored = _restore(
            draft, change.restore_gap or change.before.gap, change.before, node
        )
        if node is None:
            return restored
    elif node is not None:
        retired_sections.update(node.walk())
    return None
