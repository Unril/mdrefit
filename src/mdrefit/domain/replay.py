"""Inverse staging and restoration for committed changes."""

from collections.abc import Iterable, Iterator
from itertools import groupby

from ..errors import ConflictError, Reason
from .changes import (
    Change,
    ChangeSet,
    ConsumedDocument,
    DanglingLink,
    DerivedKind,
    FrontmatterChange,
    PhysicalAction,
    PhysicalChange,
    PlacedSection,
    ReferencePhase,
    Relocation,
    RemovedFile,
    SubtreeChange,
    TextChange,
    TextSlice,
    UndoScope,
)
from .documents import (
    Document,
    Fragment,
    Section,
    TextSplice,
)
from .draft import VfsDraft
from .edits import CharOffset
from .intents import UpdateScope
from .link_checks import (
    link_occurrences,
    verify_anchor_slugs,
    verify_link_destinations,
)
from .matching import resolve_inverse
from .paths import VfsPath
from .references import (
    ReferenceIndex,
    RepairPlan,
    reference_uses,
)
from .restore import (
    resolve_owned,
    reverse_subtree,
)
from .verification import verify_created_entry
from .virtual_overlay import ALL_ENTRIES
from .workspace import VfsEntryKind

__all__ = [
    "stage_inverse",
]


def _reverse_prose(draft: VfsDraft, changes: list[TextChange]) -> None:
    """Check all bodies in a prose operation before changing any of them."""
    first = changes[0]
    doc = draft.bindings.bind_owner(first.final_owner).document
    before = doc.prose_exclusions()
    splices: list[TextSplice] = []
    for change in changes:
        owner = draft.bindings.resolve_owner(change.final_owner)
        fragment = change.fragment
        text = fragment.read(owner)
        edits, _ = resolve_inverse(change, text, before.get((owner, fragment), ()))
        splices.append(TextSplice(owner, fragment, edits))
    draft.splice_prose(doc, splices, before, context=first.context)


def _reverse_splice(draft: VfsDraft, change: TextChange) -> None:
    """Replay a sequential splice at its own revision boundary."""
    owner = draft.bindings.resolve_owner(change.final_owner)
    if (
        change.derived_kind == DerivedKind.SEPARATOR
        and change.fragment == Fragment.FRONTMATTER
        and isinstance(owner, Document)
        and owner.markdown()
    ):
        return
    edits, links = resolve_inverse(change, change.fragment.read(owner))
    if links:
        verify_link_destinations(draft.bindings.reference_documents(), links)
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
    dangling_links: tuple[DanglingLink, ...],
    repair_links: bool,
) -> None:
    """Mark emptied absent directories removed, warn on dangling links, and reject unreviewed repairs."""
    draft.view.cleanup_empty_removed_dirs(absent_paths)
    plan = RepairPlan(
        documents=draft.bindings.reference_documents(),
        splices=draft.step.splices,
        retired_sections=tuple(retired_sections),
        dangling_links=dangling_links,
        inverse=True,
    )
    repairs = index.evaluate(
        draft.bindings.resolve_physical, plan, repair_links=repair_links
    )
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
        draft.namespace.remove_directory(directory)
        draft.namespace.cancel_removed_move(directory)


def _reverse_physical_change(draft: VfsDraft, change: PhysicalChange) -> None:
    """Verify vacancy and restore removed entries, or remove verified created entries."""
    if change.action is PhysicalAction.RESTORE:
        for removed in change.files:
            draft.remove_physical_file(draft.bindings.physical_file(removed.path))
            draft.namespace.cancel_removed_move(removed.path)
        if change.is_directory:
            _remove_created_directories(draft, change.directories)
        draft.step.record_change(change.inverse())
        return
    for path in change.paths():
        draft.namespace.verify_vacant_file(path)
    for directory in change.directories:
        draft.namespace.create_directory(directory)
    for removed in change.files:
        if not isinstance(removed, RemovedFile):
            raise ConflictError(
                Reason.MODIFIED, f"Missing restoration bytes for {removed.path}"
            )
        draft.restore_physical_file(removed.path, removed.raw)
    draft.step.record_change(change.inverse())


def _reverse_consumed(draft: VfsDraft, change: ConsumedDocument) -> None:
    """Restore a consumed donor only at a vacant address."""
    if change.action is PhysicalAction.REMOVE:
        draft.namespace.verify_vacant_file(change.path)
        if (raw := change.mixed_bytes) is not None:
            draft.restore_physical_file(change.path, raw)
            draft.bindings.resolve_owner(change.path)
        else:
            draft.create_document(change.path, change.text)
    else:
        if draft.bindings.read_text(change.path) != change.logical_text:
            raise ConflictError(
                Reason.MODIFIED, f"Restored donor changed: {change.path}"
            )
        draft.remove_physical_file(change.path)
        draft.namespace.cancel_removed_move(change.path)
    draft.step.record_change(change.inverse())


def _reverse_frontmatter(draft: VfsDraft, change: FrontmatterChange) -> None:
    """Revert reviewed keys while preserving independent changes in the receiver."""
    doc = draft.bindings.resolve_owner(change.document)
    assert isinstance(doc, Document)
    inverse = change.inverse()
    doc.frontmatter = inverse.apply(doc.frontmatter)
    draft.step.record_change(inverse)


def _inverse_order(
    draft: VfsDraft, changes: tuple[Change, ...]
) -> Iterator[Change | list[TextChange]]:
    """Keep contiguous prose changes for the same physical file together."""
    for key, group in groupby(
        reversed(changes),
        key=lambda c: (
            (True, draft.bindings.physical_file(c.final_owner))
            if isinstance(c, TextChange) and c.scope == UpdateScope.PROSE
            else (False, None)
        ),
    ):
        if key[0]:
            yield [c for c in group if isinstance(c, TextChange)]
        else:
            yield from group


def _reverse_changes(
    draft: VfsDraft,
    changes: tuple[Change, ...],
    *,
    created_receivers: frozenset[VfsPath],
) -> tuple[set[Section], Section | None]:
    """Bind all final images before reversing nested donor placements in order."""
    owned = {
        change: resolve_owned(draft, change.after)
        for change in changes
        if isinstance(change, SubtreeChange) and isinstance(change.after, PlacedSection)
    }
    retired: set[Section] = set()
    restored = None
    for change in _inverse_order(draft, changes):
        if isinstance(change, list):
            _reverse_prose(draft, change)
        elif isinstance(change, TextChange):
            _reverse_splice(draft, change)
        elif isinstance(change, PhysicalChange):
            _reverse_physical_change(draft, change)
        elif isinstance(change, ConsumedDocument):
            _reverse_consumed(draft, change)
        elif isinstance(change, FrontmatterChange):
            _reverse_frontmatter(draft, change)
        else:
            assert isinstance(change, SubtreeChange)  # Relocations reverse separately.
            section = reverse_subtree(
                draft,
                change,
                owned.get(change),
                created_receivers=created_receivers,
                retired_sections=retired,
            )
            if section is not None:
                restored = section
            draft.step.record_change(change.inverse())
    return retired, restored


def _verify_restored_links(draft: VfsDraft, effects: ChangeSet, root: Section) -> None:
    """Check links in the restored subtree, including definitions elsewhere in its file."""
    removed = effects.removed_section()
    assert removed is not None
    path = draft.bindings.physical_file(removed)
    documents = {path: draft.documents[path]}
    uses = reference_uses(documents)
    owners = set(root.walk())
    labels = {label for owner in owners for label in uses.get(owner, ())}
    targets = {
        occurrence.target
        for occurrence in link_occurrences(documents)
        if occurrence.link.fragment
        and (occurrence.owner in owners or occurrence.link.binding in labels)
    }
    draft.bindings.load_targets(documents, targets)
    index = ReferenceIndex(draft.bindings.resolve_physical, documents)
    index.verify_restored_section(root, removed, uses, effects)


def _reverse_relocation(
    draft: VfsDraft,
    move: Relocation,
    effects: ChangeSet,
    cleanup_dirs: tuple[VfsPath, ...],
    *,
    repair_links: bool,
) -> None:
    """Bind the whole postimage before reversing any linked heading or moving its file."""
    if not repair_links:
        draft.relocate(move.destination, move.source)
        draft.view.mark_empty_created_dirs_removed(cleanup_dirs)
        return
    # Repairs inside a newly ignored directory still belong to this move.
    repaired = draft.bindings.resolve_operand_files(
        effects.referenced_paths(ReferencePhase.UNDO)
    )
    documents = draft.bindings.load_documents(
        (move.destination, *repaired), discover_links=True
    )
    index = ReferenceIndex(draft.bindings.resolve_physical, documents)
    splices: list[TextSplice] = []
    links: list[tuple[TextSlice, CharOffset]] = []
    for change in effects.text_changes():
        owner = draft.bindings.resolve_owner(change.retry_owner or change.final_owner)
        text = change.fragment.read(owner)
        edits, endpoints = resolve_inverse(change, text, retry=True)
        splices.append(TextSplice(owner, change.fragment, edits))
        links.extend(endpoints)
    if splices:
        verify_link_destinations(documents, links)
        draft.splice_links(splices, derived_kind=DerivedKind.LINK_REPAIR)
    plan = RepairPlan.relocated(
        draft.bindings.reference_documents(),
        {move.destination: move.source},
        splices=draft.step.splices,
        inverse=True,
    )
    draft.relocate(move.destination, move.source)
    draft.view.mark_empty_created_dirs_removed(cleanup_dirs)
    draft.step.warnings.extend(
        index.check_relocation_undo(
            draft.bindings.resolve_physical, plan, effects.dangling_links
        )
    )


def _single_relocation(effects: ChangeSet) -> Relocation | None:
    """Return the sole Relocation when this step is a pure relocation, else None."""
    relocations = [c for c in effects.write_set if isinstance(c, Relocation)]
    if not relocations:
        return None
    if len(relocations) != 1 or any(
        isinstance(
            c,
            (SubtreeChange, ConsumedDocument, FrontmatterChange, PhysicalChange),
        )
        for c in effects.write_set
    ):
        raise ConflictError(
            Reason.CONSTRAINT,
            "Expected a single relocation without other structural changes",
        )
    return relocations[0]


def _needs_inverse_discovery(effects: ChangeSet) -> bool:
    """Report whether reversing effects requires scanning workspace backlinks."""
    return bool(effects.anchor_changes) or any(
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


def stage_inverse(
    draft: VfsDraft,
    effects: ChangeSet,
    *,
    created_receivers: frozenset[VfsPath],
    scope: UndoScope,
    repair_links: bool = True,
    include_ignored_glob: str | None = None,
) -> None:
    """Reverse effects onto draft, rejecting drift or unreviewed link repairs."""
    draft.begin_step(include_ignored_glob=include_ignored_glob)
    if (relocation := _single_relocation(effects)) is not None:
        _reverse_relocation(
            draft,
            relocation,
            effects,
            scope.cleanup_dirs,
            repair_links=repair_links,
        )
        return
    operands = draft.bindings.resolve_operand_files(
        effects.referenced_paths(ReferencePhase.UNDO)
    )
    discover = _needs_inverse_discovery(effects)
    index = ReferenceIndex(
        draft.bindings.resolve_physical,
        draft.bindings.load_documents(operands, discover_links=discover),
    )
    verify_anchor_slugs(
        draft.bindings.reference_documents(),
        (change.after for change in effects.anchor_changes),
    )
    verify_anchor_slugs(
        draft.bindings.reference_documents(),
        (
            anchor.after
            for item in effects.write_set
            if isinstance(item, ConsumedDocument)
            for anchor in item.merged_anchors
        ),
    )
    retired_sections, restored = _reverse_changes(
        draft,
        effects.write_set,
        created_receivers=created_receivers,
    )
    if repair_links and restored is not None:
        _verify_restored_links(draft, effects, restored)
    verify_anchor_slugs(
        draft.bindings.reference_documents(),
        (change.before for change in effects.anchor_changes),
    )
    if not discover and index.has_anchor_changes(draft.bindings.reference_documents()):
        raise ConflictError(
            Reason.MODIFIED, "Undo would change unreviewed heading anchors"
        )
    _check_receiver_cleanup(
        draft,
        index,
        scope.absent_paths,
        retired_sections=retired_sections,
        dangling_links=effects.dangling_links,
        repair_links=repair_links,
    )
