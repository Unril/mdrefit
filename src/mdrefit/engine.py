"""Plan isolated transactions, build storage-neutral BatchSpecs, and guard replay."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from itertools import chain
from typing import Literal

from ._compat import freeze
from .common import MAX_UNDO_PAYLOAD_BYTES, UNRESOLVED_REFERENCE_PREFIX, ContentView
from .domain.changes import (
    BatchPreview,
    ChangeSet,
    ConsumedDocument,
    FileChangeStats,
    FileDigest,
    FrontmatterChange,
    PhysicalAction,
    PhysicalChange,
    PlacedSection,
    Relocation,
    SubtreeChange,
    TextChange,
    UndoScope,
)
from .domain.draft import VfsDraft
from .domain.intents import (
    Insert,
    MoveKind,
    Operation,
    QuerySource,
    Step,
    Update,
    operation_targets,
)
from .domain.link_checks import verify_anchor_slugs
from .domain.paths import VfsPath
from .domain.preview import diff_stats
from .domain.replay import reverse_frontmatter, stage_inverse, target_counts
from .domain.staging import stage
from .domain.verification import (
    indexed_paths,
    verify_committed_step,
    verify_reviewed_context,
)
from .errors import (
    ConflictError,
    InputError,
    Reason,
    StorageError,
    StorageErrorCode,
)
from .query import generated_items
from .query_select import Selection, join_generated
from .storage.batch import (
    BatchSpec,
    FileBatch,
    PhysicalEvidence,
    WriteOrderSpec,
)
from .storage.filesystem import FileSystem, Snapshot, session

__all__ = [
    "CommitCandidate",
    "CommittedTransaction",
    "NoopResult",
    "PendingTransaction",
    "ReviewFingerprint",
    "ReviewedStep",
    "TransactionRecord",
    "ValidatedCommit",
    "ValidatedUndo",
    "plan",
]


def _count_operation_bytes(steps: tuple[ReviewedStep, ...]) -> int:
    """Count saved query expressions, literal inputs and generated Markdown."""
    total = sum(
        len(item.fingerprint.source.select.encode())
        for item in steps
        if item.fingerprint.source is not None
    )
    for op in chain.from_iterable(item.step.operations for item in steps):
        if isinstance(op, Insert) and isinstance(op.content, str):
            total += len(op.content.encode("utf-8"))
        elif isinstance(op, Update):
            if op.old is not None:
                total += len(op.old.encode("utf-8"))
            total += len(op.replacement.encode("utf-8"))
            if op.context is not None:
                total += len(op.context.before.encode("utf-8"))
                total += len(op.context.after.encode("utf-8"))
    return total


def _subtree_change_bytes(change: SubtreeChange) -> int:
    """Count UTF-8 bytes of section endpoints stored on a subtree change."""
    return sum(
        len(endpoint.source.encode("utf-8"))
        for endpoint in (change.before, change.after)
        if isinstance(endpoint, PlacedSection)
    )


def _review_sources(effects: ChangeSet) -> set[str]:
    """Collect once per transaction the logical sources shared by multiple edits."""
    sources = {prefix for _, prefix in effects.exposed_definitions}
    for change in effects.write_set:
        if isinstance(change, TextChange):
            sources.update((change.source, change.result))
        elif isinstance(change, FrontmatterChange):
            sources.update(
                block.render()
                for block in (change.before, change.after)
                if block is not None
            )
    return sources


def _check_undo_payload_size(
    effects: ChangeSet, steps: tuple[ReviewedStep, ...]
) -> None:
    """Enforce unified MAX_UNDO_PAYLOAD_BYTES across binary, text, and op strings."""
    total = _count_operation_bytes(steps)
    total += sum(
        len(signature.encode("utf-8")) for _, _, signature in effects.prior_links
    )
    for change in effects.write_set:
        if isinstance(change, PhysicalChange):
            total += sum(len(item.raw) for item in change.files)
        elif isinstance(change, ConsumedDocument):
            total += len(change.text.encode("utf-8"))
        elif isinstance(change, SubtreeChange):
            total += _subtree_change_bytes(change)
    total += sum(len(src.encode("utf-8")) for src in _review_sources(effects))
    if total > MAX_UNDO_PAYLOAD_BYTES:
        raise StorageError(
            StorageErrorCode.FILE_TOO_LARGE,
            "Transaction undo payload exceeds 20 MiB limit",
        )


def _capture_fingerprint(
    draft: VfsDraft,
    effects: ChangeSet,
    source: QuerySource | None,
) -> ReviewFingerprint:
    """Fingerprint this step's staged input, including prior changes to donors."""
    # Link repairs are recorded at their post-move owners. Replay checks the source
    # before staging this step, including any earlier edits at that address.
    sources = {
        move.destination: move.source for move in draft.step.active_relocations()
    }
    for change in effects.write_set:
        if isinstance(change, ConsumedDocument):
            draft.verify_consumed_text(change.path, change.text)
    return ReviewFingerprint(
        source=source,
        created_receivers=draft.created_receivers,
        relocation_inventories=draft.step.relocation_inventories,
        merge_donor_digests={
            change.path: FileDigest.of(draft.step_input_bytes(change.path))
            for change in effects.write_set
            if isinstance(change, ConsumedDocument)
        },
        ambiguous_base={
            path.relocated(sources): FileDigest.of(draft.step_input_bytes(path))
            for path in indexed_paths(draft, effects, inverse=False)
        },
    )


def _spec_dependencies(
    effects: ChangeSet, known: frozenset[VfsPath]
) -> tuple[WriteOrderSpec, ...]:
    """Derive cross-file donor->receiver write ordering specs from subtree transfers."""
    result: list[WriteOrderSpec] = []
    for change in effects.write_set:
        if isinstance(change, ConsumedDocument):
            donor, receiver = change.path, change.receiver
            if change.action is PhysicalAction.RESTORE:
                donor, receiver = receiver, donor
        elif (
            isinstance(change, SubtreeChange)
            and isinstance(change.before, PlacedSection)
            and isinstance(change.after, PlacedSection)
        ):
            donor = change.before.path.owning_file(known)
            receiver = change.after.path.owning_file(known)
        else:
            continue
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
            for path in change.paths()
        )
    )


def _relocated_path(path: VfsPath, moves: tuple[Relocation, ...]) -> VfsPath:
    """Follow a parent through successive staged directory moves."""
    for move in moves:
        path = path.relocated({move.source: move.destination})
    return path


def _moved_parents(
    emptied: tuple[VfsPath, ...],
    owned: tuple[VfsPath, ...],
    moves: tuple[Relocation, ...],
) -> tuple[VfsPath, ...]:
    """A moved tree carries its emptied, owned parents away from their cleanup addresses."""
    return tuple(
        target
        for path in emptied
        if path in owned and (target := _relocated_path(path, moves)) != path
    )


def _build_batch_spec(
    draft: VfsDraft,
    effects: ChangeSet,
    base: FileSystem,
    *,
    cleanup_dirs: tuple[VfsPath, ...] = (),
) -> BatchSpec:
    """Translate pure virtual draft outputs and logical ChangeSet into storage-neutral BatchSpec."""
    outputs = draft.outputs()
    removed_dirs = set(outputs.removed_directories)
    donor_digests = base.capture_exact_files(
        origin
        for change in effects.write_set
        if isinstance(change, ConsumedDocument)
        and change.action is PhysicalAction.REMOVE
        and (origin := draft.namespace.origin_of(change.path)) is not None
        and base.workspace.resolve(origin) is not None
    )
    removals = {
        path: donor_digests.get(draft.namespace.origin_of(path) or path)
        for path in outputs.removed_files
        if path not in removed_dirs
    }
    known = frozenset(
        outputs.documents.keys() | outputs.raw_files.keys() | outputs.removed_files
    )
    return BatchSpec(
        writes=outputs.documents,
        format_sources=outputs.format_sources,
        removals=freeze(removals),
        restores=outputs.raw_files,
        relocations=outputs.relocations,
        created_directories=outputs.created_directories,
        removed_directories=outputs.removed_directories
        + _moved_parents(outputs.cleanup_dirs, cleanup_dirs, outputs.relocations),
        cleanup_dirs=cleanup_dirs,
        absent_guards=_spec_absent_guards(effects),
        write_dependencies=_spec_dependencies(effects, known),
    )


def _count_direct_text_changes(effects: ChangeSet) -> int:
    """Count replacements independently of the number of edited fragments."""
    return sum(
        len(change.edits)
        for change in effects.text_changes()
        if change.derived_kind is None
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


def _effect_warnings(effects: tuple[ChangeSet, ...]) -> Iterator[str]:
    """Successive link scans can rediscover the same broken link on every step."""
    seen: set[str] = set()
    for warning in chain.from_iterable(effect.warnings for effect in effects):
        if warning.startswith(UNRESOLVED_REFERENCE_PREFIX):
            if warning in seen:
                continue
            seen.add(warning)
        yield warning


def _summarize(effects: tuple[ChangeSet, ...]) -> ChangeSet:
    counts = [
        effect.replacements for effect in effects if effect.replacements is not None
    ]
    return ChangeSet(
        write_set=tuple(chain.from_iterable(effect.write_set for effect in effects)),
        exposed_definitions=tuple(
            chain.from_iterable(effect.exposed_definitions for effect in effects)
        ),
        prior_links=tuple(
            chain.from_iterable(effect.prior_links for effect in effects)
        ),
        warnings=tuple(_effect_warnings(effects)),
        resolved_moves=tuple(
            chain.from_iterable(effect.resolved_moves for effect in effects)
        ),
        replacements=sum(counts) if counts else None,
        anchor_changes=tuple(
            chain.from_iterable(effect.anchor_changes for effect in effects)
        ),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class CommitCandidate:
    """Pair logical effects with the storage layer's compiled publication batch."""

    effects: ChangeSet
    step_effects: tuple[ChangeSet, ...]
    batch: FileBatch

    @property
    def has_writes(self) -> bool:
        """Return True when the batch writes files, moves entries, edits dirs, or cleans up dirs."""
        return not self.batch.is_empty()

    def batch_preview(self) -> BatchPreview:
        """Return pure virtual diff and directory descriptors for preview rendering."""
        return self.batch.to_preview()


@dataclass(frozen=True, slots=True, kw_only=True)
class ReviewFingerprint:
    """Compact preview verification fingerprint paired with effects on PendingTransaction."""

    source: QuerySource | None = None
    created_receivers: tuple[VfsPath, ...] = ()
    relocation_inventories: Mapping[VfsPath, tuple[VfsPath, ...]] = field(
        default_factory=frozendict
    )
    merge_donor_digests: Mapping[VfsPath, FileDigest] = field(
        default_factory=frozendict
    )
    ambiguous_base: Mapping[VfsPath, FileDigest] = field(default_factory=frozendict)

    def __post_init__(self) -> None:
        """Freeze fingerprint mappings against caller mutation."""
        object.__setattr__(
            self, "relocation_inventories", freeze(self.relocation_inventories)
        )
        object.__setattr__(
            self, "merge_donor_digests", freeze(self.merge_donor_digests)
        )
        object.__setattr__(self, "ambiguous_base", freeze(self.ambiguous_base))


@dataclass(frozen=True, slots=True, kw_only=True)
class NoopResult:
    """A preparation whose validated steps were already satisfied."""

    warnings: tuple[str, ...]
    status: Literal["noop"] = "noop"

    def to_dict(self) -> dict[str, object]:
        """Emit the preparation result without an edit ID."""
        return {"status": self.status, "warnings": list(self.warnings)}


class _Generation:
    """Share compiled filters within one pass. Each invocation sees fresh draft rows."""

    def __init__(self, draft: VfsDraft) -> None:
        self.draft = draft
        self.selections: dict[str, Selection] = {}

    def resolve(self, step: Step, source: QuerySource) -> Step:
        if source.select not in self.selections:
            self.selections[source.select] = Selection.compile(
                source.select, view=ContentView.OUTLINE, variables=None, slurp=False
            )
        items = generated_items(
            self.draft.view, source.root, self.selections[source.select]
        )
        op = step.operation
        if isinstance(op, Insert):
            return replace(
                step,
                operation=replace(op, content=join_generated(items, replacing=False)),
            )
        if isinstance(op, Update):
            return replace(
                step, operation=replace(op, new=join_generated(items, replacing=True))
            )
        raise ConflictError(
            Reason.CONSTRAINT, "Only insert and update accept generated text"
        )


def _query_source(step: Step) -> QuerySource | None:
    match step.operation:
        case (
            Insert(content=QuerySource() as source)
            | Update(new=QuerySource() as source)
        ):
            return source
        case _:
            return None


def _stage_effect(draft: VfsDraft, step: Step) -> ChangeSet:
    operations = step.operations
    effects = stage(draft, step)
    if effects.anchor_changes:
        verify_anchor_slugs(
            draft.reference_documents(),
            {change.after.path: change.after.slug for change in effects.anchor_changes},
        )
    if not effects.edits_heading and all(
        isinstance(op, Update) and op.is_trackable for op in operations
    ):
        effects = replace(effects, target_counts=target_counts(draft, operations))
    return _with_replacement_counts(effects, operations)


def _check_vacant_destinations(fs: VfsDraft, effects: ChangeSet) -> None:
    """Reject previously vacant move/extraction destinations that are now occupied."""
    for change in effects.write_set:
        if (
            isinstance(change, Relocation)
            and change.source != change.destination
            and (occupied := fs.namespace.occupied_entry(change.destination))
            is not None
            and occupied.path != change.source
            and not fs.namespace.is_same_entry(change.source, occupied.path)
        ):
            raise ConflictError(
                Reason.OCCUPIED, f"Destination occupied: {change.destination}"
            )
    for move in effects.resolved_moves:
        if move.kind is MoveKind.EXTRACT_SECTION:
            dest = move.destination.path
            if fs.namespace.occupied_entry(dest) is not None:
                raise ConflictError(Reason.OCCUPIED, f"Destination occupied: {dest}")


def _verify_review(step: Step, preview: ChangeSet, effects: ChangeSet) -> None:
    if (
        effects.anchor_changes != preview.anchor_changes
        or effects.exposed_definitions != preview.exposed_definitions
        or effects.effect_signatures() != preview.effect_signatures()
        or effects.resolved_moves != preview.resolved_moves
    ):
        raise ConflictError(Reason.MODIFIED, "Reviewed structural effect changed")
    verify_reviewed_context(step, preview, effects)
    if preview.target_counts and effects.target_counts != preview.target_counts:
        raise ConflictError(Reason.MODIFIED, "Scoped selection changed")


def _verify_input(draft: VfsDraft, fingerprint: ReviewFingerprint) -> None:
    for source, expected in fingerprint.relocation_inventories.items():
        if draft.relocation_inventory(source) != expected:
            raise ConflictError(
                Reason.MODIFIED, f"Relocation inventory changed: {source}"
            )
    for digests, reason in (
        (fingerprint.merge_donor_digests, Reason.MODIFIED),
        (fingerprint.ambiguous_base, Reason.AMBIGUOUS),
    ):
        for path, digest in digests.items():
            if (
                draft.resolve_physical(path) is None
                or FileDigest.of(draft.step_input_bytes(path)) != digest
            ):
                raise ConflictError(reason, f"Reviewed input changed: {path}")


@dataclass(frozen=True, slots=True, kw_only=True)
class ReviewedStep:
    """Keep the resolved operation with its effects and original review input."""

    step: Step
    effects: ChangeSet
    fingerprint: ReviewFingerprint


@dataclass(frozen=True, slots=True, kw_only=True)
class PendingTransaction:
    """Immutable ordered forward review shared by pending and undone edits."""

    steps: tuple[ReviewedStep, ...]

    def replay(self, live: Snapshot | FileSystem) -> CommitCandidate:
        """Verify each reviewed transition against its staged input before compiling once."""
        _, candidate = self._replay(live)
        return candidate

    def _replay(
        self, live: Snapshot | FileSystem
    ) -> tuple[PendingTransaction, CommitCandidate]:
        fs = session(live)
        draft = VfsDraft(fs.workspace)
        actual: list[ReviewedStep] = []
        indexed_origins: set[VfsPath] = set()
        generation = _Generation(draft)
        for reviewed in self.steps:
            step = reviewed.step
            guards = reviewed.fingerprint
            draft.begin_step(include_ignored_glob=step.include_ignored_glob)
            _verify_input(draft, guards)
            _check_vacant_destinations(draft, reviewed.effects)
            if guards.source is not None:
                try:
                    generated = generation.resolve(step, guards.source)
                except InputError as err:
                    raise ConflictError(Reason.MODIFIED, "Query input changed") from err
                if generated != step:
                    raise ConflictError(Reason.MODIFIED, "Generated content changed")
            effects = _stage_effect(draft, step)
            if guards.created_receivers != draft.created_receivers:
                raise ConflictError(
                    Reason.MODIFIED, "Reviewed receiver ownership changed"
                )
            _verify_review(step, reviewed.effects, effects)
            indexed_origins.update(indexed_paths(draft, effects, inverse=True))
            actual.append(replace(reviewed, effects=effects))
        pending = PendingTransaction(steps=tuple(actual))
        return pending, _compile_forward(draft, fs, pending.steps, indexed_origins)

    def revalidate(self, live: Snapshot | FileSystem) -> ValidatedCommit:
        """Capture the full forward totals before publication starts."""
        pending, candidate = self._replay(live)
        totals = diff_stats(candidate.batch_preview())
        return ValidatedCommit(
            pending=pending,
            candidate=candidate,
            stats=candidate.batch.file_change_counts(),
            diff_stats=totals,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ValidatedCommit:
    """Type-state token authorizing one publication of a revalidated PendingTransaction."""

    pending: PendingTransaction
    candidate: CommitCandidate
    stats: FileChangeStats
    diff_stats: str

    def commit(self, evidence: PhysicalEvidence) -> CommittedTransaction:
        """Construct an immutable CommittedTransaction backed by finalized PhysicalEvidence."""
        return CommittedTransaction(
            steps=self.pending.steps,
            evidence=evidence,
            stats=self.stats,
            diff_stats=self.diff_stats,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ValidatedUndo:
    """Type-state token authorizing one publication of a validated inverse."""

    committed: CommittedTransaction
    inverse: CommitCandidate


@dataclass(frozen=True, slots=True, kw_only=True)
class CommittedTransaction:
    """Immutable compact committed record authorizing write-free retries and guarded undo."""

    steps: tuple[ReviewedStep, ...]
    evidence: PhysicalEvidence
    stats: FileChangeStats
    diff_stats: str

    @property
    def summary(self) -> ChangeSet:
        """Aggregate applied warnings and replacement totals in order."""
        return _summarize(tuple(item.effects for item in self.steps))

    def as_pending(self) -> PendingTransaction:
        """Retain steps, effects and the review fingerprint while dropping committed file guards after undo."""
        return PendingTransaction(steps=self.steps)

    def verify_applied(self, live: Snapshot | FileSystem) -> None:
        """Check postimages without requiring the original first restoration gap."""
        fs = session(live)
        scope = self._verified_scope(fs)
        draft, _ = self._reverse(fs, scope, retry=True)
        # Retry stops before reversing the first step. Later steps already verified their keys.
        for change in reversed(self.steps[0].effects.write_set):
            if isinstance(change, FrontmatterChange):
                reverse_frontmatter(draft, change)

    def prepare_undo(self, live: Snapshot | FileSystem) -> ValidatedUndo:
        """Validate all inverse transitions before compiling their net writes."""
        fs = session(live)
        scope = self._verified_scope(fs)
        draft, inverse = self._reverse(fs, scope, retry=False)
        summary = _summarize(inverse)
        spec = _build_batch_spec(
            draft,
            summary,
            fs,
            cleanup_dirs=draft.empty_cleanup_dirs(scope.cleanup_dirs),
        )
        candidate = CommitCandidate(
            effects=summary,
            step_effects=inverse,
            batch=fs.compile(spec, prior=self.evidence),
        )
        return ValidatedUndo(committed=self, inverse=candidate)

    def _reverse(
        self, fs: FileSystem, scope: UndoScope, *, retry: bool
    ) -> tuple[VfsDraft, tuple[ChangeSet, ...]]:
        draft = VfsDraft(fs.workspace)
        inverse: list[ChangeSet] = []
        for position, reviewed in enumerate(reversed(self.steps), start=1):
            paths = indexed_paths(draft, reviewed.effects, inverse=True, retry=retry)
            fs.verify_evidence_postimages(self.evidence, paths)
            draft.restore_definition_owners(reviewed.effects)
            if retry:
                draft.begin_step(
                    include_ignored_glob=reviewed.step.include_ignored_glob
                )
                verify_committed_step(draft, reviewed.effects)
                if position == len(self.steps):
                    break
            inverse.append(_reverse_step(draft, scope, reviewed))
        return draft, tuple(inverse)

    def _verified_scope(self, fs: FileSystem) -> UndoScope:
        """Check committed identities and capture directory ownership once for this pass."""
        scope = fs.verify_evidence(self.evidence)
        summary = self.summary
        created: list[VfsPath] = []
        removed_dirs: list[VfsPath] = []
        for change in summary.write_set:
            if isinstance(change, PhysicalChange):
                if change.action is PhysicalAction.RESTORE:
                    created.extend(item.path for item in change.files)
                else:
                    removed_dirs.extend(change.directories)
        if created:
            fs.verify_evidence_postimages(
                self.evidence,
                created,
                reason=Reason.MODIFIED,
                message="Created file changed or is missing",
            )
        # A rebuilt parent can survive on disk. Hide it once its replacement children are gone.
        return replace(scope, absent_paths=(*scope.absent_paths, *removed_dirs))


type TransactionRecord = PendingTransaction | CommittedTransaction


def _reverse_step(
    draft: VfsDraft,
    scope: UndoScope,
    reviewed: ReviewedStep,
) -> ChangeSet:
    stage_inverse(
        draft,
        reviewed.effects,
        created_receivers=frozenset(reviewed.fingerprint.created_receivers),
        scope=scope,
        repair_links=reviewed.step.repair_links,
        include_ignored_glob=reviewed.step.include_ignored_glob,
    )
    inverse = draft.changes()
    if reviewed.effects.replacements is not None:
        inverse = replace(inverse, replacements=_count_direct_text_changes(inverse))
    return inverse


def _compile_forward(
    draft: VfsDraft,
    fs: FileSystem,
    steps: tuple[ReviewedStep, ...],
    indexed_origins: set[VfsPath] | None = None,
) -> CommitCandidate:
    effects = tuple(item.effects for item in steps)
    summary = _summarize(effects)
    _check_undo_payload_size(summary, steps)
    spec = _build_batch_spec(draft, summary, fs)
    batch = fs.compile(spec)
    if indexed_origins:
        unchanged = {
            path: origin
            for path in draft.documents.keys() - draft.view.files.keys()
            if (origin := draft.namespace.origin_of(path)) in indexed_origins
        }
        if unchanged:
            batch = fs.guard_unchanged(batch, unchanged)
    candidate = CommitCandidate(effects=summary, step_effects=effects, batch=batch)
    if not candidate.has_writes:
        raise ConflictError(Reason.CONSTRAINT, "Edit cancels to an empty net result")
    return candidate


def plan(
    base: Snapshot | FileSystem,
    steps: tuple[Step, ...],
) -> tuple[PendingTransaction, CommitCandidate, tuple[str, ...]] | NoopResult:
    """Stage ordered steps, retaining the review of effective steps only."""
    if not steps:
        raise ConflictError(Reason.CONSTRAINT, "An edit requires a step")
    fs = session(base)
    draft = VfsDraft(fs.workspace)
    saved: list[ReviewedStep] = []
    skipped: list[str] = []
    generation = _Generation(draft)
    for request in steps:
        draft.begin_step(include_ignored_glob=request.include_ignored_glob)
        source = _query_source(request)
        step = generation.resolve(request, source) if source is not None else request
        result = _stage_effect(draft, step)
        if not result.write_set:
            skipped.append(f"{next(operation_targets(step.operations))} (noop)")
            continue
        saved.append(
            ReviewedStep(
                step=step,
                effects=result,
                fingerprint=_capture_fingerprint(draft, result, source),
            )
        )
    if not saved:
        return NoopResult(warnings=tuple(skipped))
    pending = PendingTransaction(steps=tuple(saved))
    return pending, _compile_forward(draft, fs, pending.steps), tuple(skipped)
