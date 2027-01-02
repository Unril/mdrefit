"""Bind restoration gaps, check structural undo order, and reverse section placements."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from ..common import EditId
from ..errors import ConflictError, Reason
from .changes import (
    Change,
    ChangeSet,
    ConsumedDocument,
    GapEvidence,
    PhysicalChange,
    PlacedSection,
    Relocation,
    SubtreeChange,
    TextChange,
)
from .documents import Fragment, Owner, Section, Sections
from .draft import VfsDraft
from .paths import VfsPath, VfsPathPart

__all__ = [
    "CommittedUndoEntry",
    "StructuralFootprint",
    "find_blocking_commit",
    "resolve_owned",
    "reverse_subtree",
    "structural_footprint",
    "verify_undo_order",
]


@dataclass(frozen=True, slots=True, kw_only=True)
class CommittedUndoEntry:
    """Committed edit identity, per-step effects, and created receivers for undo-order checks."""

    edit_id: EditId
    effects: tuple[ChangeSet, ...]
    created_receivers: tuple[VfsPath, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class StructuralFootprint:
    """Occurrence-stripped structural and container paths touched by an edit."""

    parents: frozenset[VfsPath]
    mutated_parents: frozenset[VfsPath]
    placed: frozenset[VfsPath]
    containers: frozenset[VfsPath]

    @property
    def is_empty(self) -> bool:
        """Return True when the edit makes no structural or container changes."""
        return not (
            self.parents or self.mutated_parents or self.placed or self.containers
        )


def _strip_occurrences(path: VfsPath) -> VfsPath:
    """Drop heading occurrence indexes for conservative structural dependency checks."""
    if not path.has_occurrence:
        return path
    return VfsPath(
        tuple(
            VfsPathPart(part.name) if part.occurrence is not None else part
            for part in path.parts
        )
    )


def _gap_parent(endpoint: PlacedSection | GapEvidence) -> VfsPath:
    return (
        endpoint.gap.parent if isinstance(endpoint, PlacedSection) else endpoint.parent
    )


def _record_subtree_footprint(
    change: SubtreeChange,
    *,
    parents: set[VfsPath],
    mutated_parents: set[VfsPath],
    placed: set[VfsPath],
    containers: set[VfsPath],
) -> None:
    is_mut = isinstance(change.before, PlacedSection)
    for endpoint in (change.before, change.after):
        parent = _strip_occurrences(_gap_parent(endpoint))
        parents.add(parent)
        if is_mut:
            mutated_parents.add(parent)
        if isinstance(endpoint, PlacedSection):
            path = _strip_occurrences(endpoint.path)
            placed.add(path)
            if is_mut:
                containers.add(path)
    if change.restore_gap is not None:
        restore_parent = _strip_occurrences(change.restore_gap.parent)
        parents.add(restore_parent)
        if is_mut:
            mutated_parents.add(restore_parent)


def _record_change_footprint(
    change: Change,
    *,
    parents: set[VfsPath],
    mutated_parents: set[VfsPath],
    placed: set[VfsPath],
    containers: set[VfsPath],
) -> None:
    match change:
        case SubtreeChange():
            _record_subtree_footprint(
                change,
                parents=parents,
                mutated_parents=mutated_parents,
                placed=placed,
                containers=containers,
            )
        case Relocation():
            containers.add(_strip_occurrences(change.source))
            containers.add(_strip_occurrences(change.destination))
        case PhysicalChange():
            containers.update(_strip_occurrences(p) for p in change.paths())
        case ConsumedDocument():
            containers.add(_strip_occurrences(change.path))
            containers.add(_strip_occurrences(change.receiver))
        case TextChange() if change.fragment in (Fragment.HEADING, Fragment.DOCUMENT):
            containers.add(_strip_occurrences(change.owner))
            containers.add(_strip_occurrences(change.final_owner))
            if change.retry_owner is not None:
                containers.add(_strip_occurrences(change.retry_owner))
        case _:
            return


def structural_footprint(
    effects: Sequence[ChangeSet],
    *,
    created_receivers: Iterable[VfsPath] = (),
) -> StructuralFootprint:
    """Collect occurrence-stripped structural and container paths across all steps."""
    parents: set[VfsPath] = set()
    mutated_parents: set[VfsPath] = set()
    placed: set[VfsPath] = set()
    containers: set[VfsPath] = {_strip_occurrences(path) for path in created_receivers}
    for effect in effects:
        for change in effect.write_set:
            _record_change_footprint(
                change,
                parents=parents,
                mutated_parents=mutated_parents,
                placed=placed,
                containers=containers,
            )
    return StructuralFootprint(
        parents=frozenset(parents),
        mutated_parents=frozenset(mutated_parents),
        placed=frozenset(placed),
        containers=frozenset(containers),
    )


def _overlaps(a: VfsPath, b: VfsPath) -> bool:
    return a.has_prefix(b) or b.has_prefix(a)


def _parent_hits(
    target: StructuralFootprint,
    other: StructuralFootprint,
) -> set[VfsPath]:
    hits = {c for p in target.parents for c in other.containers if p.has_prefix(c)}
    hits.update(s for p in target.parents for s in other.placed if p.has_prefix(s))
    return hits


def _placed_hits(
    target: StructuralFootprint,
    other: StructuralFootprint,
    other_mutations: frozenset[VfsPath],
) -> set[VfsPath]:
    other_structural = other.parents | other.placed
    hits = {q for s in target.placed for q in other_mutations if _overlaps(s, q)}
    hits.update(q for s in target.placed for q in other_structural if q.has_prefix(s))
    return hits


def _container_hits(
    target: StructuralFootprint,
    other: StructuralFootprint,
    other_mutations: frozenset[VfsPath],
) -> set[VfsPath]:
    other_structural = other.parents | other.placed
    hits = {q for c in target.containers for q in other_mutations if _overlaps(c, q)}
    hits.update(
        q for c in target.containers for q in other_structural if q.has_prefix(c)
    )
    return hits


def _blocking_path(
    target: StructuralFootprint, other: StructuralFootprint
) -> VfsPath | None:
    """Return the deterministic affected path in `other` blocking `target`, if any."""
    if shared := target.parents & other.mutated_parents:
        return min(shared, key=str)
    other_mutations = other.mutated_parents | other.containers
    if hits := _parent_hits(target, other) | _placed_hits(
        target, other, other_mutations
    ):
        return min(hits, key=str)
    if not target.containers:
        return None
    if container_hits := _container_hits(target, other, other_mutations):
        return min(container_hits, key=str)
    return None


def find_blocking_commit(
    target: StructuralFootprint, later: Sequence[CommittedUndoEntry]
) -> tuple[EditId, VfsPath] | None:
    """Find the newest later committed edit that conflicts structurally with `target`."""
    if target.is_empty:
        return None
    for entry in reversed(later):
        other = structural_footprint(
            entry.effects, created_receivers=entry.created_receivers
        )
        if other.is_empty:
            continue
        if (affected := _blocking_path(target, other)) is not None:
            return entry.edit_id, affected
    return None


def verify_undo_order(
    target_effects: Sequence[ChangeSet],
    later: Sequence[CommittedUndoEntry] | None,
    *,
    target_created_receivers: Iterable[VfsPath] = (),
) -> None:
    """Reject out-of-order structural undo when later history is missing or conflicts."""
    footprint = structural_footprint(
        target_effects, created_receivers=target_created_receivers
    )
    if footprint.is_empty:
        return
    if later is None:
        raise ConflictError(
            Reason.MODIFIED,
            "Cannot verify structural undo without later committed history.",
        )
    if (blocker := find_blocking_commit(footprint, later)) is not None:
        blocker_id, affected = blocker
        raise ConflictError(
            Reason.MODIFIED,
            f"Later edit {blocker_id} changed {affected}. Undo {blocker_id} first, then retry.",
        )


def _check_indexed_neighbor(
    children: Sections,
    node_index: int,
    part: VfsPathPart,
    parent_path: VfsPath,
    *,
    expect_left: bool,
) -> None:
    neighbor = children.find(part)
    if neighbor is None:
        return
    idx = children.index(neighbor)
    if idx >= node_index if expect_left else idx <= node_index:
        raise ConflictError(
            Reason.MODIFIED,
            f"Owned subtree moved relative to {part} in {parent_path}",
        )


def _check_unindexed_neighbor(
    children: Sections,
    node_index: int,
    part: VfsPathPart,
    parent_path: VfsPath,
    *,
    expect_left: bool,
) -> None:
    matches = part.matching_indices(child.heading_key for child in children)
    if not matches:
        return
    on_expected = sum(
        idx < node_index if expect_left else idx > node_index for idx in matches
    )
    if on_expected == len(matches):
        return
    if on_expected == 0:
        raise ConflictError(
            Reason.MODIFIED,
            f"Owned subtree moved relative to {part} in {parent_path}",
        )
    raise ConflictError(
        Reason.AMBIGUOUS,
        f"Repeated neighbor {part} straddles owned subtree in {parent_path}",
    )


def _check_neighbor_side(
    children: Sections,
    node_index: int,
    part: VfsPathPart,
    parent_path: VfsPath,
    *,
    expect_left: bool,
) -> None:
    """Verify that a recorded sibling neighbor stays on its expected side of `node_index`."""
    if part.occurrence is not None:
        _check_indexed_neighbor(
            children, node_index, part, parent_path, expect_left=expect_left
        )
    else:
        _check_unindexed_neighbor(
            children, node_index, part, parent_path, expect_left=expect_left
        )


def _verify_placed_order(parent: Owner, node: Section, gap: GapEvidence) -> None:
    """Reject out-of-order rewrites that moved a recorded neighbor across `node`."""
    children = parent.children
    node_index = children.index(node)
    if gap.left is not None:
        _check_neighbor_side(
            children, node_index, gap.left, gap.parent, expect_left=True
        )
    if gap.right is not None:
        _check_neighbor_side(
            children, node_index, gap.right, gap.parent, expect_left=False
        )


def resolve_owned(draft: VfsDraft, placed: PlacedSection) -> Section:
    """Resolve a section whose rendered source, subtree checks, and sibling order match."""
    bound = draft.bindings.bind_owner(placed.path)
    node = bound.owner
    if not isinstance(node, Section) or node.render() != placed.source:
        raise ConflictError(Reason.MODIFIED, "Owned subtree changed")
    node.check_subtree()
    assert bound.parent is not None
    _verify_placed_order(bound.parent, node, placed.gap)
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
