"""Plan isolated transactions, build storage-neutral BatchSpecs, and guard replay."""

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from ._compat import freeze
from .common import MAX_UNDO_PAYLOAD_BYTES
from .domain.changes import (
    BatchPreview,
    ChangeOrigin,
    ChangeSet,
    ConsumedDocument,
    DerivedKind,
    FileDigest,
    PhysicalAction,
    PhysicalChange,
    PlacedSection,
    Relocation,
    RemovedFile,
    SubtreeChange,
    TextChange,
    TextSlice,
    WrapperAction,
    WrapperChange,
)
from .domain.documents import Fragment
from .domain.edits import CharOffset
from .domain.intents import Insert, Move, MoveKind, Operation, Update, UpdateScope
from .domain.link_checks import verify_anchor_slugs, verify_link_destinations
from .domain.paths import (
    VfsDestination,
    VfsEntryKind,
    VfsPath,
    validate_glob,
    walk_filtered_tree,
)
from .domain.preview import Diff, PreviewOptions, render_preview
from .domain.replay import stage_inverse, target_counts
from .domain.restore import resolve_owned, verify_wrapper_effect
from .domain.staging import stage
from .domain.verification import (
    indexed_paths,
    validate_group,
    verify_physical_change,
    verify_reviewed_context,
    verify_reviewed_hunks,
    verify_text_effect,
    verify_text_effect_on,
)
from .domain.vfs import VfsDraft
from .errors import (
    ConflictError,
    Reason,
    StorageError,
    StorageErrorCode,
)
from .storage.batch import (
    BatchSpec,
    FileBatch,
    FileRemoveSpec,
    FileWriteSpec,
    PhysicalEvidence,
    WriteOrderSpec,
)
from .storage.filesystem import Snapshot, StorageSession, session

__all__ = [
    "CommitCandidate",
    "CommittedTransaction",
    "PendingTransaction",
    "ReviewFingerprint",
    "TransactionRecord",
    "ValidatedCommit",
    "ValidatedUndo",
    "plan",
    "propose",
    "undo_logical",
    "undo_relocation",
]


def _count_operation_bytes(operations: tuple[Operation, ...]) -> int:
    """Count UTF-8 bytes of operation payload strings (Insert.content, Update.old, Update.new)."""
    total = 0
    for op in operations:
        if isinstance(op, Insert) and isinstance(op.content, str):
            total += len(op.content.encode("utf-8"))
        elif isinstance(op, Update):
            if op.old is not None:
                total += len(op.old.encode("utf-8"))
            total += len(op.new.encode("utf-8"))
            if op.context is not None:
                total += len(op.context.before.encode("utf-8"))
                total += len(op.context.after.encode("utf-8"))
    return total


def _subtree_change_bytes(change: SubtreeChange) -> int:
    """Count UTF-8 bytes of text endpoints stored on a SubtreeChange."""
    total = 0
    for endpoint in (change.before, change.after):
        if isinstance(endpoint, ConsumedDocument):
            total += len(endpoint.text.encode("utf-8"))
        elif isinstance(endpoint, PlacedSection):
            total += len(endpoint.source.encode("utf-8"))
    return total


def _check_undo_payload_size(
    effects: ChangeSet, operations: tuple[Operation, ...]
) -> None:
    """Enforce unified MAX_UNDO_PAYLOAD_BYTES across binary, text, and op strings."""
    unique_sources: set[str] = set()
    total = _count_operation_bytes(operations)
    for change in effects.write_set:
        if isinstance(change, PhysicalChange):
            total += sum(len(item.raw) for item in change.files)
        elif isinstance(change, TextChange):
            unique_sources.add(change.before.source)
            unique_sources.add(change.after.source)
        elif isinstance(change, SubtreeChange):
            total += _subtree_change_bytes(change)
        elif isinstance(change, WrapperChange):
            total += len(change.heading_text.encode("utf-8"))
    total += sum(len(src.encode("utf-8")) for src in unique_sources)
    if total > MAX_UNDO_PAYLOAD_BYTES:
        raise StorageError(
            StorageErrorCode.FILE_TOO_LARGE,
            "Transaction undo payload exceeds 20 MiB limit",
        )


def _walk_relocation_members(fs: StorageSession, root: VfsPath) -> tuple[VfsPath, ...]:
    """List sorted physical member paths under a relocation source root."""
    entries = walk_filtered_tree(
        root,
        resolve=fs.resolve,
        path_of=lambda entry: entry.path,
        is_dir=lambda entry: entry.kind is VfsEntryKind.DIRECTORY,
        children=lambda path: fs.list_children(path, include_ignored=True),
        is_ignored=lambda _path: False,
        include_ignored=True,
    )
    return tuple(sorted((entry.path for entry in entries), key=str))


def _capture_fingerprint(fs: StorageSession, effects: ChangeSet) -> ReviewFingerprint:
    """Capture compact relocation inventories, merge donor digests, and ambiguous-base digests."""
    relocations: dict[VfsPath, tuple[VfsPath, ...]] = {}
    merge_donors: list[VfsPath] = []
    for change in effects.write_set:
        if isinstance(change, Relocation):
            relocations[change.source] = _walk_relocation_members(fs, change.source)
        elif isinstance(change, SubtreeChange) and isinstance(
            change.before, ConsumedDocument
        ):
            merge_donors.append(change.before.path)
    ambiguous = fs.capture_exact_files(indexed_paths(effects, inverse=False))
    donor_digests = fs.capture_exact_files(merge_donors)
    return ReviewFingerprint(
        relocation_inventories=freeze(relocations),
        merge_donor_digests=donor_digests,
        ambiguous_base=ambiguous,
    )


def _spec_file_of(vfs_path: VfsPath, known: frozenset[VfsPath]) -> VfsPath:
    """Return the owning physical file VfsPath for a path inside known outputs."""
    return next(
        (prefix for prefix in vfs_path.prefixes() if prefix in known),
        vfs_path.physical_prefix,
    )


def _spec_dependencies(
    effects: ChangeSet, known: frozenset[VfsPath]
) -> tuple[WriteOrderSpec, ...]:
    """Derive cross-file donor->receiver write ordering specs from subtree transfers."""
    result: list[WriteOrderSpec] = []
    for change in effects.write_set:
        if not isinstance(change, SubtreeChange):
            continue
        if not isinstance(change.before, (PlacedSection, ConsumedDocument)):
            continue
        if not isinstance(change.after, (PlacedSection, ConsumedDocument)):
            continue
        donor = _spec_file_of(change.before.path, known)
        receiver = _spec_file_of(change.after.path, known)
        if donor != receiver:
            result.append(WriteOrderSpec(donor=donor, receiver=receiver))
    return tuple(result)


def _spec_absent_guards(effects: ChangeSet) -> tuple[VfsPath, ...]:
    """Collect deduplicated destination paths that must remain absent on physical restore."""
    return tuple(
        dict.fromkeys(
            path
            for change in effects.write_set
            if isinstance(change, PhysicalChange)
            and change.action is PhysicalAction.RESTORE
            for path in (
                change.path,
                *change.directories,
                *(f.path for f in change.files),
            )
        )
    )


def _verify_and_capture_donors(
    base: StorageSession, effects: ChangeSet
) -> Mapping[VfsPath, FileDigest]:
    """Verify staged merge donor text against base before capturing exact removal digests."""
    donor_changes = tuple(
        change.before
        for change in effects.write_set
        if isinstance(change, SubtreeChange)
        and isinstance(change.before, ConsumedDocument)
    )
    for donor in donor_changes:
        if base.read_text(donor.path) != donor.text:
            raise ConflictError(Reason.MODIFIED, f"Merge donor changed: {donor.path}")
    return base.capture_exact_files(tuple(donor.path for donor in donor_changes))


def _build_batch_spec(
    draft: VfsDraft,
    effects: ChangeSet,
    base: StorageSession,
    *,
    cleanup_dirs: tuple[VfsPath, ...] = (),
) -> BatchSpec:
    """Translate pure virtual draft outputs and logical ChangeSet into storage-neutral BatchSpec."""
    outputs = draft.outputs()
    removed_dirs = set(outputs.removed_directories)
    writes = tuple(
        FileWriteSpec(
            path=path,
            content=text,
            format_source=outputs.format_sources.get(path),
        )
        for path, text in outputs.documents.items()
        if path not in removed_dirs
    )
    restores = tuple(
        RemovedFile(path=path, raw=raw)
        for path, raw in outputs.raw_files.items()
        if path not in removed_dirs
    )
    donor_digests = _verify_and_capture_donors(base, effects)
    removals = tuple(
        FileRemoveSpec(path=path, expected_digest=donor_digests.get(path))
        for path in outputs.removed_files
        if path not in removed_dirs
    )
    known = frozenset(
        outputs.documents.keys() | outputs.raw_files.keys() | outputs.removed_files
    )
    return BatchSpec(
        writes=writes,
        removals=removals,
        restores=restores,
        relocations=outputs.relocations,
        created_directories=outputs.created_directories,
        removed_directories=outputs.removed_directories,
        cleanup_dirs=cleanup_dirs,
        absent_guards=_spec_absent_guards(effects),
        write_dependencies=_spec_dependencies(effects, known),
    )


def _count_direct_text_changes(effects: ChangeSet) -> int:
    """Count direct TextChange entries recorded in effects."""
    return sum(
        isinstance(change, TextChange) and change.origin is ChangeOrigin.DIRECT
        for change in effects.write_set
    )


def _with_replacement_counts(
    effects: ChangeSet, operations: tuple[Operation, ...]
) -> ChangeSet:
    """Populate direct replacement count for non-hunk updates when unset."""
    if effects.replacements is not None:
        return effects
    if operations and all(
        isinstance(op, Update) and (op.context is None or op.context.hunk is None)
        for op in operations
    ):
        return replace(effects, replacements=_count_direct_text_changes(effects))
    return effects


_DEFAULT_PREVIEW = PreviewOptions()


@dataclass(frozen=True, slots=True, kw_only=True)
class CommitCandidate:
    """Pair logical effects with the storage layer's compiled publication batch."""

    effects: ChangeSet
    batch: FileBatch

    @property
    def has_writes(self) -> bool:
        """Return True when the batch writes files, moves entries, edits dirs, or cleans up dirs."""
        return not self.batch.is_empty()

    def batch_preview(self) -> BatchPreview:
        """Return pure virtual diff and directory descriptors for preview rendering."""
        return self.batch.to_preview()

    def render_preview(self, preview: PreviewOptions = _DEFAULT_PREVIEW) -> Diff:
        """Render a 5-level preview with full transaction line statistics."""
        return render_preview(self.effects, self.batch_preview(), preview)

    @classmethod
    def from_draft(
        cls,
        draft: VfsDraft,
        base: StorageSession,
        *,
        prior: PhysicalEvidence | None = None,
        cleanup_dirs: tuple[VfsPath, ...] = (),
    ) -> CommitCandidate:
        """Compile a guarded FileBatch from a staged draft via StorageSession.compile(BatchSpec)."""
        raw_effects = draft.changes()
        spec = _build_batch_spec(draft, raw_effects, base, cleanup_dirs=cleanup_dirs)
        batch = base.compile(spec, prior=prior)
        changes = raw_effects.write_set if not batch.is_empty() else ()
        return cls(effects=replace(raw_effects, write_set=changes), batch=batch)


@dataclass(frozen=True, slots=True, kw_only=True)
class ReviewFingerprint:
    """Compact preview verification fingerprint paired with effects on PendingTransaction."""

    relocation_inventories: Mapping[VfsPath, tuple[VfsPath, ...]] = field(
        default_factory=lambda: freeze({})
    )
    merge_donor_digests: Mapping[VfsPath, FileDigest] = field(
        default_factory=lambda: freeze({})
    )
    ambiguous_base: Mapping[VfsPath, FileDigest] = field(
        default_factory=lambda: freeze({})
    )

    def __post_init__(self) -> None:
        """Freeze fingerprint mappings against caller mutation."""
        object.__setattr__(
            self, "relocation_inventories", freeze(dict(self.relocation_inventories))
        )
        object.__setattr__(
            self, "merge_donor_digests", freeze(dict(self.merge_donor_digests))
        )
        object.__setattr__(self, "ambiguous_base", freeze(dict(self.ambiguous_base)))


def propose(
    base: Snapshot | StorageSession,
    operations: tuple[Operation, ...],
    *,
    repair_links: bool = True,
    include_ignored_glob: str | None = None,
    prior: PhysicalEvidence | None = None,
) -> tuple[CommitCandidate, tuple[Operation, ...]]:
    """Stage operations into a CommitCandidate and return `(candidate, matched_operations)`."""
    fs = session(base)
    cleanup_dirs = fs.undo_scope(prior).cleanup_dirs if prior is not None else ()
    staged = stage(
        fs,
        operations,
        repair_links=repair_links,
        include_ignored_glob=include_ignored_glob,
        cleanup_dirs=cleanup_dirs,
    )
    draft = staged.draft
    matched = staged.matched_operations or operations
    result = CommitCandidate.from_draft(
        draft, fs, prior=prior, cleanup_dirs=staged.cleanup_dirs
    )
    verify_anchor_slugs(
        draft.reference_documents(),
        {change.after.path: change.after.slug for change in staged.anchor_changes},
    )
    effects = replace(result.effects, anchor_changes=staged.anchor_changes)
    if not effects.edits_heading and all(
        isinstance(op, Update) and op.is_trackable for op in matched
    ):
        effects = replace(effects, target_counts=target_counts(draft, matched))
    effects = _with_replacement_counts(effects, matched)
    return replace(result, effects=effects), matched


def _check_vacant_destinations(fs: StorageSession, effects: ChangeSet) -> None:
    """Reject previously vacant move/extraction destinations that are now occupied."""
    for change in effects.write_set:
        if (
            isinstance(change, Relocation)
            and change.source != change.destination
            and (occupied := fs.occupied_entry(change.destination)) is not None
            and occupied.path != change.source
            and not fs.is_same_entry(change.source, occupied.path)
        ):
            raise ConflictError(
                Reason.OCCUPIED, f"Destination occupied: {change.destination}"
            )
    for move in effects.resolved_moves:
        if move.kind is MoveKind.EXTRACT_SECTION:
            dest = move.destination.path.physical_prefix
            if fs.occupied_entry(dest) is not None:
                raise ConflictError(Reason.OCCUPIED, f"Destination occupied: {dest}")


def _verify_relocation_fingerprints(
    fs: StorageSession, fingerprint: ReviewFingerprint
) -> None:
    """Confirm no children were added or removed under any reviewed relocation root."""
    for source, expected in fingerprint.relocation_inventories.items():
        actual = _walk_relocation_members(fs, source)
        if actual != expected:
            raise ConflictError(
                Reason.MODIFIED, f"Relocation inventory changed: {source}"
            )


@dataclass(frozen=True, slots=True, kw_only=True)
class PendingTransaction:
    """Immutable reviewed preview waiting for apply, discard, or TTL expiry."""

    operations: tuple[Operation, ...]
    effects: ChangeSet
    fingerprint: ReviewFingerprint = field(default_factory=ReviewFingerprint)
    include_ignored_glob: str | None = None
    repair_links: bool = True

    def revalidate(self, live: Snapshot | StorageSession) -> ValidatedCommit:
        """Revalidate fingerprint and staged effects against live state."""
        fs = session(live)
        fs.verify_exact_files(
            self.fingerprint.merge_donor_digests, reason=Reason.MODIFIED
        )
        fs.verify_exact_files(self.fingerprint.ambiguous_base, reason=Reason.AMBIGUOUS)
        _verify_relocation_fingerprints(fs, self.fingerprint)
        _check_vacant_destinations(fs, self.effects)
        candidate, matched = propose(
            fs,
            self.operations,
            repair_links=self.repair_links,
            include_ignored_glob=self.include_ignored_glob,
        )
        effects, preview = candidate.effects, self.effects
        if (
            matched != self.operations
            or effects.anchor_changes != preview.anchor_changes
            or effects.effect_signatures() != preview.effect_signatures()
            or effects.resolved_moves != preview.resolved_moves
        ):
            raise ConflictError(Reason.MODIFIED, "Reviewed structural effect changed")
        verify_reviewed_context(preview, effects)
        verify_reviewed_hunks(self.operations, preview, effects)
        if preview.target_counts and effects.target_counts != preview.target_counts:
            raise ConflictError(Reason.MODIFIED, "Scoped selection changed")
        _check_undo_payload_size(effects, self.operations)
        return ValidatedCommit(pending=self, candidate=candidate)


@dataclass(frozen=True, slots=True, kw_only=True)
class ValidatedCommit:
    """Type-state token authorizing one publication of a revalidated PendingTransaction."""

    pending: PendingTransaction
    candidate: CommitCandidate

    def commit(self, evidence: PhysicalEvidence) -> CommittedTransaction:
        """Construct an immutable CommittedTransaction backed by finalized PhysicalEvidence."""
        return CommittedTransaction(
            operations=self.pending.operations,
            effects=self.candidate.effects,
            evidence=evidence,
            include_ignored_glob=self.pending.include_ignored_glob,
            repair_links=self.pending.repair_links,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ValidatedUndo:
    """Type-state token authorizing one publication of a validated inverse."""

    committed: CommittedTransaction
    inverse: CommitCandidate


def _verify_text_group(
    draft: VfsDraft,
    owner: VfsPath,
    group: list[TextChange],
    links: list[tuple[TextSlice, CharOffset]],
) -> None:
    """Verify a single TextChange or reverse-step a sequential multi-splice run."""
    if len(group) == 1:
        change = group[0]
        position = verify_text_effect(draft, change)
        if change.scope is UpdateScope.FILE_LINK:
            links.append((change.committed_after, position))
        return
    last_end = group[-1].committed_after
    draft.verify_text_owner(last_end)
    live_text = draft.text(owner, last_end.fragment)
    current = live_text
    for change in reversed(group):
        target_text = live_text if change.after.source == live_text else current
        position, current = verify_text_effect_on(draft, change, target_text)
        if change.scope is UpdateScope.FILE_LINK:
            links.append((change.committed_after, position))


@dataclass(frozen=True, slots=True, kw_only=True)
class CommittedTransaction:
    """Immutable compact committed record authorizing write-free retries and guarded undo."""

    operations: tuple[Operation, ...]
    effects: ChangeSet
    evidence: PhysicalEvidence
    include_ignored_glob: str | None = None
    repair_links: bool = True

    def _draft(self, live: StorageSession) -> VfsDraft:
        """Open a VfsDraft over live using this transaction's ignore-bypass setting."""
        return VfsDraft(live, include_ignored_glob=self.include_ignored_glob)

    def _verify_subtree(
        self, live: StorageSession, draft: VfsDraft, change: SubtreeChange
    ) -> None:
        """Verify placed destinations, absent merge donors, and merged anchors."""
        if isinstance(change.after, PlacedSection):
            resolve_owned(draft, change.after)
        if isinstance(change.after, ConsumedDocument):
            doc = draft.resolve_owner(change.after.path)
            if doc.render() != change.after.text:
                raise ConflictError(Reason.MODIFIED, "Created document changed")
        if isinstance(change.before, ConsumedDocument):
            if live.occupied_entry(change.before.path) is not None:
                raise ConflictError(
                    Reason.OCCUPIED, f"Merge donor was recreated: {change.before.path}"
                )
            verify_anchor_slugs(
                draft.reference_documents(),
                {item.path: item.slug for item in change.merged_anchors},
            )

    def _verify_text_changes(
        self, draft: VfsDraft
    ) -> list[tuple[TextSlice, CharOffset]]:
        """Verify committed TextChanges, stepping backward per `(owner, fragment)` for multi-splice runs."""
        groups: defaultdict[tuple[VfsPath, Fragment], list[TextChange]] = defaultdict(
            list
        )
        for change in self.effects.write_set:
            if isinstance(change, TextChange):
                owner = (
                    change.retry_owner
                    if change.retry_owner is not None
                    else change.after.owner
                )
                groups[(owner, change.after.fragment)].append(change)
        links: list[tuple[TextSlice, CharOffset]] = []
        for (owner, _fragment), group in groups.items():
            _verify_text_group(draft, owner, group, links)
        return links

    def verify_applied(self, live: Snapshot | StorageSession) -> None:
        """Confirm committed writes, links, anchors, subtrees, removals, and relocations hold."""
        fs = session(live)
        fs.verify_evidence(self.evidence)
        self._check_postimage_identity(fs, retry=True)
        draft = self._draft(fs)
        for change in self.effects.write_set:
            if (
                isinstance(change, WrapperChange)
                and change.action is WrapperAction.CREATE
            ):
                verify_wrapper_effect(draft, change)
            elif isinstance(change, SubtreeChange):
                self._verify_subtree(fs, draft, change)
            elif isinstance(change, PhysicalChange):
                verify_physical_change(fs, change)
        links = self._verify_text_changes(draft)
        documents = draft.reference_documents()
        verify_link_destinations(documents, links)
        verify_anchor_slugs(
            documents,
            {
                change.after.path: change.after.slug
                for change in self.effects.anchor_changes
            },
        )

    def prepare_undo(self, live: Snapshot | StorageSession) -> ValidatedUndo:
        """Validate live state and return a ValidatedUndo token for reversing this commit."""
        fs = session(live)
        fs.verify_evidence(self.evidence)
        self._check_postimage_identity(fs)
        if self.evidence.relocations:
            inverse = undo_relocation(
                fs,
                self.effects,
                self.evidence,
                repair_links=self.repair_links,
                include_ignored_glob=self.include_ignored_glob,
            )
        elif self.effects.write_set:
            inverse = undo_logical(
                fs,
                self.effects,
                self.evidence,
                repair_links=self.repair_links,
                include_ignored_glob=self.include_ignored_glob,
            )
        else:
            inverse = CommitCandidate.from_draft(self._draft(fs), fs)
        return ValidatedUndo(committed=self, inverse=inverse)

    def _created_physical_paths(self) -> tuple[VfsPath, ...]:
        """Collect all file paths created via PhysicalChange(RESTORE)."""
        return tuple(
            removed.path
            for change in self.effects.write_set
            if isinstance(change, PhysicalChange)
            and change.action is PhysicalAction.RESTORE
            for removed in change.files
        )

    def _check_postimage_identity(
        self, live: StorageSession, *, retry: bool = False
    ) -> None:
        """Reject revision drift on committed occurrence-indexed and physically created files."""
        paths = indexed_paths(self.effects, inverse=True, retry=retry)
        live.verify_evidence_postimages(self.evidence, paths)
        created = self._created_physical_paths()
        if created:
            live.verify_evidence_postimages(
                self.evidence,
                created,
                reason=Reason.MODIFIED,
                message="Created file changed or is missing",
            )


type TransactionRecord = PendingTransaction | CommittedTransaction


def _resolve_repair_doc(
    live: StorageSession, owner: VfsPath, cache: dict[VfsPath, VfsPath]
) -> VfsPath:
    """Resolve any link-repair owner VfsPath to its backing document path in live."""
    if owner in cache:
        return cache[owner]
    for prefix in owner.prefixes():
        if not all(part.is_physical for part in prefix.parts):
            continue
        try:
            entry = live.resolve(prefix)
        except StorageError:
            continue
        if entry is not None and entry.kind is VfsEntryKind.DOCUMENT:
            cache[owner] = prefix
            return prefix
    cache[owner] = owner
    return owner


def _link_repairs(effects: ChangeSet) -> list[TextChange]:
    """Return all derived LINK_REPAIR text changes recorded in effects."""
    return [
        change
        for change in effects.write_set
        if isinstance(change, TextChange)
        and change.derived_kind is DerivedKind.LINK_REPAIR
    ]


def _verify_relocation_undo_repairs(
    live: StorageSession,
    effects: ChangeSet,
    inverse_effects: ChangeSet,
    moves: tuple[Move, ...],
) -> None:
    """Reject relocation undo when it would rewrite unreviewed post-commit inbound links."""
    fwd_map = {move.destination.path: move.source for move in moves}
    cache: dict[VfsPath, VfsPath] = {}
    fwd_counts = Counter(
        (
            _resolve_repair_doc(live, change.after.owner, cache),
            change.after.fragment,
            change.after.value,
        )
        for change in _link_repairs(effects)
    )
    inv_counts = Counter(
        (
            _resolve_repair_doc(live, change.before.owner.relocated(fwd_map), cache),
            change.before.fragment,
            change.before.value,
        )
        for change in _link_repairs(inverse_effects)
    )
    if any(count > fwd_counts[key] for key, count in inv_counts.items()):
        raise ConflictError(Reason.MODIFIED, "Undo requires unreviewed link repairs")


def undo_relocation(
    live: StorageSession,
    effects: ChangeSet,
    evidence: PhysicalEvidence,
    *,
    repair_links: bool = True,
    include_ignored_glob: str | None = None,
) -> CommitCandidate:
    """Propose verified inverse moves, restoring prior spellings and cleanup."""
    live.verify_evidence(evidence)
    moves = tuple(
        Move(source=move.source, destination=VfsDestination(move.destination))
        for move in effects.inverse_targets()
        if isinstance(move, Relocation)
    )
    inverse, _ = propose(
        live,
        moves,
        repair_links=repair_links,
        include_ignored_glob=include_ignored_glob,
        prior=evidence,
    )
    if repair_links:
        _verify_relocation_undo_repairs(live, effects, inverse.effects, moves)
    return inverse


def undo_logical(
    live: StorageSession,
    effects: ChangeSet,
    evidence: PhysicalEvidence,
    *,
    repair_links: bool = True,
    include_ignored_glob: str | None = None,
) -> CommitCandidate:
    """Stage inverse logical edits, restoring formats and scheduling empty created-dir cleanup."""
    scope = live.undo_scope(evidence)
    draft = stage_inverse(
        live,
        effects,
        operands=scope.operands,
        created_receivers=scope.created_receivers,
        absent_paths=scope.absent_paths,
        repair_links=repair_links,
        include_ignored_glob=include_ignored_glob,
    )
    cleaned_dirs = draft.empty_cleanup_dirs(scope.cleanup_dirs)
    candidate = CommitCandidate.from_draft(
        draft, live, prior=evidence, cleanup_dirs=cleaned_dirs
    )
    if effects.replacements is not None:
        return replace(
            candidate,
            effects=replace(
                candidate.effects,
                replacements=_count_direct_text_changes(candidate.effects),
            ),
        )
    return candidate


def plan(
    base: Snapshot | StorageSession,
    operations: tuple[Operation, ...],
    *,
    repair_links: bool = True,
    include_ignored_glob: str | None = None,
) -> tuple[PendingTransaction, CommitCandidate]:
    """Preview edits without publishing, returning `(PendingTransaction, CommitCandidate)`."""
    if not operations:
        raise ConflictError(Reason.CONSTRAINT, "An edit needs an operation")
    include_ignored_glob = validate_glob(include_ignored_glob)
    fs = session(base)
    validate_group(fs, operations)
    candidate, matched = propose(
        fs,
        operations,
        repair_links=repair_links,
        include_ignored_glob=include_ignored_glob,
    )
    if not candidate.has_writes:
        raise ConflictError(Reason.CONSTRAINT, "Operation produced no changes")
    _check_undo_payload_size(candidate.effects, matched)
    fingerprint = _capture_fingerprint(fs, candidate.effects)
    pending = PendingTransaction(
        operations=matched,
        effects=candidate.effects,
        fingerprint=fingerprint,
        include_ignored_glob=include_ignored_glob,
        repair_links=repair_links,
    )
    return pending, candidate
