"""Orchestrate draft staging, reference binding, link repair and V4A body patches."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace

from ..errors import ConflictError, Reason
from .changes import (
    AnchorChange,
    AnchorTarget,
    DerivedKind,
    ReplayMode,
)
from .documents import (
    Document,
    Fragment,
    Owner,
    Section,
)
from .edits import CharOffset, Edit
from .intents import (
    Insert,
    Move,
    Operation,
    Remove,
    Update,
    UpdateContext,
    UpdateScope,
    is_hunk_group,
    needs_backlinks,
    operation_targets,
)
from .link_checks import collect_addresses, collect_anchors, resolve_local_path
from .links import Link
from .paths import (
    EditWorkspace,
    VfsDestination,
    VfsEntryKind,
    VfsPath,
    VfsPathPart,
)
from .references import (
    ReferenceEdit,
    ReferenceIndex,
    RepairPlan,
)
from .restore import BoundDestination
from .transfers import TransferTracker
from .updates import apply_update
from .v4a import resolve_hunks
from .vfs import VfsDraft

__all__ = [
    "StagedDraft",
    "stage",
    "stage_draft",
]


@dataclass(frozen=True, slots=True, kw_only=True)
class StagedDraft:
    """Structured result of staging operations into a validated draft."""

    draft: VfsDraft
    owners: tuple[Owner, ...]
    anchor_changes: tuple[AnchorChange, ...]
    cleanup_dirs: tuple[VfsPath, ...] = ()
    matched_operations: tuple[Operation, ...] = ()


def _is_relocation_only(
    draft: VfsDraft,
    operations: tuple[Operation, ...],
    repair_links: bool,
    cleanup_dirs: tuple[VfsPath, ...] = (),
) -> bool:
    """Check whether all moves relocate whole entries without merging, empty-dir cleanup, or link repair."""
    return (
        not repair_links
        and not cleanup_dirs
        and all(
            isinstance(op, Move)
            and (src := draft.resolve(op.source)) is not None
            and src.kind
            in (VfsEntryKind.DOCUMENT, VfsEntryKind.FILE, VfsEntryKind.DIRECTORY)
            and (
                (dest := draft.resolve(op.destination.path)) is None
                or dest.path == src.path
                or dest.kind not in (VfsEntryKind.DOCUMENT, VfsEntryKind.SECTION)
            )
            for op in operations
        )
    )


def stage_draft(
    workspace: EditWorkspace,
    *operations: Operation,
    repair_links: bool = True,
    include_ignored_glob: str | None = None,
) -> VfsDraft:
    """Stage a group of operations into one fresh draft."""
    return stage(
        workspace,
        operations,
        repair_links=repair_links,
        include_ignored_glob=include_ignored_glob,
    ).draft


def _needs_reference_index(
    draft: VfsDraft,
    operations: tuple[Operation, ...],
    *,
    repair_links: bool,
    cleanup_dirs: tuple[VfsPath, ...],
) -> bool:
    """Determine whether operations require binding ReferenceIndex up front."""
    if cleanup_dirs:
        return True
    if is_hunk_group(operations):
        return False
    if _is_relocation_only(draft, operations, repair_links, cleanup_dirs):
        return False
    if all(isinstance(op, Insert) for op in operations):
        return repair_links and any(
            isinstance(op, Insert) and isinstance(op.content, VfsPath)
            for op in operations
        )
    return not all(
        isinstance(op, Update)
        and op.scope in (UpdateScope.ALL, UpdateScope.BODY, UpdateScope.PROSE)
        for op in operations
    )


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
    entry = draft.resolve(target)
    if entry is None or entry.kind is not VfsEntryKind.DOCUMENT:
        return None
    owner = draft.resolve_owner(target)
    return (target, owner) if isinstance(owner, Document) else None


def _load_doc_fragment_targets(
    draft: VfsDraft,
    path: VfsPath,
    doc: Document,
    loaded: dict[VfsPath, Document],
) -> None:
    """Load DOCUMENT targets referenced by non-empty #fragment links in one operand."""
    for link in doc.links():
        found = _fragment_target_doc(draft, path, link, loaded)
        if found is not None:
            loaded[found[0]] = found[1]


def _load_fragment_targets(
    draft: VfsDraft, operands: Iterable[VfsPath], loaded: dict[VfsPath, Document]
) -> None:
    """Load DOCUMENT targets of non-empty #fragment links inside operands for slug verification."""
    for path in operands:
        doc = loaded.get(path)
        if doc is not None:
            _load_doc_fragment_targets(draft, path, doc, loaded)


def _snapshot_anchors(draft: VfsDraft) -> dict[Owner, tuple[VfsPath, str]]:
    """Snapshot owner -> (address, slug) for loaded operand documents without resolving links."""
    docs = draft.reference_documents()
    if not docs:
        return {}
    addresses = collect_addresses(docs)
    return {
        owner: (addresses[owner], slug)
        for owner, (_, slug) in collect_anchors(docs).items()
    }


def _diff_anchor_snapshots(
    before: dict[Owner, tuple[VfsPath, str]], draft: VfsDraft
) -> tuple[AnchorChange, ...]:
    """Detect existing section owners whose slug shifted during staging (even if occurrence shifted)."""
    docs = draft.reference_documents()
    current = collect_anchors(docs)
    addresses = collect_addresses(docs)
    return tuple(
        AnchorChange(
            before=AnchorTarget(path=old_addr, slug=old_slug),
            after=AnchorTarget(path=addresses[owner], slug=current[owner][1]),
        )
        for owner, (old_addr, old_slug) in before.items()
        if owner in current and current[owner][1] != old_slug
    )


def _tracks_anchors(operations: tuple[Operation, ...]) -> bool:
    """Report whether operations can shift existing heading anchors."""
    return all(isinstance(op, Update) for op in operations) or any(
        isinstance(op, Insert) for op in operations
    )


def _finalize_staged(
    draft: VfsDraft,
    transfers: TransferTracker,
    index: ReferenceIndex | None,
    *,
    repair_links: bool,
    cleanup_dirs: tuple[VfsPath, ...],
) -> tuple[VfsPath, ...]:
    """Clean empty dirs, check/repair links, verify merge definitions, and finalize."""
    cleaned = (
        draft.mark_empty_created_dirs_removed(cleanup_dirs) if cleanup_dirs else ()
    )
    if index is not None:
        _repair_references(draft, transfers, index, repair_links=repair_links)
        transfers.verify_merge_definitions(index)
        if transfers.merged:
            transfers.record_merged_anchors(index)
    transfers.trim_donor_tails()
    draft.validate_structure()
    transfers.finalize()
    return cleaned


def _stage_once(
    workspace: EditWorkspace,
    operations: tuple[Operation, ...],
    *,
    substitutions: tuple[Update, ...],
    repair_links: bool,
    include_ignored_glob: str | None,
    cleanup_dirs: tuple[VfsPath, ...],
    force_discover: bool = False,
) -> tuple[
    VfsDraft,
    TransferTracker,
    ReferenceIndex | None,
    tuple[Owner, ...],
    tuple[AnchorChange, ...],
    tuple[Operation, ...],
]:
    """Run one staging pass and return draft state alongside shifted anchors and matched ops."""
    draft = VfsDraft(workspace, include_ignored_glob=include_ignored_glob)
    transfers = TransferTracker(draft)
    operands = draft.resolve_operand_files(operation_targets(operations))
    discover = force_discover or needs_backlinks(operations) or bool(cleanup_dirs)
    metadata_only = not force_discover and _is_relocation_only(
        draft, operations, repair_links, cleanup_dirs
    )
    need_index = force_discover or _needs_reference_index(
        draft, operations, repair_links=repair_links, cleanup_dirs=cleanup_dirs
    )
    loaded = draft.load_documents(
        () if metadata_only else operands,
        discover=discover and not metadata_only,
        filter_links=discover and not metadata_only,
    )
    if need_index and not metadata_only:
        _load_fragment_targets(draft, operands, loaded)
    index = ReferenceIndex(draft, loaded) if need_index else None
    before_anchors = (
        _snapshot_anchors(draft)
        if not force_discover and _tracks_anchors(operations)
        else {}
    )
    selected, matched = _stage_request(
        draft, transfers, index, operations, substitutions
    )
    anchor_changes = (
        _diff_anchor_snapshots(before_anchors, draft) if before_anchors else ()
    )
    return draft, transfers, index, selected, anchor_changes, matched


_IGNORED_REPAIR_WARNING = (
    "Links inside .gitignore-excluded files were not scanned for repairs."
)


def _dir_has_ignored_markdown(draft: VfsDraft, root: VfsPath) -> bool:
    """Check iteratively whether a directory contains any .gitignore'd Markdown file."""
    pending = [root]
    while pending:
        current = pending.pop()
        for child in draft.list_children(current, include_ignored=True):
            if child.kind is VfsEntryKind.DIRECTORY:
                pending.append(child.path)
            elif child.kind is VfsEntryKind.DOCUMENT and not draft.is_discovered(
                child.path
            ):
                return True
    return False


def _has_ignored_target(draft: VfsDraft, operations: tuple[Operation, ...]) -> bool:
    """Return True if any explicitly targeted operand resides in a .gitignore'd path."""
    for target in operation_targets(operations):
        if not target.parts:
            continue
        phys = draft.physical_file(target)
        if draft.resolve(phys) is not None and draft.is_ignored(phys):
            return True
    return False


def _has_ignored_moved_dir(draft: VfsDraft, operations: tuple[Operation, ...]) -> bool:
    """Return True if any moved directory contains a .gitignore'd Markdown file."""
    for op in operations:
        if not isinstance(op, Move) or not op.source.parts:
            continue
        phys = draft.physical_file(op.source)
        entry = draft.resolve(phys)
        if (
            entry is not None
            and entry.kind is VfsEntryKind.DIRECTORY
            and _dir_has_ignored_markdown(draft, phys)
        ):
            return True
    return False


def _warn_ignored_operands(
    draft: VfsDraft,
    operations: tuple[Operation, ...],
    *,
    repair_links: bool,
    include_ignored_glob: str | None,
) -> None:
    """Warn when repair_links=True touches .gitignore'd operands or dirs with ignored .md files."""
    if not repair_links or include_ignored_glob is not None:
        return
    if _has_ignored_target(draft, operations) or _has_ignored_moved_dir(
        draft, operations
    ):
        draft.warn(_IGNORED_REPAIR_WARNING)


def stage(
    workspace: EditWorkspace,
    operations: tuple[Operation, ...],
    *,
    substitutions: tuple[Update, ...] = (),
    repair_links: bool = True,
    include_ignored_glob: str | None = None,
    cleanup_dirs: tuple[VfsPath, ...] = (),
) -> StagedDraft:
    """Stage operations with lazy link resolution, rebinding backlinks only when required."""
    probe = VfsDraft(workspace, include_ignored_glob=include_ignored_glob)
    _warn_ignored_operands(
        probe,
        operations,
        repair_links=repair_links,
        include_ignored_glob=include_ignored_glob,
    )
    ignored_warnings = tuple(probe.warnings)
    draft, transfers, index, selected, anchor_changes, matched = _stage_once(
        workspace,
        operations,
        substitutions=substitutions,
        repair_links=repair_links,
        include_ignored_glob=include_ignored_glob,
        cleanup_dirs=cleanup_dirs,
    )
    if anchor_changes and not needs_backlinks(operations) and not cleanup_dirs:
        # Bind backlinks to their pre-edit owners before replaying over the same observations.
        draft, transfers, index, selected, _, matched = _stage_once(
            workspace,
            operations,
            substitutions=substitutions,
            repair_links=repair_links,
            include_ignored_glob=include_ignored_glob,
            cleanup_dirs=cleanup_dirs,
            force_discover=True,
        )
    for warning in ignored_warnings:
        draft.warn(warning)
    cleaned = _finalize_staged(
        draft,
        transfers,
        index,
        repair_links=repair_links,
        cleanup_dirs=cleanup_dirs,
    )
    return StagedDraft(
        draft=draft,
        owners=selected,
        anchor_changes=anchor_changes,
        cleanup_dirs=cleaned,
        matched_operations=matched,
    )


def _splice_references(
    draft: VfsDraft,
    edits: tuple[ReferenceEdit, ...],
    *,
    context: UpdateContext | None = None,
    derived_kind: DerivedKind | None = None,
) -> None:
    """Apply grouped exact-offset FILE_LINK edits via the draft."""
    draft.splice_owner_edits(
        ((edit.owner, edit.fragment, edit.edit) for edit in edits),
        scope=UpdateScope.FILE_LINK,
        context=context,
        derived_kind=derived_kind,
    )


def _repair_references(
    draft: VfsDraft,
    transfers: TransferTracker,
    index: ReferenceIndex,
    *,
    repair_links: bool = True,
) -> None:
    """Check safety or propose, splice, and verify derived link repairs and warnings."""
    mapping = {move.source: move.destination for move in draft.active_relocations()}
    clones = transfers.clones
    merged = transfers.merged
    plan = RepairPlan(
        documents=draft.reference_documents(),
        path_mapping=mapping,
        splices=draft.splices,
        clones=clones,
        merged=merged,
    )
    if not repair_links:
        for warning in index.check_safety(draft, plan):
            draft.warn(warning)
        index.verify(draft.reference_documents())
        return
    repairs = index.propose_repairs(draft, plan)
    if clones:
        _splice_references(
            draft,
            tuple(edit for edit in repairs.edits if edit.owner in clones),
            derived_kind=DerivedKind.LINK_REPAIR,
        )
        repairs = index.propose_repairs(
            draft,
            RepairPlan(
                documents=draft.reference_documents(),
                path_mapping=mapping,
                splices=draft.splices,
                clones=clones,
                merged=merged,
            ),
        )
    _splice_references(
        draft,
        repairs.edits,
        derived_kind=DerivedKind.LINK_REPAIR,
    )
    for warning in repairs.warnings:
        draft.warn(warning)
    index.verify(draft.reference_documents())


def _check_disjoint_subtree(node: Section, seen: set[Section], message: str) -> None:
    """Reject a section whose subtree overlaps already-bound sections, then record it."""
    subtree = set(node.walk())
    if subtree & seen:
        raise ConflictError(Reason.CONSTRAINT, message)
    seen.update(subtree)


def _bind_remove_sections(
    draft: VfsDraft, operations: tuple[Operation, ...]
) -> dict[Remove, Section]:
    """Pre-bind section targets before grouped removals, rejecting duplicate or nested subtrees."""
    bound: dict[Remove, Section] = {}
    seen: set[Section] = set()
    for op in operations:
        if not isinstance(op, Remove):
            continue
        entry = draft.resolve(op.target)
        if entry is not None and entry.kind == VfsEntryKind.SECTION:
            owner = draft.resolve_owner(op.target)
            assert isinstance(owner, Section)
            _check_disjoint_subtree(
                owner,
                seen,
                "Grouped removals cannot contain duplicate or overlapping sections",
            )
            bound[op] = owner
    return bound


def _prepare_group_transfers(
    draft: VfsDraft, transfers: TransferTracker, operations: tuple[Operation, ...]
) -> tuple[dict[Move, Section], dict[Move, BoundDestination], dict[Remove, Section]]:
    """Pre-bind section donors, multi-extraction wrappers, destinations, and grouped removals."""
    donors = _resolve_donors(draft, operations)
    if len(donors) > 1:
        transfers.prepare_multi_extractions(operations, donors)
        transfers.remember_donor_order(donors.values())
    elif (
        sum(
            isinstance(op, Insert) and isinstance(op.content, VfsPath)
            for op in operations
        )
        > 1
    ):
        transfers.prepare_multi_extractions(operations, donors)
    destinations = (
        _bind_group_destinations(draft, donors) if len(operations) > 1 else {}
    )
    removed_sections = (
        _bind_remove_sections(draft, operations)
        if len(operations) > 1 and all(isinstance(op, Remove) for op in operations)
        else {}
    )
    if len(removed_sections) > 1:
        transfers.remember_donor_order(removed_sections.values())
    return donors, destinations, removed_sections


def _dispatch_operation(
    draft: VfsDraft,
    transfers: TransferTracker,
    index: ReferenceIndex | None,
    operation: Operation,
    donors: dict[Move, Section],
    destinations: dict[Move, BoundDestination],
    removed_sections: dict[Remove, Section],
    *,
    allow_missing_update: bool,
) -> bool:
    """Execute one staged operation and report whether it matched any target."""
    if isinstance(operation, Move):
        node = donors.get(operation)
        slug = (
            index.original_slug(node) if node is not None and index is not None else ""
        )
        transfers.move(operation, node, destinations.get(operation), original_slug=slug)
        return True
    if isinstance(operation, Remove):
        transfers.remove(operation, prebound=removed_sections.get(operation))
        return True
    if not allow_missing_update:
        _execute(draft, transfers, index, operation)
        return True
    if isinstance(operation, Update):
        # Validate target existence before ignoring missing replacement matches.
        draft.resolve_owner(operation.target)
    try:
        _execute(draft, transfers, index, operation)
    except ConflictError as exc:
        if exc.reason is not Reason.MISSING:
            raise
        return False
    return True


def _stage_request(
    draft: VfsDraft,
    transfers: TransferTracker,
    index: ReferenceIndex | None,
    operations: tuple[Operation, ...],
    substitutions: tuple[Update, ...],
) -> tuple[tuple[Owner, ...], tuple[Operation, ...]]:
    """Dispatch patch hunks or grouped operations and return resolved owners and matched ops."""
    if is_hunk_group(operations):
        _patch_body(draft, tuple(op for op in operations if isinstance(op, Update)))
        return (), operations
    selected = tuple(draft.resolve_owner(sub.target) for sub in substitutions)
    donors, destinations, removed_sections = _prepare_group_transfers(
        draft, transfers, operations
    )
    multi_literal_update = len(operations) > 1 and all(
        isinstance(op, Update)
        and op.context is None
        and op.scope in (UpdateScope.PROSE, UpdateScope.ALL)
        for op in operations
    )
    matched = tuple(
        operation
        for operation in operations
        if _dispatch_operation(
            draft,
            transfers,
            index,
            operation,
            donors,
            destinations,
            removed_sections,
            allow_missing_update=multi_literal_update,
        )
    )
    if multi_literal_update and not matched:
        raise ConflictError(Reason.MISSING, "Replacement text missing")
    transfers.finalize_extraction_runs()
    return selected, matched


def _patch_body(draft: VfsDraft, updates: tuple[Update, ...]) -> None:
    """Apply exact-offset V4A hunks to a section body or whole post-frontmatter document."""
    target = updates[0].target
    if any(update.target != target for update in updates):
        raise ConflictError(Reason.CONSTRAINT, "Patch hunks must share one owner")
    owner = draft.resolve_owner(target)
    if isinstance(owner, Document):
        path, fragment = target, Fragment.DOCUMENT
    else:
        ((path, fragment),) = draft.fragments(target, UpdateScope.BODY)
    body = draft.text(path, fragment)
    edits = resolve_hunks(body, updates)
    if (
        not body
        and isinstance(owner, Section)
        and not owner.heading.source.endswith("\n")
    ):
        # The join belongs to the heading; the hunk remains body-relative.
        end = CharOffset(len(owner.heading.source))
        draft.splice(
            path,
            Fragment.HEADING,
            (Edit(start=end, end=end, text="\n"),),
            replay_mode=ReplayMode.EXACT,
        )
        edits = tuple(
            replace(edit, text=edit.text.removesuffix("\n")) for edit in edits
        )
    draft.splice(path, fragment, edits, replay_mode=ReplayMode.EXACT)


def _resolve_section_donor(draft: VfsDraft, op: Move) -> Section | None:
    """Resolve a move source to a Section, returning None for missing or non-section entries."""
    entry = draft.resolve(op.source)
    if entry is None or entry.kind != VfsEntryKind.SECTION:
        return None
    node = draft.resolve_owner(op.source)
    if not isinstance(node, Section):
        raise ConflictError(Reason.CONSTRAINT, "Move requires a section")
    return node


def _resolve_donors(
    draft: VfsDraft, operations: tuple[Operation, ...]
) -> dict[Move, Section]:
    """Collect section donors, rejecting overlapping subtrees and donor-receiver file cycles."""
    donors: dict[Move, Section] = {}
    seen: set[Section] = set()
    donor_files: set[VfsPath] = set()
    receivers: set[VfsPath] = set()
    for op in operations:
        if not isinstance(op, Move):
            continue
        node = _resolve_section_donor(draft, op)
        if node is None:
            continue
        _check_disjoint_subtree(node, seen, "Overlapping donor subtrees")
        donors[op] = node
        source_file = draft.physical_file(op.source)
        receiver = draft.physical_file(op.destination.path)
        if source_file != receiver:
            donor_files.add(source_file)
            receivers.add(receiver)
    if donor_files & receivers:
        raise ConflictError(
            Reason.CONSTRAINT,
            "A cross-file group cannot use a file as both donor and receiver",
        )
    return donors


def _bind_group_destinations(
    draft: VfsDraft, moves: Iterable[Move]
) -> dict[Move, BoundDestination]:
    """Pre-bind resolvable move destination slots before group mutations shift the tree."""
    return {
        move: bound
        for move in moves
        if (bound := _bind_destination(draft, move.destination)) is not None
    }


def _bind_destination(draft: VfsDraft, slot: VfsDestination) -> BoundDestination | None:
    """Pin a move slot to its parent and sibling; return None if absent or unanchored in a doc."""
    try:
        entry = draft.resolve(slot.path)
    except ConflictError as exc:
        if exc.reason != Reason.MISSING:
            raise
        return None
    if entry is None or entry.kind not in (VfsEntryKind.DOCUMENT, VfsEntryKind.SECTION):
        return None
    if entry.kind == VfsEntryKind.DOCUMENT and slot.before is None:
        return None
    parent = draft.resolve_owner(slot.path)
    sibling = _original_sibling(parent, slot.before)
    if isinstance(parent, Document) and sibling is None:
        return None
    # A missing sibling may arrive later without changing the bound parent.
    original = draft.addresses()[sibling if sibling is not None else parent]
    return BoundDestination(parent, sibling, original)


def _original_sibling(parent: Owner, before: VfsPathPart | None) -> Section | None:
    """Find the named child section under parent, or None when unspecified or absent."""
    return None if before is None else parent.children.find(before)


def _execute(
    draft: VfsDraft,
    transfers: TransferTracker,
    index: ReferenceIndex | None,
    operation: Update | Insert | Remove,
) -> None:
    """Stage one non-move operation, failing on missing explicit FILE_LINK targets."""
    if isinstance(operation, Update) and operation.scope == UpdateScope.FILE_LINK:
        assert index is not None
        owner = draft.resolve_owner(operation.target)
        edits = index.explicit(draft.reference_documents(), owner, operation)
        if not edits:
            raise ConflictError(Reason.MISSING, "FILE_LINK target missing")
        _splice_references(draft, edits, context=operation.context)
    elif isinstance(operation, Update):
        apply_update(draft, operation)
    elif isinstance(operation, Insert):
        transfers.insert(operation)
    else:
        transfers.remove(operation)
