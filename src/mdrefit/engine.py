"""Plan isolated transactions, build storage-neutral BatchSpecs, and guard replay."""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Literal

from ._compat import freeze
from .common import MAX_UNDO_PAYLOAD_BYTES
from .domain.changes import (
    ChangeSet,
    ConsumedDocument,
    FileChangeStats,
    FileDigest,
    FrontmatterChange,
    PhysicalAction,
    PhysicalChange,
    UndoScope,
)
from .domain.draft import VfsDraft
from .domain.intents import (
    Insert,
    QuerySource,
    Step,
    Update,
    operation_targets,
)
from .domain.paths import VfsPath
from .domain.preview import Review, diff_stats
from .domain.replay import reverse_frontmatter, stage_inverse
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
    StorageError,
    StorageErrorCode,
)
from .query import GeneratedContent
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
        + outputs.moved_cleanup_dirs(cleanup_dirs),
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
                draft.verify_consumed_text(change.path, change.text)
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
                for path in indexed_paths(draft, effects, inverse=False)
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
                    draft.resolve_physical(path) is None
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

    def replay(self, draft: VfsDraft, generation: GeneratedContent) -> ReviewedStep:
        """Revalidate and stage one transition on top of earlier steps."""
        step = self.step
        guards = self.fingerprint
        draft.begin_step(include_ignored_glob=step.include_ignored_glob)
        guards.verify_input(draft)
        verify_vacant_destinations(draft, self.effects)
        if guards.source is not None:
            try:
                generated = generation.resolve(draft.view, step, guards.source)
            except InputError as err:
                raise ConflictError(Reason.MODIFIED, "Query input changed") from err
            if generated != step:
                raise ConflictError(Reason.MODIFIED, "Generated content changed")
        effects = stage(draft, step)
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
        total = len(source.select.encode("utf-8")) if source is not None else 0
        for op in self.step.operations:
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


@dataclass(frozen=True, slots=True, kw_only=True)
class PendingTransaction:
    """Immutable ordered forward review shared by pending and undone edits."""

    steps: tuple[ReviewedStep, ...]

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
        if total > MAX_UNDO_PAYLOAD_BYTES:
            raise StorageError(
                StorageErrorCode.FILE_TOO_LARGE,
                f"Transaction undo payload exceeds {MAX_UNDO_PAYLOAD_BYTES // (1024 * 1024)} MiB limit",
            )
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
        candidate = CommitCandidate(effects=summary, batch=batch)
        if not candidate.has_writes:
            raise ConflictError(
                Reason.CONSTRAINT, "Edit cancels to an empty net result"
            )
        return candidate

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
        generation = GeneratedContent()
        for reviewed in self.steps:
            staged = reviewed.replay(draft, generation)
            indexed_origins.update(indexed_paths(draft, staged.effects, inverse=True))
            actual.append(staged)
        pending = PendingTransaction(steps=tuple(actual))
        return pending, pending.compile(draft, fs, indexed_origins)

    def revalidate(self, live: Snapshot | FileSystem) -> ValidatedCommit:
        """Capture the full forward totals before publication starts."""
        pending, candidate = self._replay(live)
        totals = diff_stats(candidate.batch.to_preview())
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
        return ChangeSet.summarize(tuple(item.effects for item in self.steps))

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
        summary = ChangeSet.summarize(inverse)
        spec = _build_batch_spec(
            draft,
            summary,
            fs,
            cleanup_dirs=draft.empty_cleanup_dirs(scope.cleanup_dirs),
        )
        candidate = CommitCandidate(
            effects=summary,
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
            inverse.append(reviewed.reverse(draft, scope))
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
    for request in steps:
        draft.begin_step(include_ignored_glob=request.include_ignored_glob)
        source = request.query_source
        step = (
            generation.resolve(draft.view, request, source)
            if source is not None
            else request
        )
        result = stage(draft, step)
        if not result.write_set:
            skipped.append(f"{next(operation_targets(step.operations))} (noop)")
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
    return pending, pending.compile(draft, fs), tuple(skipped)
