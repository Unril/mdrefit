"""Orchestrate draft staging, reference binding, link repair and V4A body patches."""

from collections.abc import Mapping
from dataclasses import replace

from ..errors import ConflictError, Reason
from .changes import (
    AnchorChange,
    AnchorTarget,
    ChangeSet,
    DerivedKind,
    Relocation,
    ReplayMode,
    SubtreeChange,
)
from .documents import (
    Fragment,
    Owner,
    collect_addresses,
)
from .draft import VfsDraft
from .intents import (
    Insert,
    Move,
    MoveKind,
    Operation,
    Patch,
    Remove,
    Step,
    Update,
    UpdateScope,
    needs_backlinks,
    operation_targets,
)
from .link_checks import (
    ReferenceDocuments,
    collect_anchors,
    verify_anchor_slugs,
)
from .paths import VfsPath
from .references import (
    ReferenceIndex,
    RepairPlan,
    lost_reference_warnings,
    reference_uses,
)
from .transfers import Transfer, TransferTracker, remove_entry
from .updates import apply_update, join_empty_body, review_update
from .v4a import resolve_hunks, without_final_lf
from .workspace import ResolvedDestination, VacantDestination, VfsEntry, VfsEntryKind

__all__ = ["stage"]


def _bind_endpoints(
    draft: VfsDraft, op: Operation
) -> Transfer | ResolvedDestination | None:
    """Resolve structural endpoints afresh on each attempt."""
    if isinstance(op, Insert) and isinstance(op.content, str):
        return draft.bindings.resolve_destination(op.destination.path)
    if isinstance(op, (Insert, Move)):
        return Transfer.bind(draft, op)
    if isinstance(op, Remove):
        try:
            return draft.bindings.resolve(op.target)
        except ConflictError as exc:
            if exc.reason != Reason.MISSING:
                raise
    return None


def _needs_reference_index(step: Step) -> bool:
    """Bind references only for operations with link-dependent semantics."""
    match step.operation:
        case Patch():
            return False
        case Insert(content=content):
            return isinstance(content, VfsPath)
        case Update(scope=scope):
            return scope in (UpdateScope.HEADING, UpdateScope.FILE_LINK)
        case _:
            return True


def _snapshot_anchors(
    docs: ReferenceDocuments, bound: Transfer | ResolvedDestination | None
) -> dict[Owner, tuple[VfsPath | None, str]]:
    """Snapshot owner -> (address, slug) for already-loaded documents that can change anchors."""
    if not docs or (isinstance(bound, Transfer) and bound.kind is MoveKind.RELOCATE):
        return {}
    addresses = collect_addresses(docs)
    return {
        owner: (addresses.get(owner), slug)
        for owner, (_, slug) in collect_anchors(docs).items()
    }


def _diff_anchor_snapshots(
    before: dict[Owner, tuple[VfsPath | None, str]], docs: ReferenceDocuments
) -> tuple[AnchorChange, ...]:
    """Detect existing section owners whose slug shifted during staging (even if occurrence shifted)."""
    if not before:
        return ()
    current = collect_anchors(docs)
    changed = [
        owner
        for owner, (_, slug) in before.items()
        if owner in current and current[owner][1] != slug
    ]
    if not changed:
        return ()
    addresses = collect_addresses(docs)
    shifts: list[AnchorChange] = []
    for owner in changed:
        old_addr, old_slug = before[owner]
        if old_addr is None:
            raise ConflictError(
                Reason.CONSTRAINT,
                "Cannot track an anchor change inside an untitled section",
            )
        shifts.append(
            AnchorChange(
                before=AnchorTarget(path=old_addr, slug=old_slug),
                after=AnchorTarget(path=addresses[owner], slug=current[owner][1]),
            )
        )
    return tuple(shifts)


def _repair_plan(
    draft: VfsDraft,
    sources: ReferenceDocuments,
    transfers: TransferTracker | None,
    moves: tuple[Relocation, ...],
    operation: Operation,
) -> RepairPlan:
    if transfers is not None:
        return transfers.prepare_repair()
    if moves:
        return RepairPlan.relocated(
            sources, {move.source: move.destination for move in moves}
        )
    # Text edits mutate the selected documents in place. Removal can drop owners.
    documents = (
        draft.bindings.reference_documents()
        if isinstance(operation, Remove)
        else sources
    )
    return RepairPlan(documents=documents, splices=draft.step.splices)


def _repair_references(
    draft: VfsDraft,
    index: ReferenceIndex | None,
    uses: Mapping[Owner, set[str]],
    plan: RepairPlan,
    *,
    repair_links: bool,
) -> None:
    """Evaluate the staged documents and verify the resulting repairs."""
    draft.step.warnings.extend(
        lost_reference_warnings(uses, plan.documents, plan.clone_sources)
    )
    if index is not None:
        repairs = index.evaluate(
            draft.bindings.resolve_physical, plan, repair_links=repair_links
        )
        if repairs.edits:
            draft.splice_links(repairs.edits, derived_kind=DerivedKind.LINK_REPAIR)
        draft.step.warnings.extend(repairs.warnings)
        repairs.verify(plan.documents)


_IGNORED_REPAIR_WARNING = (
    "Links inside .gitignore-excluded files were not scanned for repairs."
)


def _dir_has_ignored_markdown(draft: VfsDraft, root: VfsPath) -> bool:
    """Report ignored Markdown without loading its contents."""
    return any(
        entry.kind is VfsEntryKind.DOCUMENT and not draft.view.is_discovered(entry.path)
        for entry in draft.view.walk_physical(root, links="skip")
    )


def _operands(
    draft: VfsDraft, step: Step, bound: Transfer | ResolvedDestination | None
) -> tuple[VfsPath | ResolvedDestination, ...]:
    """Reuse physical endpoints. Heading and metadata operands need their containing file."""
    if isinstance(bound, Transfer):
        endpoints = (*(bound.donors or (bound.entry,)), bound.target)
    elif bound is not None:
        endpoints = (bound,)
    else:
        return draft.bindings.resolve_operand_files(operation_targets(step.operation))
    return tuple(
        entry if entry.kind.is_physical else draft.bindings.physical_file(entry.path)
        for entry in endpoints
    )


def _has_ignored_target(
    draft: VfsDraft, operands: tuple[VfsPath | ResolvedDestination, ...]
) -> bool:
    """Return True if any explicitly targeted operand resides in a .gitignore'd path."""
    for operand in operands:
        if isinstance(operand, VacantDestination):
            continue
        path = operand if isinstance(operand, VfsPath) else operand.path
        if (
            path.parts
            and draft.view.is_ignored(path)
            and (
                isinstance(operand, VfsEntry)
                or draft.bindings.resolve_physical(path) is not None
            )
        ):
            return True
    return False


def _warn_ignored_operands(
    draft: VfsDraft,
    step: Step,
    operands: tuple[VfsPath | ResolvedDestination, ...],
    bound: Transfer | ResolvedDestination | None,
) -> None:
    """Warn when repair_links=True touches .gitignore'd operands or dirs with ignored .md files."""
    if not step.repair_links or step.include_ignored_glob is not None:
        return
    if _has_ignored_target(draft, operands) or (
        isinstance(step.operation, Move)
        and isinstance(bound, Transfer)
        and bound.entry.kind == VfsEntryKind.DIRECTORY
        and bound.entry.path.parts
        and _dir_has_ignored_markdown(draft, bound.entry.path)
    ):
        draft.step.warn(_IGNORED_REPAIR_WARNING)


def _bind_step_references(
    draft: VfsDraft,
    step: Step,
    bound: Transfer | ResolvedDestination | None,
    *,
    discover_links: bool,
) -> tuple[tuple[VfsPath | ResolvedDestination, ...], ReferenceIndex | None]:
    """Load only the operands and inbound link owners needed for this step."""
    op = step.operation
    if (
        not step.repair_links
        and isinstance(op, Move)
        and isinstance(bound, Transfer)
        and bound.kind is MoveKind.RELOCATE
    ):
        return (), None
    operands = _operands(draft, step, bound)
    _warn_ignored_operands(draft, step, operands, bound)
    # A copy can change multiple owners. Only a literal insert can retry as text.
    discover = discover_links or (
        isinstance(bound, Transfer)
        and isinstance(bound.target, VfsEntry)
        and bound.target.kind in (VfsEntryKind.DOCUMENT, VfsEntryKind.SECTION)
    )
    loaded = draft.bindings.load_documents(operands, discover_links=discover)
    if not discover and not _needs_reference_index(step):
        return operands, None
    draft.bindings.load_fragment_targets(loaded)
    return operands, ReferenceIndex(draft.bindings.resolve_physical, loaded)


def _text_operands(
    draft: VfsDraft,
    operands: tuple[VfsPath | ResolvedDestination, ...],
    bound: Transfer | ResolvedDestination | None,
    *,
    discover: bool,
) -> dict[VfsPath, str]:
    """Keep the original receiver text for a possible retry after a slug shift."""
    if discover or isinstance(bound, Transfer):
        return {}
    paths = (item if isinstance(item, VfsPath) else item.path for item in operands)
    return {
        path: draft.documents[path].render()
        for path in paths
        if path in draft.documents
    }


def _record_undo_links(
    effects: ChangeSet,
    index: ReferenceIndex,
    moves: tuple[Relocation, ...],
    uses: Mapping[Owner, set[str]],
    documents: ReferenceDocuments,
    *,
    repair_links: bool,
) -> ChangeSet:
    """Keep only the evidence needed by this step's inverse checks."""
    if moves and repair_links:
        return replace(effects, dangling_links=index.relocation_links(moves))
    if repair_links and (removed := effects.removed_section()) is not None:
        dangling, labels = index.removed_section_links(removed, uses)
        return replace(effects, dangling_links=dangling, working_labels=labels)
    if any(isinstance(change, SubtreeChange) for change in effects.write_set):
        return replace(effects, dangling_links=index.dangling_backlinks(documents))
    return effects


def _stage_attempt(
    draft: VfsDraft, step: Step, *, discover_links: bool
) -> ChangeSet | None:
    """Run one staging attempt; return None when an anchor shift requires link discovery."""
    op = step.operation
    for target in operation_targets(op, writes_only=True):
        draft.namespace.occupied_entry(draft.bindings.physical_file(target))
    bound = _bind_endpoints(draft, op)
    if isinstance(op, Remove) and bound is None:
        return ChangeSet(write_set=())
    discover = discover_links or needs_backlinks(op)
    operands, index = _bind_step_references(draft, step, bound, discover_links=discover)
    sources = draft.bindings.reference_documents()
    uses = reference_uses(sources)
    before = _snapshot_anchors(sources, bound)
    original = (
        _text_operands(draft, operands, bound, discover=discover) if before else {}
    )
    transfers = _execute(draft, index, op, bound, sources)
    moves = draft.step.active_relocations()
    plan = _repair_plan(draft, sources, transfers, moves, op)
    if original and _diff_anchor_snapshots(before, plan.documents):
        draft.retry_text_step(original, include_ignored_glob=step.include_ignored_glob)
        return None
    _repair_references(draft, index, uses, plan, repair_links=step.repair_links)
    if transfers is not None:
        transfers.finalize(index)
    documents = draft.bindings.reference_documents()
    shifts = _diff_anchor_snapshots(before, documents)
    verify_anchor_slugs(documents, (change.after for change in shifts))
    changes = draft.changes()
    effects = replace(changes, anchor_changes=shifts)
    if index is not None:
        effects = _record_undo_links(
            effects, index, moves, uses, documents, repair_links=step.repair_links
        )
    if isinstance(op, Patch):
        return effects.with_direct_replacements()
    return review_update(draft, op, effects) if isinstance(op, Update) else effects


def stage(draft: VfsDraft, step: Step, *, discover_links: bool = False) -> ChangeSet:
    """Apply the step after the engine has opened its scope and inspected the inputs."""
    result = _stage_attempt(draft, step, discover_links=discover_links)
    if result is not None:
        return result
    retried = _stage_attempt(draft, step, discover_links=True)
    assert retried is not None
    return retried


def _patch_body(draft: VfsDraft, patch: Patch) -> None:
    """Apply exact-offset V4A hunks to a section body, post-frontmatter document or @references."""
    target = patch.target
    entry = draft.bindings.require_entry(target)
    if entry.kind == VfsEntryKind.FRONTMATTER:
        raise ConflictError(
            Reason.CONSTRAINT, "Patch the body or @references, not frontmatter"
        )
    if entry.kind == VfsEntryKind.REFERENCES:
        bound = draft.bindings.bind_block(target)
        body = bound.document.references
        target = bound.physical
        fragment = Fragment.REFERENCES
    elif entry.kind in (VfsEntryKind.DOCUMENT, VfsEntryKind.SECTION):
        bound = draft.bindings.bind_owner(target)
        fragment = (
            Fragment.DOCUMENT if entry.kind == VfsEntryKind.DOCUMENT else Fragment.BODY
        )
        body = fragment.read(bound.owner)
    else:
        raise ConflictError(Reason.MISSING, f"Document missing: {target}")
    owner = bound.owner
    edits = resolve_hunks(body, patch.hunks)
    if not body and join_empty_body(draft, bound):
        edits = tuple(replace(edit, text=without_final_lf(edit.text)) for edit in edits)
    draft.splice(target, fragment, edits, owner=owner, replay_mode=ReplayMode.EXACT)


def _apply_file_link_update(
    draft: VfsDraft,
    index: ReferenceIndex,
    operation: Update,
    sources: ReferenceDocuments,
) -> None:
    """Resolve the target kind before running explicit FILE_LINK rewrites."""
    entry = draft.bindings.require_entry(operation.target)
    if entry.kind == VfsEntryKind.FRONTMATTER:
        raise ConflictError(
            Reason.CONSTRAINT,
            "Scope 'file_link' cannot target frontmatter. Use body or all.",
        )
    if entry.kind == VfsEntryKind.REFERENCES:
        owner = draft.bindings.bind_block(operation.target).owner
    elif entry.kind in (VfsEntryKind.DOCUMENT, VfsEntryKind.SECTION):
        owner = draft.bindings.bind_owner(operation.target).owner
    else:
        raise ConflictError(Reason.MISSING, f"Document missing: {operation.target}")
    assert operation.old
    edits = index.explicit(
        sources,
        owner,
        VfsPath.parse(operation.old),
        VfsPath.parse(operation.replacement),
        target_is_references=entry.kind == VfsEntryKind.REFERENCES,
    )
    if not edits:
        raise ConflictError(Reason.MISSING, "FILE_LINK target missing")
    draft.splice_links(edits, context=operation.context)


def _execute(
    draft: VfsDraft,
    index: ReferenceIndex | None,
    operation: Operation,
    bound: Transfer | ResolvedDestination | None,
    sources: ReferenceDocuments,
) -> TransferTracker | None:
    """Stage one operation, allocating transfer state only for structural edits."""
    if isinstance(operation, Patch):
        _patch_body(draft, operation)
        return None
    if isinstance(operation, Update) and operation.scope == UpdateScope.FILE_LINK:
        assert index is not None
        _apply_file_link_update(draft, index, operation, sources)
        return None
    if isinstance(operation, Update):
        apply_update(draft, operation)
        return None
    if isinstance(operation, Remove):
        assert isinstance(bound, VfsEntry)
        remove_entry(draft, bound)
        return None
    transfers = TransferTracker(draft)
    if isinstance(bound, Transfer):
        return transfers if transfers.transfer(operation, bound, index) else None
    assert isinstance(operation, Insert)
    assert bound is not None
    transfers.insert(operation, bound)
    return transfers
