"""Inverse staging and extraction-run restoration for committed changes."""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from graphlib import CycleError, TopologicalSorter
from itertools import groupby

from more_itertools import unique_everseen

from ..errors import ConflictError, Reason
from .changes import (
    Change,
    ChangeOrigin,
    ChangeSet,
    ConsumedDocument,
    GapEvidence,
    PhysicalAction,
    PhysicalChange,
    PlacedSection,
    ReplayMode,
    SubtreeChange,
    TextChange,
    TextSlice,
    WrapperAction,
    WrapperChange,
    reverse_endpoints,
)
from .documents import (
    Fragment,
    Section,
)
from .edits import Edit, Edits
from .intents import (
    Operation,
    Update,
    UpdateScope,
)
from .link_checks import (
    verify_anchor_slugs,
    verify_link_destinations,
)
from .matching import (
    change_groups,
    drifted_edits,
    merge_insertions,
    verify_postimage,
)
from .paths import EditWorkspace, VfsEntryKind, VfsPath
from .references import (
    ReferenceIndex,
    RepairPlan,
)
from .restore import (
    BoundGap,
    bind_restore_gap,
    resolve_owned,
    restore_at,
    reverse_subtree,
    verify_wrapper_effect,
)
from .text import Span
from .updates import match_update
from .vfs import VfsDraft

__all__ = [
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
            counts[op.target] = counts.get(op.target, 0) + sum(
                map(len, match_update(draft, op).values())
            )
    return counts


def _verify_inverse_edits(
    draft: VfsDraft,
    change: TextChange,
    text: str,
    excluded: tuple[Span, ...],
    edits: Edits,
    pairs: list[tuple[TextSlice, TextSlice]],
) -> None:
    """Confirm inverse postimages keep context and protection, plus link syntax for FILE_LINK scope."""
    endpoints = tuple(
        (endpoint, edit.start) for edit, (endpoint, _) in zip(edits, pairs, strict=True)
    )
    for endpoint, start in endpoints:
        verify_postimage(change, endpoint, text, start, excluded)
    if change.scope == UpdateScope.FILE_LINK:
        verify_link_destinations(draft.reference_documents(), endpoints)


def _replay_inverse_group(draft: VfsDraft, group: tuple[TextChange, ...]) -> None:
    """Resolve, verify, and splice one contiguous inverse TextChange group."""
    pairs = sorted(
        ((change.after, change.before) for change in group),
        key=lambda pair: (pair[0].start, pair[1].start),
    )
    change = group[0]
    first, _ = pairs[0]
    draft.verify_text_owner(first)
    text = draft.text(first.owner, first.fragment)
    excluded = draft.exclusions(first.owner, first.fragment, change.scope)
    exact = any(item.replay_mode is ReplayMode.EXACT for item in group)
    if text == first.source:
        edits = tuple(
            Edit(start=before.start, end=before.end, text=after.value)
            for before, after in pairs
        )
    else:
        edits = drifted_edits(
            text, pairs, contextual=exact, context=change.context, excluded=excluded
        )
    _verify_inverse_edits(draft, change, text, excluded, edits, pairs)
    draft.splice(
        first.owner,
        first.fragment,
        merge_insertions(edits, pairs),
        replay_mode=change.replay_mode,
        scope=change.scope,
        context=change.context,
        derived_kind=change.derived_kind,
        allow_level_change=first.fragment == Fragment.HEADING,
    )


def _order_restore_run(members: list[SubtreeChange]) -> list[SubtreeChange]:
    """Order contiguous extraction members in source order using left and right sibling links."""
    if len(members) <= 1:
        return members
    by_part = {m.before.part: m for m in members if isinstance(m.before, PlacedSection)}
    sorter: TopologicalSorter[SubtreeChange] = TopologicalSorter()
    for member in members:
        sorter.add(member)
        if not isinstance(member.before, PlacedSection):
            continue
        if (left := member.before.gap.left) is not None and (
            pred := by_part.get(left)
        ) is not None:
            sorter.add(member, pred)
        if (right := member.before.gap.right) is not None and (
            succ := by_part.get(right)
        ) is not None:
            sorter.add(succ, member)
    try:
        return list(sorter.static_order())
    except CycleError:
        return members


@dataclass(slots=True)
class _RestoreRun:
    """Hold deferred extraction members until the last sibling detaches, then restore in original order."""

    bound: BoundGap
    members: list[SubtreeChange] = field(default_factory=list)
    remaining: int = 0

    def after_detach(self, owned: Mapping[SubtreeChange, Section]) -> None:
        """Decrement remaining detaches and reinsert members at the bound gap once it reaches zero."""
        self.remaining -= 1
        if self.remaining:
            return
        for index, change in enumerate(
            _order_restore_run(self.members), start=self.bound.index()
        ):
            assert isinstance(change.before, PlacedSection)
            restore_at(self.bound.parent, index, change.before, owned.get(change))


def _extraction_restore_runs(
    draft: VfsDraft, changeset: tuple[Change, ...]
) -> tuple[dict[GapEvidence, _RestoreRun], set[SubtreeChange]]:
    """Group multi-member extraction changes sharing one restore_gap and validate each gap."""
    by_gap: defaultdict[GapEvidence, list[SubtreeChange]] = defaultdict(list)
    for change in changeset:
        if isinstance(change, SubtreeChange) and change.restore_gap is not None:
            by_gap[change.restore_gap].append(change)
    runs: dict[GapEvidence, _RestoreRun] = {}
    deferred: set[SubtreeChange] = set()
    for gap, members in by_gap.items():
        if len(members) < 2:
            continue
        bound = bind_restore_gap(draft, gap)
        bound.index()
        runs[gap] = _RestoreRun(bound, members=members, remaining=len(members))
        deferred.update(members)
    return runs, deferred


def _check_merge_vacancy(draft: VfsDraft, changes: tuple[Change, ...]) -> None:
    """Raise ConflictError if any merge donor consumed by changes is no longer vacant in draft."""
    for change in changes:
        if isinstance(change, SubtreeChange) and isinstance(
            change.before, ConsumedDocument
        ):
            draft.verify_vacant_file(change.before.path)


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
        splices=draft.splices,
        retired_sections=tuple(retired_sections),
        inverse=True,
    )
    if repair_links:
        repairs = index.propose_repairs(draft, plan)
        if repairs.edits:
            raise ConflictError(
                Reason.MODIFIED, "Undo requires unreviewed link repairs"
            )
        warnings = repairs.warnings
    else:
        warnings = index.check_safety(draft, plan)
    for warning in warnings:
        draft.warn(warning)
    index.verify(draft.reference_documents())


def _reverse_wrapper(
    draft: VfsDraft,
    change: WrapperChange,
    *,
    created_receivers: frozenset[VfsPath],
    retired_sections: set[Section],
    kept_wrappers: set[VfsPath],
) -> None:
    """Remove an empty unchanged derived wrapper (and created file if empty), or keep it."""
    if change.action is not WrapperAction.CREATE:
        return
    doc, root = verify_wrapper_effect(draft, change)
    expected_sep = change.heading_text.partition("\n")[2]
    if not root.children and root.body.source == expected_sep:
        doc.children.remove(root)
        retired_sections.add(root)
        draft.record_change(reverse_endpoints(change))
        if change.document in created_receivers and not doc.render():
            draft.remove_document(draft.physical_file(change.document))
    elif change.document in created_receivers:
        kept_wrappers.add(change.document)
    else:
        raise ConflictError(Reason.MODIFIED, "Generated merge wrapper changed")


def _reverse_text_run(
    draft: VfsDraft,
    changes: Iterable[Change],
    *,
    created_receivers: frozenset[VfsPath],
    retired_sections: set[Section],
    kept_wrappers: set[VfsPath],
) -> None:
    """Replay a contiguous inverse text run, handling derived wrappers in reverse order."""
    for is_wrapper, run in groupby(
        changes, lambda change: isinstance(change, WrapperChange)
    ):
        if is_wrapper:
            for change in run:
                assert isinstance(change, WrapperChange)
                _reverse_wrapper(
                    draft,
                    change,
                    created_receivers=created_receivers,
                    retired_sections=retired_sections,
                    kept_wrappers=kept_wrappers,
                )
            continue
        filtered = tuple(
            change
            for change in run
            if isinstance(change, TextChange)
            and not (
                change.origin == ChangeOrigin.DERIVED
                and change.before.owner in kept_wrappers
                and change.before.fragment in (Fragment.FRONTMATTER, Fragment.PREAMBLE)
            )
        )
        for group in change_groups(filtered, inverse=True):
            _replay_inverse_group(draft, group)


def _remove_created_directories(
    draft: VfsDraft, directories: tuple[VfsPath, ...]
) -> None:
    """Verify created directories still exist and are empty bottom-up, then remove on undo."""
    for directory in reversed(directories):
        entry = draft.resolve(directory)
        if entry is None or entry.kind is not VfsEntryKind.DIRECTORY:
            raise ConflictError(
                Reason.MODIFIED, f"Created directory missing or changed: {directory}"
            )
        if draft.list_children(directory, include_ignored=True):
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
        draft.record_change(reverse_endpoints(change))
        return
    for path in unique_everseen(
        (change.path, *change.directories, *(f.path for f in change.files))
    ):
        draft.verify_vacant_file(path)
    for directory in change.directories:
        draft.restore_physical_directory(directory)
    for removed in change.files:
        draft.restore_physical_file(removed.path, removed.raw)
    draft.record_change(reverse_endpoints(change))


def _reverse_subtree_run(
    draft: VfsDraft,
    changes: Iterable[Change],
    owned: Mapping[SubtreeChange, Section],
    runs: Mapping[GapEvidence, _RestoreRun],
    deferred: set[SubtreeChange],
    *,
    created_receivers: frozenset[VfsPath],
    retired_sections: set[Section],
) -> None:
    """Reverse contiguous subtree and physical changes and notify restore runs."""
    for change in changes:
        if isinstance(change, PhysicalChange):
            _reverse_physical_change(draft, change)
            continue
        if not isinstance(change, SubtreeChange):
            continue
        is_deferred = change in deferred
        reverse_subtree(
            draft,
            change,
            owned.get(change),
            created_receivers=created_receivers,
            retired_sections=retired_sections,
            deferred_restore=is_deferred,
        )
        draft.record_change(reverse_endpoints(change))
        if is_deferred and change.restore_gap is not None:
            runs[change.restore_gap].after_detach(owned)


def _reverse_changes(
    draft: VfsDraft,
    changeset: tuple[Change, ...],
    owned: Mapping[SubtreeChange, Section],
    *,
    created_receivers: frozenset[VfsPath],
) -> set[Section]:
    """Reverse contiguous text/wrapper and subtree runs backwards; return retired merge donors."""
    runs, deferred = _extraction_restore_runs(draft, changeset)
    retired_sections: set[Section] = set()
    kept_wrappers: set[VfsPath] = set()
    for is_text, changes in groupby(
        reversed(changeset),
        lambda change: isinstance(change, (TextChange, WrapperChange)),
    ):
        if is_text:
            _reverse_text_run(
                draft,
                changes,
                created_receivers=created_receivers,
                retired_sections=retired_sections,
                kept_wrappers=kept_wrappers,
            )
        else:
            _reverse_subtree_run(
                draft,
                changes,
                owned,
                runs,
                deferred,
                created_receivers=created_receivers,
                retired_sections=retired_sections,
            )
    return retired_sections


def _verify_merged_anchors(
    draft: VfsDraft, owned: Mapping[SubtreeChange, Section]
) -> None:
    """Confirm all merged donor anchor expectations remain consistent and intact."""
    expected_merged: dict[VfsPath, str] = {}
    for change in owned:
        for item in change.merged_anchors:
            prior = expected_merged.get(item.path)
            if prior is not None and prior != item.slug:
                raise ConflictError(Reason.MODIFIED, "Reviewed heading anchors changed")
            expected_merged[item.path] = item.slug
    verify_anchor_slugs(draft.reference_documents(), expected_merged)


def _verify_inverse_preconditions(
    draft: VfsDraft, effects: ChangeSet
) -> dict[SubtreeChange, Section]:
    """Verify derived wrappers, physical-removal vacancies, owned subtrees and merged anchors."""
    for change in effects.write_set:
        if isinstance(change, WrapperChange) and change.action is WrapperAction.CREATE:
            verify_wrapper_effect(draft, change)
        elif (
            isinstance(change, PhysicalChange)
            and change.action is PhysicalAction.REMOVE
        ):
            draft.verify_vacant_file(change.path)
    owned = {
        change: resolve_owned(draft, change.after)
        for change in effects.write_set
        if isinstance(change, SubtreeChange) and isinstance(change.after, PlacedSection)
    }
    _verify_merged_anchors(draft, owned)
    return owned


def stage_inverse(
    live: EditWorkspace,
    effects: ChangeSet,
    *,
    operands: Iterable[VfsPath],
    created_receivers: frozenset[VfsPath],
    absent_paths: Iterable[VfsPath],
    repair_links: bool = True,
    include_ignored_glob: str | None = None,
) -> VfsDraft:
    """Build and verify a draft reversing effects against live, rejecting drift or unreviewed repairs."""
    draft = VfsDraft(live, include_ignored_glob=include_ignored_glob)
    _check_merge_vacancy(draft, effects.write_set)
    discover = bool(effects.anchor_changes) or any(
        isinstance(change, SubtreeChange)
        or (
            isinstance(change, PhysicalChange)
            and change.action is PhysicalAction.RESTORE
        )
        or (
            isinstance(change, TextChange)
            and (
                change.before.fragment == Fragment.HEADING
                or change.scope == UpdateScope.ALL
            )
        )
        for change in effects.write_set
    )
    index = ReferenceIndex(
        draft, draft.load_documents(operands, discover=discover, filter_links=discover)
    )
    verify_anchor_slugs(
        draft.reference_documents(),
        {change.after.path: change.after.slug for change in effects.anchor_changes},
    )
    owned = _verify_inverse_preconditions(draft, effects)
    retired_sections = _reverse_changes(
        draft,
        effects.write_set,
        owned,
        created_receivers=created_receivers,
    )
    verify_anchor_slugs(
        draft.reference_documents(),
        {change.before.path: change.before.slug for change in effects.anchor_changes},
    )
    if not discover and index.anchor_changes(draft.reference_documents()):
        raise ConflictError(
            Reason.MODIFIED, "Undo would change unreviewed heading anchors"
        )
    _check_receiver_cleanup(
        draft,
        index,
        absent_paths,
        retired_sections=retired_sections,
        repair_links=repair_links,
    )
    return draft
