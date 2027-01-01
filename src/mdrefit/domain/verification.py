"""Verify reviewed sites before applying and committed effects on retry."""

from collections import defaultdict
from collections.abc import Iterable, Iterator
from functools import cache

from ..errors import ConflictError, Reason
from .changes import (
    ChangeSet,
    ConsumedDocument,
    DerivedKind,
    FrontmatterChange,
    PhysicalAction,
    PhysicalChange,
    PlacedSection,
    ReferencePhase,
    Relocation,
    ReplayMode,
    SubtreeChange,
    TextChange,
    TextSlice,
)
from .documents import Document, Fragment, collect_addresses
from .draft import VfsDraft
from .edits import CharOffset, apply_edits
from .frontmatter import Frontmatter
from .intents import MoveKind, Patch, Step, UpdateScope
from .link_checks import verify_anchor_slugs, verify_link_destinations
from .links import relabeled_destinations
from .matching import (
    context_position,
    exact_position,
    resolve_inverse,
    scoped_locator,
)
from .paths import VfsPath
from .restore import resolve_owned
from .v4a import anchor_context
from .workspace import VfsEntryKind

__all__ = [
    "indexed_paths",
    "verify_committed_step",
    "verify_created_entry",
    "verify_reviewed_step",
    "verify_vacant_destinations",
]


def _verify_reviewed_text_change(old: TextChange, new: TextChange) -> None:
    """Ensure a shifted derived link, contextual edit, or scoped edit still matches its reviewed site."""
    derived_link = old.derived_kind == DerivedKind.LINK_REPAIR
    relabeled = relabeled_destinations(old.source, new.source) if derived_link else {}
    same_source = old.source == new.source
    locate = scoped_locator(new.source, new.excluded)
    for edit, live in zip(old.edits, new.edits, strict=True):
        if same_source and edit.start == live.start:
            continue
        before = old.before_slice(edit)
        if derived_link:
            matched = exact_position(new.source, before, relabeled=relabeled)
        elif old.context is not None:
            matched = context_position(new.source, before)
        else:
            matched = locate(before, edit.text)
        if matched != live.start:
            raise ConflictError(
                Reason.MODIFIED, "Reviewed contextual occurrence changed"
            )


def _require_vacant(draft: VfsDraft, path: VfsPath) -> None:
    if (entry := draft.namespace.occupied_entry(path)) is not None:
        raise ConflictError.occupied(str(path), str(entry.path))


def _vacant_destinations(
    effects: ChangeSet, created_receivers: Iterable[VfsPath]
) -> Iterator[VfsPath]:
    for change in effects.write_set:
        if (
            isinstance(change, PhysicalChange)
            and change.action is PhysicalAction.RESTORE
        ):
            yield from change.paths()
    for move in effects.resolved_moves:
        if move.kind is MoveKind.EXTRACT_SECTION:
            yield move.destination.path
    yield from created_receivers


def verify_vacant_destinations(
    draft: VfsDraft,
    effects: ChangeSet,
    *,
    created_receivers: Iterable[VfsPath] = (),
) -> None:
    """Reject previously vacant move, extraction, or creation destinations that are now occupied."""
    for change in effects.write_set:
        if (
            isinstance(change, Relocation)
            and change.source != change.destination
            and (occupied := draft.namespace.occupied_entry(change.destination))
            is not None
            and occupied.path != change.source
            and not draft.namespace.is_same_entry(change.source, occupied.path)
        ):
            raise ConflictError.occupied(str(change.destination), str(occupied.path))
    for dest in _vacant_destinations(effects, created_receivers):
        _require_vacant(draft, dest)


def verify_reviewed_step(step: Step, preview: ChangeSet, effects: ChangeSet) -> None:
    """Require the same structure, edit sites and scoped match counts."""
    if (
        effects.anchor_changes != preview.anchor_changes
        or effects.exposed_definitions != preview.exposed_definitions
        or effects.effect_signatures() != preview.effect_signatures()
        or effects.resolved_moves != preview.resolved_moves
    ):
        raise ConflictError(Reason.MODIFIED, "Reviewed structural effect changed")
    _verify_reviewed_context(step, preview, effects)
    if preview.target_counts and effects.target_counts != preview.target_counts:
        raise ConflictError(Reason.MODIFIED, "Scoped selection changed")


def _verify_reviewed_context(step: Step, preview: ChangeSet, live: ChangeSet) -> None:
    """Recheck each paired text change according to how it was staged."""
    for old, new in zip(preview.write_set, live.write_set, strict=True):
        if not isinstance(old, TextChange) or not isinstance(new, TextChange):
            continue
        if isinstance(step.operation, Patch) and old.derived_kind is None:
            _verify_hunks(step.operation, old, new)
        elif (
            old.derived_kind == DerivedKind.LINK_REPAIR
            or old.context is not None
            or (old.replay_mode is ReplayMode.SCOPED and old.scope is not None)
        ):
            _verify_reviewed_text_change(old, new)


def _hunk_sites(change: TextChange) -> list[tuple[VfsPath, Fragment, int]]:
    """Keep the owner and length of each fragment covered by the ordered hunks."""
    document = Document.from_markdown(change.source)
    addresses = collect_addresses({change.owner: document})
    fragments = document.fragment_offsets()
    owner, fragment, text, offset = next(fragments)
    sites: list[tuple[VfsPath, Fragment, int]] = []
    for edit in change.edits:
        # A pure insertion belongs to the gap after the preceding fragment.
        position = edit.start - 1 if edit.start == edit.end else edit.start
        while offset + len(text) <= position:
            owner, fragment, text, offset = next(fragments)
        start: int = edit.start
        while True:
            end = min(offset + len(text), edit.end)
            sites.append((addresses[owner], fragment, end - start))
            if end == edit.end:
                break
            start = end
            owner, fragment, text, offset = next(fragments)
    return sites


def _verify_hunks(patch: Patch, old: TextChange, new: TextChange) -> None:
    """Recheck V4A hunks on whole documents, section bodies and reference blocks."""
    # An empty section can need a heading separator before the first hunk.
    if old.fragment is Fragment.HEADING or old.source == new.source:
        return
    if old.fragment is Fragment.DOCUMENT and _hunk_sites(old) != _hunk_sites(new):
        raise ConflictError(Reason.MODIFIED, "Reviewed V4A section changed")
    anchors = frozenset(anchor for hunk in patch.hunks for anchor in hunk.anchors)
    for reviewed, current in zip(old.edits, new.edits, strict=True):
        _verify_hunk_position(
            old.before_slice(reviewed), new.before_slice(current), anchors
        )


def _verify_hunk_position(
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


def indexed_paths(
    draft: VfsDraft,
    changes: ChangeSet,
    phase: ReferencePhase,
) -> tuple[VfsPath, ...]:
    """Bind indexed references to staged inputs or their surviving published files."""
    referenced = changes.referenced_paths(phase)
    owners = dict.fromkeys(
        draft.bindings.physical_file(path) for path in referenced if path.has_occurrence
    )
    if phase is ReferencePhase.APPLY:
        return tuple(owners)
    # Undo has already reversed later renames. Restored donors have no live postimage.
    return tuple(
        origin
        for path in owners
        if not draft.namespace.is_created(path)
        and (origin := draft.namespace.origin_of(path)) is not None
    )


def verify_created_entry(live: VfsDraft, path: VfsPath, kind: VfsEntryKind) -> None:
    """Require a created physical entry to retain its reviewed kind on retry or undo."""
    entry = live.bindings.resolve(path)
    if entry is None or entry.kind is not kind:
        label = "directory" if kind is VfsEntryKind.DIRECTORY else "file"
        raise ConflictError(
            Reason.MODIFIED, f"Created {label} missing or changed: {path}"
        )


def _verify_physical_change(live: VfsDraft, change: PhysicalChange) -> None:
    """Confirm removed physical entries stay absent and created physical entries still exist on retry."""
    if change.action is PhysicalAction.RESTORE:
        for directory in change.directories:
            verify_created_entry(live, directory, VfsEntryKind.DIRECTORY)
        for item in change.files:
            verify_created_entry(live, item.path, VfsEntryKind.for_file(item.path))
        return
    for path in change.paths():
        if (entry := live.namespace.occupied_entry(path)) is not None:
            raise ConflictError.occupied(
                str(path), str(entry.path), role="Removed path"
            )


def _verify_text_changes(
    draft: VfsDraft, effects: ChangeSet
) -> list[tuple[TextSlice, CharOffset]]:
    """Verify committed TextChanges, stepping backward per `(owner, fragment)` for multi-splice runs."""
    groups: defaultdict[tuple[VfsPath, Fragment], list[TextChange]] = defaultdict(list)
    for change in effects.text_changes():
        path = change.retry_owner or change.final_owner
        groups[path, change.fragment].append(change)
    links: list[tuple[TextSlice, CharOffset]] = []
    prose = cache(Document.prose_exclusions)
    for (path, fragment), group in groups.items():
        bound = draft.bindings.bind_owner(path)
        owner = bound.owner
        current = fragment.read(owner)
        while group:
            change = group.pop()
            excluded = ()
            if change.scope is UpdateScope.PROSE:
                excluded = prose(bound.document).get((owner, fragment), ())
            edits, endpoints = resolve_inverse(change, current, excluded, retry=True)
            links.extend(endpoints)
            if group:
                current = apply_edits(current, edits)
    return links


def verify_committed_step(draft: VfsDraft, effects: ChangeSet) -> None:
    """Check one postimage before reconstructing the preceding step."""
    draft.bindings.load_documents(
        draft.bindings.resolve_operand_files(
            effects.referenced_paths(ReferencePhase.RETRY)
        ),
        discover_links=False,
    )
    frontmatter_images: dict[VfsPath, Frontmatter | None] = {}
    for change in reversed(effects.write_set):
        if isinstance(change, ConsumedDocument):
            draft.namespace.verify_vacant_file(change.path)
            draft.bindings.resolve_owner(change.receiver)
            verify_anchor_slugs(
                draft.bindings.reference_documents(),
                (item.after for item in change.merged_anchors),
            )
        elif isinstance(change, FrontmatterChange):
            if change.document in frontmatter_images:
                current = frontmatter_images[change.document]
            else:
                doc = draft.bindings.resolve_owner(change.document)
                assert isinstance(doc, Document)
                current = doc.frontmatter
            frontmatter_images[change.document] = change.inverse().apply(current)
        elif isinstance(change, SubtreeChange) and isinstance(
            change.after, PlacedSection
        ):
            resolve_owned(draft, change.after)
        elif isinstance(change, PhysicalChange):
            _verify_physical_change(draft, change)
    links = _verify_text_changes(draft, effects)
    documents = draft.bindings.reference_documents()
    verify_link_destinations(documents, links)
    verify_anchor_slugs(
        documents,
        (item.after for item in effects.anchor_changes),
    )
