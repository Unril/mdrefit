"""Inverse staging and restoration for committed changes."""

from collections.abc import Iterable, Iterator

from ..errors import ConflictError, Reason
from .changes import (
    Change,
    ChangeSet,
    ConsumedDocument,
    DerivedKind,
    FrontmatterChange,
    PhysicalAction,
    PhysicalChange,
    PlacedSection,
    Relocation,
    SubtreeChange,
    TextChange,
    TextSlice,
    UndoScope,
    reverse_endpoints,
)
from .documents import (
    Document,
    Fragment,
    Section,
    TextSplice,
)
from .draft import VfsDraft
from .edits import CharOffset
from .intents import (
    Operation,
    Update,
    UpdateScope,
)
from .link_checks import (
    verify_anchor_slugs,
    verify_link_destinations,
)
from .matching import resolve_inverse
from .paths import VfsPath
from .references import (
    ReferenceIndex,
    RepairPlan,
)
from .restore import (
    resolve_owned,
    reverse_subtree,
)
from .updates import count_update
from .verification import verify_created_entry
from .virtual_overlay import ALL_ENTRIES
from .workspace import VfsEntryKind

__all__ = [
    "reverse_frontmatter",
    "stage_inverse",
    "target_counts",
]


def target_counts(
    draft: VfsDraft, operations: tuple[Operation, ...]
) -> dict[VfsPath, int]:
    """Snapshot total match counts per target path for trackable scoped Update operations."""
    counts: dict[VfsPath, int] = {}
    for op in operations:
        if isinstance(op, Update) and op.is_trackable and op.old:
            counts[op.target] = counts.get(op.target, 0) + count_update(draft, op)
    return counts


def _reverse_prose(draft: VfsDraft, changes: list[TextChange]) -> None:
    """Check all bodies in a prose operation before changing any of them."""
    first = changes[0]
    doc = draft.resolve_owner(draft.physical_file(first.final_owner))
    assert isinstance(doc, Document)
    before = doc.prose_exclusions()
    splices: list[TextSplice] = []
    for change in changes:
        owner = draft.resolve_owner(change.final_owner)
        fragment = change.fragment
        text = draft.fragment_text(owner, fragment)
        edits, _ = resolve_inverse(change, text, before.get((owner, fragment), ()))
        splices.append(TextSplice(owner, fragment, edits))
    draft.splice_prose(doc, splices, before, context=first.context)


def _reverse_splice(draft: VfsDraft, change: TextChange) -> None:
    """Replay a sequential splice at its own revision boundary."""
    owner = draft.resolve_owner(change.final_owner)
    if (
        change.derived_kind == DerivedKind.SEPARATOR
        and change.fragment == Fragment.FRONTMATTER
        and isinstance(owner, Document)
        and owner.markdown()
    ):
        return
    edits, links = resolve_inverse(change, draft.fragment_text(owner, change.fragment))
    if links:
        verify_link_destinations(draft.reference_documents(), links)
    draft.splice(
        change.final_owner,
        change.fragment,
        edits,
        owner=owner,
        replay_mode=change.replay_mode,
        scope=change.scope,
        context=change.context,
        derived_kind=change.derived_kind,
        allow_level_change=change.fragment == Fragment.HEADING,
    )


def _check_receiver_cleanup(
    draft: VfsDraft,
    index: ReferenceIndex,
    absent_paths: Iterable[VfsPath],
    *,
    retired_sections: set[Section],
    repair_links: bool,
) -> None:
    """Mark emptied absent directories removed, warn on dangling links, and reject unreviewed repairs."""
    draft.cleanup_empty_removed_dirs(absent_paths)
    plan = RepairPlan(
        documents=draft.reference_documents(),
        splices=draft.step.splices,
        retired_sections=tuple(retired_sections),
        inverse=True,
    )
    repairs = index.evaluate(draft.resolve_physical, plan, repair_links=repair_links)
    if repairs.edits:
        raise ConflictError(Reason.MODIFIED, "Undo requires unreviewed link repairs")
    draft.step.warnings.extend(repairs.warnings)
    repairs.verify(plan.documents)


def _remove_created_directories(
    draft: VfsDraft, directories: tuple[VfsPath, ...]
) -> None:
    """Verify created directories still exist and are empty bottom-up, then remove on undo."""
    for directory in reversed(directories):
        verify_created_entry(draft, directory, VfsEntryKind.DIRECTORY)
        if draft.view.list_physical(directory, ALL_ENTRIES):
            raise ConflictError(
                Reason.MODIFIED, f"Created directory changed: {directory}"
            )
        draft.remove_physical_directory(directory)


def _reverse_physical_change(draft: VfsDraft, change: PhysicalChange) -> None:
    """Verify vacancy and restore removed entries, or remove verified created entries."""
    if change.action is PhysicalAction.RESTORE:
        for removed in change.files:
            draft.remove_physical_file(draft.physical_file(removed.path))
        if change.is_directory:
            _remove_created_directories(draft, change.directories)
        draft.step.record_change(reverse_endpoints(change))
        return
    for path in change.paths():
        draft.namespace.verify_vacant_file(path)
    for directory in change.directories:
        draft.restore_physical_directory(directory)
    for removed in change.files:
        draft.restore_physical_file(removed.path, removed.raw)
    draft.step.record_change(reverse_endpoints(change))


def _reverse_consumed(draft: VfsDraft, change: ConsumedDocument) -> None:
    """Restore a consumed donor only at a vacant address."""
    if change.action is PhysicalAction.REMOVE:
        draft.namespace.verify_vacant_file(change.path)
        draft.create_document(change.path, change.text)
    else:
        if draft.read_text(change.path) != change.text:
            raise ConflictError(
                Reason.MODIFIED, f"Restored donor changed: {change.path}"
            )
        draft.remove_physical_file(change.path)
    draft.step.record_change(reverse_endpoints(change))


def reverse_frontmatter(draft: VfsDraft, change: FrontmatterChange) -> None:
    """Revert reviewed keys while preserving independent changes in the receiver."""
    doc = draft.resolve_owner(change.document)
    assert isinstance(doc, Document)
    inverse = reverse_endpoints(change)
    assert isinstance(inverse, FrontmatterChange)
    doc.frontmatter = inverse.apply(doc.frontmatter)
    draft.step.record_change(inverse)


def _inverse_order(changes: tuple[Change, ...]) -> Iterator[Change | list[TextChange]]:
    """Keep contiguous prose changes together across fragment boundaries."""
    prose: list[TextChange] = []
    for change in reversed(changes):
        if isinstance(change, TextChange) and change.scope == UpdateScope.PROSE:
            prose.append(change)
            continue
        if prose:
            yield prose
            prose = []
        yield change
    if prose:
        yield prose


def _reverse_changes(
    draft: VfsDraft,
    changes: tuple[Change, ...],
    *,
    created_receivers: frozenset[VfsPath],
) -> set[Section]:
    """Bind all final images before reversing nested donor placements in order."""
    owned = {
        change: resolve_owned(draft, change.after)
        for change in changes
        if isinstance(change, SubtreeChange) and isinstance(change.after, PlacedSection)
    }
    retired: set[Section] = set()
    for change in _inverse_order(changes):
        if isinstance(change, list):
            _reverse_prose(draft, change)
        elif isinstance(change, TextChange):
            _reverse_splice(draft, change)
        elif isinstance(change, PhysicalChange):
            _reverse_physical_change(draft, change)
        elif isinstance(change, ConsumedDocument):
            _reverse_consumed(draft, change)
        elif isinstance(change, FrontmatterChange):
            reverse_frontmatter(draft, change)
        elif isinstance(change, SubtreeChange):
            reverse_subtree(
                draft,
                change,
                owned.get(change),
                created_receivers=created_receivers,
                retired_sections=retired,
            )
            draft.step.record_change(reverse_endpoints(change))
    return retired


def _reverse_relocation(
    draft: VfsDraft,
    move: Relocation,
    effects: ChangeSet,
    cleanup_dirs: tuple[VfsPath, ...],
    *,
    repair_links: bool,
) -> None:
    """Bind the whole postimage before reversing any linked heading or moving its file."""
    if not repair_links and not cleanup_dirs:
        draft.relocate(move.destination, move.source)
        return
    # Repairs inside a newly ignored directory still belong to this move.
    repaired = draft.resolve_operand_files(effects.referenced_paths(inverse=True))
    documents = draft.load_documents((move.destination, *repaired), discover_links=True)
    index = ReferenceIndex(draft.resolve_physical, documents)
    splices: list[TextSplice] = []
    links: list[tuple[TextSlice, CharOffset]] = []
    for change in effects.text_changes():
        owner = draft.resolve_owner(change.retry_owner or change.final_owner)
        text = draft.fragment_text(owner, change.fragment)
        edits, endpoints = resolve_inverse(change, text, retry=True)
        splices.append(TextSplice(owner, change.fragment, edits))
        links.extend(endpoints)
    if splices:
        verify_link_destinations(documents, links)
        draft.splice_links(splices, derived_kind=DerivedKind.LINK_REPAIR)
    plan = RepairPlan.relocated(
        draft.reference_documents(),
        {move.destination: move.source},
        splices=draft.step.splices,
        inverse=True,
    )
    draft.relocate(move.destination, move.source)
    draft.mark_empty_created_dirs_removed(cleanup_dirs)
    warnings = (
        index.check_relocation_undo(draft.resolve_physical, plan, effects.prior_links)
        if repair_links
        else index.evaluate(draft.resolve_physical, plan, repair_links=False).warnings
    )
    draft.step.warnings.extend(warnings)


def stage_inverse(
    draft: VfsDraft,
    effects: ChangeSet,
    *,
    created_receivers: frozenset[VfsPath],
    scope: UndoScope,
    repair_links: bool = True,
    include_ignored_glob: str | None = None,
) -> VfsDraft:
    """Build and verify a draft reversing effects against a shared draft, rejecting drift or unreviewed repairs."""
    draft.begin_step(include_ignored_glob=include_ignored_glob)
    for change in effects.write_set:
        if isinstance(change, Relocation):
            _reverse_relocation(
                draft, change, effects, scope.cleanup_dirs, repair_links=repair_links
            )
            return draft
    operands = draft.resolve_operand_files(effects.referenced_paths(inverse=True))
    discover = bool(effects.anchor_changes) or any(
        isinstance(change, (SubtreeChange, ConsumedDocument))
        or (
            isinstance(change, PhysicalChange)
            and change.action is PhysicalAction.RESTORE
        )
        or (
            isinstance(change, TextChange)
            and (change.fragment == Fragment.HEADING or change.scope == UpdateScope.ALL)
        )
        for change in effects.write_set
    )
    index = ReferenceIndex(
        draft.resolve_physical, draft.load_documents(operands, discover_links=discover)
    )
    verify_anchor_slugs(
        draft.reference_documents(),
        {change.after.path: change.after.slug for change in effects.anchor_changes},
    )
    verify_anchor_slugs(
        draft.reference_documents(),
        {
            anchor.after.path: anchor.after.slug
            for item in effects.write_set
            if isinstance(item, ConsumedDocument)
            for anchor in item.merged_anchors
        },
    )
    retired_sections = _reverse_changes(
        draft,
        effects.write_set,
        created_receivers=created_receivers,
    )
    verify_anchor_slugs(
        draft.reference_documents(),
        {change.before.path: change.before.slug for change in effects.anchor_changes},
    )
    if not discover and index.has_anchor_changes(draft.reference_documents()):
        raise ConflictError(
            Reason.MODIFIED, "Undo would change unreviewed heading anchors"
        )
    _check_receiver_cleanup(
        draft,
        index,
        scope.absent_paths,
        retired_sections=retired_sections,
        repair_links=repair_links,
    )
    return draft
