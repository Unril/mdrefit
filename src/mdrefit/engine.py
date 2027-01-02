"""Plan isolated transactions, build storage-neutral BatchSpecs, and guard replay."""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Literal

from ._compat import freeze
from .common import EditId, check_undo_budget
from .domain.changes import (
    ChangeSet,
    ConsumedDocument,
    FileChangeStats,
    FileDigest,
    NormalizedInputs,
    PhysicalAction,
    PhysicalChange,
    ReferencePhase,
    RemovedFile,
    SubtreeChange,
    UndoScope,
    surviving_restored_files,
)
from .domain.draft import VfsDraft
from .domain.intents import (
    Insert,
    QuerySource,
    Step,
    operation_targets,
)
from .domain.link_checks import (
    canonical_destination,
    canonical_path,
    fragment_resolver,
)
from .domain.paths import VfsPath
from .domain.preview import Review, diff_stats
from .domain.replay import stage_inverse
from .domain.restore import (
    CommittedUndoEntry,
    structural_footprint,
    verify_undo_order,
)
from .domain.staging import stage
from .domain.verification import (
    indexed_paths,
    verify_committed_step,
    verify_reviewed_step,
    verify_vacant_destinations,
)
from .domain.workspace import VirtualWorkspace
from .errors import (
    ConflictError,
    InputError,
    Reason,
)
from .query import GeneratedContent
from .storage.batch import (
    BatchSpec,
    FileBatch,
    PhysicalEvidence,
    WriteOrderSpec,
)
from .storage.compilation import compile_batch, guard_unchanged
from .storage.evidence import (
    capture_exact_files,
    verify_created_files,
    verify_evidence,
    verify_evidence_postimages,
)
from .storage.filesystem import FileSystem, Snapshot, session

__all__ = [
    "AppliedEdit",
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
    "review_inputs",
]


def _build_batch_spec(
    draft: VfsDraft,
    effects: ChangeSet,
    base: FileSystem,
    *,
    cleanup_dirs: tuple[VfsPath, ...] = (),
) -> BatchSpec:
    """Translate pure virtual draft outputs and logical ChangeSet into storage-neutral BatchSpec."""
    outputs = draft.outputs()
    donor_digests = capture_exact_files(
        base,
        (
            origin
            for change in effects.write_set
            if isinstance(change, ConsumedDocument)
            and change.action is PhysicalAction.REMOVE
            and (origin := draft.namespace.origin_of(change.path)) is not None
            and base.workspace.resolve(origin) is not None
        ),
    )
    removals = {
        path: donor_digests.get(draft.namespace.origin_of(path) or path)
        for path in outputs.removed_files
    }
    known = frozenset(
        outputs.documents.keys() | outputs.raw_files.keys() | outputs.removed_files
    )
    return BatchSpec(
        writes=outputs.documents,
        format_sources=outputs.format_sources,
        removals=freeze(removals),
        restores=outputs.raw_files,
        created_files=draft.namespace.created,
        relocations=outputs.relocations,
        created_directories=outputs.created_directories,
        removed_directories=tuple(
            dict.fromkeys(
                outputs.removed_directories + outputs.moved_cleanup_dirs(cleanup_dirs)
            )
        ),
        cleanup_dirs=cleanup_dirs,
        absent_guards=effects.restore_paths(),
        write_dependencies=tuple(
            WriteOrderSpec(donor=donor, receiver=receiver)
            for donor, receiver in effects.file_transfers(known)
        ),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class CommitCandidate:
    """Pair logical effects with the storage layer's compiled publication batch."""

    effects: ChangeSet
    batch: FileBatch
    mixed_originals: tuple[RemovedFile, ...] = ()
    normalized_copies: tuple[VfsPath, ...] = ()

    @property
    def normalized_paths(self) -> tuple[VfsPath, ...]:
        return (*self.batch.normalized, *self.normalized_copies)

    @property
    def has_writes(self) -> bool:
        """Return True when the batch writes files, moves entries, edits dirs, or cleans up dirs."""
        return not self.batch.is_empty()

    def review(self, workspace: VirtualWorkspace) -> Review:
        """Bind the compiled batch and its logical effects to the workspace under review."""
        return Review(
            batch=self.batch.to_preview(), effects=self.effects, workspace=workspace
        )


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

    @classmethod
    def capture(
        cls,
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
        donor_digests: dict[VfsPath, FileDigest] = {}
        for change in effects.write_set:
            if isinstance(change, ConsumedDocument):
                draft.verify_consumed_text(change.path, change.logical_text)
                donor_digests[change.path] = FileDigest.of(
                    draft.step_input_bytes(change.path)
                )
        return cls(
            source=source,
            created_receivers=draft.created_receivers,
            relocation_inventories=draft.step.relocation_inventories,
            merge_donor_digests=donor_digests,
            ambiguous_base={
                path.relocated(sources): FileDigest.of(draft.step_input_bytes(path))
                for path in indexed_paths(draft, effects, ReferencePhase.APPLY)
            },
        )

    def __post_init__(self) -> None:
        """Freeze fingerprint mappings against caller mutation."""
        object.__setattr__(
            self, "relocation_inventories", freeze(self.relocation_inventories)
        )
        object.__setattr__(
            self, "merge_donor_digests", freeze(self.merge_donor_digests)
        )
        object.__setattr__(self, "ambiguous_base", freeze(self.ambiguous_base))

    def verify_input(self, draft: VfsDraft) -> None:
        """Check inventories and digests against this step's staged input."""
        for source, expected in self.relocation_inventories.items():
            if draft.relocation_inventory(source) != expected:
                raise ConflictError(
                    Reason.MODIFIED, f"Relocation inventory changed: {source}"
                )
        for digests, reason in (
            (self.merge_donor_digests, Reason.MODIFIED),
            (self.ambiguous_base, Reason.AMBIGUOUS),
        ):
            for path, digest in digests.items():
                if (
                    draft.bindings.resolve_physical(path) is None
                    or FileDigest.of(draft.step_input_bytes(path)) != digest
                ):
                    raise ConflictError(reason, f"Reviewed input changed: {path}")


@dataclass(frozen=True, slots=True, kw_only=True)
class NoopResult:
    """A preparation whose validated steps were already satisfied."""

    warnings: tuple[str, ...]
    status: Literal["noop"] = "noop"

    def to_dict(self) -> dict[str, object]:
        """Emit the preparation result without an edit ID."""
        return {"status": self.status, "warnings": list(self.warnings)}


@dataclass(frozen=True, slots=True, kw_only=True)
class ReviewedStep:
    """Keep the resolved operation with its effects and original review input."""

    step: Step
    effects: ChangeSet
    fingerprint: ReviewFingerprint

    def __post_init__(self) -> None:
        """Reject unresolved generated operations before replay or persistence."""
        if self.step.query_source is not None:
            raise ValueError("ReviewedStep cannot contain an unresolved QuerySource")

    def replay(
        self, draft: VfsDraft, generation: GeneratedContent, *, capture_undo: bool
    ) -> ReviewedStep:
        """Revalidate and stage one transition on top of earlier steps."""
        step = self.step
        guards = self.fingerprint
        draft.begin_step(include_ignored_glob=step.include_ignored_glob)
        guards.verify_input(draft)
        verify_vacant_destinations(
            draft, self.effects, created_receivers=guards.created_receivers
        )
        if guards.source is not None:
            try:
                generated = generation.resolve(draft.view, step, guards.source)
            except InputError as err:
                raise ConflictError(Reason.MODIFIED, "Query input changed") from err
            if generated != step:
                raise ConflictError(Reason.MODIFIED, "Generated content changed")
        # A literal insertion can satisfy broken backlinks without shifting any
        # existing slug. Bind them against the live input retained for undo.
        discover = (
            capture_undo
            and isinstance(step.operation, Insert)
            and isinstance(step.operation.content, str)
            and any(isinstance(item, SubtreeChange) for item in self.effects.write_set)
        )
        effects = stage(draft, step, discover_links=discover)
        if guards.created_receivers != draft.created_receivers:
            raise ConflictError(Reason.MODIFIED, "Reviewed receiver ownership changed")
        verify_reviewed_step(step, self.effects, effects)
        return replace(self, effects=effects)

    def reverse(self, draft: VfsDraft, scope: UndoScope) -> ChangeSet:
        """Stage this step's inverse and return its actual effects."""
        stage_inverse(
            draft,
            self.effects,
            created_receivers=frozenset(self.fingerprint.created_receivers),
            scope=scope,
            repair_links=self.step.repair_links,
            include_ignored_glob=self.step.include_ignored_glob,
        )
        inverse = draft.changes()
        if self.effects.replacements is not None:
            inverse = inverse.with_direct_replacements()
        return inverse

    def operation_bytes(self) -> int:
        """Count saved query expressions, literal inputs and generated Markdown."""
        source = self.fingerprint.source
        select_bytes = len(source.select.encode("utf-8")) if source is not None else 0
        return select_bytes + self.step.payload_bytes()

    def after_normalization(
        self, inputs: NormalizedInputs, draft: VfsDraft
    ) -> ReviewedStep:
        """Pin the current step's inputs before advancing to the next step."""
        fingerprint = self.fingerprint
        if fingerprint.ambiguous_base or fingerprint.merge_donor_digests:
            fingerprint = replace(
                fingerprint,
                ambiguous_base=inputs.digests(fingerprint.ambiguous_base),
                merge_donor_digests=inputs.digests(fingerprint.merge_donor_digests),
            )
        op = self.step.operation
        source = (
            draft.bindings.copy_source(op.content)
            if isinstance(op, Insert) and isinstance(op.content, VfsPath)
            else None
        )
        effects = inputs.advance(self.effects, source)
        return replace(self, fingerprint=fingerprint, effects=effects)


@dataclass(frozen=True, slots=True, kw_only=True)
class PendingTransaction:
    """Immutable ordered forward review shared by pending and undone edits."""

    steps: tuple[ReviewedStep, ...]
    normalized_paths: tuple[VfsPath, ...] = ()

    def compile(
        self,
        draft: VfsDraft,
        fs: FileSystem,
        indexed_origins: set[VfsPath] | None = None,
    ) -> CommitCandidate:
        """Compile the staged review and guard unchanged indexed files during replay."""
        effects = tuple(item.effects for item in self.steps)
        summary = ChangeSet.summarize(effects)
        total = summary.undo_bytes() + sum(
            step.operation_bytes() for step in self.steps
        )
        originals = draft.mixed_originals
        check_undo_budget(
            total + sum(len(item.raw) for item in originals), "Transaction undo payload"
        )
        spec = _build_batch_spec(draft, summary, fs)
        batch = compile_batch(fs, spec)
        unchanged = draft.unchanged_origins(indexed_origins) if indexed_origins else {}
        restored = surviving_restored_files(effects)
        if unchanged or restored:
            batch = guard_unchanged(fs, batch, unchanged, restored=restored)
        return CommitCandidate(
            effects=summary,
            batch=batch,
            mixed_originals=originals,
            normalized_copies=draft.normalized_copies,
        )

    def replay(self, live: Snapshot | FileSystem) -> CommitCandidate:
        """Verify each reviewed transition against its staged input before compiling once."""
        _, candidate, _ = self._replay(live, capture_undo=False)
        return candidate

    def _replay(
        self, live: Snapshot | FileSystem, *, capture_undo: bool
    ) -> tuple[PendingTransaction, CommitCandidate, VfsDraft]:
        fs = session(live)
        draft = VfsDraft(fs.workspace)
        actual: list[ReviewedStep] = []
        indexed_origins: set[VfsPath] = set()
        generation = GeneratedContent()
        for reviewed in self.steps:
            staged = reviewed.replay(draft, generation, capture_undo=capture_undo)
            indexed_origins.update(
                indexed_paths(draft, staged.effects, ReferencePhase.UNDO)
            )
            actual.append(staged)
        pending = PendingTransaction(steps=tuple(actual))
        candidate = pending.compile(draft, fs, indexed_origins)
        approved = set(self.normalized_paths)
        for path in candidate.normalized_paths:
            if path not in approved:
                raise ConflictError(
                    Reason.MODIFIED,
                    f"{path} now has mixed line endings. Prepare a fresh preview before converting to LF.",
                )
        if not candidate.has_writes:
            raise ConflictError(
                Reason.MODIFIED, "Reviewed edit no longer writes anything"
            )
        return pending, candidate, draft

    def revalidate(self, live: Snapshot | FileSystem) -> ValidatedCommit:
        """Capture the full forward totals before publication starts."""
        pending, candidate, draft = self._replay(live, capture_undo=True)
        totals = diff_stats(candidate.batch.to_preview())
        return ValidatedCommit(
            pending=pending._for_reapplication(draft, candidate.batch),
            candidate=candidate,
            stats=candidate.batch.file_change_counts(),
            diff_stats=totals,
        )

    def _for_reapplication(
        self, draft: VfsDraft, batch: FileBatch
    ) -> PendingTransaction:
        """Start with the exact files undo leaves in LF, before any moves."""
        if not batch.normalized:
            return self
        inputs = NormalizedInputs(
            {
                origin: raw
                for path, raw in batch.normalized.items()
                if (origin := draft.namespace.origin_of(path)) is not None
            }
        )
        return replace(
            self,
            steps=tuple(step.after_normalization(inputs, draft) for step in self.steps),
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
            mixed_originals=self.candidate.mixed_originals,
            normalized_copies=self.candidate.normalized_copies,
            stats=self.stats,
            diff_stats=self.diff_stats,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ValidatedUndo:
    """Type-state token authorizing one publication of a validated inverse."""

    committed: CommittedTransaction
    inverse: CommitCandidate


@dataclass(frozen=True, slots=True, kw_only=True)
class AppliedEdit:
    """Active committed edit paired with its EditId in application order."""

    edit_id: EditId
    transaction: CommittedTransaction


@dataclass(frozen=True, slots=True, kw_only=True)
class CommittedTransaction:
    """Immutable compact committed record authorizing write-free retries and guarded undo."""

    steps: tuple[ReviewedStep, ...]
    evidence: PhysicalEvidence
    stats: FileChangeStats
    diff_stats: str
    mixed_originals: tuple[RemovedFile, ...] = ()
    normalized_copies: tuple[VfsPath, ...] = ()

    @property
    def summary(self) -> ChangeSet:
        """Aggregate applied warnings and replacement totals in order."""
        return ChangeSet.summarize(tuple(item.effects for item in self.steps))

    def _undo_footprint_inputs(
        self,
    ) -> tuple[tuple[ChangeSet, ...], tuple[VfsPath, ...]]:
        return (
            tuple(step.effects for step in self.steps),
            tuple(
                path
                for step in self.steps
                for path in step.fingerprint.created_receivers
            ),
        )

    def _to_undo_entry(self, edit_id: EditId) -> CommittedUndoEntry:
        effects, created_receivers = self._undo_footprint_inputs()
        return CommittedUndoEntry(
            edit_id=edit_id,
            effects=effects,
            created_receivers=created_receivers,
        )

    @property
    def needs_later_history(self) -> bool:
        """Report whether undo must inspect later committed edits in the same workspace."""
        effects, created_receivers = self._undo_footprint_inputs()
        return not structural_footprint(
            effects, created_receivers=created_receivers
        ).is_empty

    def as_pending(self) -> PendingTransaction:
        """Retain steps, effects and the review fingerprint while dropping committed file guards after undo."""
        return PendingTransaction(
            steps=self.steps, normalized_paths=self.normalized_copies
        )

    def verify_applied(self, live: Snapshot | FileSystem) -> None:
        """Check postimages without requiring the original first restoration gap."""
        fs = session(live)
        scope = self._verified_scope(fs)
        draft = VfsDraft(fs.workspace)
        for position, reviewed in enumerate(reversed(self.steps), start=1):
            self._prepare_step_check(draft, fs, reviewed, ReferencePhase.RETRY)
            draft.begin_step(include_ignored_glob=reviewed.step.include_ignored_glob)
            verify_committed_step(draft, reviewed.effects)
            if position < len(self.steps):
                reviewed.reverse(draft, scope)

    def prepare_undo(
        self,
        live: Snapshot | FileSystem,
        *,
        later_committed: Sequence[AppliedEdit] | None,
    ) -> ValidatedUndo:
        """Validate ordering and all inverse transitions before compiling their net writes."""
        effects, created_receivers = self._undo_footprint_inputs()
        verify_undo_order(
            effects,
            None
            if later_committed is None
            else tuple(
                entry.transaction._to_undo_entry(entry.edit_id)
                for entry in later_committed
            ),
            target_created_receivers=created_receivers,
        )
        fs = session(live)
        scope = self._verified_scope(fs)
        draft = VfsDraft(fs.workspace)
        inverse: list[ChangeSet] = []
        for reviewed in reversed(self.steps):
            self._prepare_step_check(draft, fs, reviewed, ReferencePhase.UNDO)
            inverse.append(reviewed.reverse(draft, scope))
        draft.namespace.cancel_created_moves(scope.cleanup_dirs)
        draft.restore_mixed_originals(self.mixed_originals)
        summary = ChangeSet.summarize(tuple(inverse))
        spec = _build_batch_spec(
            draft,
            summary,
            fs,
            cleanup_dirs=draft.view.empty_cleanup_dirs(scope.cleanup_dirs),
        )
        candidate = CommitCandidate(
            effects=summary,
            batch=compile_batch(fs, spec, prior=self.evidence),
        )
        if candidate.batch.normalized:
            path = next(iter(candidate.batch.normalized))
            raise ConflictError(
                Reason.MODIFIED,
                f"{path} now has mixed line endings. Restore its uniform line endings before undo.",
            )
        return ValidatedUndo(committed=self, inverse=candidate)

    def _prepare_step_check(
        self,
        draft: VfsDraft,
        fs: FileSystem,
        reviewed: ReviewedStep,
        phase: ReferencePhase,
    ) -> None:
        """Check ambiguous postimages before restoring reference definition ownership."""
        verify_evidence_postimages(
            fs,
            self.evidence,
            indexed_paths(draft, reviewed.effects, phase),
            reason=Reason.AMBIGUOUS,
            message="Repeated heading cannot be identified after revision drift",
        )
        draft.restore_definition_owners(reviewed.effects)

    def _verified_scope(self, fs: FileSystem) -> UndoScope:
        """Check committed identities and capture directory ownership once for this pass."""
        scope = verify_evidence(fs, self.evidence)
        verify_created_files(
            fs,
            self.evidence,
            surviving_restored_files(item.effects for item in self.steps),
        )
        removed_dirs = tuple(
            directory
            for change in self.summary.write_set
            if isinstance(change, PhysicalChange)
            and change.action is PhysicalAction.REMOVE
            for directory in change.directories
        )
        # A rebuilt parent can survive on disk. Hide it once its replacement children are gone.
        return replace(scope, absent_paths=(*scope.absent_paths, *removed_dirs))


type TransactionRecord = PendingTransaction | CommittedTransaction


def review_inputs(
    record: TransactionRecord,
) -> Iterator[tuple[Step, QuerySource | None]]:
    """Pair each reviewed forward step with the query that supplied its text."""
    for item in record.steps:
        yield item.step, item.fingerprint.source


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
    generation = GeneratedContent()
    for submitted in steps:
        draft.begin_step(include_ignored_glob=submitted.include_ignored_glob)
        resolver = fragment_resolver(draft.view)
        request = submitted.bind_paths(
            partial(canonical_path, draft.view, resolve_fragment=resolver),
            partial(canonical_destination, draft.view, resolve_fragment=resolver),
        )
        source = request.query_source
        step = (
            generation.resolve(draft.view, request, source)
            if source is not None
            else request
        )
        result = stage(draft, step)
        if not result.write_set:
            skipped.append(f"{next(operation_targets(step.operation))} (noop)")
            continue
        saved.append(
            ReviewedStep(
                step=step,
                effects=result,
                fingerprint=ReviewFingerprint.capture(draft, result, source),
            )
        )
    if not saved:
        return NoopResult(warnings=tuple(skipped))
    pending = PendingTransaction(steps=tuple(saved))
    candidate = pending.compile(draft, fs)
    if not candidate.has_writes:
        return NoopResult(warnings=tuple(skipped))
    return (
        replace(pending, normalized_paths=candidate.normalized_paths),
        candidate,
        tuple(skipped),
    )
