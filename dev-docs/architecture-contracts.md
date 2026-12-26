# Markdown editing engine contracts

This document is the authoritative specification for `mdrefit`'s layer protocols, value types, unified error taxonomy, Mermaid class diagrams, operation matrices, and live validation rules. It is organized by architectural layer rather than concrete source filenames.

Companion docs:

- [Engine architecture](./architecture.md): conceptual invariants and lifecycle rules ([objective](./architecture.md#objective), [design decisions and deliberate non-goals](./architecture.md#design-decisions-and-deliberate-non-goals), [risks and limits](./architecture.md#risks-and-limits))
- [Use cases](./use-cases.md): user-facing workflows
- [Architecture scenarios](./architecture-scenarios.md): component sequences (`S01`--`S30`)
- [CLI and MCP design](./cli-mcp-design.md): interleaved CLI commands, MCP tool signatures, wire TypedDicts, discriminated MCP 5-op / CLI 6-op edit schemas, flags, exit codes, and pipelines
- [Module layout](./module-layout.md): concrete package mapping

## Contents

- [Class diagrams](#class-diagrams)
  - [Pure virtual domain and operations](#pure-virtual-domain-and-operations)
  - [Orchestration, immutable transactions, and physical storage](#orchestration-immutable-transactions-and-physical-storage)
- [Unified error taxonomy](#unified-error-taxonomy): `MdrefitError` hierarchy and `Backend` error-translation boundary
- [Core signatures](#core-signatures)
  - [Virtual addresses, document model, and frontmatter](#virtual-addresses-document-model-and-frontmatter)
  - [Source coordinates and logical evidence](#source-coordinates-and-logical-evidence)
  - [Virtual workspace port and draft](#virtual-workspace-port-and-draft)
  - [Reference resolution](#reference-resolution)
  - [Operations](#operations), [Move endpoints](#move-endpoints), [Update scope](#update-scope), and [Update examples and V4A translation](#update-examples-and-v4a-translation)
  - [Logical changesets and immutable transactions](#logical-changesets-and-immutable-transactions)
  - [Physical storage and guarded publication](#physical-storage-and-guarded-publication)
  - [Orchestration, stores, and preview](#orchestration-stores-and-preview)
  - [Read-only VFS query layer](#read-only-vfs-query-layer)
- [Adapter surface (CLI and MCP)](#adapter-surface-cli-and-mcp)
- [Operations and compensation](#operations-and-compensation)
- [Live input checks](#live-input-checks)
  - [Behavioral guarantees summary](#behavioral-guarantees-summary)

### Layer and symbol jump table

| Layer / concern | Key symbols | Section |
| - | - | - |
| Errors & IDs | `EditId`, `MdrefitError`, `Reason`, `ConflictError`, `InputError` (`InputErrorCode`), `StorageError` (`StorageErrorCode`), `TransactionError` (`TransactionCode`), `CommitError` | [Unified error taxonomy](#unified-error-taxonomy) |
| Domain & frontmatter | `Fragment`, `VfsPathPart`, `VirtualTail`, `VfsPath`, `FrontmatterFormat`, `Frontmatter`, `Heading`, `MarkdownText`, `Sections`, `Section`, `Document` | [Virtual addresses, document model, and frontmatter](#virtual-addresses-document-model-and-frontmatter) |
| Coordinates & evidence | `CharOffset`, `LineIndex`, `LineNumber`, `Span`, `Edit`, `TextSlice`, `GapEvidence`, `PlacedSection` | [Source coordinates and logical evidence](#source-coordinates-and-logical-evidence) |
| Virtual workspace & draft | `VfsEntryKind`, `VfsEntry`, `VirtualWorkspace`, `EditWorkspace`, `VfsView`, `VfsDraft`, `StagedDraft` | [Virtual workspace port and draft](#virtual-workspace-port-and-draft) |
| References & links | `LinkKind`, `Link`, `Occurrence`, `ReferenceEdit`, `LinkRepairs`, `RepairPlan`, `ReferenceIndex`, `verify_anchor_slugs` | [Reference resolution](#reference-resolution) |
| Operations & V4A | `VfsDestination`, `Move`, `Insert`, `Remove`, `UpdateScope`, `HunkConstraints`, `UpdateContext`, `Update`, `MoveKind`, `ResolvedMove`, `parse_v4a` | [Operations](#operations), [Move endpoints](#move-endpoints), [Update scope](#update-scope), [Update examples and V4A translation](#update-examples-and-v4a-translation) |
| Changesets & tx states | `TextChange`, `WrapperChange`, `ConsumedDocument`, `SubtreeChange`, `Relocation`, `PhysicalChange`, `ChangeSet`, `CommitCandidate`, `ReviewFingerprint`, `PendingTransaction`, `ValidatedCommit`, `CommittedTransaction`, `ValidatedUndo`, `plan` | [Logical changesets and immutable transactions](#logical-changesets-and-immutable-transactions) |
| Physical storage & IR | `MAX_FILE_BYTES`, `MAX_UNDO_PAYLOAD_BYTES`, `BatchSpec`, `FileWriteSpec`, `FileRemoveSpec`, `WriteOrderSpec`, `FileTextFormat`, `FileGuard`, `FileRevision`, `FsMove`, `FileBatch`, `PhysicalEvidence`, `StorageSession`, `WorkspaceLock`, `FileSystem` | [Physical storage and guarded publication](#physical-storage-and-guarded-publication) |
| Backend, SQLite store & preview | `DEFAULT_TRANSACTION_TTL`, `SCHEMA_VERSION`, `PublicationGuard`, `TransactionStore`, `SqliteTransactionStore`, `DiffMode`, `PreviewOptions`, `Diff`, `ApplyStatus`, `FileChangeStats`, `EditResult`, `ApplyResult`, `EditBackend`, `Backend` | [Orchestration, stores, and preview](#orchestration-stores-and-preview) |
| Read-only queries | `LinkStatus`, `ResolvedLinkTarget`, `ResolvedLink`, `QueryTemplate`, `VfsQuery`, `VfsNode`, `QueryMeta`, `QueryResult`, `walk_vfs`, `query_vfs`, `query_nodes` | [Read-only VFS query layer](#read-only-vfs-query-layer) |

## Class diagrams

Composition shows ownership. Dashed arrows show use or protocol implementation. Shared virtual values (`VfsPath`, `Operation`, `Frontmatter`, `EditResult`) are safe across boundaries; live drafts and physical storage guards stay encapsulated inside their owning layers.

### Pure virtual domain and operations

```mermaid
classDiagram
    accTitle: Pure virtual domain and operation contracts
    accDescr: VirtualWorkspace port, VfsDraft, Document with Frontmatter, Sections, ReferenceIndex, and the four backend operations.
    class VirtualWorkspace {
        <<interface>>
        +resolve(path, on_skipped)
        +list_children(path, include_ignored, include_ignored_glob, exclude_globs, on_skipped, on_excluded)
        +is_ignored(path)
        +read_text(path)
        +read_bytes(path)
    }
    class EditWorkspace {
        <<interface>>
        +is_same_entry(first, second)
        +occupied_entry(path)
        +paths_overlap(first, second)
        +validate_relocations(pairs)
    }
    EditWorkspace --|> VirtualWorkspace
    class VfsView {
        <<interface>>
        +resolve(path)
        +list_children(path, include_ignored)
        +read_text(path)
    }
    class Staging {
        <<module>>
        +stage(workspace, operations)
    }
    class Replay {
        <<module>>
        +stage_inverse(workspace, effects)
    }
    class V4A {
        <<module>>
        +parse_v4a(target, patch)
    }
    class Engine {
        <<module>>
        +plan(session, operations)
    }
    VfsDraft ..|> VfsView
    VfsDraft : +resolve(path)
    VfsDraft : +list_children(path, include_ignored)
    VfsDraft : +read_text(path)
    VfsDraft : +changes()
    VfsPath : +parse(text)
    Document : +parse(source)
    Document : +from_markdown(source, frontmatter)
    Document : +render()
    Frontmatter : +create(fmt, interior)
    Frontmatter : +parse(text)
    Frontmatter : +extract(source)
    Frontmatter : +with_interior(interior)
    Frontmatter : +render()
    Frontmatter : +data()
    Document *-- "0..1" Frontmatter : frontmatter
    Document *-- MarkdownText : body
    Document *-- Sections : children
    Document *-- "0..*" Link : syntactic links
    Sections *-- "0..*" Section : ordered
    Section *-- Heading
    Section *-- MarkdownText : body
    Section *-- Sections : children
    Section *-- "0..*" Link : syntactic links
    VfsDraft --> EditWorkspace : lazy virtual reads
    VfsDraft *-- "0..*" Document : opened docs
    Engine ..> BatchSpec : builds from VfsDraft + ChangeSet
    Engine ..> Staging : stages forward
    Engine ..> Replay : stages inverse
    Staging ..> VfsDraft : orchestrates
    Staging ..> TransferTracker : executes transfers
    Staging ..> ReferenceIndex : checks & repairs
    Replay ..> VfsDraft : orchestrates inverse
    ReferenceIndex ..> VfsView : inspects staged tree
    ReferenceIndex ..> RepairPlan : consumes
    ReferenceIndex ..> LinkRepairs : proposes
    Operation <|.. Move
    Operation <|.. Insert
    Operation <|.. Remove
    Operation <|.. Update
    Move --> VfsPath : source
    Move --> VfsDestination
    Insert --> VfsDestination
    Insert --> "0..1" VfsPath : copy source
    Remove --> VfsPath : target
    Update --> VfsPath : target
    Update --> UpdateScope
    Update --> "0..1" UpdateContext
    V4A ..> Update : translates patch
```

Index links in document preamble and section bodies, and exclude YAML and TOML frontmatter from reference discovery and `FILE_LINK` repair even when a metadata value looks like a Markdown link.

- `Staging` executes forward operations via `TransferTracker` (the insert/remove/move/extract/merge coordinator inside one draft pass).
- `Replay` stages inverse operations from committed `ChangeSet` effects.
- Draft section object identities and `ReferenceIndex` exist only inside one pass.
- Forward reference: `BatchSpec` is defined in [Physical storage and guarded publication](#physical-storage-and-guarded-publication).

### Orchestration, immutable transactions, and physical storage

```mermaid
classDiagram
    accTitle: Orchestration, immutable transactions, and physical storage contracts
    accDescr: Backend coordinating WorkspaceLock, TransactionStore publication guard, immutable transaction type-states, Preview, and StorageSession compiling FileBatch into opaque PhysicalEvidence.
    class TransactionStore {
        <<interface>>
        +register(tx, diff_stats)
        +require(edit_id)
        +get_if_present(edit_id)
        +discard(edit_id)
        +publication(edit_id)
        +list_records(workspace_root)
        +sweep_expired(workspace_root, older_than, include_busy, compact)
    }
    class StorageSession {
        <<interface>>
        +compile(spec, prior)
        +publish(batch)
        +verify_evidence(evidence)
        +capture_exact_files(paths)
        +verify_exact_files(expected, reason)
        +verify_evidence_postimages(evidence, paths)
        +undo_scope(prior)
    }
    class EditBackend {
        <<interface>>
        +open_workspace()
        +list_records(all_workspaces)
        +sweep_expired(older_than, include_busy, all_workspaces, compact)
        +prepare(*operations, include_ignored_glob, repair_links, preview)
        +preview_transaction(edit_id, preview)
        +apply(edit_id)
        +undo(edit_id)
    }
    class Engine {
        <<module>>
        +plan(session, operations)
    }
    Backend ..|> EditBackend
    Backend : +for_workspace(root, ttl) Backend
    Backend : +for_roots(roots, ttl) Backend
    Backend : +open_workspace_for_roots(roots) VirtualWorkspace
    Backend : +resolve_workspace_info(roots) WorkspaceInfo
    Backend : +open_workspace() VirtualWorkspace
    Backend : +list_records(all_workspaces) tuple
    Backend : +sweep_expired(older_than, include_busy, all_workspaces, compact) int
    Backend : +prepare(*operations, include_ignored_glob, repair_links, preview) EditResult
    Backend : +preview_transaction(edit_id, preview) EditResult
    Backend : +apply(edit_id) ApplyResult
    Backend : +undo(edit_id) ApplyResult
    PendingTransaction : +revalidate(session) ValidatedCommit
    ValidatedCommit : +commit(evidence) CommittedTransaction
    CommittedTransaction : +verify_applied(session)
    CommittedTransaction : +prepare_undo(session) ValidatedUndo
    PublicationGuard : +mark_published()
    PublicationGuard : +complete_commit(committed)
    PublicationGuard : +complete_undo()
    ChangeSet : +inverse_targets()
    CommitCandidate : +batch_preview() BatchPreview
    CommitCandidate : +render_preview(preview) Diff
    StorageSession --|> EditWorkspace
    FileSystem ..|> StorageSession
    Backend --> WorkspaceLock : serializes passes
    Backend --> TransactionStore : register, require, get_if_present, discard, publication, list_records, sweep_expired
    Backend --> Engine : plan() & transaction lifecycle
    Backend --> StorageSession : publish
    Engine --> StorageSession : compile & verify
    Backend ..> EditResult : returns on prepare / preview_transaction
    Backend ..> ApplyResult : returns on apply/undo
    TransactionStore ..> PublicationGuard : scopes busy state
    TransactionStore *-- "0..*" TransactionRecord : 1-day TTL
    TransactionRecord <|.. PendingTransaction
    TransactionRecord <|.. CommittedTransaction
    PendingTransaction *-- ReviewFingerprint : compact fingerprint
    PendingTransaction ..> ValidatedCommit : creates
    ValidatedCommit ..> CommittedTransaction : produces
    CommittedTransaction *-- ChangeSet : effects
    CommittedTransaction *-- PhysicalEvidence : opaque compact guards
    CommittedTransaction ..> ValidatedUndo : creates
    CommitCandidate --> ChangeSet : effects
    CommitCandidate --> FileBatch : compiled batch
    Engine ..> BatchSpec : storage-neutral IR
    StorageSession ..> BatchSpec : compiles
    ChangeSet *-- "0..*" Change : write_set
    ChangeSet *-- "0..*" ResolvedMove : resolved_moves
    Change <|.. TextChange
    Change <|.. SubtreeChange
    Change <|.. WrapperChange
    Change <|.. Relocation
    Change <|.. PhysicalChange
    FileBatch *-- "0..*" FileChange : files
    FileBatch *-- "0..*" FsMove : relocations
    FileBatch *-- "0..*" WriteDependency : dependencies
    FileBatch *-- "0..*" DirectoryChange : directories
    FileBatch --> CreatedDirectories : cleanup
    StorageSession ..> PhysicalEvidence : returns
```

`TransactionRecord`, `Operation`, and `Change` are typed Python unions (no runtime base classes required). Physical types (`FileBatch`, `FileChange`, `FsMove`, `FsEntry`, `FileRevision`, `CreatedDirectories`, `PhysicalEvidence`) remain strictly inside the Physical Storage & Publication layer and opaque to virtual domain logic.

Forward references in the diagram above:

- `ReviewFingerprint`: [Logical changesets and immutable transactions](#logical-changesets-and-immutable-transactions)
- `BatchSpec`, `FileBatch`, `PhysicalEvidence`, and `StorageSession`: [Physical storage and guarded publication](#physical-storage-and-guarded-publication)
- `PreviewOptions` and `TransactionStore`: [Orchestration, stores, and preview](#orchestration-stores-and-preview)

## Unified error taxonomy

All domain, storage, and transaction errors inherit from one root `MdrefitError` and carry a typed `StrEnum` code (never untyped message prefixes):

```py
EditId = NewType("EditId", str)


class MdrefitError(Exception):
    """Root exception for all expected mdrefit domain, storage, and transaction failures."""


class Reason(StrEnum):
    """Categorize why a virtual operation or validation check conflicted."""

    MISSING = "missing"
    OCCUPIED = "occupied"
    MODIFIED = "modified"
    AMBIGUOUS = "ambiguous"
    CONSTRAINT = "constraint"


class ConflictError(MdrefitError):
    """Logical or structural conflict carrying a typed Reason."""

    reason: Reason

    def __init__(self, reason: Reason, message: str) -> None: ...


class InputErrorCode(StrEnum):
    """Machine-readable codes for malformed caller inputs, invalid operations, and jq query errors."""

    INVALID_PATH = "INVALID_PATH"
    INVALID_GLOB = "INVALID_GLOB"
    INVALID_QUERY = "INVALID_QUERY"
    INVALID_OPERATION = "INVALID_OPERATION"


class InputError(MdrefitError):
    """Caller input, operation, flag, or query validation failure (maps to CLI ExitCode.INVALID_INPUT)."""

    code: InputErrorCode

    def __init__(self, code: InputErrorCode, message: str) -> None: ...


class StorageErrorCode(StrEnum):
    """Machine-readable codes for workspace path, encoding, and size failures."""

    INVALID_WORKSPACE = (
        "INVALID_WORKSPACE"  # Bad workspace root (ExitCode.INVALID_INPUT)
    )
    STORE_ERROR = "STORE_ERROR"  # Corrupt/tampered rows, user_version mismatch, SQLite I/O, or EditId exhaustion (ExitCode.FAILURE)
    PATH_OUTSIDE_WORKSPACE = (
        "PATH_OUTSIDE_WORKSPACE"  # Resolved path escapes workspace root
    )
    PATH_RESERVED = "PATH_RESERVED"  # Windows reserved device names (CON, PRN, AUX, NUL, COM1-9, LPT1-9) or trailing dots/spaces
    SYMLINK_UNSUPPORTED = "SYMLINK_UNSUPPORTED"
    DECODE_ERROR = "DECODE_ERROR"
    IO_ERROR = "IO_ERROR"  # Unreadable workspace file or .gitignore (ExitCode.FAILURE)
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    UNSUPPORTED_LINE_ENDINGS = "UNSUPPORTED_LINE_ENDINGS"  # Mixed LF/CRLF on text rewrite or consumed merge donor


class StorageError(MdrefitError):
    """Physical workspace, path-safety, size, or encoding failure."""

    code: StorageErrorCode

    def __init__(self, code: StorageErrorCode, message: str) -> None: ...


class TransactionCode(StrEnum):
    """Stable transaction lifecycle and publication outcomes."""

    EDIT_EXPIRED = "EDIT_EXPIRED"
    FILE_CHANGED = "FILE_CHANGED"
    UNDO_FILE_CHANGED = "UNDO_FILE_CHANGED"
    WORKSPACE_BUSY = "WORKSPACE_BUSY"
    WRITE_FAILED = "WRITE_FAILED"
    MANUAL_RECOVERY = "MANUAL_RECOVERY"


class TransactionError(MdrefitError):
    """Transaction lifecycle or publication failure with phase code and optional detail."""

    code: TransactionCode
    reason: Reason | None
    uncertain_paths: tuple[str, ...]

    def __init__(
        self,
        code: TransactionCode,
        message: str,
        *,
        reason: Reason | None = None,
        uncertain_paths: tuple[str, ...] = (),
    ) -> None: ...


class CommitError(TransactionError):
    """Publication failed after writes, and all completed writes were verified as compensated."""

    path: str | None
    cleanup_warnings: tuple[str, ...]

    def __init__(
        self,
        message: str,
        *,
        path: str | None = None,
        cleanup_warnings: tuple[str, ...] = (),
    ) -> None: ...
```

`Backend` is the single error-translation boundary (see [Error formatting and exit codes](./cli-mcp-design.md#error-formatting-and-exit-codes) for CLI exit-code mapping):

| Phase | Logical `ConflictError(reason)` outcome | Other failures & special returns |
| - | - | - |
| `Backend.prepare` | Propagates `ConflictError(reason)` directly | `InputError`, `StorageError`, `TransactionError` (`WORKSPACE_BUSY`) |
| `Backend.preview_transaction` | `FILE_CHANGED` (pending) or `UNDO_FILE_CHANGED` (committed), preserving `reason=err.reason` | `InputError`, `TransactionError`, `StorageError`; returns `PREVIEW` or `UNDO_PREVIEW` |
| `Backend.apply` | `TransactionError(FILE_CHANGED, reason=err.reason) from err` | `InputError`, `TransactionError`, `CommitError`, `StorageError` |
| `Backend.undo` | `TransactionError(UNDO_FILE_CHANGED, reason=err.reason) from err` | `InputError`, `TransactionError`, `CommitError`, `StorageError`; returns `NOOP` if absent |

Boundary details:

- `Backend.prepare` registers no transaction when raising `ConflictError(reason)`.
- Malformed (non-8-hex) transaction IDs raise `InputError(INVALID_OPERATION)` on `preview_transaction`, `apply`, and `undo`.
- `preview_transaction` also raises `InputError(INVALID_OPERATION)` on an empty `files` filter match or invalid `max_lines`. It never resets `updated_at` or modifies active transaction state, and returns `EditResult(mode=PreviewMode.PREVIEW)` for pending IDs or `EditResult(mode=PreviewMode.UNDO_PREVIEW)` for committed IDs.
- Valid 8-hex IDs that are absent, expired, or belong to another workspace raise `TransactionError(EDIT_EXPIRED)` on `preview_transaction` and `apply`. On `undo`, wrong-workspace valid 8-hex IDs raise `TransactionError(EDIT_EXPIRED)`, whereas genuinely absent (or expired non-busy) valid 8-hex IDs return `ApplyResult(status=ApplyStatus.NOOP)`.
- `WORKSPACE_BUSY` and `MANUAL_RECOVERY` (`TransactionError`) apply across lifecycle phases.

## Core signatures

### Virtual addresses, document model, and frontmatter

```py
class Fragment(StrEnum):
    """Distinguish source ranges that share a virtual owner."""

    PREAMBLE = "preamble"
    BODY = "body"
    HEADING = "heading"
    DOCUMENT = "document"
    FRONTMATTER = "frontmatter"


@dataclass(frozen=True, slots=True)
class VfsPathPart:
    """Select a child by name and disambiguate rare duplicate sibling headings."""

    name: str
    occurrence: int | None = None

    @classmethod
    def heading(
        cls, title: str, level: int, *, occurrence: int | None = None
    ) -> VfsPathPart: ...
    @property
    def heading_key(self) -> tuple[str, int] | None: ...
    @property
    def metadata_format(self) -> FrontmatterFormat | None: ...
    @property
    def is_virtual(self) -> bool: ...
    @property
    def is_physical(self) -> bool: ...
    def __str__(self) -> str: ...


@dataclass(frozen=True, slots=True)
class VirtualTail:
    """Document-relative virtual path tail selecting frontmatter or a heading chain."""

    parts: tuple[VfsPathPart, ...] = ()

    @property
    def metadata_format(self) -> FrontmatterFormat | None: ...
    @property
    def is_metadata(self) -> bool: ...
    @property
    def is_valid(self) -> bool: ...
    def has_prefix(self, prefix: VirtualTail) -> bool: ...
    def overlaps(self, other: VirtualTail) -> bool: ...
    def __bool__(self) -> bool: ...
    def __len__(self) -> int: ...
    def __iter__(self) -> Iterator[VfsPathPart]: ...
    def __str__(self) -> str: ...


@dataclass(frozen=True, slots=True)
class VfsPath:
    """Address any workspace entry without requiring callers to know its kind."""

    parts: tuple[VfsPathPart, ...] = ()

    @classmethod
    def parse(cls, text: str) -> VfsPath: ...
    def physical_parts(self) -> tuple[str, ...]: ...
    def as_posix(self) -> str: ...
    def child(self, part: VfsPathPart | str) -> VfsPath: ...
    @property
    def parent(self) -> VfsPath: ...
    @property
    def file_kind(
        self,
    ) -> VfsEntryKind: ...  # Vacant-name classification only (case-insensitive `.md` suffix -> DOCUMENT, else FILE); never overrides live storage kind
    @property
    def is_metadata(self) -> bool: ...
    def has_prefix(self, prefix: VfsPath) -> bool: ...
    def relocated(self, mapping: Mapping[VfsPath, VfsPath]) -> VfsPath: ...
    def split_virtual(self, *, start: int = 1) -> tuple[VfsPath, VirtualTail]: ...
    def matches_glob(self, pattern: str) -> bool: ...
    def glob_may_match_under(self, pattern: str) -> bool: ...
    def __str__(self) -> str: ...


class FrontmatterFormat(StrEnum):
    """Bind the virtual filename to the document's delimiter convention."""

    YAML = "yaml"
    TOML = "toml"

    @property
    def name_in_document(self) -> str: ...
    @property
    def delimiter(self) -> str: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class Frontmatter:
    """Immutable YAML or TOML frontmatter value owning delimiters, validation, and parsed data."""

    format: FrontmatterFormat
    opening: str
    interior: str
    closing: str

    @classmethod
    def create(cls, fmt: FrontmatterFormat, interior: str) -> Frontmatter: ...
    @classmethod
    def parse(cls, text: str) -> Frontmatter: ...
    @classmethod
    def extract(cls, source: str) -> tuple[Frontmatter | None, str]: ...
    def with_interior(self, interior: str) -> Frontmatter: ...
    def render(self) -> str: ...
    def data(self) -> frozendict[str, object] | None: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class Heading:
    """Keep the original spelling, parsed title, and CommonMark H1--H6 depth consistent."""

    source: str
    title: str
    level: int

    @classmethod
    def atx(cls, title: str, level: int = 1) -> Heading: ...
    @property
    def name(self) -> str: ...
    def with_source(self, source: str) -> Heading: ...
    def at_level(self, level: int) -> Heading: ...


@dataclass(frozen=True, slots=True)
class MarkdownText:
    """Apply edits and locate eligible start offsets in one immutable Markdown string."""

    source: str

    def apply(self, edits: Edits) -> MarkdownText: ...
    def matches(self, value: str, *, excluded: tuple[Span, ...] = ()) -> list[int]: ...
    def heading_separator(self, fence: OpenFence | None) -> str: ...


class Sections:
    """Resolve and order sibling sections without persistent external IDs."""

    def select(self, part: VfsPathPart) -> Section: ...
    def find(self, part: VfsPathPart) -> Section | None: ...
    def index(self, section: Section) -> int: ...
    def addressed(self) -> Iterator[tuple[VfsPathPart, Section]]: ...
    def insert(self, section: Section, *, before: Section | None = None) -> None: ...
    def remove(self, section: Section) -> None: ...
    def walk(self) -> Iterator[Section]: ...
    def render(self) -> str: ...


@dataclass(eq=False, slots=True)
class Section:
    """Keep a movable subtree together as its virtual address changes."""

    heading: Heading
    body: MarkdownText
    children: Sections = field(default_factory=Sections)
    in_list: bool = False

    def links(
        self,
    ) -> tuple[
        Link, ...
    ]: ...  # Syntactic links owned directly by this section (heading + direct body, excluding child sections); VfsNode.links aggregates across descendants
    def render(self) -> str: ...
    def clone(self) -> Section: ...
    def contains(self, section: Section) -> bool: ...
    def normalize_levels(self, level: int) -> None: ...
    def separate_from_next(self) -> None: ...


@dataclass(eq=False, slots=True)
class Document:
    """Render optional Frontmatter, introductory preamble, and ordered sections into one file."""

    body: MarkdownText
    children: Sections
    frontmatter: Frontmatter | None = None

    @classmethod
    def parse(cls, source: str) -> Document: ...
    @classmethod
    def from_markdown(
        cls, source: str, *, frontmatter: Frontmatter | None
    ) -> Document: ...
    def markdown(self) -> str: ...
    def links(
        self,
    ) -> tuple[
        Link, ...
    ]: ...  # All syntactic links across document preamble and sections (excluding frontmatter), cached per immutable markdown string
    def render(self) -> str: ...
    def check_subtree(self, section: Section) -> None: ...
    def check_body_edits(self, section: Section, edits: Edits, result: str) -> None: ...
    def set_heading(self, section: Section, new: Heading) -> None: ...
    def prose_exclusions(self) -> dict[tuple[Owner, Fragment], tuple[Span, ...]]: ...
```

Key document and parsing invariants:

- `VfsPath.parse` uses POSIX-style `/` separators on all platforms, including Windows:
  - `""` represents the workspace root, and a single unescaped trailing `/` on physical paths is normalized away.
  - Literal `/`, `\`, `[`, and `]` characters escape as `\/`, `\\`, `\[`, and `\]`. Multi-line Setext headings cannot be moved or extracted (no `\n` escaping in `VfsPath`).
  - Heading segments accept optional 1-based duplicate indexes (`[2]`; `[1]` is accepted on parse and omitted on `__str__`). Physical segments reject occurrence indexes.
  - `VfsPathPart.is_virtual` is `True` for heading segments (`heading_key is not None`) and `@frontmatter.yaml`/`@frontmatter.toml` leaves (`metadata_format is not None`); `is_physical` is `not is_virtual`.
  - `VfsPath.file_kind` classifies vacant filenames solely by case-insensitive `.md` suffix (`DOCUMENT` if `.md`, else `FILE`).
- One shared CommonMark H1--H6 parser (`parse_blocks` / `ParsedSource` / `ParsedHeading`) handles ATX and Setext headings, code spans, and list contexts across domain, link, and query code.
  - Lines with 7+ `#` characters parse as plain paragraph text.
  - Moves, merges, normalizations, and heading-level updates that would exceed H6 fail with `ConflictError(Reason.CONSTRAINT)` naming the offending heading.
- `Frontmatter` parsing and mutations stay isolated at the document boundary:
  - `Frontmatter.extract(source)` splits leading YAML (`---`, closing `---` or `...`) or TOML (`+++`) once after any BOM before parsing Markdown with frontmatter detection disabled. Never detect frontmatter on body fragments, even when they start with thematic breaks.
  - `Frontmatter.with_interior()` enforces LF before the closing delimiter for nonempty interiors, preserves closing newline state, and validates delimiter closure only (no full YAML/TOML syntax rejection on `Insert`/`Update`).
  - `Frontmatter.data()` dispatches exhaustively on `FrontmatterFormat` to private pure parsers (`ruamel.yaml` YAML 1.2 safe / stdlib `tomllib`), deep-freezing nested mappings to `frozendict` and sequences to `tuple`. It returns `None` if syntactically invalid or non-mapping so read queries stay resilient.
  - Add the removed frontmatter line prefix back when reporting 1-based document line positions.
  - Reject `before` sibling ordering and any `Move` targeting or sourcing `@frontmatter.*` leaves; document relocation preserves frontmatter verbatim and section extraction creates no frontmatter.
- Targeting a `Document` with `UpdateScope.BODY` edits `Fragment.PREAMBLE`; targeting a `Section` edits `Fragment.BODY`.
- `MarkdownText` stores one immutable LF-normalized `str` per revision and derives lines on demand, preserving final newline distinctions.
- `Sections.insert(section, *, before=None)` resolves `before` to a direct child object before detaching anything. Implicit append at EOF infers the enclosing parent from the last shallower heading; `before` ordering is rejected on physical relocations and new files.
- `Document` and `Section` expose mutable fields (`body`, `children`, `heading`, `in_list`) solely as internal draft ASTs owned by `VfsDraft` (never mutated directly outside `domain/`), keeping per-markdown-string `ParsedSource` and syntactic `Link` caches coherent.
- List-embedded headings (`Section.in_list`) and whole-document splices (`Fragment.DOCUMENT`) preserve structural identity:
  - Whole-document `ALL` splices apply only to post-frontmatter Markdown, update existing section nodes in place so link bindings survive, project link offsets through document edits back to fragment offsets, and enforce `heading_key`, `frontmatter`, and `in_list` preservation.
  - Structural moves, copies, extractions, merges, and removals of list-embedded headings fail with `ConflictError(Reason.CONSTRAINT)`.
  - Section text edits enforce list-ownership invariants via `Document.check_body_edits` and `crosses_list_item` (checking whether an edit crosses an enclosing list-item boundary). Verify restored content in its parent document because isolated parsing loses outer list context.

### Source coordinates and logical evidence

```py
CharOffset = NewType("CharOffset", int)
LineIndex = NewType("LineIndex", int)  # 0-based line index
LineNumber = NewType("LineNumber", int)  # 1-based line number
type Span = tuple[CharOffset, CharOffset]  # half-open, end excluded
type Owner = Document | Section  # Live AST node owning a Markdown fragment
type ReferenceDocuments = Mapping[VfsPath, Document]
type TextSplice = tuple[Owner, Fragment, Edits]


@dataclass(frozen=True, slots=True, kw_only=True)
class Edit:
    """Half-open character range and replacement text in one source string."""

    start: CharOffset
    end: CharOffset
    text: str


type Edits = tuple[Edit, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class TextSlice:
    """Locate one reviewed or committed occurrence in the exact fragment that supplied it."""

    owner: VfsPath
    fragment: Fragment
    source: str
    start: CharOffset
    value: str
    excluded: tuple[Span, ...] = ()

    @property
    def end(self) -> CharOffset: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class GapEvidence:
    """Locate a restoration slot even after its former occupant has been removed."""

    parent: VfsPath
    left: VfsPathPart | None
    right: VfsPathPart | None


@dataclass(frozen=True, slots=True, kw_only=True)
class PlacedSection:
    """Keep exact subtree evidence together with its sibling slot."""

    part: VfsPathPart
    source: str
    gap: GapEvidence

    @property
    def path(self) -> VfsPath: ...
```

Validation and sibling-gap rules:

- `Edit` requires `0 <= start <= end <= len(source)` and disjoint ranges (allowing an empty insertion range at EOF).
- `TextSlice` validates `0 <= start <= end <= len(source)` and `source[start:end] == value` at capture.
- For adjacent siblings leaving the same parent together, capture one outer gap per contiguous run in original sibling order regardless of request order. Keep separate gaps across surviving siblings or different list owners.
- Before undo, verify all owned destinations and check each outer gap once with outgoing transfers detached. Restore each run in source order and reject occupied gaps before publication.

### Virtual workspace port and draft

```py
class VfsEntryKind(StrEnum):
    """Identify what can be listed or read without loading the target body."""

    DIRECTORY = "directory"
    DOCUMENT = "document"
    SECTION = "section"
    FRONTMATTER = "frontmatter"
    FILE = "file"


@dataclass(frozen=True, slots=True)
class VfsEntry:
    """Report a virtual path, its kind, and physical byte size without retaining live draft nodes."""

    path: VfsPath
    kind: VfsEntryKind
    size: int | None = None  # Byte size on DOCUMENT/FILE; None otherwise


class VirtualWorkspace(Protocol):
    """Read-only physical-entry seam (DIRECTORY/DOCUMENT/FILE only; zero Markdown parsing)."""

    def resolve(
        self,
        path: VfsPath,
        *,
        on_skipped: Callable[[VfsPath, str], None] | None = None,
    ) -> VfsEntry | None: ...
    def list_children(
        self,
        path: VfsPath,
        *,
        include_ignored: bool = False,
        include_ignored_glob: str | None = None,
        exclude_globs: tuple[str, ...] = (),
        on_skipped: Callable[[VfsPath, str], None] | None = None,
        on_excluded: Callable[[VfsPath], None] | None = None,
    ) -> tuple[VfsEntry, ...]: ...
    def is_ignored(self, path: VfsPath) -> bool: ...
    def read_text(self, path: VfsPath) -> str: ...
    def read_bytes(self, path: VfsPath) -> bytes: ...


class EditWorkspace(VirtualWorkspace, Protocol):
    """Staging predicate seam extending VirtualWorkspace for mutation checks."""

    def is_same_entry(self, first: VfsPath, second: VfsPath) -> bool: ...
    def occupied_entry(self, path: VfsPath) -> VfsEntry | None: ...
    def paths_overlap(self, first: VfsPath, second: VfsPath) -> bool: ...
    def validate_relocations(
        self, pairs: tuple[tuple[VfsPath, VfsPath], ...]
    ) -> None: ...


class VfsView(Protocol):
    """Read-only full virtual tree (including FRONTMATTER and SECTION nodes) implemented by VfsDraft."""

    def resolve(self, path: VfsPath) -> VfsEntry | None: ...
    def list_children(
        self, path: VfsPath, *, include_ignored: bool = False
    ) -> tuple[VfsEntry, ...]: ...
    def read_text(self, path: VfsPath) -> str: ...


class VfsDraft:
    """Private virtual draft implementing VfsView; all Markdown and virtual-tree mutations use VfsPath."""

    def __init__(
        self,
        workspace: EditWorkspace,
        *,
        include_ignored_glob: str | None = None,
    ) -> None: ...
    def resolve(self, path: VfsPath) -> VfsEntry | None: ...
    def list_children(
        self, path: VfsPath, *, include_ignored: bool = False
    ) -> tuple[VfsEntry, ...]: ...
    def read_text(self, path: VfsPath) -> str: ...
    def changes(self) -> ChangeSet: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class StagedDraft:
    """Named return value for staging a group of operations against a VirtualWorkspace."""

    draft: VfsDraft
    owners: tuple[Owner, ...]
    anchor_changes: tuple[AnchorChange, ...]
    cleanup_dirs: tuple[VfsPath, ...] = ()
```

Boundary and resolution rules for `VirtualWorkspace` (physical-entry level only, implemented by `FileSystem`):

- `resolve` and `list_children` operate strictly on physical workspace entries (`DIRECTORY`, `DOCUMENT`, `FILE`) with zero Markdown parsing, heading resolution, or frontmatter awareness.
- `list_children` applies `.gitignore` (when `not include_ignored`), any explicit non-blank `include_ignored_glob`, and any `exclude_globs` (always excluding `.git/`):
  - Matched ignored candidates from `include_ignored_glob` must still satisfy discovery scope, and live membership is rechecked before apply.
  - Passing `include_ignored=True` exposes all safe non-excluded entries for occupancy/relocation checks or read-only `--no-ignore` queries. Never treat an ignored destination as vacant.
  - An explicitly named non-empty `.gitignore`d `root` on read-only `query`, `check-links`, and folder-merge source directories is auto-opted in (still honoring deeper `.gitignore` rules inside that directory and always excluding `.git/`); `root=""` and tracked directories keep full `.gitignore` enforcement.
- Storage evaluates `.gitignore` and `exclude_globs` **before** symlink probing:
  - Excluded entries are reported to `on_excluded` without symlink probing, so excluded fixtures, dirs, or `.gitignore`d symlinks never trigger `on_skipped` or `INCOMPLETE_SCAN`.
  - When `on_skipped` is `None` (default for all edits, `Remove`, and relocations), any non-excluded symlink or junction fails closed with `StorageError(SYMLINK_UNSUPPORTED)`.
  - Read-only `query_vfs` always supplies `on_skipped(vfs_path, reason)` to both `resolve` and `list_children` so symlinks (including explicit symlink `root`s and symlink link targets) are skipped safely regardless of `include_meta`, recording them in `meta.skipped` when `include_meta=True`.
- `include_ignored_glob` and `exclude_globs` share one glob dialect: workspace-relative POSIX `/` separators supporting `*`, `**`, `?`, and `[seq]`, case-folded on Windows matching `.gitignore` (`igittigitt`). Blank, leading `/`, drive-prefixed, backslash-separator, `..`-escaping, or malformed patterns raise `InputError(InputErrorCode.INVALID_GLOB)`.
- `read_text` decodes document UTF-8 LF text; `read_bytes` reads raw file bytes within `MAX_FILE_BYTES`. Both raise `ValueError` on directories (programming error after `resolve()`), `StorageError(IO_ERROR)` on missing or unreadable files, and `StorageError(FILE_TOO_LARGE)` above `MAX_FILE_BYTES`. `read_text` also raises `StorageError(DECODE_ERROR)` on invalid UTF-8.
- `EditWorkspace` (`is_same_entry`, `occupied_entry`, `paths_overlap`, `validate_relocations`) encapsulates OS case-folding, inode identity checks, case-only rename verification, overlap/chain/cycle checks, and exact relocation subtree membership verification (rejecting extra unreviewed children on move or reverse) inside storage. Upper layers never inspect `Path`, `FsEntry`, or `case_insensitive_fs()` (storage's OS filesystem case-sensitivity check).

Rules for `VfsDraft` / `VfsView` (full virtual tree, Markdown-aware):

- Overlays draft creations, removals, relocations, and opened `Document` trees above `VirtualWorkspace`. `Engine` builds storage-neutral [`BatchSpec`](#physical-storage-and-guarded-publication) from `VfsDraft` outputs and `ChangeSet` so `domain/` never imports `storage/`.
- `resolve` returns `None` only for a valid vacancy, raising `ConflictError(Reason.MISSING)` on `<opaque>/@frontmatter.*`, missing intermediate headings, or invalid paths.
- `list_children` returns optional `FRONTMATTER` followed by root `SECTION` entries on a `DOCUMENT`, direct child sections on a `SECTION` (both in source order), and rejects leaves (`FILE`, `FRONTMATTER`).
- `read_text` reads document text, rendered section subtree, or frontmatter interior; it refuses directories and opaque files.

Single-pass caching assumes no concurrent external mutations during read, planning, or staging within one `prepare`, `preview_transaction`, `apply`, `undo`, or `query` pass:

- Cache observed filesystem entries, directory listings, `.gitignore` lookups, file reads, parsed `Document`s, `ParsedSource`, `Frontmatter.data()`, syntactic `Link`s, VFS `ResolvedLinkTarget` results, and derived address/anchor/link maps keyed by `Document`'s immutable markdown string (invalidated on mutation).
- Discard all caches when the pass returns. `StorageSession.publish`'s live pre-replace time-of-check to time-of-use (TOCTOU) checks guard visible writes (see [performance guardrails and hotspot catches](./architecture.md#performance-guardrails-and-hotspot-catches)).

### Reference resolution

```py
class LinkKind(StrEnum):
    """Classify discovered CommonMark link forms."""

    LINK = "link"
    IMAGE = "image"
    DEFINITION = "definition"


@dataclass(frozen=True, slots=True, kw_only=True)
class Link:
    """Pure syntactic CommonMark link, image, or reference definition owned by Document/Section."""

    kind: LinkKind
    target: str  # Full raw destination string including optional query + fragment, without `<...>`
    spelling: str  # Path portion as written in source before query/fragment (e.g., `./guide.md`)
    query: str
    fragment: str
    angle: bool  # True when destination was wrapped in `<...>`
    start: CharOffset
    end: CharOffset
    line: LineNumber
    signature: (
        str  # Normalized structural identity used to match links across rebase edits
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class Occurrence:
    """Parsed supported link with its owning node, fragment, and document path."""

    owner: Owner
    fragment: Fragment
    document: VfsPath
    link: Link

    @property
    def target(self) -> VfsPath | None: ...
    @property
    def key(self) -> tuple[Owner, Fragment, CharOffset]: ...
    @property
    def spelling(self) -> str: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class ReferenceEdit:
    """One proposed splice edit attached to its owning node and fragment."""

    owner: Owner
    fragment: Fragment
    edit: Edit


@dataclass(frozen=True, slots=True, kw_only=True)
class LinkRepairs:
    """Return proposed edits and deduplicated warnings without mutating owners."""

    edits: tuple[ReferenceEdit, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class RepairPlan:
    """Parameter object grouping transfer state needed for link safety checks and repairs."""

    documents: ReferenceDocuments
    path_mapping: Mapping[VfsPath, VfsPath] = field(default_factory=frozendict)
    splices: Sequence[TextSplice] = ()
    clones: Mapping[Section, Section] = field(default_factory=frozendict)
    merged: Mapping[VfsPath, Section] = field(default_factory=frozendict)
    retired_sections: tuple[Section, ...] = ()
    inverse: bool = False


class ReferenceIndex:
    """Bind incoming links once per pass and propose safe repairs from final addresses."""

    @classmethod
    def bind(cls, view: VfsView, documents: ReferenceDocuments) -> ReferenceIndex: ...
    def explicit(
        self, documents: ReferenceDocuments, owner: Owner, update: Update
    ) -> tuple[ReferenceEdit, ...]: ...
    def check_safety(self, view: VfsView, plan: RepairPlan) -> tuple[str, ...]: ...
    def propose_repairs(self, view: VfsView, plan: RepairPlan) -> LinkRepairs: ...
    def verify(
        self, documents: ReferenceDocuments
    ) -> tuple[Occurrence, ...]: ...  # Return bindings invalidated after mutation


def verify_anchor_slugs(
    documents: ReferenceDocuments, expected: Mapping[VfsPath, str]
) -> None: ...
```

Key reference rules:

`Link` values on `Document`/`Section` stay purely syntactic, and VFS link resolution runs lazily only when required:

| Case | Reference resolution behavior |
| - | - |
| `query_vfs` with link template or `.links` in `select` | Resolves VFS links; opens target documents for slugs only on non-empty `#fragment` targets of `DOCUMENT` entries |
| Structural `Move`, `Remove`, `Update(HEADING)` | Resolves and binds `ReferenceIndex` (see `check_safety()` / `propose_repairs()` below) |
| `Insert` (including `copy`) | Compares pre/post document heading slugs in memory over operand documents first; skips workspace-wide backlink scans when no anchors shift, and binds `ReferenceIndex` when anchors shift |
| Cross-file `copy` with `repair_links=True`, no anchor shift | Binds and rebases only links inside the copied subtree without scanning unrelated workspace backlinks |
| `Update(FILE_LINK)` | Uses lexical matching via `explicit()` (`update(scope="file_link")` has no `repair_links` flag and always rewrites matched destinations) |
| Pure `BODY`/`PROSE`/`@frontmatter.*`, `Update(ALL)`, document/section-body `patch`, non-shifting literal `Insert`, `repair_links=False` pure relocation | Skips `ReferenceIndex` binding and VFS `resolve()` checks entirely; emits no unrelated pre-existing broken-link warnings |

Additional reference rules:

- `Fragment.DOCUMENT` preserves `heading_key`s, so `Update(ALL)` and document `patch` skip workspace-wide backlink scans; `PROSE` performs syntactic link scanning only for exclusion spans.
- Within a pass, `Document` caches its `ParsedSource` and syntactic `Link` tuple keyed by its immutable markdown string (invalidated on mutation). Backlink discovery skips full Markdown parsing on non-operand documents containing neither `](` nor `]:` (lossless CommonMark pre-filter, no persistent link cache).
- `check_safety()` runs against the staged `VfsView` on structural edits (removals, section moves, merges, heading renames, anchor-shifting inserts, and extraction undo) even when `repair_links=False`. Pure physical relocations (`MoveKind.RELOCATE`) with `repair_links=False` skip `ReferenceIndex` and backlink scanning entirely (`S24`).
  - Emits dangling-link warnings on deleted sections, documents, directories, or removed extraction receivers.
  - Rejects silent target switches when deleting one of identical sibling headings would retarget an inbound link to a remaining sibling (`ConflictError(Reason.AMBIGUOUS)`).
- `propose_repairs()` runs only when `repair_links=True`:
  - Computes canonical relative destinations from final addresses, including rebasing missing local links inside moved, copied, or relocated content with warnings while leaving remote URLs and raw HTML tags untouched.
  - Supports titled inline links and angle-bracket destinations via `markdown-it-py`'s `parseLinkDestination`/`parseLinkTitle`, wrapping rebased paths containing spaces or parentheses in `<...>`.
  - Verifies heading-title link edits do not change heading slugs (`verify_anchor_slugs`).
- Supported relative links escaping the workspace (such as `../outside.md`) have no addressable workspace target (`LinkStatus.EXTERNAL`, `resolved=None`); preserve their lexical destination without opening them or allowing traversal in `VfsPath`.
- Undo rebases committed links using canonical relative spelling (`guide.md`) without memorizing redundant `./` prefixes while keeping user-edited labels intact.
- **Strict unreviewed-link rule on undo:** Across both structural transfers and physical relocations, newly authored post-commit links targeting relocated files reject undo (`UNDO_FILE_CHANGED`) rather than silently rewriting unreviewed files.

### Operations

```py
@dataclass(frozen=True, slots=True)
class VfsDestination:
    """Keep the placement path and its optional sibling anchor together."""

    path: VfsPath
    before: VfsPathPart | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class VacantDestination:
    """Distinguish a checked absent path from a missing metadata leaf."""

    path: VfsPath
    ancestor: VfsEntry
    kind: VfsEntryKind


type ResolvedDestination = VfsEntry | VacantDestination


@dataclass(frozen=True, slots=True, kw_only=True)
class Move:
    """Relocate existing content while preserving links when repair_links=True."""

    source: VfsPath
    destination: VfsDestination
    drop_donor_frontmatter: bool = False

    def classify(
        self, *, source: VfsEntry, destination: ResolvedDestination
    ) -> MoveKind: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class Insert:
    """Insert new Markdown/frontmatter content or uniformly copy any addressed VfsPath node."""

    content: str | VfsPath
    destination: VfsDestination
    drop_donor_frontmatter: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class Remove:
    """Remove any VFS node (section, frontmatter, document, opaque file, or directory)."""

    target: VfsPath


class UpdateScope(StrEnum):
    """Limit which parts of the selected Markdown an update may change."""

    ALL = "all"
    PROSE = "prose"
    BODY = "body"
    HEADING = "heading"
    FILE_LINK = "file_link"


@dataclass(frozen=True, slots=True)
class HunkConstraints:
    """Keep ordered line anchors and the direct body's EOF check for V4A revalidation."""

    anchors: tuple[str, ...] = ()
    eof: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class UpdateContext:
    """Constrain a single edit occurrence or insertion gap."""

    before: str = ""
    after: str = ""
    hunk: HunkConstraints | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Update:
    """Replace eligible matches (or whole fragment when old is None) with optional context."""

    target: VfsPath
    scope: UpdateScope
    old: str | None = None
    new: str = ""
    context: UpdateContext | None = None


type Operation = Move | Insert | Remove | Update


class MoveKind(StrEnum):
    """Distinguish reviewed move semantics that must never be reinterpreted on apply."""

    RELOCATE = "relocate"
    MOVE_SECTION = "move_section"
    EXTRACT_SECTION = "extract_section"
    MERGE_DOCUMENT = "merge_document"
    MERGE_DIRECTORY = "merge_directory"
    MOVE_FRONTMATTER = "move_frontmatter"


@dataclass(frozen=True, slots=True, kw_only=True)
class ResolvedMove:
    """Pin the reviewed move kind, destination, and ordered directory donors at preview."""

    kind: MoveKind
    source: VfsPath
    destination: VfsDestination
    donors: tuple[VfsPath, ...] = ()
    original_anchor: VfsPath | None = (
        None  # Pre-move sibling anchor pinned for undo/revalidation
    )
```

### Move endpoints

One `Move` (and its non-destructive twin `Copy`, modeled as `Insert(content=VfsPath, ...)`) takes two `VfsPath` addresses. Resolve entry kinds before classifying the transfer through the shared classifier:

| Source | Destination | Result |
| - | - | - |
| Document, opaque file, or directory | Directory or vacant physical name | Relocate/copy under original basename or target path (rejecting opaque-binary -> `.md` copies) |
| Section | Existing document or section | Transfer, reorder, or copy the subtree at the requested position |
| Section | Directory or vacant Markdown filename | Extract/copy the subtree into a new document (`<dir>/<slug>.md` for an existing directory) |
| Document | Another document or its section | Merge (or merge-copy) the source into the receiver (`move` removes the donor in the same batch) |
| Directory | Document or section | Merge (or merge-copy) its direct Markdown files as ordered sibling subtrees in one transaction |
| Frontmatter | Vacant matching-format frontmatter node | Relocate or copy the YAML/TOML block (`move` removes the source block; `copy` keeps it) |

Rules:

- Reject exact self-addressed physical moves (`a.md -> a.md`) and same-slot section moves (moving a section onto its own current position): `ConflictError(Reason.MISSING)` if absent, `ConflictError(Reason.CONSTRAINT)` if identical. No persistent no-op transactions are created.
- Support case-only renames (`Readme.md` -> `readme.md`). Reject moving a document into its own section, a section into itself or a descendant, or a directory below itself. Reject other same-inode aliases (`is_same_entry`), binary merges, and occupied generated paths.
- Grouped physical relocations are validated together: reject overlapping paths, chains (`A -> B` with `B -> C`), cycles, same-inode or case-folded aliases (while permitting case-only renames), and mixing relocations with merges or section moves.
- Extraction naming and `ResolvedMove` pinning:
  - Heading slugs approximate GitHub-style anchors: lowercase visible heading text, map spaces to `-`, retain `-`, `_`, and Unicode letters/marks/numbers (`L`/`M`/`N`) while dropping other punctuation, and deduplicate collisions with `-1`, `-2`, and so on.
  - Extracting into an existing directory derives `<slug>.md` from the selected heading's original document slug (including duplicate-heading suffix); reject empty/unsafe slugs and collisions.
  - For missing parent directories, supply an explicit final filename (`tutorials/installation.md`); bare missing directories are rejected.
  - `ResolvedMove.destination.path` pins the final physical path (including any derived filename) for `RELOCATE` and `EXTRACT_SECTION`, and the resolved parent for `MOVE_SECTION`, `MERGE_DOCUMENT`, and `MERGE_DIRECTORY`.
- Heading normalization and CommonMark H1--H6 depth:
  - Single-section extraction or copy into a vacant `.md` file promotes the selected root to H1 (no wrapper) and inherits the donor's line-ending format.
  - Multi-section extraction or copy into the same vacant filename, or multi-donor merge into an existing empty file, synthesizes a filename-stem H1 wrapper (`# <receiver-stem>`, exact stem casing) as a `WrapperChange` above sibling H2s, dropping leading blank lines on the first donor (on merges, `ConsumedDocument` restores donors verbatim).
  - A single-donor `MERGE_DOCUMENT` into an existing empty `.md` file promotes a lone non-list root to H1 with no wrapper, or synthesizes `# <receiver-stem>` if preamble or multiple/zero roots exist.
  - Merging places each donor root one level below the destination heading with contiguous increments, emitting ATX headings (`#`, `##`, etc.) when re-leveling. Setext headings parse untouched when not re-leveled; multi-line Setext headings cannot be moved or extracted (`ConflictError(Reason.CONSTRAINT)`).
  - Any move, merge, normalization, or heading update that would exceed H6 is rejected with `ConflictError(Reason.CONSTRAINT)` naming the offending heading.
- Merge receivers, drift, and donor frontmatter:
  - A single enclosing H1 acts as parent when merging into a document; ambiguous multi-root receivers require an explicit parent section. For an empty-receiver merge, pin the receiver document itself and never look up a generated wrapper as an existing parent.
  - Folder merges expand direct eligible Markdown files (case-insensitive `.md` suffix) in ascending filename order, leaving the folder, subdirectories, ignored files, and assets in place (rejecting an empty folder or a receiver inside the source folder). An explicitly named `.gitignore`d source directory auto-opts in its direct Markdown files while still honoring deeper `.gitignore` rules inside it and always excluding `.git/`; non-ignored source folders still exclude `.gitignore`d files unless `include_ignored_glob` matches.
  - Donors containing frontmatter are refused by default (`drop_donor_frontmatter=False`, `ConflictError(Reason.CONSTRAINT)`). Passing `drop_donor_frontmatter=True` discards donor frontmatter with a preview warning and restores it verbatim on undo; receiver frontmatter stays intact. Passing `drop_donor_frontmatter=True` on a non-merge `Move` raises `ConflictError(Reason.CONSTRAINT)`.
  - Unlike a physical rename (which carries independent body edits with the file), a document merge consumes the donor completely, so changed donor text invalidates apply. Retry and undo recheck donor absence and refuse to overwrite a recreated donor.
  - On folder-merge undo, if the receiver was modified independently under the synthesized `# <receiver-stem>` wrapper, reject undo with `UNDO_FILE_CHANGED` (keep `S28` extraction-undo receiver retention).

```mermaid
flowchart TD
    accTitle: Move endpoint classification
    accDescr: Decision tree mapping source and destination VfsEntry kinds to MoveKind outcomes or rejection.
    M["VfsPath and VfsDestination"] --> S{"Resolved source"}
    S -->|Missing or invalid| X["Reject (ConflictError)"]
    S -->|Section| V{"Resolved destination"}
    S -->|Document| D1{"Resolved destination"}
    S -->|Directory| D2{"Resolved destination"}
    S -->|Opaque file| D3{"Resolved destination"}
    S -->|Frontmatter| D4{"Resolved destination"}
    D4 -->|Vacant matching frontmatter| MF["MOVE_FRONTMATTER"]
    D4 -->|Occupied, mismatched, or other| X
    D1 -->|Exact self-address| X
    D1 -->|Directory or vacant name| R["RELOCATE"]
    D1 -->|Document or section| MD["MERGE_DOCUMENT"]
    D1 -->|Opaque file or missing dir| X
    D2 -->|Exact self-address| X
    D2 -->|Directory or vacant name| R
    D2 -->|Document or section| MG["MERGE_DIRECTORY (ordered .md donors)"]
    D2 -->|Opaque file or missing dir| X
    D3 -->|Exact self-address| X
    D3 -->|Directory or vacant name| R
    D3 -->|Document, section, or missing dir| X
    V -->|Directory or vacant .md name| E["EXTRACT_SECTION"]
    V -->|Document or section| T["MOVE_SECTION"]
    V -->|Opaque file, missing dir, or vacant non-.md name| X
    E --> F["Validate structure and apply link policy"]
    MD --> F
    MG --> F
    T --> F
    R --> F
    MF --> F
    F --> B["Compile guarded candidate"]
```

### Update scope

`VfsPath` selects **where** to edit; `UpdateScope` filters eligible content:

| `UpdateScope` | Region | Eligible content |
| - | - | - |
| `ALL` | Document, section subtree, or explicit `@frontmatter.*` leaf | All Markdown including code. Only an explicit metadata path selects raw metadata interior. |
| `BODY` | Document, section, or explicit `@frontmatter.*` leaf | Direct text after frontmatter (`Fragment.PREAMBLE` on `Document`) or heading (`Fragment.BODY` on `Section`) before the first child section or end of record, or raw interior on `@frontmatter.*`. |
| `HEADING` | Selected section's heading | Title text or H1--H6 level (`parent_level < new_level < min_child_level`). Omit `old` for a full ATX/Setext line (e.g. `"### Setup"`); pass `old` for substring replacement (e.g. `old="Installation"`, `new="Setup"`). |
| `PROSE` | Selected document or section subtree | Body text including visible link labels; excludes titles, frontmatter, code blocks, inline code, and link destinations. |
| `FILE_LINK` | Selected document or section subtree | Supported local destinations resolving to the requested virtual file address. |

### Update examples and V4A translation

`UpdateContext` selects one exact occurrence or gap within eligible content. `None` replaces all eligible matches; empty `UpdateContext()` requires exactly one match.

`HunkConstraints` is supplied only by `parse_v4a`. A bare `@@` starts a hunk without an anchor; named headers give ordered exact lines in the selected body. Keep `UpdateContext(hunk=HunkConstraints())` distinct from `UpdateContext()` because even an unnamed hunk advances the patch cursor.

```diff
@@ Windows
@@ PowerShell
-install old
+install new
*** End of File
```

`parse_v4a` parses the line-oriented V4A patch syntax (adapted from OpenAI Agents SDK `apply_diff.py`) into ordered `Update` operations:

- **Hunk grammar:** Optional `@@` (unanchored) or `@@ <anchor>` header lines (one or more consecutive anchor headers before a hunk; subsequent hunks require a header), followed by lines prefixed with `" "` (context; an empty line counts as blank context), `"-"` (remove), or `"+"` (add), and an optional trailing `*** End of File`.
- **Normalization and syntax errors:** Normalizes `\r\n` to `\n` and never falls back to whitespace-insensitive matching. Raises `InputError(INVALID_OPERATION)` on empty patches, lone `\r`, git headers (`---`/`+++`), outer envelopes (`*** Begin Patch` / `*** Update File:`), empty hunks, hunks after `*** End of File`, and unsupported directives.
- **Target scope:** When `target` has no virtual heading tail (`Document`), emits `UpdateScope.ALL` targeting `Fragment.DOCUMENT` (post-frontmatter Markdown). When `target` has a heading tail (`Section`), emits `UpdateScope.BODY` targeting `Fragment.BODY`.
- **Anchor and cursor matching:** In the example above, `parse_v4a` records `HunkConstraints(anchors=("Windows", "PowerShell"), eof=True)`. Locate anchor lines in order from the previous hunk's cursor (never replacing anchors), require the exact old block after them and at the end of the target fragment when `eof=True`, or require a unique match in the remaining search region otherwise.
- **Pure insertions and conflicts:** For an insertion without old lines, an anchor marks the gap immediately after it and EOF marks the final gap. Hunk-not-found or ambiguous placement raises `ConflictError`.

| Old | New | `UpdateContext` | Result |
| - | - | - | - |
| `pip` | `uv` | `UpdateContext(before="Install using ", after=".")` | Change only the unique matching instruction |
| `""` | `"recommended "` | `UpdateContext(before="Install the ", after="package.")` | Insert at the gap in `Install the package.` |
| `"recommended "` | `""` | Same neighbors | Delete the word and its space; keep the gap for undo |
| `pip` | `uv` | `UpdateContext()` | Reject two eligible occurrences |
| `pip` | `uv` | `None` | Replace both occurrences |

`FILE_LINK` parses `old` and `new` as escaped workspace-root virtual file addresses. It matches supported local destinations resolving to `old` and preserves relative spelling style where possible, leaving remote URLs and code examples untouched. Passing `UpdateContext` (`before_context`, `after_context`, `unique=True`) or `old=""` raises `InputError(INVALID_OPERATION)`.

Zero-match handling for `Update(..., context=None)`:

- Single-target `Update` raises `ConflictError(Reason.MISSING)` (no persistent no-op transactions).
- Multi-target `Update(context=None)` (`PROSE`/`ALL`) skips individual 0-match documents and prunes untouched documents from `PendingTransaction.operations` and `target_counts` at `prepare` (so unpreviewed files never block `apply` with `FILE_CHANGED`). It raises `ConflictError(Reason.MISSING)` only when total matches across all targets is `0`.

```py
def parse_v4a(target: VfsPath, patch: str) -> tuple[Update, ...]: ...
```

### Logical changesets and immutable transactions

This block defines logical `Change` records, preview descriptors (`FilePreview`, `BatchPreview`), `ChangeSet`, `CommitCandidate`, `ReviewFingerprint`, immutable transaction type-states (`PendingTransaction` -> `ValidatedCommit` -> `CommittedTransaction` -> `ValidatedUndo`), and `plan()`. Forward references: `FileBatch`, `PhysicalEvidence`, and `StorageSession` are defined in [Physical storage and guarded publication](#physical-storage-and-guarded-publication); `PreviewOptions` and `Diff` are defined in [Orchestration, stores, and preview](#orchestration-stores-and-preview).

```py
class ChangeOrigin(StrEnum):
    """Distinguish author-requested edits from automatic derived effects in previews."""

    DIRECT = "direct"
    DERIVED = "derived"


class DerivedKind(StrEnum):
    """Classify automatic derived text changes so previews never drop them."""

    LINK_REPAIR = "link_repair"
    SEPARATOR = "separator"


class ReplayMode(StrEnum):
    """Select exact-offset vs. scoped match replay for a TextChange."""

    EXACT = "exact"
    SCOPED = "scoped"


@dataclass(frozen=True, slots=True, kw_only=True)
class TextChange:
    """Keep exact committed evidence to verify and reverse one text replacement."""

    before: TextSlice
    after: TextSlice
    derived_kind: DerivedKind | None = None
    replay_mode: ReplayMode = ReplayMode.SCOPED  # EXACT forces exact-offset replay even when context is None (whole-fragment, frontmatter, separators, link repairs, V4A hunks)
    scope: UpdateScope | None = None
    context: UpdateContext | None = None
    retry_owner: VfsPath | None = (
        None  # Final post-rename owner path for earlier body splices
    )

    @property
    def origin(self) -> ChangeOrigin:
        """Derive DIRECT vs. DERIVED strictly from whether derived_kind is set."""
        return (
            ChangeOrigin.DERIVED
            if self.derived_kind is not None
            else ChangeOrigin.DIRECT
        )


class WrapperAction(StrEnum):
    """Explicitly synthesize or remove a filename-stem H1 wrapper heading."""

    CREATE = "create"
    REMOVE = "remove"


@dataclass(frozen=True, slots=True, kw_only=True)
class WrapperChange:
    """Record synthesis or removal of a filename-stem H1 wrapper heading."""

    document: VfsPath
    heading_text: str
    action: WrapperAction


@dataclass(frozen=True, slots=True, kw_only=True)
class ConsumedDocument:
    """Restore a merged donor without reconstructing its original Markdown."""

    path: VfsPath
    text: str


@dataclass(frozen=True, slots=True, kw_only=True)
class SubtreeChange:
    """Preserve both locations, including the gap left by a removed subtree.

    Valid `(before, after)` endpoint pairs:
    - `(PlacedSection, PlacedSection)`: section move or extraction
    - `(PlacedSection, GapEvidence)` / `(GapEvidence, PlacedSection)`: section removal, `Insert`/`copy`, or restoration
    - `(ConsumedDocument, PlacedSection)` / `(PlacedSection, ConsumedDocument)`: document/folder merge or undo
    Full-document `Insert` on a vacant headingless `.md` path records `PhysicalChange(action=PhysicalAction.RESTORE, ...)` (inverted to `PhysicalAction.REMOVE`).
    """

    before: PlacedSection | GapEvidence | ConsumedDocument
    after: PlacedSection | GapEvidence | ConsumedDocument
    origin: ChangeOrigin = ChangeOrigin.DIRECT
    restore_gap: GapEvidence | None = (
        None  # Shared outer gap for contiguous extraction runs (S16 in architecture-scenarios.md)
    )
    final_donor: VfsPath | None = (
        None  # Final donor path for extraction-run verification
    )
    merged_anchors: tuple[
        AnchorTarget, ...
    ] = ()  # Donor -> final anchor map on document/folder merges


@dataclass(frozen=True, slots=True, kw_only=True)
class Relocation:
    """Keep resolved virtual entry addresses for reversal before mapping to storage."""

    source: VfsPath
    destination: VfsPath


@dataclass(frozen=True, slots=True, kw_only=True)
class RemovedFile:
    """Capture exact raw file bytes for reversible physical removal."""

    path: VfsPath
    raw: bytes


class PhysicalAction(StrEnum):
    """Explicitly remove or restore a physical file, document, or directory subtree."""

    REMOVE = "remove"
    RESTORE = "restore"


@dataclass(frozen=True, slots=True, kw_only=True)
class PhysicalChange:
    """Record reversible removal or restoration of a physical file, document, or directory subtree."""

    action: PhysicalAction
    path: VfsPath
    is_directory: bool
    files: tuple[RemovedFile, ...] = ()
    directories: tuple[VfsPath, ...] = ()
    origin: ChangeOrigin = ChangeOrigin.DIRECT


type Change = TextChange | WrapperChange | SubtreeChange | Relocation | PhysicalChange


@dataclass(frozen=True, slots=True, kw_only=True)
class AnchorTarget:
    """One document path paired with its CommonMark heading anchor slug."""

    path: VfsPath
    slug: str


@dataclass(frozen=True, slots=True, kw_only=True)
class AnchorChange:
    """Before-and-after anchor pair for a shifted heading."""

    before: AnchorTarget
    after: AnchorTarget


@dataclass(frozen=True, slots=True, kw_only=True)
class FileDigest:
    """Compact byte-size and SHA-256 digest used in guards and JSON DTOs."""

    size: int
    sha256: str

    @classmethod
    def of(cls, raw: bytes) -> FileDigest: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class FilePreview:
    """Pure virtual diff input for one file transition (zero Path or storage imports)."""

    path: VfsPath
    before: str | None = None
    after: str | None = None
    before_binary_bytes: int | None = None
    after_binary_bytes: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class BatchPreview:
    """Pure virtual summary input produced by CommitCandidate.batch_preview()."""

    files: tuple[FilePreview, ...] = ()
    relocations: tuple[tuple[VfsPath, VfsPath], ...] = ()
    created_directories: tuple[VfsPath, ...] = ()
    removed_directories: tuple[VfsPath, ...] = ()
    cleanup_directories: tuple[VfsPath, ...] = ()

    def is_empty(self) -> bool: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class UndoScope:
    """Pure virtual operands, created receivers, and absent paths derived by StorageSession.undo_scope()."""

    operands: tuple[VfsPath, ...]
    created_receivers: frozenset[VfsPath]
    absent_paths: tuple[VfsPath, ...]
    cleanup_dirs: tuple[VfsPath, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class ChangeSet:
    """Immutable logical transition with exact reversal evidence."""

    write_set: tuple[Change, ...]
    warnings: tuple[str, ...] = ()
    resolved_moves: tuple[ResolvedMove, ...] = ()
    target_counts: Mapping[VfsPath, int] = field(default_factory=frozendict)
    replacements: int | None = (
        None  # Total direct literal/contextual/scoped/patch substitutions (None for non-replacement operations)
    )
    anchor_changes: tuple[AnchorChange, ...] = ()

    def inverse_targets(self) -> tuple[Change, ...]:
        """Reverse owned endpoints (swapping before/after via reverse_endpoints) in reversed write order for safe unwinding."""
        return tuple(reverse_endpoints(change) for change in reversed(self.write_set))


@dataclass(frozen=True, slots=True, kw_only=True)
class CommitCandidate:
    """Pair logical effects with the storage layer's compiled publication batch."""

    effects: ChangeSet
    batch: FileBatch

    @property
    def has_writes(self) -> bool: ...
    def batch_preview(self) -> BatchPreview: ...
    def render_preview(self, preview: PreviewOptions = PreviewOptions()) -> Diff: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class ValidatedCommit:
    """Type-state token authorizing one publication of a revalidated PendingTransaction."""

    pending: PendingTransaction
    candidate: CommitCandidate

    def commit(self, evidence: PhysicalEvidence) -> CommittedTransaction: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class ValidatedUndo:
    """Type-state token authorizing one publication of a validated inverse."""

    committed: CommittedTransaction
    inverse: CommitCandidate


@dataclass(frozen=True, slots=True, kw_only=True)
class ReviewFingerprint:
    """Compact preview verification fingerprint paired with effects on PendingTransaction (no FileBatch across review pause)."""

    relocation_inventories: Mapping[VfsPath, tuple[VfsPath, ...]] = field(
        default_factory=frozendict
    )  # Reviewed member paths under each relocated source root (detects added/removed children)
    merge_donor_digests: Mapping[VfsPath, FileDigest] = field(
        default_factory=frozendict
    )  # Exact byte digests of consumed merge donors verified at apply
    ambiguous_base: Mapping[VfsPath, FileDigest] = field(
        default_factory=frozendict
    )  # Exact byte digests of occurrence-indexed files guarding duplicate-heading ambiguity


@dataclass(frozen=True, slots=True, kw_only=True)
class PendingTransaction:
    """Immutable reviewed preview waiting for apply, discard, or TTL expiry (no FileBatch retained)."""

    operations: tuple[Operation, ...]
    effects: ChangeSet
    fingerprint: ReviewFingerprint
    include_ignored_glob: str | None = None
    repair_links: bool = True

    def revalidate(self, session: StorageSession) -> ValidatedCommit: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class CommittedTransaction:
    """Immutable committed record authorizing write-free retries and guarded undo."""

    operations: tuple[Operation, ...]
    effects: ChangeSet
    evidence: PhysicalEvidence
    include_ignored_glob: str | None = None
    repair_links: bool = True

    def verify_applied(self, session: StorageSession) -> None: ...
    def prepare_undo(self, session: StorageSession) -> ValidatedUndo: ...


type TransactionRecord = PendingTransaction | CommittedTransaction


def plan(
    session: StorageSession,
    operations: tuple[Operation, ...],
    *,
    repair_links: bool = True,
    include_ignored_glob: str | None = None,
) -> tuple[PendingTransaction, CommitCandidate]: ...
```

Immutable transaction type-states prevent illegal lifecycle call sequences without runtime status flags:

- `SqliteTransactionStore` persists compact validated `JSONB` payloads (details in [Orchestration, stores, and preview](#orchestration-stores-and-preview)):
  - Pending records store `ReviewFingerprint` (no `FileBatch` across the review pause); committed records omit forward `FileBatch`.
  - `TextSlice.source` values share a per-record deduplicated string table; binary-only `RemovedFile.raw` moves to `payload_blobs`.
  - Deserialization enforces workspace-containment checks on load.
- Calling `commit()` without `revalidate()`, or `prepare_undo()` on a pending record, is a static type error.
- `PhysicalChange(action=PhysicalAction)` and `WrapperChange(action=WrapperAction)` eliminate boolean polarity flags on `Change`.

### Physical storage and guarded publication

Type ownership across the storage boundary:

- Physical-only types: `FsEntry`, `FileIdentity`, `FileRevision`, `FileTextFormat`, `FileGuard`, `CommittedFile`, `CreatedDirectories`, `DirectoryChange`, `FsMove`, `FileChange`, `WriteDependency`, `FileBatch`, and `PhysicalEvidence`. Upper layers hold `PhysicalEvidence` only as an opaque token.
- Storage-neutral compilation IR (`Engine` -> `StorageSession`): `BatchSpec`, `FileWriteSpec`, `FileRemoveSpec`, and `WriteOrderSpec`. Reuses `Relocation` and `RemovedFile` from `domain/changes.py`, keeps `Change` out of `storage/`, and shares compact value types (`FileDigest`, `FilePreview`, `BatchPreview`, `UndoScope`).
- Size-cap constants: `MAX_FILE_BYTES` and `MAX_UNDO_PAYLOAD_BYTES` live in `primitives` (`errors.py`).

```py
MAX_FILE_BYTES: int = 5 * 1024 * 1024
MAX_UNDO_PAYLOAD_BYTES: int = (
    20 * 1024 * 1024
)  # Raw bytes of RemovedFile.raw + UTF-8 bytes of ConsumedDocument.text, PlacedSection.source, unique TextSlice.source (both before and after, deduplicated), and operations strings (Insert.content, Update.old, Update.new)
type FilePermissions = int  # POSIX permission mode bits / Windows writability mask


@dataclass(frozen=True, slots=True, kw_only=True)
class FileWriteSpec:
    """Create or rewrite a UTF-8 Markdown document."""

    path: VfsPath
    content: str
    format_source: VfsPath | None = (
        None  # Donor path whose BOM/EOL encoding this newly created file inherits
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class FileRemoveSpec:
    """Remove an existing file (capturing exact deletion guard digest when provided)."""

    path: VfsPath
    expected_digest: FileDigest | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class WriteOrderSpec:
    """Order unmoved receiver publication before donor removal."""

    donor: VfsPath
    receiver: VfsPath


@dataclass(frozen=True, slots=True, kw_only=True)
class BatchSpec:
    """Storage-neutral compilation IR decoupling storage/ from domain Change types."""

    writes: tuple[FileWriteSpec, ...] = ()
    removals: tuple[FileRemoveSpec, ...] = ()
    restores: tuple[RemovedFile, ...] = ()
    relocations: tuple[Relocation, ...] = ()
    created_directories: tuple[VfsPath, ...] = ()
    removed_directories: tuple[VfsPath, ...] = ()
    cleanup_dirs: tuple[VfsPath, ...] = ()
    absent_guards: tuple[
        VfsPath, ...
    ] = ()  # Paths that must remain absent on apply/undo (distinct from FileRemoveSpec.expected_digest, which guards existing files being deleted)
    write_dependencies: tuple[WriteOrderSpec, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class Snapshot:
    """Immutable in-memory workspace tree for pure backend tests."""

    files: Mapping[Path, bytes]
    directories: frozenset[Path] = frozenset()
    identities: Mapping[Path, FileIdentity] = field(default_factory=frozendict)


@dataclass(frozen=True, slots=True, kw_only=True)
class FsEntry:
    """Identity and kind observed at lookup for physical ownership checks."""

    path: Path
    identity: FileIdentity
    is_directory: bool


@dataclass(frozen=True, slots=True)
class FileTextFormat:
    """Reproduce observed UTF-8 BOM and line endings on write."""

    bom: bool = False
    newline: Literal["\n", "\r\n"] = "\n"

    @classmethod
    def decode(cls, raw: bytes) -> tuple[str, FileTextFormat]: ...
    def encode(self, text: str) -> bytes: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class FileGuard:
    """Compact physical identity, digest, and mode guard stored in persisted DTOs."""

    identity: FileIdentity
    digest: FileDigest
    mode: FilePermissions


class CommittedFileAction(StrEnum):
    """Mutually exclusive per-file outcome recorded in CommittedFile."""

    CREATED = "created"
    MODIFIED = "modified"
    DELETED = "deleted"


@dataclass(frozen=True, slots=True, kw_only=True)
class CommittedFile:
    """Compact per-file commit summary stored on CommittedTransaction (postimage digests live in PhysicalEvidence.revisions)."""

    path: Path
    action: CommittedFileAction
    format: FileTextFormat  # Encoding written by this publication (distinct from PhysicalEvidence.restore_formats for deleted donors)


class FileIdentity(NamedTuple):
    """Recognize the same physical entry without reading its contents."""

    device: int
    inode: int


@dataclass(frozen=True, slots=True, kw_only=True)
class FileRevision:
    """Bind planning bytes to the observed physical file."""

    identity: FileIdentity
    raw: bytes
    mode: FilePermissions
    mtime_ns: int
    ctime_ns: int

    def same_publication(
        self, other: FileRevision
    ) -> bool: ...  # True when identity, raw bytes, and mode match (ignoring benign mtime/ctime drift)


type CreatedDirectories = Mapping[
    Path, FileIdentity
]  # Empty parent dirs created by this publication, eligible for cleanup


class DirectoryAction(StrEnum):
    """Explicitly create or remove a workspace directory."""

    CREATE = "create"
    REMOVE = "remove"


@dataclass(frozen=True, slots=True, kw_only=True)
class DirectoryChange:
    """Typed directory transition without impossible boolean pairs."""

    path: Path
    action: DirectoryAction


type FsInventory = Mapping[Path, FsEntry | FileRevision | FileGuard | None]


@dataclass(frozen=True, slots=True, kw_only=True)
class FsMove:
    """Map a physical subtree with its observed member inventory."""

    source: Path
    destination: Path
    members: tuple[FsEntry, ...]

    def map_path(self, path: Path) -> Path: ...
    def inverse(self) -> FsMove: ...
    def is_inverse_of(self, move: FsMove) -> bool: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class FileChange:
    """Byte-exact physical write; None distinguishes absence from an empty file."""

    path: Path
    before: bytes | None
    after: bytes | None
    format: FileTextFormat = FileTextFormat()


@dataclass(frozen=True, slots=True, kw_only=True)
class WriteDependency:
    """Order unmoved receiver publication before donor removal."""

    donor: Path
    receiver: Path


@dataclass(frozen=True, slots=True)
class FileBatch:
    """Guarded physical effects compiled by StorageSession for publication."""

    files: tuple[FileChange, ...] = ()
    relocations: tuple[FsMove, ...] = ()
    dependencies: tuple[WriteDependency, ...] = ()
    guards: FsInventory = field(default_factory=frozendict)
    directories: tuple[DirectoryChange, ...] = ()
    cleanup: CreatedDirectories = field(default_factory=frozendict)

    def is_empty(
        self,
    ) -> (
        bool
    ): ...  # True when no files, relocations, directories, or cleanup dirs exist
    def to_preview(self) -> BatchPreview: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class PhysicalEvidence:
    """Opaque post-publication evidence owned and re-verified by StorageSession.

    `revisions` stores only `FileGuard | FsEntry | None` (never ephemeral `FileRevision`),
    so in-memory and reloaded `CommittedTransaction` instances verify identically.
    `restore_formats` preserves original BOM/EOL encoding of deleted donors for undo restoration,
    distinct from `CommittedFile.format` (encoding written on forward publication).
    """

    revisions: Mapping[Path, FsEntry | FileGuard | None] = field(
        default_factory=frozendict
    )
    created: CreatedDirectories = field(default_factory=frozendict)
    restore_formats: Mapping[Path, FileTextFormat] = field(default_factory=frozendict)
    relocations: tuple[FsMove, ...] = ()
    cleanup_warnings: tuple[str, ...] = ()
    files: tuple[CommittedFile, ...] = ()
    absent_guards: tuple[Path, ...] = ()


class StorageSession(EditWorkspace, Protocol):
    """Physical boundary compiling storage-neutral BatchSpec into guarded batches and publishing them."""

    def compile(
        self,
        spec: BatchSpec,
        *,
        prior: PhysicalEvidence | None = None,
    ) -> FileBatch: ...
    def publish(
        self, batch: FileBatch
    ) -> PhysicalEvidence: ...  # Verifies every write/relocation/dir and returns finalized compact PhysicalEvidence
    def verify_evidence(
        self, evidence: PhysicalEvidence
    ) -> None: ...  # Raises ConflictError(MODIFIED/OCCUPIED) for absent paths, CreatedDirectories, and any relocation subtree member inventories
    def capture_exact_files(
        self, paths: Iterable[VfsPath]
    ) -> frozendict[VfsPath, FileDigest]: ...
    def verify_exact_files(
        self,
        expected: Mapping[VfsPath, FileDigest],
        *,
        reason: Reason = Reason.MODIFIED,
    ) -> None: ...  # Raises ConflictError(reason) naming the first mismatched or missing path (used for merge donors and pending ambiguous_base)
    def verify_evidence_postimages(
        self, evidence: PhysicalEvidence, paths: Iterable[VfsPath]
    ) -> None: ...  # Raises ConflictError(MODIFIED) if a committed postimage digest (evidence.revisions FileGuard.digest) drifted
    def undo_scope(self, prior: PhysicalEvidence) -> UndoScope: ...


class WorkspaceLock:
    """OS kernel lock under ~/.mdrefit/locks/<sha256(canonical_workspace)>.lock."""

    def __init__(
        self, root: Path, *, timeout: float = 5.0
    ) -> None: ...  # Blocking poll with AnyIO cancellation check; raises WORKSPACE_BUSY on timeout
    def __enter__(self) -> Self: ...
    def __exit__(self, *args: object) -> None: ...


# `FileSystem(source: Path | Snapshot)` is the concrete `StorageSession` implementation
# over a real workspace directory or an in-memory `Snapshot`.
```

Global state directory, path safety, and OS kernel locks:

- No `.mdrefit/` folder, `.gitignore`, or lock file is created inside user workspaces, and workspaces do not reserve `.mdrefit/`. Global runtime state lives under `~/.mdrefit/` (overridable via `MDREFIT_STATE_DIR`).
- Windows reserved device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`--`COM9`, `LPT1`--`LPT9`) and trailing dots/spaces raise `StorageError(PATH_RESERVED)`. Workspace-escaping paths raise `StorageError(PATH_OUTSIDE_WORKSPACE)`.
- Both `WorkspaceLock` filename hashing and `state.db`'s `workspace_root` column share one canonicalizer helper (case-folded on Windows).
- `WorkspaceLock(root, timeout=5.0)` acquires an OS kernel lock at `~/.mdrefit/locks/<sha256(canonical_workspace)>.lock` (via `filelock`: `LockFileEx` on Windows, `flock` on POSIX) using a blocking poll that checks AnyIO cancellation and raises `TransactionError(WORKSPACE_BUSY)` on timeout. Crashes auto-release immediately with zero abandoned locks and zero manual unlock commands; 0-byte lock files remain persistent anchors (never unlinked during `gc` to avoid POSIX `flock` races).
- `FileSystem(snapshot).publish()` raises `RuntimeError` (programming/test misuse, distinct from user-facing workspace errors).
- In `FsInventory`, a missing key means unobserved, whereas `None` records verified absence.

Encoding, mixed-EOL, and size bounds:

- Decode UTF-8 and record BOM and LF/CRLF per text revision. Reject undecodable bytes (`DECODE_ERROR`) or mixed line endings (`UNSUPPORTED_LINE_ENDINGS`) on rewrite and on consumed merge donors; byte-preserving relocation of mixed-EOL files remains allowed.
- Enforce `MAX_FILE_BYTES` (`5 MiB`) per file.
- Enforce `MAX_UNDO_PAYLOAD_BYTES` (`20 MiB`) total captured payload per transaction across:
  - Raw bytes of `RemovedFile.raw`.
  - UTF-8 bytes of `ConsumedDocument.text`, `PlacedSection.source`, unique `TextSlice.source` (both `before.source` and `after.source`, deduplicated per record via a per-record string table), and `operations` strings (`Insert.content`, `Update.old`, `Update.new`).
- Exceeding either cap during staging raises `StorageError(FILE_TOO_LARGE)`. If live growth pushes an edit past `20 MiB` at `apply` time, `apply` raises `StorageError(FILE_TOO_LARGE)` and leaves the pending transaction intact.
- Output encoding rules: keep receiver format on merge, source format on relocation or single-donor extraction/copy into a vacant `.md` file, current formatting on surviving files, and UTF-8 LF (`\n`) without BOM for brand-new files. Preserve final newline state independently.
- Move unchanged files without decoding. Flush and close normally without `fsync`.

`Remove(directory)` and `Move(directory)` symlink and `.gitignore` checks:

- `Remove(directory)` enumerates with `list_children(..., include_ignored=True, on_skipped=None)` **before** `.gitignore` / `include_ignored_glob` refusal, byte capture, or size-cap checks. Even `.gitignore`d symlinks or junctions fail closed unconditionally with `StorageError(SYMLINK_UNSUPPORTED)` (CLI exit `1`; never bypassed by `include_ignored_glob`).
- `.gitignore` refusal raises `ConflictError(Reason.CONSTRAINT)` naming ignored entries unless `include_ignored_glob` matches them. For `Remove(ignored_dir)`, the glob must match the directory or all entries inside it.
- `Move(directory)` relocates `.gitignore`d `.md` members opaquely without opening or rebasing them unless `include_ignored_glob` matches, emitting the ignored-files preview warning when skipped under `repair_links=True`.

Batch compilation and verification:

- `StorageSession.compile(spec: BatchSpec, ...)` emits at most one `FileChange` per path (none for pure renames), copies `prior.created` into the inverse batch's `cleanup`, verifies inverse relocation symmetry when `prior.relocations` is non-empty, and treats a batch with `cleanup` as non-empty (`FileBatch.is_empty() == False`).
- `StorageSession.publish(batch)` verifies every write, relocation, and directory change and returns finalized compact `PhysicalEvidence` directly.
- `Engine` verifies merge donor digests and pending `ambiguous_base` digests via `StorageSession.verify_exact_files(...)` so `storage/` has zero `Change` dependencies.
- `ValidatedCommit.commit(evidence)` requires non-optional `PhysicalEvidence` (no persistent no-op transactions).
- `CommittedTransaction.verify_applied` and `prepare_undo` call `session.verify_evidence(self.evidence)` to validate strict physical boundaries (absent paths, `CreatedDirectories`, and any relocation member inventories) without breaking `PhysicalEvidence` opacity.

Ordered publication, Windows mechanics, and compensation:

- Preserve file permissions and Windows writability; publish via staged files using atomic replacement (with non-clobber create fallback for new files).
- Order writes as: unmoved referrers and receivers before donors (`WriteDependency` topological ordering) -> relocate -> moved-file writes.
- Pre-replace TOCTOU checks verify expected identity and bytes before writing, and each published file is verified immediately after replacement. Only redundant post-batch re-reads of unrelated non-deleted files are omitted.
- On Windows case-only renames, omit the colliding `None` source key when building `PhysicalEvidence.revisions`.
- Record every visible effect in the completion list before honoring cancellation; finish recording success and committing store state before delivering deferred cancellation.
- Reverse completed steps on `Exception`, `KeyboardInterrupt`, or `anyio` cancellation, retaining the original exception with cleanup diagnostics on failure.
- Raise `CommitError` only when compensation proves the prior state; raise `TransactionError(MANUAL_RECOVERY, uncertain_paths=...)` whenever ownership or restoration is uncertain.
- Skip replaced or populated parents during directory cleanup and report cleanup issues as `cleanup_warnings` without failing an already-verified commit.

### Orchestration, stores, and preview

```py
DEFAULT_TRANSACTION_TTL: timedelta = timedelta(days=1)
SCHEMA_VERSION: int = 8


class PublicationGuard(Protocol):
    """Scoped store guard managing busy state and post-publication completion."""

    def mark_published(self) -> None:
        """Record that workspace writes succeeded so subsequent cancellation never clears busy=0."""
        ...

    def complete_commit(self, committed: CommittedTransaction) -> None:
        """Atomically persist CommittedTransaction and clear busy=0."""
        ...

    def complete_undo(self) -> None:
        """Atomically delete the transaction row and cascading payload_blobs."""
        ...


class TransactionStatus(StrEnum):
    """Persisted transaction lifecycle status."""

    PENDING = "pending"
    COMMITTED = "committed"


@dataclass(frozen=True, slots=True, kw_only=True)
class TransactionSummary:
    """Public metadata projection for CLI status without exposing internal batches or guards."""

    edit_id: EditId
    workspace_root: str
    status: TransactionStatus
    busy: bool
    created_at: datetime
    updated_at: datetime
    uncertain_paths: tuple[str, ...] = ()
    diff_stats: str = ""  # Canonical un-truncated "+<added> -<removed>" (distinct from EditResult.diff_stats)


class TransactionStore(Protocol):
    """Lock-free persistence port for pending and committed transactions with TTL and busy guards."""

    def register(self, tx: PendingTransaction, *, diff_stats: str = "") -> EditId: ...
    def require(self, edit_id: EditId) -> TransactionRecord: ...
    def get_if_present(
        self, edit_id: EditId
    ) -> (
        TransactionRecord | None
    ): ...  # Single PK lookup on workspace miss: raises EDIT_EXPIRED if ID belongs to another workspace; returns None only when genuinely absent (or expired non-busy)
    def discard(
        self, edit_id: EditId
    ) -> None: ...  # Delete pending or committed row + cascading blobs without touching workspace files
    def publication(
        self, edit_id: EditId
    ) -> AbstractContextManager[PublicationGuard]: ...
    def list_records(
        self, *, workspace_root: str | None = None
    ) -> tuple[
        TransactionSummary, ...
    ]: ...  # Ordered by updated_at DESC, rowid DESC; pure read excluding expired non-busy rows (busy=1 retained)
    def sweep_expired(
        self,
        *,
        workspace_root: str | None = None,
        older_than: timedelta | None = None,
        include_busy: bool = False,
        compact: bool = False,
    ) -> int: ...


class DiffMode(StrEnum):
    """Select totals-only, compact files, detailed ops, middle-elided trimmed, or patchable full diffs."""

    STATS = "stats"
    FILES = "files"
    OPS = "ops"
    TRIMMED = "trimmed"
    FULL = "full"


@dataclass(frozen=True, slots=True, kw_only=True)
class PreviewOptions:
    """Select diff detail, optional file/directory filters, and whole-preview line cap."""

    diff: DiffMode = DiffMode.FILES
    files: tuple[VfsPath, ...] = ()
    max_lines: int | None = None  # 1..500; valid only with trimmed or full
    untruncated: bool = False  # Internal/CLI-only (-F patch); valid only with DiffMode.FULL and max_lines is None


@dataclass(frozen=True, slots=True, kw_only=True)
class Diff:
    """Pure virtual rendered preview returned by CommitCandidate.render_preview()."""

    summary: str
    diff: str = ""
    diff_stats: str = ""


class PreviewMode(StrEnum):
    """Result mode returned by prepare and preview_transaction."""

    PREVIEW = "preview"
    UNDO_PREVIEW = "undo_preview"


class ApplyStatus(StrEnum):
    """Short execution status returned by apply and undo."""

    APPLIED = "applied"
    VERIFIED = "verified"  # Idempotent retry (apply on committed); zeroed stats
    UNDONE = "undone"
    DISCARDED = "discarded"  # Undo on pending ID; deletes row/blobs without touching workspace files
    NOOP = "noop"  # Undo on genuinely absent valid 8-hex ID; zeroed stats


@dataclass(frozen=True, slots=True, kw_only=True)
class FileChangeStats:
    """Files-only counts (single bucket per file; moved overrides modified; zeroed on verified/discarded/noop)."""

    modified: int = 0
    added: int = 0
    deleted: int = 0
    moved: int = 0


@dataclass(frozen=True, slots=True, kw_only=True)
class EditResult:
    """Public preview response exposing summary, diff, warnings, stats, and counts without engine internals."""

    edit_id: EditId
    mode: PreviewMode = PreviewMode.PREVIEW  # UNDO_PREVIEW renders the already-inverted ValidatedUndo.inverse candidate (no double inversion)
    summary: str
    diff: str = ""
    warnings: tuple[str, ...]
    stats: FileChangeStats = FileChangeStats()
    replacements: int | None = None
    diff_stats: str = ""  # Format: "+<added> -<removed> lines" (plus "\nPreview truncated." when truncated)


@dataclass(frozen=True, slots=True, kw_only=True)
class ApplyResult:
    """Compact execution response for apply and undo without diff bodies or verbose file lists."""

    edit_id: EditId
    status: ApplyStatus
    stats: FileChangeStats
    replacements: int | None = (
        None  # On undone, reports reversed direct replacement count (None on non-replacement ops)
    )
    warnings: tuple[
        str, ...
    ] = ()  # Merges (*effects.warnings, *evidence.cleanup_warnings)


class EditBackend(Protocol):
    """Adapter-facing edit/query boundary implemented by Backend and test fakes."""

    def open_workspace(self) -> VirtualWorkspace: ...
    def list_records(
        self, *, all_workspaces: bool = False
    ) -> tuple[
        TransactionSummary, ...
    ]: ...  # Ordered by updated_at DESC, rowid DESC; excludes expired non-busy rows (busy=1 retained)
    def sweep_expired(
        self,
        *,
        older_than: timedelta | None = None,
        include_busy: bool = False,
        all_workspaces: bool = False,
        compact: bool = False,
    ) -> int: ...
    def prepare(
        self,
        *operations: Operation,
        include_ignored_glob: str | None = None,
        repair_links: bool = True,
        preview: PreviewOptions = PreviewOptions(),
    ) -> EditResult: ...
    def preview_transaction(
        self,
        edit_id: EditId,
        *,
        preview: PreviewOptions = PreviewOptions(),
    ) -> EditResult: ...
    def apply(self, edit_id: EditId) -> ApplyResult: ...
    def undo(self, edit_id: EditId) -> ApplyResult: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkspaceRoots:
    """Candidate workspace roots passed to Backend resolution factories."""

    explicit: str | None = None
    explicit_source: str = "argument"
    client: str | Sequence[str] | None = None
    client_source: str = "client"
    cwd: str | Path | None = None
    require_absolute: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkspaceInfo:
    """Resolved canonical workspace root path paired with its selection source."""

    root: str
    source: str


class Backend:
    """Implement EditBackend with WorkspaceLock coordination, error translation, and guarded publication."""

    def __init__(
        self,
        open_session: Callable[[], StorageSession],
        store: TransactionStore,
        workspace_lock: AbstractContextManager[object],
    ) -> None: ...
    @classmethod
    def for_workspace(
        cls, root: Path, *, ttl: timedelta | None = DEFAULT_TRANSACTION_TTL
    ) -> Backend: ...
    @classmethod
    def for_roots(
        cls,
        roots: WorkspaceRoots = WorkspaceRoots(),
        *,
        ttl: timedelta
        | None = DEFAULT_TRANSACTION_TTL,  # None disables automatic TTL expiration
    ) -> Backend: ...  # Precedence: explicit (explicit_source) > MCP_WORKSPACE_ROOT ("env") > client (client_source) > cwd ("cwd")
    @classmethod
    def open_workspace_for_roots(
        cls,
        roots: WorkspaceRoots = WorkspaceRoots(),
    ) -> VirtualWorkspace: ...
    @classmethod
    def resolve_workspace_info(
        cls,
        roots: WorkspaceRoots = WorkspaceRoots(),
    ) -> WorkspaceInfo: ...  # Keeps mcp.py pathlib-free


# `backend.py` re-exports `TransactionSummary`, `TransactionStatus`, `WorkspaceRoots`,
# and `WorkspaceInfo` so adapters never import `persistence/store.py`.
```

Store wiring and global SQLite setup:

- Both CLI and MCP construct `Backend` through `Backend.for_workspace(root)` or `Backend.for_roots(...)`, backed by:
  - `SqliteTransactionStore(db_path, *, clock=..., id_generator=..., ttl=DEFAULT_TRANSACTION_TTL)` at `~/.mdrefit/state.db` (overridable via `MDREFIT_STATE_DIR`).
  - `WorkspaceLock` at `~/.mdrefit/locks/<sha256(canonical_workspace)>.lock`.
- Adapters obtain read-only `VirtualWorkspace` sessions via `open_workspace()` / `open_workspace_for_roots(...)`, inspect metadata via `list_records(...)`, and run cleanup via `sweep_expired(...)` without importing storage or store modules.

SQLite schema and concurrency (`WAL`):

- Requires SQLite `3.46+` (native `JSONB` and `json_pretty`). Configures `PRAGMA journal_mode = WAL`, `PRAGMA busy_timeout = 5000`, and per-connection `PRAGMA foreign_keys = ON`.
- Keep SQLite write transactions brief; never hold them across workspace filesystem I/O.
- `transactions` table columns:
  - `edit_id TEXT PRIMARY KEY`: globally unique 8-hex `EditId` (retrying only on `edit_id` primary-key collision and raising `StorageError(STORE_ERROR)` if exhausted).
  - `workspace_root TEXT NOT NULL`: canonical path via the shared canonicalizer (case-folded on Windows).
  - `status TEXT NOT NULL`: `pending` or `committed`.
  - `busy INTEGER NOT NULL`: publication guard flag (`0` or `1`).
  - `created_at TEXT NOT NULL` and `updated_at TEXT NOT NULL`: UTC ISO-8601 timestamps.
  - `uncertain_paths TEXT NOT NULL`: JSON list of paths requiring manual recovery.
  - `diff_stats TEXT NOT NULL DEFAULT ''`: canonical un-truncated `+<added> -<removed>` line delta displayed by `mdrefit status` without decoding `JSONB` (distinct from `EditResult.diff_stats`, which appends `" lines"` and optional `"\nPreview truncated."`).
  - `payload BLOB NOT NULL`: SQLite `JSONB`.
- `payload_blobs` child table: `edit_id TEXT NOT NULL`, `ordinal INTEGER NOT NULL`, `data BLOB NOT NULL`, `PRIMARY KEY (edit_id, ordinal)`, `FOREIGN KEY (edit_id) REFERENCES transactions(edit_id) ON DELETE CASCADE`.
  - Stores only binary `RemovedFile.raw` payloads natively and cascades deletes automatically whenever a row is deleted.
  - UTF-8 text (`ConsumedDocument.text`, `PlacedSection.source`, unique `TextSlice.source`, and `operations` strings) stays directly in `JSONB`.

- `transactions_readable` read-only SQLite `VIEW`: formats `created_at`/`updated_at` via `strftime('%Y-%m-%d %H:%M:%S', ..., 'localtime')` and expands `uncertain_paths`/`payload` (`JSONB`) via `json_pretty(...)` ordered by `updated_at DESC, rowid DESC` for browsing `state.db` in SQLite GUI tools.

ID lookup scoping and read purity:

- Every lookup validates `^[0-9a-f]{8}$` strictly and rejects malformed (non-8-hex) IDs uniformly with `InputError(InputErrorCode.INVALID_OPERATION)` before querying **both** `edit_id` AND canonical `workspace_root`.
- `require()` is a pure read (zero SQLite `DELETE`s). It raises `TransactionError(EDIT_EXPIRED)` when a valid 8-hex ID is missing, expired, or belongs to another workspace, `StorageError(STORE_ERROR)` on corrupt/tampered rows or SQLite failures, and `TransactionError(MANUAL_RECOVERY)` when `busy=1`.
- `get_if_present(edit_id)` is also a pure read. On workspace miss it performs a single PK lookup, raising `TransactionError(EDIT_EXPIRED, "Transaction belongs to another workspace")` if the ID exists elsewhere, and returning `None` only when genuinely absent (or expired non-busy).
- On `undo()`, malformed IDs raise `InputError(INVALID_OPERATION)`, `busy=1` raises `MANUAL_RECOVERY`, wrong-workspace valid 8-hex IDs raise `TransactionError(EDIT_EXPIRED, "Transaction belongs to another workspace")`, and genuinely absent valid 8-hex IDs return `ApplyResult(edit_id=edit_id, status=ApplyStatus.NOOP, stats=FileChangeStats(), warnings=())` idempotently.

Compact `JSONB` persistence:

- Serializes compact validated `JSONB` payloads (for example via Pydantic v2 `TypeAdapter` with custom leaf serializers/validators or a compact tagged codec, without 1:1 mirror DTO boilerplate).
- Replaces `FileRevision.raw` with `FileDigest(size, sha256)` and stores compact `ReviewFingerprint` on pending transactions (no raw `FileBatch` bytes across the review pause; `effects: ChangeSet` still stores reviewed `Change` records).
- Omits forward `FileBatch` from `CommittedTransaction` and deduplicates `TextSlice.source` (both `before.source` and `after.source`) into a per-record string table.
- Stores binary `RemovedFile.raw` in `payload_blobs` under the unified `MAX_UNDO_PAYLOAD_BYTES` (`20 MiB`) cap. If live growth exceeds `20 MiB` at `apply` time, `apply` raises `StorageError(FILE_TOO_LARGE)` and leaves the pending transaction intact.
- Validates strict types, rejects unknown fields, and checks every deserialized `VfsPath`, `ReviewFingerprint` path, and `include_ignored_glob` against workspace containment on load (raising `StorageError(STORE_ERROR)` on corrupt rows).

Expiration, immediate deletion, compaction, and locked busy cleanup (`DEFAULT_TRANSACTION_TTL = 1 day`):

- `SqliteTransactionStore` is lock-free and accepts an injectable `clock: Callable[[], datetime]`, `id_generator: Callable[[], EditId]` (for deterministic PK-collision tests), and `ttl: timedelta | None = DEFAULT_TRANSACTION_TTL` (`None` disables automatic TTL expiry).
- Opportunistic sweeps in `register()` are scoped strictly to the active locked workspace (`WHERE workspace_root = ? AND busy = 0 AND updated_at < ?`) using a zero/short busy wait, deferring immediately on `SQLITE_BUSY` instead of stalling for the full 5-second `busy_timeout`.
- SQLite compaction (`VACUUM` via `compact=True`) runs strictly during `mdrefit gc`.
- `require()` and `get_if_present()` are pure reads (treating expired non-busy rows as expired/absent without issuing `DELETE`). Physical deletion happens solely in command methods: `register()`, `discard()`, `PublicationGuard.complete_undo()`, and `sweep_expired()` / `mdrefit gc`.
- Both committed `undo` (`guard.complete_undo()`) and pending `discard(edit_id)` immediately delete the row (cascading `payload_blobs`) with zero tombstones.
- `Backend.sweep_expired(...)` rejects `older_than < timedelta(0)` with `InputError(INVALID_OPERATION)`; `older_than == timedelta(0)` sweeps immediately.
- Locking rules for `sweep_expired()` / `gc`:
  - `include_busy=False` acquires no workspace lock (`WHERE busy = 0 AND updated_at < ?`, safe with `all_workspaces=True`).
  - `include_busy=True` is strictly single-workspace under its `WorkspaceLock` (`include_busy=True, all_workspaces=True` raises `InputError(INVALID_OPERATION)` -- pass `-W PATH` instead). It clears `busy=1` rows immediately when `older_than=None` while keeping the 1-day TTL for non-busy rows (explicit `older_than` gates both), and never undoes partial disk changes.

Store lifecycle edge-case matrix (precedence order for matching rows: `malformed` -> `wrong-workspace` -> `busy=1` -> `expired` -> `absent`):

| Method / case | Malformed ID | Absent in workspace | Exists in other workspace | Expired non-busy | Pending (`busy=0`) | Committed (`busy=0`) | Active `busy=1` |
| - | - | - | - | - | - | - | - |
| `require(edit_id)` | Raises `INVALID_OPERATION` | Raises `EDIT_EXPIRED` | Raises `EDIT_EXPIRED` | Raises `EDIT_EXPIRED` | Returns `PendingTransaction` | Returns `CommittedTransaction` | Raises `MANUAL_RECOVERY` |
| `get_if_present(edit_id)` | Raises `INVALID_OPERATION` | Returns `None` | Raises `EDIT_EXPIRED` | Returns `None` | Returns `PendingTransaction` | Returns `CommittedTransaction` | Raises `MANUAL_RECOVERY` |
| `discard(edit_id)` | Raises `INVALID_OPERATION` | No-op (returns `None`) | Raises `EDIT_EXPIRED` | Deletes (no-op) | Deletes row & blobs | Deletes row & blobs | Raises `MANUAL_RECOVERY` |
| `list_records()` | N/A | N/A | Filtered unless `all_workspaces=True` | Excluded (pure read; `busy=1` retained) | Included (`status="pending"`) | Included (`status="committed"`) | Included (`busy=True`, `uncertain_paths`) |
| `Backend.apply(edit_id)` | Raises `INVALID_OPERATION` | Raises `EDIT_EXPIRED` | Raises `EDIT_EXPIRED` | Raises `EDIT_EXPIRED` | Revalidates, publishes & returns `APPLIED` | Verifies & returns `ApplyStatus.VERIFIED` | Raises `MANUAL_RECOVERY` |
| `Backend.undo(edit_id)` | Raises `INVALID_OPERATION` | Returns `ApplyStatus.NOOP` | Raises `EDIT_EXPIRED` | Returns `NOOP` | Deletes row & returns `DISCARDED` | Reverses, deletes row & returns `UNDONE` | Raises `MANUAL_RECOVERY` |
| `preview_transaction(edit_id)` | Raises `INVALID_OPERATION` | Raises `EDIT_EXPIRED` | Raises `EDIT_EXPIRED` | Raises `EDIT_EXPIRED` | Returns `PREVIEW` | Returns `UNDO_PREVIEW` | Raises `MANUAL_RECOVERY` |

Schema reset (`PRAGMA user_version = SCHEMA_VERSION`):

- There is no per-row `schema_version` column and no migration code.
- On `PRAGMA user_version` mismatch inside `BEGIN IMMEDIATE`, if any `busy=1` row exists, fail closed with `StorageError(STORE_ERROR)` naming `state.db` (no raw-SQLite fallback parser in `mdrefit status`).
- Otherwise drop and recreate the tables, stamp `PRAGMA user_version = SCHEMA_VERSION`, and log a warning to `stderr` / Python logging (never MCP `stdout`).

Scoped `publication(edit_id)` guard:

- Entering runs `UPDATE transactions SET busy = 1, updated_at = ? WHERE edit_id = ? AND workspace_root = ? AND busy = 0` inside `BEGIN IMMEDIATE` and verifies `rowcount == 1` before any workspace write. It raises `EDIT_EXPIRED` if absent, expired, or deleted by lock-free `gc`, or `MANUAL_RECOVERY` if already `busy=1`.
- Immediately after `publish()` succeeds (still inside deferred signal handling covering `publish()` through completion), `Backend` calls `guard.mark_published()`.
- `guard.complete_commit(committed)` atomically writes the new state while clearing `busy=0`; `guard.complete_undo()` atomically deletes the row and cascading `payload_blobs`. Both verify `rowcount == 1`.
- Exiting on verified non-destructive failure (`CommitError`, `StorageError`, `FILE_CHANGED`, `UNDO_FILE_CHANGED`) or cancellation clears `busy=0` **only while `not published`**.
- Exiting on `MANUAL_RECOVERY` persists `err.uncertain_paths` into `transactions.uncertain_paths` when SQLite is writable and leaves `busy=1` persisted. Any error or cancellation after `mark_published()` also leaves `busy=1` persisted and raises `MANUAL_RECOVERY`.

Preview formatting and `preview_transaction`:

- `CommitCandidate.render_preview(preview=PreviewOptions())` (delegating to `render_preview(effects, batch: BatchPreview, preview=PreviewOptions())`) returns `Diff(summary, diff, diff_stats)` over pure virtual `BatchPreview`/`FilePreview` descriptors (zero `storage` or `pathlib` imports), following [preview and diff formats](./architecture.md#preview-and-diff-formats).
- `PreviewOptions.files` matches `BatchPreview.relocations` (source or destination), `removed_directories`, and `BatchPreview.files`, and is validated in `Backend.prepare` **before** `store.register(pending)`.
- Option validation (`InputError(INVALID_OPERATION)`): reject `max_lines` unless `diff in (DiffMode.TRIMMED, DiffMode.FULL)`; reject `untruncated=True` unless `DiffMode.FULL` and `max_lines is None`; reject `files` with `DiffMode.STATS`, an empty `files` list at adapter boundaries, or a non-empty `PreviewOptions.files` filter matching zero affected files.
- `warnings` are always included across all `DiffMode` values.
- `Backend.preview_transaction(edit_id, preview=...)` never resets `updated_at` or modifies active transaction state.
- `apply` and `undo` (MCP `idempotent_hint=True`) return compact `ApplyResult` values without `summary` or `diff`.

Contract trade-offs and limits:

- `purejq` and `ruamel.yaml` run in-process without sandboxing under the trusted single-user local PC assumption.
- 8-hex `EditId` gives $2^{32}$ keys (retrying on PK collision and failing with `STORE_ERROR` if exhausted).
- `filelock` acquires OS kernel locks with a `5.0`s blocking timeout (`WORKSPACE_BUSY`).
- `BatchSpec` adds one small IR translation layer to keep `storage/` free of `Change` dependencies.

### Read-only VFS query layer

Built directly on `VirtualWorkspace` without leaking physical paths or mutating drafts. It uses discovery-filtered `list_children`, cached parsed `Document`s with `Frontmatter.data()` and syntactic `Link`s, and the shared pure link-resolution helpers (`LinkStatus`, `ResolvedLinkTarget`, `resolve_local_path`) owned by `domain/link_checks.py` so `Query --> Domain` stays acyclic:

```py
# Defined in domain/link_checks.py (shared by ReferenceIndex and query_vfs):
class LinkStatus(StrEnum):
    """Classify VFS-resolved link target status (shared pure resolver used by queries and link checks)."""

    OK = "ok"
    BROKEN_FILE = "broken_file"
    BROKEN_FRAGMENT = "broken_fragment"
    EXTERNAL = "external"
    SKIPPED = "skipped"  # Referenced target was skipped (symlink, > 5 MiB, decode error, or IO_ERROR)


@dataclass(frozen=True, slots=True, kw_only=True)
class ResolvedLinkTarget:
    """VFS-layer resolution of a Link target string (cached during traversal)."""

    status: LinkStatus
    resolved: VfsPath | None = (
        None  # None when external (URI scheme or workspace-escaping relative path like ../outside.md) or invalid
    )
    fragment: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ResolvedLink:
    """Link enriched with owning VfsPath and cached VFS resolution for queries."""

    source: VfsPath
    document: VfsPath
    target: str
    resolved: VfsPath | None
    fragment: str | None
    kind: LinkKind
    status: LinkStatus
    line: LineNumber  # Emitted as int in to_record()

    def to_record(self) -> dict[str, object]: ...


class QueryTemplate(StrEnum):
    """Built-in read-only query presets carrying defaults and metadata flags."""

    BROKEN_LINKS = "broken_links"
    LINKS = "links"
    BACKLINKS = "backlinks"
    FRONTMATTER = "frontmatter"


@dataclass(frozen=True, slots=True, kw_only=True)
class VfsQuery:
    """Standalone read-only VFS query (zero subclass override widening)."""

    root: VfsPath = VfsPath()
    max_depth: int | None = None  # 0 = root only, 1 = direct children, None = unlimited
    heading_depth: int | None = (
        None  # 0 = no virtual heading descent (files/docs only for dir/doc roots, skipping heading parsing; root section only for SECTION roots), 1 = +1 level (frontmatter + root headings for dir/doc roots; direct child headings for SECTION roots), None = all
    )
    select: str | None = None  # Optional jq filter expression (via purejq)
    vars: Mapping[str, object] | None = (
        None  # CLI --arg / --argjson jq variables (omitted on MCP query)
    )
    no_ignore: bool = False  # Disable .gitignore (.git/ always excluded; CLI-only)
    exclude: tuple[
        str, ...
    ] = ()  # Repeatable workspace-relative exclusion globs (CLI-only)
    slurp: bool = (
        False  # True collects flat records into one JSON array (jq -s; CLI-only)
    )
    template: QueryTemplate | None = None
    include_meta: bool = (
        False  # CLI-only opt-in; always enabled when template is broken_links
    )
    skip: int = 0
    limit: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class VfsNode:
    """Flat immutable record emitted lazily for each visited VFS entry."""

    path: VfsPath
    kind: VfsEntryKind
    name: str
    parent: VfsPath | None
    fs_depth: int  # Kept as emitted jq field name (bounded by query max_depth)
    heading_depth: int
    stem: str | None = None
    suffix: str | None = None
    size: int | None = None
    slug: str | None = None
    title: str | None = None
    document: VfsPath | None = None
    level: int | None = None
    occurrence: int | None = None
    line: LineNumber | None = (
        None  # Line fields emit as int in to_record() / to_summary()
    )
    end_line: LineNumber | None = None
    body_start: LineNumber | None = None
    body_end: LineNumber | None = None
    frontmatter: frozendict[str, object] | None = None
    content: str | None = None
    body: str | None = None
    links: tuple[ResolvedLink, ...] | None = None

    def to_summary(self) -> dict[str, object]: ...
    def to_record(self) -> dict[str, object]: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class QueryMeta:
    """Opt-in execution completeness diagnostics for read-only queries."""

    scanned: int
    excluded: tuple[VfsPath, ...]
    skipped: tuple[str, ...]
    total: int


@dataclass(frozen=True, slots=True, kw_only=True)
class QueryResult[T]:
    """Paginated read-only query result carrying optional execution metadata."""

    items: tuple[T, ...]
    truncated: bool
    next_skip: int | None
    meta: QueryMeta | None = None


def walk_vfs(
    workspace: VirtualWorkspace,
    query: VfsQuery = VfsQuery(),
    *,
    kinds: frozenset[VfsEntryKind] | None = None,
    content: bool = False,
    links: bool = False,
    frontmatter: bool = False,
    line_spans: bool = False,
) -> Iterator[VfsNode]: ...
def query_vfs(
    workspace: VirtualWorkspace,
    query: VfsQuery = VfsQuery(),
    *,
    force_content: bool = False,
) -> QueryResult[object]: ...
def query_nodes(
    workspace: VirtualWorkspace,
    query: VfsQuery = VfsQuery(),
    *,
    content: bool = False,
) -> QueryResult[
    VfsNode
]: ...  # Raises ValueError if query.select or query.template is set
```

Streaming, aggregation (`slurp`), bounds validation, and error translation:

- `query_vfs` rejects invalid bounds (`max_depth < 0`, `heading_depth < 0`, `skip < 0`, or `limit is not None and limit < 1`) with `InputError(InputErrorCode.INVALID_QUERY, ...)`.
- Compiles `select` once via `purejq` (`purejq>=0.3.1`, forwarding `vars` when supplied) and translates `JqParseError`/`JqError` into `InputError(InputErrorCode.INVALID_QUERY, ...)`.
- Streams O(1)-memory matches with early-stop I/O when `slurp=False` and `include_meta` resolves to `False`.
- Collects all flat records into one JSON array (`jq -s`) when `slurp=True`. Combining `slurp=True` with `include_meta=True` still populates `meta` with `total` equal to the emitted post-aggregation items; `skip`/`limit` paginate the emitted `jq` output values (returning `[result]` for a single aggregation).
- When an explicit non-empty `root` does not resolve, raises `ConflictError(Reason.MISSING)` with up to 5 close candidate `VfsPath` suggestions if the owning document exists.

Auto-loading flags and lazy pruning (`query_vfs` inspects the parsed `purejq` AST rather than substring matching, avoiding false positives on `.body_start`/`.body_end` or string literals):

| Flag | Automatically enabled when | Notes |
| - | - | - |
| `content=True` | `.body` or `.content` is referenced in `select` | CLI `-F tree` and implicit `-F raw` (`select=None`, `template=None`) call `query_nodes(workspace, query, content=...)` directly for typed `VfsNode` instances with zero dict round-trip, passing `content=True` when `-C`/`--context > 0` or implicit `-F raw` slices are needed |
| `links=True` | `.links` is referenced or a link template is active | Uses the shared pure resolver |
| `frontmatter=True` | `.frontmatter` is referenced or `template="frontmatter"` is active | Uses `Frontmatter.extract` even when `heading_depth == 0`, with zero heading parsing |
| `line_spans=True` | `.line`, `.end_line`, `.body_start`, or `.body_end` is referenced | Opens documents consistently even at `heading_depth == 0` |

- When `heading_depth == 0`, no template is active, and none of `.content`, `.body`, `.links`, `.frontmatter`, `.line`, `.end_line`, `.body_start`, or `.body_end` is referenced in `select`, `walk_vfs` opens zero Markdown files.
- When `heading_depth == 0` and `line_spans`, `frontmatter`, and `content` are `False` (`template="broken_links"`, `"links"`, `"backlinks"`, or `select` AST referencing `.links` alone), documents containing neither `](` nor `]:` skip full Markdown parsing (while still reading bytes for UTF-8 / `5 MiB` checks and `meta.scanned`).
- Opaque `FILE` entries and directories are never opened and omit `.content`, `.body`, `.links`, `.line`, `.end_line`, `.body_start`, and `.body_end` (which evaluate to `null` in `jq`).

Built-in templates (`QueryTemplate`; see [Built-in query templates](./architecture.md#built-in-query-templates) for the complete 4-template reference table and verbatim `jq` pipelines):

- `broken_links`: applies `heading_depth=0` uniformly (`kinds={DOCUMENT}` on dir/doc roots; root section only on `SECTION` roots; empty `items=()` on `FILE`/`FRONTMATTER` roots, with `meta.scanned=0` on `FILE`). Enables link resolution and `include_meta=True`; rejects explicit `heading_depth`.
- `links`: same `root`-adaptive scoping with link resolution enabled and `include_meta=False` (opt-in on CLI); rejects explicit `heading_depth`.
- `backlinks`: **requires non-empty `root`** (`root=""` raises `InputError(INVALID_QUERY)`; missing `root` raises `ConflictError(MISSING)` with up to 5 close heading suggestions; `@frontmatter.*` root emits `items=()`).
  - Resolves `root` first (auto-opting-in an explicitly named `.gitignore`d target), then scans workspace `""` with `kinds={DOCUMENT}`, `heading_depth=0`, and `links=True`, respecting `.gitignore` (unless `no_ignore=True`), `exclude`, and the lossless `](` / `]:` pre-filter.
  - Matches inbound links targeting the resolved directory prefix, document, opaque file, or exact section anchor slug (including `-1`/`-2` duplicate suffixes; self-links are included and filterable via `select(.document != .resolved)`).
  - Defaults `include_meta=False` (opt-in on CLI) and rejects explicit `max_depth` and `heading_depth` (`InputError(INVALID_QUERY)`).
- `frontmatter`: sets `kinds={DOCUMENT}` and `heading_depth=0` (`Frontmatter.extract()` only, zero heading parsing; `FILE`/`SECTION`/`FRONTMATTER` roots emit `items=()`). Permits `max_depth`, rejects explicit `heading_depth`, defaults `include_meta=False`, and emits `{path, frontmatter}` for documents with valid YAML 1.2 or TOML mapping frontmatter.
- Supplying `select` alongside any template pipes it after the template (`(base) | (select)`). Explicit `heading_depth` overrides alongside any template fail with `InputError(INVALID_QUERY)`.

Opt-in execution metadata (`include_meta`):

- Defaults to `False` (early-stop lazy streaming, `meta=None`), except on `broken_links` where the template enables it.
- Read-only `query_vfs` always passes `on_skipped` to both `VirtualWorkspace.resolve` and `VirtualWorkspace.list_children`, so symlinks (including explicit symlink `root`s and symlink link targets) are skipped safely regardless of `include_meta`.
- When `include_meta` resolves to `False`, unreadable (`IO_ERROR`), invalid-UTF-8 (`DECODE_ERROR`), or oversized (`> 5 MiB`, `FILE_TOO_LARGE`) files still fail closed with `StorageError`.
- When `include_meta` resolves to `True`, `query_vfs` also passes `on_excluded` (so excluded paths and `.gitignore`d symlinks appear under `meta.excluded` rather than `meta.skipped`), scans the full `root` subtree to completion, classifies skipped referenced link targets as `LinkStatus.SKIPPED` (never false `broken_*` or `ok`), and populates `meta`:
  - `scanned`: count of Markdown documents scanned inside `root` (or workspace `""` for `backlinks`).
  - `excluded`: top-most `.gitignore`- or `exclude`-excluded directory or file `VfsPath`s (`no_ignore=True` disables `.gitignore`, still honoring `exclude` and excluding `.git/`).
  - `skipped`: `"<vfs_path>: <reason>"` strings (deduplicated by `vfs_path`) covering oversized (`> 5 MiB`), unreadable, invalid-UTF-8, and symlink files (including referenced link targets outside `root`) instead of aborting the stream.
  - `total`: count of matched output items before `skip`/`limit` pagination.

Compact default `to_summary()` vs. full `to_record()` shape (see [query return formats and examples](./architecture.md#query-return-formats-and-examples) for serialized JSON and CLI output examples):

- When `select=None` and `template=None`, `query_vfs` emits compact 2--4 key summaries via `VfsNode.to_summary()`:
  - `directory`: `{path, kind}`
  - `file` / unopened `document`: `{path, kind, size}`
  - Opened `document` / `frontmatter` / `section`: `{path, kind, line, end_line}`
- When `select` is supplied, `purejq` receives the full non-null `VfsNode.to_record()` object (so `select="."` returns full non-null `VfsNode` records).
- Serialization rules: every `VfsPath` serializes as a canonical trailing-slash-free `str`; enums emit string values; `frontmatter` is a plain `dict | None` (via `Document.frontmatter.data()`); `None`/absent fields are omitted from `VfsNode.to_record()` (evaluating to `null` in `jq`). `ResolvedLink.to_record()` retains its fixed 8 keys so explicit `resolved: null` remains visible on `broken_file`.
- Field semantics: `.size` holds byte size on `DOCUMENT`/`FILE`; `.suffix` holds file extension on `DOCUMENT`/`FILE`; `.slug` holds the CommonMark anchor slug on `SECTION`; `.body_start`/`.body_end` hold 1-based inclusive direct body line spans; `.body` holds direct owned text.
- `.links` matches `.content` range semantics (whole document on `DOCUMENT`, section + subsections on `SECTION`, `None` on directories/frontmatter/opaque files), resolved through the same shared pure link-resolution helper as `ReferenceIndex` and cached lazily to `ResolvedLink`.

## Adapter surface (CLI and MCP)

All CLI commands, MCP tool signatures, wire `TypedDict` payloads, workspace-resolution precedence, the discriminated MCP 5-op / CLI 6-op edit schemas, and exit-code mappings live side-by-side in [CLI and MCP design](./cli-mcp-design.md):

- [Workspace resolution](./cli-mcp-design.md#workspace-resolution) (CLI `-W`/`--workspace` and MCP `workspace` tool / per-call override)
- [Read and inspection](./cli-mcp-design.md#read-and-inspection) (`mdrefit query`, `mdrefit check-links`, and MCP `query`)
- [Discriminated edit operation schemas (MCP 5-op vs. CLI 6-op)](./cli-mcp-design.md#discriminated-edit-operation-schemas-mcp-5-op-vs-cli-6-op) (MCP: `move`, `copy`, `insert`, `remove`, `update`; CLI adds `patch`)
- [Preparing and previewing edits](./cli-mcp-design.md#preparing-and-previewing-edits) (`mdrefit prepare` and MCP `prepare_edit`)
- [Applying and undoing edits](./cli-mcp-design.md#applying-and-undoing-edits) (`mdrefit apply`/`undo` and MCP `apply_edit`/`undo_edit`)
- [Error formatting and exit codes](./cli-mcp-design.md#error-formatting-and-exit-codes) (shared JSON error payload and CLI `ExitCode` mapping)

## Operations and compensation

| Operation | Read set and apply checks | Net write set | Undo or conflict |
| - | - | - | - |
| Frontmatter | Verify format and affected source, or absence of both formats on insert | Change only selected `Frontmatter` on the document | Verify committed interior or absence before restoring removed block; preserve unrelated body edits |
| Insert or copy | Verify parent, slot, and any copy source (section, frontmatter, document, opaque file, or directory) | Fresh subtree, frontmatter block, document/directory merge without donor removal, or `PhysicalChange(RESTORE)` with rebased outbound links | Remove only the intact owned insertion, created files, and empty created directories |
| Remove | Verify ownership (any `VfsEntryKind`), inventory, `.gitignore` / symlink guards, and `5`/`20 MiB` caps | Vacated slot or `PhysicalChange(REMOVE)` plus dangling-link warnings | Restore into verified gap, frontmatter verbatim, or vacant path with exact bytes and format |
| Section move | Verify intact donor and destination slot | One `SubtreeChange` per moved subtree | Return intact subtree to proven gap; reject occupied gaps |
| Extract section | Verify source(s) and resolved filename vacancy | Create receiver, transfer subtree(s), repair links by default | Restore donor gap(s), remove owned content/wrapper, delete receiver only if empty |
| Merge document | Verify complete donor, placement, and affected references | Insert subtree (dropping donor frontmatter only if `drop_donor_frontmatter=True`), repair links by default, remove donor | Restore donor text (including frontmatter) at vacant path and remove only the proven insertion |
| Merge folder | Verify ordered direct donors and shared placement | One document merge per donor in one final batch | Preflight all donor paths and owned roots before reversing any transfer |
| Heading update | Check title/level (H1--H6, hierarchy preserved), ancestry, and affected bindings | Title/level `TextChange` and requested repairs | Restore title/level and bindings while preserving unrelated body edits |
| Contextual update & `patch` | Locate exact slice or gap with required hunk constraints | Exact `TextChange`(s) | Verify committed slice or both sides of deletion gap; reject ambiguity (`UNDO_FILE_CHANGED`) |
| Scoped update | Verify reviewed `old` match set unchanged on apply | Only substitutions actually made | Verify each committed occurrence and its local context before reversing; never mutate unrelated rewritten prose |
| Physical move | Verify source ownership, inventory, destination vacancy (preserving case-only renames), and reviewed link bindings | `Relocation` mapping and requested repairs | Verify reverse ownership, vacancy, and absence of unreviewed late links; rebase committed links to canonical relative paths |

Key invariants:

- `Remove` checks separators/inventory, refuses `.gitignore`d directories unless `include_ignored_glob` matches, rejects symlinks unconditionally, enforces `5 MiB` / unified `20 MiB` payload caps, and rejects duplicates/overlaps in groups. Undoing physical removal emits `PhysicalChange(action=PhysicalAction.RESTORE)` at the vacant path.
- `Extract section` creates an H1 root inheriting donor EOL for 1 donor, or a `WrapperChange` (`# <receiver-stem>`) for 2+ donors. Undoing an extraction deletes the created receiver only when empty, warning on any newly dangling file-level links.
- Case-only renames preserve both path spellings: `Readme.md` -> `readme.md` is allowed when vacant or verified as the same entry under new casing, while other same-inode aliases and collisions are rejected.
- Self-addressed physical moves are rejected (`Reason.MISSING` if absent, `Reason.CONSTRAINT` if identical); no persistent no-op transactions are created.
- **Warning (ignored operands):** When an edit with `repair_links=True` modifies, moves, or renames an explicitly targeted `.gitignore`d operand without `include_ignored_glob`, emit a preview warning noting that links inside `.gitignore`-excluded files were not scanned for repairs.
- Scoped vs. contextual satisfaction:
  - Both contextual and scoped pending edits require the reviewed match set on apply and reject mid-preview partial satisfaction with `FILE_CHANGED`.
  - Committed retries verify outcomes idempotently without writing; undo reverses only committed occurrences with verified local context.
  - Independent edits to distinct terms in the same paragraph ([`S11`](./architecture-scenarios.md#s11-independently-preview-and-undo-changes-in-one-paragraph)) still apply and undo cleanly.
  - Warn at preview about pre-existing matches of `new` in scope without rejecting apply solely because `new` exists.

## Live input checks

`TransactionStore.require` checks workspace, ID format, TTL expiration, and `busy` state. Immutable transaction states enforce lifecycle rules:

- **Pending apply:** `PendingTransaction.revalidate(session)` keeps the stored preview intact on refusal and returns `ValidatedCommit` on success. Publishing returns `PhysicalEvidence` (with refreshed `FsMove.members` identities for rewritten moved files), and `validated.commit(evidence)` produces `CommittedTransaction`.
- **Committed retry:** `CommittedTransaction.verify_applied(session)` verifies committed outcomes without writing or requiring an intact undo gap.
- **Undo:** Only `CommittedTransaction.prepare_undo(session)` constructs `ValidatedUndo`.
- **Three-way merge rule:** First verify identity and predicates. If live equals base, take proposed; if proposed equals base, keep live. Equality alone cannot authorize removing a donor or overwriting an occupied destination.
- **Strict rule (unreviewed repairs):** Across all operations with `repair_links=True` (section moves, extractions, merges, heading title changes, and physical file or directory relocations), newly required unreviewed repairs -- including late inbound links added after preview or commit -- reject apply or undo (`FILE_CHANGED` / `UNDO_FILE_CHANGED`) rather than modifying unreviewed files.
  - Exception: on extraction undo (`S28`), deleting an empty created receiver with late file-level links emits a dangling-link warning matching forward `Remove`, because no unreviewed referrer file is modified.
- **Drift caveats:** Never overwrite a surviving file with its preview copy. After drift, an occurrence number alone cannot distinguish identical siblings; if a new identical `Notes` appears before a recorded `Notes[2]`, refuse removal unless independent evidence (`GapEvidence`, `ReviewFingerprint.ambiguous_base`, or `TextSlice`) proves ownership.

| Live observation | Decision |
| - | - |
| Required file or section missing | Reject (`FILE_CHANGED` / `UNDO_FILE_CHANGED` with `Reason.MISSING`). Never search for a replacement. |
| Destination expected absent now occupied | Reject (`Reason.OCCUPIED`) before overwriting. |
| Relevant ownership and predicates unchanged | Reuse reviewed selections and compile the validated candidate from live input. |
| Unrelated content changed in the same file | Verify affected evidence and reconstruct the edit against live text, preserving independent edits. |

### Behavioral guarantees summary

| Guarantee | Scope |
| - | - |
| Grouped physical relocations | Validated together against one inventory and final path map, rejecting overlaps, chains, cycles, and case-folded aliases while preserving case-only renames |
| `repair_links=True` default | Repairs inbound and rebased links by default (`repair_links=False` opts out; see caveats below) |
| Implicit append parent inference | Appending a section to a document infers its enclosing parent from the last shallower heading |
| Separate frontmatter & preamble | `Document.frontmatter` (optional `Frontmatter`) and `Fragment.PREAMBLE` stay distinct from the first section |
| Homogeneous multi-document `Update` | Workspace literal replacement (`PROSE` or `ALL`) executes across matched documents under one `EditId` with all-or-nothing validation |

`repair_links` caveats:

- Non-modifying safety checks (dangling-link warnings and duplicate-heading silent target-switch refusal) stay active on structural edits (removals, section moves, merges, heading renames, anchor-shifting inserts, and extraction undo) even when `repair_links=False`.
- Explicit `update(scope="file_link")` has no `repair_links` flag and always rewrites matched destinations.
- Pure `BODY`/`PROSE`/`@frontmatter.*` updates, section patches, and `repair_links=False` pure relocations (`S24`) skip `ReferenceIndex` and link resolution entirely.
- `Update(ALL)`, document `patch` (which preserve `heading_key`s), and non-shifting `Insert` / `copy` skip workspace-wide backlink scans; read queries resolve `.links` lazily only when requested.
