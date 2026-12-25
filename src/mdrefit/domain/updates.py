"""Execute metadata, whole-fragment, scoped, and contextual Update operations on VfsDraft."""

from dataclasses import replace

from ..errors import ConflictError, Reason
from .changes import ChangeOrigin, ReplayMode, TextChange
from .documents import Document, Fragment, MarkdownText, Owner, Section
from .edits import CharOffset, Edit, Edits
from .intents import Update, UpdateContext, UpdateScope
from .matching import is_heading_level_edit, replacement_starts, substitution_edits
from .paths import VfsEntryKind, VfsPath
from .vfs import VfsDraft

__all__ = [
    "apply_update",
    "match_update",
]


def match_update(
    draft: VfsDraft, operation: Update
) -> dict[tuple[VfsPath, Fragment], Edits]:
    """Collect replacement edits per fragment, falling back to full document text when cross-boundary."""
    owner = draft.resolve_owner(operation.target)
    exclusions = (
        draft.document_prose_exclusions(
            draft.documents[draft.physical_file(operation.target)]
        )
        if operation.scope == UpdateScope.PROSE
        else {}
    )
    matches: dict[tuple[VfsPath, Fragment], Edits] = {}
    for path, fragment in draft.fragments(operation.target, operation.scope):
        text = draft.text(path, fragment)
        eligible = replacement_starts(
            text,
            operation,
            excluded=exclusions.get((draft.resolve_owner(path), fragment), ()),
        )
        if eligible:
            matches[path, fragment] = substitution_edits(operation, eligible)
    if operation.scope == UpdateScope.ALL and isinstance(owner, Document):
        full = draft.text(operation.target, Fragment.DOCUMENT)
        full_matches = replacement_starts(full, operation)
        if len(full_matches) != sum(map(len, matches.values())):
            matches = {
                (operation.target, Fragment.DOCUMENT): substitution_edits(
                    operation, full_matches
                )
            }
    return matches


def _compute_metadata_replacement(interior: str, operation: Update) -> tuple[str, int]:
    """Compute replacement frontmatter interior and match count."""
    if operation.old is None:
        return operation.new, 1
    if not operation.old and operation.context is None:
        raise ConflictError(
            Reason.CONSTRAINT, "Metadata insertion requires a proven gap"
        )
    starts = replacement_starts(interior, operation)
    if not starts or (operation.context is not None and len(starts) != 1):
        raise ConflictError(
            Reason.AMBIGUOUS if starts else Reason.MISSING,
            "Metadata selection is not valid",
        )
    result = MarkdownText(interior).apply(substitution_edits(operation, starts)).source
    return result, len(starts)


def _update_metadata(draft: VfsDraft, operation: Update) -> None:
    """Replace matching text (or whole interior when old is None) inside frontmatter."""
    if operation.scope not in (UpdateScope.ALL, UpdateScope.BODY):
        raise ConflictError(Reason.CONSTRAINT, "Metadata requires BODY or ALL scope")
    interior = draft.read_text(operation.target)
    result, count = _compute_metadata_replacement(interior, operation)
    _, owner, _ = draft.metadata_owner(operation.target)
    assert owner.frontmatter is not None
    updated = owner.frontmatter.with_interior(result)
    draft.write_metadata(operation.target, updated.render())
    draft.record_replacements(count if updated.interior != interior else 0)


def _whole_fragment_update(draft: VfsDraft, operation: Update) -> None:
    """Replace an entire document, body, or heading fragment when `operation.old` is None."""
    if operation.scope is UpdateScope.ALL:
        owner = draft.resolve_owner(operation.target)
        if not isinstance(owner, Document):
            raise ConflictError(
                Reason.CONSTRAINT,
                "Omitting 'old' with scope='all' requires a document target",
            )
        current = draft.text(operation.target, Fragment.DOCUMENT)
        draft.splice(
            operation.target,
            Fragment.DOCUMENT,
            (
                Edit(
                    start=CharOffset(0),
                    end=CharOffset(len(current)),
                    text=operation.new,
                ),
            ),
            replay_mode=ReplayMode.EXACT,
            scope=UpdateScope.ALL,
        )
        draft.record_replacements(1 if operation.new != current else 0)
        return
    if operation.scope not in (UpdateScope.BODY, UpdateScope.HEADING):
        raise ConflictError(
            Reason.CONSTRAINT,
            "Omitting 'old' is supported only for ALL, BODY, HEADING, or frontmatter",
        )
    ((path, fragment),) = draft.fragments(operation.target, operation.scope)
    current = draft.text(path, fragment)
    replacement = operation.new
    if fragment == Fragment.HEADING:
        owner = draft.resolve_owner(path)
        assert isinstance(owner, Section)
        replacement = owner.heading.format_replacement(replacement)
    draft.splice(
        path,
        fragment,
        (Edit(start=CharOffset(0), end=CharOffset(len(current)), text=replacement),),
        replay_mode=ReplayMode.EXACT,
        scope=operation.scope,
        allow_level_change=fragment == Fragment.HEADING,
    )
    draft.record_replacements(1 if replacement != current else 0)


def _destination_collisions(draft: VfsDraft, operation: Update) -> int:
    """Count existing occurrences of the replacement text within the same update scope."""
    if not operation.new or operation.new == operation.old:
        return 0
    destinations = match_update(
        draft, replace(operation, old=operation.new, new=operation.old, context=None)
    )
    return sum(map(len, destinations.values()))


def _refresh_retry_owners(draft: VfsDraft, spans: list[tuple[Owner, int, int]]) -> None:
    """Record final post-rename owner paths in retry_owner for earlier body splices."""
    final_addresses = draft.addresses()
    for owner, start, end in spans:
        final_path = final_addresses.get(owner)
        if final_path is None:
            continue
        for slot in draft.slots_slice(start, end):
            change = slot.change
            if isinstance(change, TextChange) and change.after.owner != final_path:
                slot.change = replace(change, retry_owner=final_path)


def _record_direct_replacements(
    draft: VfsDraft, context: UpdateContext | None, spans: list[tuple[Owner, int, int]]
) -> None:
    """Record direct TextChange counts for non-hunk matched updates."""
    if context is not None and context.hunk is not None:
        return
    draft.record_replacements(
        sum(
            isinstance(slot.change, TextChange)
            and slot.change.origin == ChangeOrigin.DIRECT
            for _, start, end in spans
            for slot in draft.slots_slice(start, end)
        )
    )


def _splice_selected_matches(
    draft: VfsDraft,
    operation: Update,
    selected: list[tuple[Owner, Fragment, Edits]],
    context: UpdateContext | None,
) -> list[tuple[Owner, int, int]]:
    """Splice selected matches bottom-up, refreshing addresses only after heading edits."""
    spans: list[tuple[Owner, int, int]] = []
    addresses = draft.addresses()
    for owner, fragment, edits in reversed(selected):
        before_slot = draft.slot_count()
        owner_path = addresses[owner]
        allow_level = (
            fragment == Fragment.HEADING
            and operation.scope == UpdateScope.HEADING
            and is_heading_level_edit(draft.text(owner_path, fragment), edits)
        )
        draft.splice(
            owner_path,
            fragment,
            edits,
            replay_mode=ReplayMode.EXACT if context is not None else ReplayMode.SCOPED,
            scope=operation.scope,
            context=context,
            allow_level_change=allow_level,
        )
        if fragment == Fragment.HEADING:
            addresses = draft.addresses()
        spans.append((owner, before_slot, draft.slot_count()))
    return spans


def _apply_matched_update(draft: VfsDraft, operation: Update) -> None:
    """Locate and splice non-empty scoped or contextual matches from descendants upward."""
    context = operation.context
    if not operation.old and context is None:
        raise ConflictError(Reason.CONSTRAINT, "An insertion requires a unique gap")
    matches = match_update(draft, operation)
    count = sum(map(len, matches.values()))
    if count == 0:
        raise ConflictError(Reason.MISSING, "Replacement text missing")
    if context is not None and count != 1:
        raise ConflictError(
            Reason.AMBIGUOUS, "Context does not uniquely select replacement"
        )
    collisions = _destination_collisions(draft, operation)
    selected: list[tuple[Owner, Fragment, Edits]] = [
        (draft.resolve_owner(path), fragment, edits)
        for (path, fragment), edits in matches.items()
    ]
    spans = _splice_selected_matches(draft, operation, selected, context)
    if any(fragment == Fragment.HEADING for _, fragment, _ in selected):
        _refresh_retry_owners(draft, spans)
    _record_direct_replacements(draft, context, spans)
    if collisions:
        draft.warn(
            f"{collisions} existing destination occurrence(s) of {operation.new!r}; "
            "undo requires exact ownership when values collide"
        )


def apply_update(draft: VfsDraft, operation: Update) -> None:
    """Apply a contextual, whole-fragment, or scoped update and record undo warnings."""
    target_entry = draft.resolve(operation.target)
    if target_entry is not None and target_entry.kind == VfsEntryKind.FRONTMATTER:
        _update_metadata(draft, operation)
        return
    if target_entry is None and operation.target.is_metadata:
        raise ConflictError(Reason.MISSING, f"Metadata missing: {operation.target}")
    if operation.old is None:
        _whole_fragment_update(draft, operation)
        return
    _apply_matched_update(draft, operation)
