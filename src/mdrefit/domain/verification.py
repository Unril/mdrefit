"""Pure virtual operation group validation and reviewed-edit verification."""

from collections.abc import Iterable

from ..errors import ConflictError, Reason
from .changes import (
    ChangeOrigin,
    ChangeSet,
    PhysicalAction,
    PhysicalChange,
    ReplayMode,
    TextChange,
    TextSlice,
)
from .documents import Fragment
from .edits import CharOffset
from .intents import (
    Insert,
    Move,
    Operation,
    Remove,
    Update,
    UpdateScope,
    is_hunk_group,
)
from .matching import (
    context_position,
    exact_position,
    scoped_position,
    verify_postimage,
)
from .paths import EditWorkspace, VfsEntryKind, VfsPath, VirtualTail
from .v4a import anchor_context
from .vfs import VfsDraft

__all__ = [
    "indexed_paths",
    "validate_group",
    "verify_hunk_position",
    "verify_physical_change",
    "verify_reviewed_context",
    "verify_reviewed_hunks",
    "verify_text_effect",
]


def _verify_reviewed_text_change(old: TextChange, new: TextChange) -> None:
    """Ensure a shifted derived link, contextual edit, or scoped edit still matches its reviewed site."""
    derived_link = (
        old.origin == ChangeOrigin.DERIVED and old.scope == UpdateScope.FILE_LINK
    )
    scoped = old.replay_mode is ReplayMode.SCOPED and old.scope is not None
    if not (derived_link or old.context is not None or scoped):
        return
    before, live_before = old.before, new.before
    if (before.source, before.start) == (live_before.source, live_before.start):
        return
    if derived_link:
        matched = exact_position(live_before.source, before)
    elif old.context is not None:
        matched = context_position(live_before.source, before)
    else:
        matched = scoped_position(
            live_before.source, before, old.after.value, live_before.excluded
        )
    if matched != live_before.start:
        raise ConflictError(Reason.MODIFIED, "Reviewed contextual occurrence changed")


def verify_reviewed_context(preview: ChangeSet, live: ChangeSet) -> None:
    """Verify strictly paired contextual, derived-link, and scoped edits match their reviewed sites."""
    for old, new in zip(preview.write_set, live.write_set, strict=True):
        if isinstance(old, TextChange) and isinstance(new, TextChange):
            _verify_reviewed_text_change(old, new)


def verify_reviewed_hunks(
    operations: tuple[Operation, ...], preview: ChangeSet, live: ChangeSet
) -> None:
    """Verify paired direct body and preamble edits still match reviewed V4A hunk anchors."""
    hunks = [
        op.context.hunk
        for op in operations
        if isinstance(op, Update) and op.context and op.context.hunk is not None
    ]
    if not hunks:
        return
    anchors = frozenset(anchor for hunk in hunks for anchor in hunk.anchors)
    for old, new in zip(preview.write_set, live.write_set, strict=True):
        if (
            isinstance(old, TextChange)
            and isinstance(new, TextChange)
            and old.origin == ChangeOrigin.DIRECT
            and old.before.fragment in (Fragment.BODY, Fragment.PREAMBLE)
        ):
            verify_hunk_position(old.before, new.before, anchors)


def verify_hunk_position(
    before: TextSlice, after: TextSlice, anchors: frozenset[str]
) -> None:
    """Ensure a revalidated V4A hunk still resolves to the reviewed anchor or line context."""
    if before.start == after.start and after.source.startswith(before.source):
        return
    reviewed = anchor_context(before, anchors)
    if reviewed != anchor_context(after, anchors) or (
        reviewed is None and context_position(after.source, before) != after.start
    ):
        raise ConflictError(Reason.MODIFIED, "Reviewed V4A occurrence changed")


def _match_candidate_prefixes(
    referenced: Iterable[VfsPath], pool: tuple[VfsPath, ...]
) -> tuple[VfsPath, ...]:
    """Map occurrence-indexed referenced paths onto their longest matching candidate prefix."""
    matched: dict[VfsPath, None] = {}
    for path in referenced:
        if not path.has_occurrence:
            continue
        hits = [prefix for prefix in pool if path.has_prefix(prefix)]
        if hits:
            matched.setdefault(max(hits, key=lambda p: len(p.parts)), None)
    return tuple(matched)


def indexed_paths(
    changes: ChangeSet,
    candidates: Iterable[VfsPath] = (),
    *,
    inverse: bool,
    retry: bool = False,
) -> tuple[VfsPath, ...]:
    """Return physical VfsPaths containing occurrence-indexed headings requiring exact digests."""
    referenced = changes.referenced_paths(inverse=inverse, retry=retry)
    pool = tuple(candidates)
    if pool:
        return _match_candidate_prefixes(referenced, pool)
    return tuple(
        dict.fromkeys(
            path.physical_prefix
            for path in referenced
            if path.has_occurrence and path.physical_prefix.parts
        )
    )


def _verify_physical_restore(live: EditWorkspace, change: PhysicalChange) -> None:
    """Confirm created physical directories and files still exist on committed retry."""
    if change.is_directory:
        for directory in change.directories:
            entry = live.resolve(directory)
            if entry is None or entry.kind is not VfsEntryKind.DIRECTORY:
                raise ConflictError(
                    Reason.MODIFIED,
                    f"Created directory missing or changed: {directory}",
                )
    for removed in change.files:
        entry = live.resolve(removed.path)
        if entry is None or entry.kind is VfsEntryKind.DIRECTORY:
            raise ConflictError(
                Reason.MODIFIED,
                f"Created file missing or changed: {removed.path}",
            )


def verify_physical_change(live: EditWorkspace, change: PhysicalChange) -> None:
    """Confirm removed physical entries stay absent and created physical entries still exist on retry."""
    if change.action is PhysicalAction.RESTORE:
        _verify_physical_restore(live, change)
        return
    if live.occupied_entry(change.path) is not None:
        raise ConflictError(
            Reason.OCCUPIED, f"Removed entry was recreated: {change.path}"
        )
    for directory in change.directories:
        if live.occupied_entry(directory) is not None:
            raise ConflictError(
                Reason.OCCUPIED, f"Removed directory was recreated: {directory}"
            )
    for removed in change.files:
        if live.occupied_entry(removed.path) is not None:
            raise ConflictError(
                Reason.OCCUPIED, f"Removed file was recreated: {removed.path}"
            )


def verify_text_effect_on(
    draft: VfsDraft, change: TextChange, text: str
) -> tuple[CharOffset, str]:
    """Verify one committed text effect against `text` and return `(start, prior_text)`."""
    end = change.committed_after
    excluded = draft.exclusions(end.owner, end.fragment, change.scope)
    if text == end.source or change.replay_mode is ReplayMode.EXACT:
        start = exact_position(text, end, change.context)
    else:
        start = scoped_position(text, end, change.before.value, excluded)
    verify_postimage(change, end, text, start, excluded)
    prior = text[:start] + change.before.value + text[start + len(change.after.value) :]
    return start, prior


def verify_text_effect(draft: VfsDraft, change: TextChange) -> CharOffset:
    """Locate and validate a committed text effect, using local-context matching on drifted text."""
    end = change.committed_after
    draft.verify_text_owner(end)
    text = draft.text(end.owner, end.fragment)
    start, _ = verify_text_effect_on(draft, change, text)
    return start


def _validate_move_group(view: VfsDraft, moves: tuple[Move, ...]) -> None:
    """Allow homogeneous section-move or physical-relocation groups; reject merges and mixes."""
    kinds: set[str] = set()
    for op in moves:
        entry = view.resolve(op.source)
        if entry is None:
            continue
        if entry.kind == VfsEntryKind.SECTION:
            kinds.add("section")
            continue
        if entry.kind == VfsEntryKind.FRONTMATTER:
            kinds.add("frontmatter")
            continue
        dest = view.resolve(op.destination.path)
        if (
            dest is not None
            and dest.path != entry.path
            and dest.kind in (VfsEntryKind.DOCUMENT, VfsEntryKind.SECTION)
        ):
            raise ConflictError(
                Reason.CONSTRAINT,
                "Document and folder merges cannot be grouped with other moves",
            )
        kinds.add("relocate")
    if len(kinds) > 1:
        raise ConflictError(
            Reason.CONSTRAINT,
            "Cannot mix section moves and physical relocations in one group",
        )
    if kinds == {"relocate"}:
        view.validate_relocations(moves)


def _validate_update_group(
    base: EditWorkspace, view: VfsDraft, updates: tuple[Update, ...]
) -> None:
    """Allow homogeneous PROSE or ALL multi-document updates without duplicate target files."""
    seen: list[VfsPath] = []
    for op in updates:
        if op.context and op.context.hunk:
            raise ConflictError(
                Reason.CONSTRAINT, "Cannot mix V4A hunks with document updates"
            )
        if op.scope not in (UpdateScope.PROSE, UpdateScope.ALL):
            raise ConflictError(
                Reason.CONSTRAINT,
                "Multi-document updates require PROSE or ALL scope",
            )
        entry = view.resolve(op.target)
        if entry is not None and entry.kind != VfsEntryKind.DOCUMENT:
            raise ConflictError(
                Reason.CONSTRAINT, "Multi-document updates require document targets"
            )
        if any(
            prior == op.target or base.is_same_entry(prior, op.target) for prior in seen
        ):
            raise ConflictError(
                Reason.CONSTRAINT, f"Duplicate update target document: {op.target}"
            )
        seen.append(op.target)


def _remove_paths_overlap(
    base: EditWorkspace,
    first: tuple[VfsPath, VirtualTail],
    second: tuple[VfsPath, VirtualTail],
) -> bool:
    """Detect duplicate or ancestor/descendant Remove targets via VirtualWorkspace overlap rules."""
    phys_a, inner_a = first
    phys_b, inner_b = second
    if phys_a != phys_b:
        return base.paths_overlap(phys_a, phys_b)
    return inner_a.overlaps(inner_b)


def _validate_remove_group(
    base: EditWorkspace, view: VfsDraft, removes: tuple[Remove, ...]
) -> None:
    """Reject duplicate or ancestor/descendant overlapping targets in grouped Remove."""
    split = [view.split_virtual_path(op.target) for op in removes]
    for i, first in enumerate(split):
        for second in split[i + 1 :]:
            if _remove_paths_overlap(base, first, second):
                raise ConflictError(
                    Reason.CONSTRAINT,
                    "Grouped removals cannot contain duplicates or overlapping paths",
                )


def _is_section_copy_group(operations: tuple[Operation, ...]) -> bool:
    """Report whether every operation copies a section or entry by VfsPath."""
    return all(
        isinstance(op, Insert) and isinstance(op.content, VfsPath) for op in operations
    )


def _homogeneous_kind(operations: tuple[Operation, ...]) -> type[Operation] | None:
    """Return the shared Operation class when every item in operations has the same type."""
    first_type = type(operations[0])
    return first_type if all(isinstance(op, first_type) for op in operations) else None


def _validate_typed_group(
    base: EditWorkspace,
    op_type: type[Operation] | None,
    operations: tuple[Operation, ...],
) -> bool:
    """Validate a homogeneous Move, Update, or Remove group; return False if unsupported."""
    if op_type is Move:
        _validate_move_group(
            VfsDraft(base), tuple(op for op in operations if isinstance(op, Move))
        )
        return True
    if op_type is Update:
        _validate_update_group(
            base,
            VfsDraft(base),
            tuple(op for op in operations if isinstance(op, Update)),
        )
        return True
    if op_type is Remove:
        _validate_remove_group(
            base,
            VfsDraft(base),
            tuple(op for op in operations if isinstance(op, Remove)),
        )
        return True
    return False


def validate_group(base: EditWorkspace, operations: tuple[Operation, ...]) -> None:
    """Allow homogeneous hunks, moves, section copies, doc updates, or removals."""
    if len(operations) <= 1 or is_hunk_group(operations):
        return
    if _is_section_copy_group(operations):
        return
    if _validate_typed_group(base, _homogeneous_kind(operations), operations):
        return
    raise ConflictError(
        Reason.CONSTRAINT,
        "Only homogeneous moves, section copies, document updates, removals, or patch hunks can be grouped",
    )
