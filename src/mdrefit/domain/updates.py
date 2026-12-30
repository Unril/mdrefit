"""Execute metadata, whole-fragment, scoped, and contextual Update operations on VfsDraft."""

from collections import Counter
from collections.abc import Iterator
from dataclasses import replace

from ..errors import ConflictError, Reason
from .changes import ChangeSet, DerivedKind, ReplayMode
from .documents import (
    Document,
    Fragment,
    Owner,
    ProseExclusions,
    Section,
    TextSplice,
    heading_separator,
)
from .draft import BoundOwner, VfsDraft
from .edits import CharOffset, Edit, apply_edits
from .intents import Update, UpdateScope
from .markdown import OpenFence
from .matching import is_heading_level_edit, replacement_starts, substitution_edits
from .paths import VfsPath
from .text import missing_blank_separator

__all__ = [
    "apply_update",
    "file_link_endpoints",
    "join_empty_body",
    "review_update",
]


def file_link_endpoints(update: Update) -> tuple[VfsPath, VfsPath]:
    """Parse and validate non-root workspace-relative endpoints for a FILE_LINK update."""
    assert update.old
    old, new = VfsPath.parse(update.old), VfsPath.parse(update.replacement)
    if not old.parts or not new.parts:
        raise ConflictError(
            Reason.CONSTRAINT, "FILE_LINK needs workspace-relative file paths"
        )
    old.physical_parts()
    new.physical_parts()
    return old, new


type _Match = tuple[Owner, Fragment, list[int]]


def _fragments(
    owner: Owner, scope: UpdateScope
) -> Iterator[tuple[Owner, Fragment, str]]:
    """Select direct heading or body text, or walk the selected subtree in source order."""
    if scope == UpdateScope.HEADING:
        if not isinstance(owner, Section):
            raise ConflictError(
                Reason.CONSTRAINT, "A heading update requires a section"
            )
        yield owner, Fragment.HEADING, owner.heading.source
        return
    if scope == UpdateScope.BODY:
        fragment = Fragment.PREAMBLE if isinstance(owner, Document) else Fragment.BODY
        yield owner, fragment, owner.body
        return
    for node, fragment, text in owner.fragments():
        if scope != UpdateScope.PROSE or fragment != Fragment.HEADING:
            yield node, fragment, text


def _match_count(matches: list[_Match]) -> int:
    """Count occurrences across the selected fragments."""
    return sum(len(starts) for _, _, starts in matches)


def _match_update(
    owner: Owner, operation: Update, exclusions: ProseExclusions | None
) -> list[_Match]:
    """Keep offsets on their owners unless a document match crosses fragment boundaries."""
    if operation.target.is_references:
        assert isinstance(owner, Document)
        starts = replacement_starts(owner.references, operation)
        return [(owner, Fragment.REFERENCES, starts)] if starts else []
    heading = owner.heading if isinstance(owner, Section) else None
    matches: list[_Match] = []
    for node, fragment, text in _fragments(owner, operation.scope):
        eligible = replacement_starts(
            text,
            operation,
            heading=heading,
            excluded=exclusions[node, fragment] if exclusions is not None else (),
        )
        if eligible:
            matches.append((node, fragment, eligible))
    if operation.scope == UpdateScope.ALL and isinstance(owner, Document):
        full_matches = replacement_starts(owner.markdown(), operation)
        if len(full_matches) != _match_count(matches):
            return [(owner, Fragment.DOCUMENT, full_matches)]
    return matches


def _match_scope(bound: BoundOwner, operation: Update) -> ProseExclusions | None:
    """Use the same protection spans for replacement, collision checks and replay."""
    return (
        bound.document.prose_exclusions()
        if operation.scope == UpdateScope.PROSE
        else None
    )


def review_update(draft: VfsDraft, operation: Update, effects: ChangeSet) -> ChangeSet:
    """Capture remaining matches and direct replacements after all link repairs."""
    if operation.is_trackable and operation.old and not effects.edits_heading:
        bound = draft.bind_owner(operation.target)
        exclusions = _match_scope(bound, operation)
        count = _match_count(_match_update(bound.owner, operation, exclusions))
        effects = replace(effects, target_counts={operation.target: count})
    if effects.replacements is None:
        return effects.with_direct_replacements()
    return effects


def _metadata_replacement(interior: str, operation: Update) -> tuple[str, int]:
    """Replace all or part of the frontmatter interior."""
    if operation.old is None:
        return operation.replacement, 1
    starts = replacement_starts(interior, operation)
    if not starts or (operation.context is not None and len(starts) != 1):
        raise ConflictError(
            Reason.AMBIGUOUS if starts else Reason.MISSING,
            "Metadata selection is not valid",
        )
    result = apply_edits(interior, substitution_edits(operation, starts))
    return result, len(starts)


def _update_metadata(draft: VfsDraft, operation: Update) -> None:
    """Replace matching text (or whole interior when old is None) inside frontmatter."""
    bound = draft.bind_block(operation.target)
    if operation.scope not in (UpdateScope.ALL, UpdateScope.BODY):
        raise ConflictError(Reason.CONSTRAINT, "Metadata requires BODY or ALL scope")
    metadata = bound.document.frontmatter
    assert metadata is not None
    interior = metadata.interior
    result, count = _metadata_replacement(interior, operation)
    updated = metadata.with_interior(result)
    draft.replace_block(bound, Fragment.FRONTMATTER, updated.render())
    draft.step.record_replacements(count if updated.interior != interior else 0)


def join_empty_body(draft: VfsDraft, bound: BoundOwner) -> bool:
    """Keep the missing LF on the preceding heading or metadata block for undo."""
    owner, fragment = bound.owner.direct_tail()
    if fragment not in (Fragment.HEADING, Fragment.FRONTMATTER):
        return False
    source = fragment.read(owner)
    if source.endswith("\n"):
        return False
    end = CharOffset(len(source))
    draft.splice(
        bound.addresses()[owner],
        fragment,
        (Edit(start=end, end=end, text="\n"),),
        owner=owner,
        replay_mode=ReplayMode.EXACT,
        derived_kind=DerivedKind.SEPARATOR,
    )
    return True


def _body_separator(document: Document, owner: Owner, replacement: str) -> str:
    """Protect the next heading or closing definitions from the replacement body."""
    if (following := document.following_heading(owner)) is not None:
        fence = OpenFence.at_end(replacement)
        if following.style == "setext" and fence is None:
            return missing_blank_separator(replacement)
        return heading_separator(replacement, fence)
    return missing_blank_separator(replacement) if document.references else ""


def _whole_fragment_update(
    draft: VfsDraft, bound: BoundOwner, operation: Update
) -> None:
    """Replace an entire document, body, or heading fragment when `operation.old` is None."""
    owner = bound.owner
    if operation.target.is_references:
        fragment, current = Fragment.REFERENCES, bound.document.references
    elif operation.scope is UpdateScope.ALL:
        if not isinstance(owner, Document):
            raise ConflictError(
                Reason.CONSTRAINT,
                "Omitting 'old' with scope='all' requires a document target",
            )
        fragment, current = Fragment.DOCUMENT, owner.markdown()
    else:
        ((_, fragment, current),) = _fragments(owner, operation.scope)
    replacement = operation.replacement
    if bound.document.starts_file(owner, fragment):
        replacement = replacement.removeprefix("\ufeff")
    if fragment == Fragment.REFERENCES:
        draft.replace_block(bound, fragment, replacement)
        draft.step.record_replacements(int(replacement != current))
        return
    if fragment == Fragment.HEADING:
        assert isinstance(owner, Section)
        replacement = owner.heading.format_replacement(replacement)
    elif fragment in (Fragment.BODY, Fragment.PREAMBLE) and replacement:
        replacement += _body_separator(bound.document, owner, replacement)
    if not current and replacement:
        join_empty_body(draft, bound)
    draft.splice(
        operation.target,
        fragment,
        (Edit(start=CharOffset(0), end=CharOffset(len(current)), text=replacement),),
        owner=owner,
        replay_mode=ReplayMode.EXACT,
        scope=operation.scope,
        allow_level_change=fragment == Fragment.HEADING,
    )
    draft.step.record_replacements(1 if replacement != current else 0)


def _record_replacements(
    draft: VfsDraft,
    owner: Owner,
    operation: Update,
    exclusions: ProseExclusions | None,
    splices: list[TextSplice],
) -> None:
    """Count changes and check collisions using the text each splice will write."""
    replacements = Counter(
        edit.text
        for splice in splices
        for edit in splice.edits
        if edit.text != operation.old
    )
    draft.step.record_replacements(replacements.total())
    for text in replacements:
        if not text:
            continue
        destination = replace(operation, old=text, context=None)
        collisions = _match_count(_match_update(owner, destination, exclusions))
        if collisions:
            draft.step.warn(
                f"{operation.target}: {collisions} existing destination occurrence(s) of {text!r}; "
                "undo requires exact ownership when values collide"
            )


def _splice_selected_matches(
    draft: VfsDraft,
    bound: BoundOwner,
    operation: Update,
    splices: list[TextSplice],
) -> None:
    """Splice selected matches bottom-up, refreshing addresses only after heading edits."""
    context = operation.context
    addresses = bound.addresses()
    for owner, fragment, edits in splices:
        owner_path = addresses[owner]
        allow_level = (
            fragment == Fragment.HEADING
            and operation.scope == UpdateScope.HEADING
            and isinstance(owner, Section)
            and is_heading_level_edit(owner.heading, edits)
        )
        draft.splice(
            owner_path,
            fragment,
            edits,
            owner=owner,
            replay_mode=ReplayMode.EXACT if context is not None else ReplayMode.SCOPED,
            scope=operation.scope,
            context=context,
            allow_level_change=allow_level,
        )
        if fragment == Fragment.HEADING:
            addresses.update(bound.addresses())


def _validate_match_count(owner: Owner, operation: Update, count: int) -> None:
    """Explain which target failed without echoing potentially large input text."""
    if count == 0:
        detail = f"No match in {operation.target} (scope={operation.scope.value})."
        if (
            operation.scope == UpdateScope.BODY
            and isinstance(owner, Document)
            and not operation.target.is_references
        ):
            detail += " Document body covers only text before the first heading. Target a section or use scope=prose."
        raise ConflictError(Reason.MISSING, detail)
    if operation.context is not None and count != 1:
        raise ConflictError(
            Reason.AMBIGUOUS,
            f"Context does not uniquely select replacement in {operation.target} ({count} matches)",
        )


def _apply_matched_update(
    draft: VfsDraft, bound: BoundOwner, operation: Update
) -> None:
    """Locate and splice non-empty scoped or contextual matches from descendants upward."""
    owner = bound.owner
    exclusions = _match_scope(bound, operation)
    matches = _match_update(owner, operation, exclusions)
    _validate_match_count(owner, operation, _match_count(matches))
    splices = [
        TextSplice(
            node,
            fragment,
            substitution_edits(
                operation,
                starts,
                at_file_start=bound.document.starts_file(node, fragment),
            ),
        )
        for node, fragment, starts in reversed(matches)
    ]
    _record_replacements(draft, owner, operation, exclusions, splices)
    if exclusions is None:
        _splice_selected_matches(draft, bound, operation, splices)
    else:
        draft.splice_prose(
            bound.document, splices, exclusions, context=operation.context
        )


def apply_update(draft: VfsDraft, operation: Update) -> None:
    """Apply a contextual, whole-fragment, or scoped update and record undo warnings."""
    if operation.target.is_references:
        if operation.scope not in (UpdateScope.ALL, UpdateScope.BODY):
            raise ConflictError(
                Reason.CONSTRAINT, "References require BODY or ALL scope"
            )
        bound = draft.bind_block(operation.target)
    elif operation.target.is_metadata:
        _update_metadata(draft, operation)
        return
    else:
        bound = draft.bind_owner(operation.target)
    if operation.old is None:
        _whole_fragment_update(draft, bound, operation)
        return
    _apply_matched_update(draft, bound, operation)
