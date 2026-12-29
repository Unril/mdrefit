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
)
from .documents import (
    Document,
    Fragment,
    Owner,
    Section,
    collect_addresses,
)
from .draft import VfsDraft
from .edits import CharOffset, Edit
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
    resolve_local_path,
    verify_anchor_slugs,
)
from .links import Link
from .paths import VfsPath
from .references import (
    ReferenceIndex,
    RepairPlan,
    lost_reference_warnings,
    reference_uses,
)
from .transfers import Transfer, TransferTracker, remove_entry
from .updates import apply_update, file_link_endpoints, review_update
from .v4a import resolve_hunks
from .workspace import ResolvedDestination, VacantDestination, VfsEntry, VfsEntryKind

__all__ = ["stage"]


def _bind_endpoints(
    draft: VfsDraft, op: Operation
) -> Transfer | ResolvedDestination | None:
    """Resolve structural endpoints afresh on each attempt."""
    if isinstance(op, Insert) and isinstance(op.content, str):
        return draft.resolve_destination(op.destination.path)
    if isinstance(op, (Insert, Move)):
        return Transfer.bind(draft, op)
    if isinstance(op, Remove):
        try:
            return draft.resolve(op.target)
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


def _fragment_target_doc(
    draft: VfsDraft,
    path: VfsPath,
    link: Link,
    loaded: Mapping[VfsPath, Document],
) -> tuple[VfsPath, Document] | None:
    """Resolve one #fragment link to an unloaded DOCUMENT target, or None."""
    if not link.fragment or not link.spelling:
        return None
    resolved = resolve_local_path(link, path)
    target = resolved[1] if resolved is not None else None
    if target is None or target in loaded:
        return None
    entry = draft.resolve_physical(target)
    if entry is None or entry.kind is not VfsEntryKind.DOCUMENT:
        return None
    owner = draft.resolve_owner(target)
    return (target, owner) if isinstance(owner, Document) else None


def _load_fragment_targets(draft: VfsDraft, loaded: dict[VfsPath, Document]) -> None:
    """Load direct fragment targets for slug verification without following links recursively."""
    for path, doc in tuple(loaded.items()):
        for link in doc.analysis().links:
            found = _fragment_target_doc(draft, path, link, loaded)
            if found is not None:
                target, document = found
                loaded[target] = document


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
        draft.reference_documents() if isinstance(operation, Remove) else sources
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
            draft.resolve_physical, plan, repair_links=repair_links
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
        return draft.resolve_operand_files(operation_targets(step.operation))
    return tuple(
        entry if entry.kind.is_physical else draft.physical_file(entry.path)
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
                or draft.resolve_physical(path) is not None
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
    target = bound.target if isinstance(bound, Transfer) else bound
    # Structural transfers cannot be retried by resetting fragment text alone.
    occupied_receiver = (
        isinstance(op, Insert)
        and isinstance(target, VfsEntry)
        and target.kind in (VfsEntryKind.DOCUMENT, VfsEntryKind.SECTION)
    )
    discover = discover_links or occupied_receiver
    loaded = draft.load_documents(operands, discover_links=discover)
    if not discover and not _needs_reference_index(step):
        return operands, None
    _load_fragment_targets(draft, loaded)
    return operands, ReferenceIndex(draft.resolve_physical, loaded)


def _text_operands(
    draft: VfsDraft,
    operands: tuple[VfsPath | ResolvedDestination, ...],
    step: Step,
    *,
    discover: bool,
) -> dict[VfsPath, str]:
    """Only fragment edits can be retried by restoring a document's pre-step text."""
    if discover or isinstance(step.operation, Insert):
        return {}
    return {
        path: draft.documents[path].render()
        for path in operands
        if isinstance(path, VfsPath) and path in draft.documents
    }


def _stage_attempt(
    draft: VfsDraft, step: Step, *, discover_links: bool
) -> ChangeSet | None:
    """Run one staging attempt; return None when an anchor shift requires link discovery."""
    op = step.operation
    for target in operation_targets(op, writes_only=True):
        draft.namespace.occupied_entry(draft.physical_file(target))
    bound = _bind_endpoints(draft, op)
    if isinstance(op, Remove) and bound is None:
        return ChangeSet(write_set=())
    discover = discover_links or needs_backlinks(op)
    operands, index = _bind_step_references(draft, step, bound, discover_links=discover)
    sources = draft.reference_documents()
    uses = reference_uses(sources)
    before = _snapshot_anchors(sources, bound)
    original = (
        _text_operands(draft, operands, step, discover=discover) if before else {}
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
    shifts = _diff_anchor_snapshots(before, draft.reference_documents())
    prior = index.prior_links(moves) if index and step.repair_links else ()
    effects = replace(draft.changes(), anchor_changes=shifts, prior_links=prior)
    if shifts:
        verify_anchor_slugs(
            draft.reference_documents(),
            (change.after for change in shifts),
        )
    return review_update(draft, op, effects) if isinstance(op, Update) else effects


def stage(draft: VfsDraft, step: Step) -> ChangeSet:
    """Apply the step after the engine has opened its scope and inspected the inputs."""
    result = _stage_attempt(draft, step, discover_links=False)
    if result is not None:
        return result
    retried = _stage_attempt(draft, step, discover_links=True)
    assert retried is not None
    return retried


def _patch_body(draft: VfsDraft, patch: Patch) -> None:
    """Apply exact-offset V4A hunks to a section body or whole post-frontmatter document."""
    target = patch.target
    if target.is_references:
        bound = draft.bind_block(target)
        body = bound.document.references
        target = bound.physical
        fragment = Fragment.REFERENCES
    else:
        bound = draft.bind_owner(target)
        fragment = (
            Fragment.DOCUMENT if isinstance(bound.owner, Document) else Fragment.BODY
        )
        body = fragment.read(bound.owner)
    owner = bound.owner
    edits = resolve_hunks(body, patch.hunks)
    if (
        not body
        and isinstance(owner, Section)
        and not owner.heading.source.endswith("\n")
    ):
        # The join belongs to the heading; the hunk remains body-relative.
        end = CharOffset(len(owner.heading.source))
        draft.splice(
            target,
            Fragment.HEADING,
            (Edit(start=end, end=end, text="\n"),),
            owner=owner,
            replay_mode=ReplayMode.EXACT,
        )
        edits = tuple(
            replace(edit, text=edit.text.removesuffix("\n")) for edit in edits
        )
    draft.splice(target, fragment, edits, owner=owner, replay_mode=ReplayMode.EXACT)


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
        owner = draft.resolve_owner(
            operation.target.parent
            if operation.target.is_references
            else operation.target
        )
        old, new = file_link_endpoints(operation)
        edits = index.explicit(
            sources,
            owner,
            old,
            new,
            target_is_references=operation.target.is_references,
        )
        if not edits:
            raise ConflictError(Reason.MISSING, "FILE_LINK target missing")
        draft.splice_links(edits, context=operation.context)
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
