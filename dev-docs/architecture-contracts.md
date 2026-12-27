# Markdown editing engine contracts

This document is the authoritative specification for `mdrefit`'s layer protocols, value types, unified error taxonomy, Mermaid class diagrams, operation matrices, and live validation rules. It is organized by architectural layer rather than concrete source filenames.

**Implementation pending.** These contracts specify ordered edits, retained history, shared views and edit references for CLI and MCP. Upgrading to schema 9 resets all history, including incomplete edits, once the store rules out active publication.

Companion docs:

- [Engine architecture](./architecture.md): conceptual invariants and lifecycle rules ([objective](./architecture.md#objective), [design decisions and deliberate non-goals](./architecture.md#design-decisions-and-deliberate-non-goals), [risks and limits](./architecture.md#risks-and-limits))
- [Use cases](./use-cases.md): user-facing workflows
- [Architecture scenarios](./architecture-scenarios.md): component sequences (`S01`--`S30`)
- [Query and preview](./query-and-preview.md) defines the records available to selection and shows rendered results.
- [CLI and MCP design](./cli-mcp-design.md) covers commands, tool signatures, shared operations, MCP patch input, flags, exit codes and pipelines.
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
    - [SQLite storage](#sqlite-storage), [retention and GC](#history-retention-and-garbage-collection), [lifecycle matrix](#store-lifecycle-edge-case-matrix), [schema reset](#schema-reset) and [publication guard](#publication-guard)
  - [Preview rendering rules](#preview-rendering-rules)
  - [Read-only VFS query layer](#read-only-vfs-query-layer)
- [Adapter surface (CLI and MCP)](#adapter-surface-cli-and-mcp)
- [Operations and compensation](#operations-and-compensation)
- [Live input checks](#live-input-checks)

### Layer and symbol jump table

| Layer / concern | Key symbols | Section |
| - | - | - |
| Errors & IDs | `EditId`, `MdrefitError`, `Reason`, `ConflictError`, `InputError` (`InputErrorCode`), `StorageError` (`StorageErrorCode`), `TransactionError` (`TransactionCode`), `CommitError` | [Unified error taxonomy](#unified-error-taxonomy) |
| Domain & frontmatter | `Fragment`, `VfsPathPart`, `VirtualTail`, `VfsPath`, `FrontmatterFormat`, `Frontmatter`, `Heading`, `MarkdownText`, `Sections`, `Section`, `Document` | [Virtual addresses, document model, and frontmatter](#virtual-addresses-document-model-and-frontmatter) |
| Coordinates & evidence | `CharOffset`, `LineIndex`, `LineNumber`, `Span`, `Edit`, `TextSlice`, `GapEvidence`, `PlacedSection` | [Source coordinates and logical evidence](#source-coordinates-and-logical-evidence) |
| Virtual workspace & draft | `VfsEntryKind`, `VfsEntry`, `VirtualWorkspace`, `EditWorkspace`, `VfsView`, `VfsDraft`, `StagedDraft` | [Virtual workspace port and draft](#virtual-workspace-port-and-draft) |
| References & links | `LinkKind`, `Link`, `Occurrence`, `ReferenceEdit`, `LinkRepairs`, `RepairPlan`, `ReferenceIndex`, `verify_anchor_slugs` | [Reference resolution](#reference-resolution) |
| Operations & V4A | `Step`, `VfsDestination`, `Move`, `Insert`, `Remove`, `UpdateScope`, `HunkConstraints`, `UpdateContext`, `Update`, `MoveKind`, `ResolvedMove`, `parse_v4a` | [Operations](#operations), [Move endpoints](#move-endpoints), [Update scope](#update-scope), [Update examples and V4A translation](#update-examples-and-v4a-translation) |
| Changesets & tx states | `TextChange`, `FrontmatterChange`, `ConsumedDocument`, `SubtreeChange`, `Relocation`, `PhysicalChange`, `ChangeSet`, `CommitCandidate`, `ReviewFingerprint`, `PendingTransaction`, `ValidatedCommit`, `CommittedTransaction`, `ValidatedUndo`, `plan` | [Logical changesets and immutable transactions](#logical-changesets-and-immutable-transactions) |
| Physical storage & IR | `MAX_FILE_BYTES`, `MAX_UNDO_PAYLOAD_BYTES`, `BatchSpec`, `FileWriteSpec`, `FileRemoveSpec`, `WriteOrderSpec`, `FileTextFormat`, `FileGuard`, `FileRevision`, `FsMove`, `FileBatch`, `PhysicalEvidence`, `StorageSession`, `WorkspaceLock`, `FileSystem` | [Physical storage and guarded publication](#physical-storage-and-guarded-publication) |
| Backend, SQLite store & preview | `DEFAULT_TRANSACTION_TTL`, `SCHEMA_VERSION`, `PublicationGuard`, `TransactionStore`, `SqliteTransactionStore`, `ApplyStatus`, `FileChangeStats`, `EditResult`, `ApplyResult`, `EditBackend`, `Backend` | [Orchestration, stores, and preview](#orchestration-stores-and-preview) |
| Read-only queries | `QueryRoot`, `View`, `LinkStatus`, `ResolvedLinkTarget`, `ResolvedLink`, `VfsQuery`, `VfsNode`, `QueryMeta`, `QueryPage`, `walk_vfs`, `query_vfs`, `query_nodes` | [Read-only VFS query layer](#read-only-vfs-query-layer) |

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
        +stage(workspace, steps)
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
        +plan(session, steps)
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

The backend holds the workspace lock during an edit pass. The engine compiles a batch. Only the backend can ask storage to publish it. The store records the outcome while the publication guard is active.

```mermaid
classDiagram
    accTitle: Publication boundary
    accDescr: Backend coordinates the workspace lock and store guard. The engine plans and checks the batch. Storage publishes it.
    class EditBackend {
        <<interface>>
        +prepare()
        +query()
        +apply()
        +undo()
        +list_records()
        +sweep_expired()
    }
    class TransactionStore {
        <<interface>>
        +register()
        +require()
        +get_if_present()
        +mark_undone()
        +publication()
        +list_records()
        +sweep_expired()
    }
    class StorageSession {
        <<interface>>
        +compile()
        +verify_evidence()
        +publish()
    }
    class Engine {
        <<module>>
        +plan()
    }
    Backend ..|> EditBackend
    Backend --> WorkspaceLock : serializes edits
    Backend --> TransactionStore : manages history
    Backend --> Engine : plans edits
    Backend --> StorageSession : publishes
    Engine --> StorageSession : compiles and verifies
    TransactionStore ..> PublicationGuard : guards one record
    FileSystem ..|> StorageSession
    StorageSession --|> EditWorkspace
```

The [transaction types](#logical-changesets-and-immutable-transactions) separate the evidence kept across calls from the candidate compiled for one pass. Each candidate pairs logical effects with a temporary [file batch](#physical-storage-and-guarded-publication).

```mermaid
classDiagram
    accTitle: Review and publication evidence
    accDescr: Pending and committed edits retain a fingerprint and logical changes. Only committed edits keep physical evidence. A validated action supplies a temporary candidate.
    PendingTransaction *-- ReviewFingerprint
    PendingTransaction *-- ChangeSet : preview
    PendingTransaction ..> ValidatedCommit : revalidate
    ValidatedCommit ..> CommittedTransaction : commit
    CommittedTransaction *-- ReviewFingerprint
    CommittedTransaction *-- ChangeSet : applied effects
    CommittedTransaction *-- PhysicalEvidence
    CommittedTransaction ..> ValidatedUndo : prepare undo
    ValidatedCommit --> CommitCandidate
    ValidatedUndo --> CommitCandidate : inverse
    CommitCandidate --> ChangeSet
    CommitCandidate --> FileBatch
```

`TransactionRecord`, `Operation` and `Change` are Python unions. They require no runtime base classes. The virtual domain never inspects physical evidence. See [store and preview signatures](#orchestration-stores-and-preview) for the full methods and [publication guard](#publication-guard) for the order of writes.

## Unified error taxonomy

All domain, storage, and transaction errors inherit from one root `MdrefitError` and carry a typed `StrEnum` code (never untyped message prefixes):

```py
class EditRef(str):
    """Workspace-local edit reference, including a prefix or recent position."""


class EditId(EditRef):
    """Full eight-character ID. No history search is required."""


def parse_edit_ref(text: str) -> EditRef: ...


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
    EDIT_INCOMPLETE = "EDIT_INCOMPLETE"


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
| `Backend.query` on an edit | `FILE_CHANGED` for forward checks or `UNDO_FILE_CHANGED` for inverse checks, preserving `reason=err.reason` | `InputError`, `TransactionError`, `StorageError`. Path lookup after validation uses ordinary query errors. |
| `Backend.apply` | `TransactionError(FILE_CHANGED, reason=err.reason) from err` | `InputError`, `TransactionError`, `CommitError`, `StorageError` |
| `Backend.undo` | `TransactionError(UNDO_FILE_CHANGED, reason=err.reason) from err` | `InputError`, `TransactionError`, `CommitError`, `StorageError`; returns `NOOP` if absent or already undone |

Boundary details:

- `Backend.prepare` registers no transaction when raising `ConflictError(reason)`.
- Reject malformed edit references before workspace access with `InputError(INVALID_OPERATION)`. See the [lifecycle matrix](#store-lifecycle-edge-case-matrix) for lookup, locking and publication errors.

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
    def merge(self, incoming: Frontmatter) -> Frontmatter: ...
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
  - Reject absolute and drive-prefixed physical paths, empty interior components, `.`, `..`, malformed escapes, zero occurrences and trailing separators on virtual entries. Physical segments must decode to one filename without slashes or backslashes.
  - Address headings by level markers, one space and parsed title. Follow the actual ancestor chain across skipped levels and preserve the original ATX or Setext spelling separately. Number siblings of the same title and level from one. Physical segments reject occurrence indexes.
  - `VfsPathPart.is_virtual` is `True` for heading segments (`heading_key is not None`) and `@frontmatter.yaml`/`@frontmatter.toml` leaves (`metadata_format is not None`); `is_physical` is `not is_virtual`.
  - `VfsPath.file_kind` classifies vacant filenames solely by case-insensitive `.md` suffix (`DOCUMENT` if `.md`, else `FILE`).
  - Reuse the exact `path` from [query](./query-and-preview.md#node-fields). For example, the unique heading `## Input/Output` under `# Guide` is `guide.md/# Guide/## Input\/Output`. In a JSON string the escaped slash becomes `Input\\/Output`. Only duplicate siblings receive occurrence suffixes in query results. Adding `[1]` to a unique heading can make lookup fail.
- One shared CommonMark H1--H6 parser (`parse_blocks` / `ParsedSource` / `ParsedHeading`) handles ATX and Setext headings, code spans, and list contexts across domain, link, and query code.
  - Lines with 7+ `#` characters parse as plain paragraph text.
  - A requested [placement](#move-endpoints) or heading update outside H1–H6 fails with `ConflictError(Reason.CONSTRAINT)` naming the offending heading.
- `Frontmatter` parsing and mutations stay isolated at the document boundary:
  - `Frontmatter.extract(source)` splits leading YAML (`---`, closing `---` or `...`) or TOML (`+++`) once after any BOM before parsing Markdown with frontmatter detection disabled. Never detect frontmatter on body fragments, even when they start with thematic breaks.
  - `Frontmatter.with_interior()` enforces LF before the closing delimiter for nonempty interiors, preserves closing newline state, and validates delimiter closure only (no full YAML/TOML syntax rejection on `Insert`/`Update`).
  - `Frontmatter.data()` dispatches exhaustively on `FrontmatterFormat` to private pure parsers (`ruamel.yaml` YAML 1.2 safe / stdlib `tomllib`), deep-freezing nested mappings to `frozendict` and sequences to `tuple`. It returns `None` if syntactically invalid or non-mapping so read queries stay resilient.
  - `Frontmatter.merge` returns a new block under the [shallow merge rules](#move-endpoints). Use source-preserving YAML and TOML edits. Keep comments, key spelling, order and whitespace outside the changed values. For TOML, include every table belonging to a replaced top-level key. A parsed mapping alone loses this information. Reparse and verify the result before accepting the step.
  - Add the removed frontmatter line prefix back when reporting 1-based document line positions.
  - Frontmatter has no sibling position, so reject `before`. For insertion, supply the interior without delimiters. For transfers, follow [move endpoints](#move-endpoints). Relocating a document preserves its frontmatter verbatim. Extracting a section creates no frontmatter.
- Targeting a `Document` with `UpdateScope.BODY` edits `Fragment.PREAMBLE`; targeting a `Section` edits `Fragment.BODY`.
- `MarkdownText` stores one immutable LF-normalized `str` per revision and derives lines on demand, preserving final newline distinctions.
- Ignore insignificant trailing prose spaces only for matching and duplicate detection. Preserve two-space hard breaks, tabs, indentation, code, literal data and unrelated bytes. Check whether an edit is already satisfied before adjusting separators.
- Reject insertion or transfer after an unclosed top-level code fence with `ConflictError(Reason.CONSTRAINT)` naming the opening line. Reparse changed documents and verify the intended tree, heading keys, frontmatter boundaries and list ownership. A heading swallowed by code, HTML or a blockquote fails this check.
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
- Resolve the owning document, ancestor chain and fragment before locating a range. Check the reviewed source on apply and the exact committed text on undo, including adjacent context or explicit fragment edges. Treat an empty endpoint as a gap between neighbors. Never infer ownership from fuzzy similarity, a nearby offset or guessed indentation.
- Materialize every match for a substitution or link repair before splicing the disjoint ranges. Keep whole-document `ALL` ranges and independent predicates for uniqueness, vacancy and link bindings. A contextual EOF insertion may shift with verified boundaries. An occupied sibling gap fails the strict `left == right` check even at the former EOF.
- Capture each step's restoration gap using the neighbors present at that step. Undo the steps in reverse order on the draft. Check each gap against the reconstructed tree before restoring its section. Reject occupied gaps before publication. [S16](./architecture-scenarios.md#s16-restore-adjacent-sections-in-source-order) shows why adjacent extractions need no special ordering.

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

    def __init__(self, workspace: EditWorkspace) -> None: ...
    def begin_step(self, *, include_ignored_glob: str | None) -> None: ...
    def resolve(self, path: VfsPath) -> VfsEntry | None: ...
    def list_children(
        self, path: VfsPath, *, include_ignored: bool = False
    ) -> tuple[VfsEntry, ...]: ...
    def read_text(self, path: VfsPath) -> str: ...
    def changes(self) -> ChangeSet: ...  # Effects of the current step


@dataclass(frozen=True, slots=True, kw_only=True)
class StagedDraft:
    """Named return value for staging one step against a VirtualWorkspace."""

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
  - Read-only `query_vfs` always supplies `on_skipped(vfs_path, reason)` to both `resolve` and `list_children` to skip symlinks safely, including explicit symlink roots and symlink link targets. Only `broken_links` records them in `meta.skipped`.
- Scope `IgnoreCache` to one scan. Reuse `igittigitt.IgnoreParser` for the same inherited rules, folding case on Windows. Load ancestors first and each directory's rules before descending so deeper negations take effect. Reject unreadable or invalid UTF-8 ignore files and incomplete trailing escapes in non-comment rules with `StorageError(IO_ERROR)`. Treating the rules as empty could expose excluded files.
- `include_ignored_glob` and `exclude_globs` share one glob dialect: workspace-relative POSIX `/` separators supporting `*`, `**`, `?`, and `[seq]`, case-folded on Windows matching `.gitignore` (`igittigitt`). Blank, leading `/`, drive-prefixed, backslash-separator, `..`-escaping, or malformed patterns raise `InputError(InputErrorCode.INVALID_GLOB)`.
- `read_text` decodes document UTF-8 LF text; `read_bytes` reads raw file bytes within `MAX_FILE_BYTES`. Both raise `ValueError` on directories (programming error after `resolve()`), `StorageError(IO_ERROR)` on missing or unreadable files, and `StorageError(FILE_TOO_LARGE)` above `MAX_FILE_BYTES`. `read_text` also raises `StorageError(DECODE_ERROR)` on invalid UTF-8.
- `EditWorkspace` (`is_same_entry`, `occupied_entry`, `paths_overlap`, `validate_relocations`) encapsulates OS case-folding, inode identity checks, case-only rename verification, overlap/chain/cycle checks, and exact relocation subtree membership verification (rejecting extra unreviewed children on move or reverse) inside storage. Upper layers never inspect `Path`, `FsEntry`, or `case_insensitive_fs()` (storage's OS filesystem case-sensitivity check).

Rules for `VfsDraft` / `VfsView` (full virtual tree, Markdown-aware):

- Overlays draft creations, removals, relocations, and opened `Document` trees above `VirtualWorkspace`. `Engine` builds storage-neutral [`BatchSpec`](#physical-storage-and-guarded-publication) from `VfsDraft` outputs and `ChangeSet` so `domain/` never imports `storage/`.
- `resolve` returns `None` only for a valid vacancy, raising `ConflictError(Reason.MISSING)` on `<opaque>/@frontmatter.*`, missing intermediate headings, or invalid paths.
- `list_children` returns optional `FRONTMATTER` followed by root `SECTION` entries on a `DOCUMENT`, direct child sections on a `SECTION` (both in source order), and rejects leaves (`FILE`, `FRONTMATTER`).
- `read_text` reads document text, rendered section subtree, or frontmatter interior; it refuses directories and opaque files.

Single-pass caching assumes no concurrent external mutations during one `prepare`, `apply`, `undo` or `query` pass. Invalidate affected cached entries between steps:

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
    merged: Mapping[VfsPath, Owner] = field(default_factory=frozendict)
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
| `query_vfs` with a link view or `.links` in `select` | Resolve VFS links. Open target documents for slugs only on non-empty `#fragment` targets of `DOCUMENT` entries. |
| Section moves, extractions, merges, removals and heading updates | Binds `ReferenceIndex` for safety checks even if repairs are off |
| Physical relocation with `repair_links=True` | Binds `ReferenceIndex` for inbound links and rebasing |
| `Insert` (including `copy`) | Compares pre/post document heading slugs in memory over operand documents first; skips workspace-wide backlink scans when no anchors shift, and binds `ReferenceIndex` when anchors shift |
| Cross-file `copy` with `repair_links=True`, no anchor shift | Binds and rebases only links inside the copied subtree without scanning unrelated workspace backlinks |
| `Update(FILE_LINK)` | Uses lexical matching via `explicit()` (`update(scope="file_link")` has no `repair_links` flag and always rewrites matched destinations) |
| Pure `BODY`/`PROSE`/`@frontmatter.*`, `Update(ALL)`, document/section-body `patch`, non-shifting literal `Insert`, `repair_links=False` pure relocation | Skips `ReferenceIndex` binding and VFS `resolve()` checks entirely; emits no unrelated pre-existing broken-link warnings |

Additional reference rules:

- `Fragment.DOCUMENT` preserves `heading_key`s, so `Update(ALL)` and document `patch` skip workspace-wide backlink scans; `PROSE` performs syntactic link scanning only for exclusion spans.
- Within a pass, `Document` caches its `ParsedSource` and syntactic `Link` tuple keyed by its immutable markdown string (invalidated on mutation). Backlink discovery skips full Markdown parsing on non-operand documents containing neither `](` nor `]:` (lossless CommonMark pre-filter, no persistent link cache).
- `check_safety()` runs against the staged `VfsView` on removals, section moves, merges, heading renames, anchor-shifting inserts and extraction undo even when `repair_links=False`.
  - Emits dangling-link warnings on deleted sections, documents, directories, or removed extraction receivers.
  - Rejects silent target switches when deleting one of identical sibling headings would retarget an inbound link to a remaining sibling (`ConflictError(Reason.AMBIGUOUS)`).
- Both safety checks and repairs warn when a section using reference-style links moves or is copied into another document. The definition may remain in the source. See [the split in S02](./architecture-scenarios.md#s02-split-mutually-linked-sections).
- On a document merge, bind links to the donor file itself to the receiving document, or to the explicit destination section. Map links to donor headings by their actual final slugs. During undo reverse only the reviewed repairs. A pre-existing link to the receiver must keep its target. A copy keeps inbound links pointing to the original.
- `propose_repairs()` runs only when `repair_links=True`:
  - Computes canonical relative destinations from final addresses, including rebasing missing local links inside moved, copied, or relocated content with warnings while leaving remote URLs and raw HTML tags untouched.
  - Supports titled inline links and angle-bracket destinations via `markdown-it-py`'s `parseLinkDestination`/`parseLinkTitle`, wrapping rebased paths containing spaces or parentheses in `<...>`.
  - Verifies heading-title link edits do not change heading slugs (`verify_anchor_slugs`).
- Supported relative links escaping the workspace (such as `../outside.md`) have no addressable workspace target (`LinkStatus.EXTERNAL`, `resolved=None`); preserve their lexical destination without opening them or allowing traversal in `VfsPath`.
- Undo rebases committed links using canonical relative spelling (`guide.md`) without memorizing redundant `./` prefixes while keeping user-edited labels intact.
- **Late links.** With `repair_links=True`, reject any newly required repair outside the review on apply (`FILE_CHANGED`) or undo (`UNDO_FILE_CHANGED`). This includes new links to relocated files. A file-level link to an empty receiver being deleted needs no rewrite, so [S28](./architecture-scenarios.md#s28-undo-extraction-consistently-with-forward-removal) warns about the dangling link. A late fragment link that must follow a section still blocks undo.

### Operations

Both adapters accept a nonempty `paths` list of `VfsPath` values for `move`, `copy`, `remove` and `update`. JSON always represents this list as an array of path strings, even for one path. The CLI collects positional paths or reads the array or individual NDJSON strings with per-command `--from-json`. At the preparation level, `prepare --from-json` reads an array of operation objects. CLI `+` separates successive steps.

Expand `paths` in input order before planning. `mdrefit prepare remove a.md b.md` means `mdrefit prepare remove a.md + remove b.md`. For `move`, `copy`, `remove` and `update`, each path produces its own `Step` with the same options. Lower it to `Move`, `Insert` with path content, `Remove` or `Update`, respectively. Repeat the destination and optional `before` anchor for every transfer. Literal `insert` takes one destination and content. Resolve each step against the preceding result. If any step fails, discard the entire draft.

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

    def classify(
        self, *, source: VfsEntry, destination: ResolvedDestination
    ) -> MoveKind: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class Insert:
    """Insert new Markdown/frontmatter content or uniformly copy any addressed VfsPath node."""

    content: str | VfsPath
    destination: VfsDestination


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


@dataclass(frozen=True, slots=True, kw_only=True)
class Step:
    """Pair a single operation or a parsed V4A hunk sequence with its options."""

    operation: Operation | tuple[Update, ...]
    include_ignored_glob: str | None = None
    repair_links: bool = True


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

`mdrefit prepare move a.md --to b.md` and `mdrefit prepare move a.md b.md` mean the same thing. If `b.md` is absent, rename `a.md`. If it exists as a document, append the body of `a.md` after the existing body of `b.md` and merge their frontmatter at the top. Applying the move removes `a.md`. Copy (`Insert(content=VfsPath, ...)`) keeps it. Pin this classification at review so a newly occupied destination can never turn a rename into a merge.

| Source | Destination | Result |
| - | - | - |
| Document, opaque file, or directory | Directory or vacant physical name | Relocate/copy under original basename or target path (rejecting opaque-binary -> `.md` copies) |
| Section | Existing document or section | Transfer, reorder, or copy the subtree at the requested position |
| Section | Directory or vacant Markdown filename | Extract/copy the subtree into a new document (`<dir>/<slug>.md` for an existing directory) |
| Document | Another document or its section | Merge (or merge-copy) the source into the receiver (`move` removes the donor in the same batch) |
| Directory | Document or section | Merge the direct Markdown files in filename order, keeping the originals on copy |
| Frontmatter | Matching-format leaf in an existing document | Adopt the block if absent or merge its keys. Move removes the source block. Copy keeps it. |

Rules:

- After checking the source and placement, [skip](#logical-changesets-and-immutable-transactions) a move or copy of an existing file to its exact path before classifying merges. Also skip a section move that preserves its current slot. A missing source still raises `ConflictError(Reason.MISSING)`.
- Preserve both spellings of a case-only rename (`Readme.md` -> `readme.md`). The destination must be vacant or verified as the same entry under new casing. Reject other same-inode aliases (`is_same_entry`), binary merges and occupied generated paths.
- Reject moving a document into its own section, a section into itself or a descendant, or a directory below itself.
- **Physical copies.** A directory copy includes discovered entries only. Ignored children stay behind unless the applicable ignore rules include them. With link repair enabled, a copied document's own `#fragment` links stay local. Links between copied files point to their copies. Rebase relative paths to targets outside the copy so they still reach the originals. Existing links into the source keep pointing there.
- Extraction naming and `ResolvedMove` pinning:
  - Heading slugs approximate GitHub-style anchors: lowercase visible heading text, map spaces to `-`, retain `-`, `_`, and Unicode letters/marks/numbers (`L`/`M`/`N`) while dropping other punctuation, and deduplicate collisions with `-1`, `-2`, and so on.
  - Extracting into an existing directory derives `<slug>.md` from the selected heading's original document slug (including duplicate-heading suffix); reject empty/unsafe slugs and collisions.
  - For missing parent directories, supply an explicit final filename (`tutorials/installation.md`); bare missing directories are rejected.
  - `ResolvedMove.destination.path` pins the final physical path (including any derived filename) for `RELOCATE` and `EXTRACT_SECTION`, and the resolved parent for `MOVE_SECTION`, `MERGE_DOCUMENT`, and `MERGE_DIRECTORY`.
- **Heading placement for move, copy and insert.** This includes extraction and document or folder merges.
  - **File destination without `before`.** Keep incoming heading levels, including skipped levels. This applies to one or many inputs and to new, empty and populated files. Never add a title. Preserve the donor's line endings on single-source extraction or copy to a new file.
  - **Append in order.** Parse the combined Markdown to determine ancestry. For example, an H3 after an H2 belongs to that H2, even across a donor boundary. A paragraph can join the preceding section. Show the resulting paths in `outline`. For an explicit title, insert it in a separate step.
  - **Named section or `before` sibling.** Each incoming root must become a direct child of the named parent or a direct sibling immediately before the named child, in input order. Keep levels if the placement fits. Otherwise shift each incoming subtree by the smallest uniform offset that satisfies the placement. Preserve gaps within it. Never relevel existing neighbors or change their parent.
  - Verify the rendered tree, including the previous and next siblings. Reject an impossible placement, a shift outside H1–H6 or a structural edit to a list-owned heading with `CONSTRAINT`. Preserve unchanged ATX and Setext spelling. Emit ATX when shifting levels. The [multi-line Setext restriction](#virtual-addresses-document-model-and-frontmatter) still applies.
  - A [heading update](#update-scope) explicitly changes the selected heading. It must preserve the hierarchy.
- Merge receivers, drift, and donor frontmatter:
  - Pin the document end for a file append, including empty and multi-root documents. For a named parent or `before` sibling, pin the resolved parent and insertion gap. Verify the placement and required shifts before replay.
  - Folder merges expand direct eligible Markdown files (case-insensitive `.md` suffix) in ascending filename order, leaving the folder, subdirectories, ignored files, and assets in place (rejecting an empty folder or a receiver inside the source folder). An explicitly named `.gitignore`d source directory auto-opts in its direct Markdown files while still honoring deeper `.gitignore` rules inside it and always excluding `.git/`; non-ignored source folders still exclude `.gitignore`d files unless `include_ignored_glob` matches.
  - Apply one shallow merge to direct frontmatter transfers and document or folder merges, including copies. Adopt an incoming block if absent. Otherwise require matching formats and valid mappings. Preserve receiver-only keys and replace each duplicate with its entire incoming value, including lists and nested mappings. Later donors win in filename order. Show overwritten keys in review. Reject YAML/TOML mismatches before publication.
  - Preserve the receiver's delimiters and unrelated text. Record absence or the prior value of each affected key and its reviewed result. Undo verifies ownership, restores overwritten values and removes owned additions while retaining independent changes. Restore consumed blocks and documents verbatim. To omit metadata from a move, remove the source block in a preceding step. Section transfers omit document metadata.
  - Unlike a physical rename (which carries independent body edits with the file), a document merge consumes the donor completely, so changed donor text invalidates apply. Retry and undo recheck donor absence and refuse to overwrite a recreated donor.
  - On folder-merge undo, validate all owned insertions and affected keys before restoring any donor. Independent edits outside those insertions can survive.

```mermaid
flowchart TD
    accTitle: Move endpoint classification
    accDescr: Classify a move by its endpoints, skipping same-file and current-slot moves before staging.
    M["VfsPath and VfsDestination"] --> S{"Resolved source"}
    S -->|Missing or invalid| X["Reject (ConflictError)"]
    S -->|Section| V{"Resolved destination"}
    S -->|Document| D1{"Resolved destination"}
    S -->|Directory| D2{"Resolved destination"}
    S -->|Opaque file| D3{"Resolved destination"}
    S -->|Frontmatter| D4{"Resolved destination"}
    D4 -->|Matching format| MF["MOVE_FRONTMATTER"]
    D4 -->|Mismatched or other| X
    D1 -->|Exact self-address| N["Skip step (noop)"]
    D1 -->|Directory or vacant name| R["RELOCATE"]
    D1 -->|Document or section| MD["MERGE_DOCUMENT"]
    D1 -->|Opaque file or missing dir| X
    D2 -->|Exact self-address| X
    D2 -->|Directory or vacant name| R
    D2 -->|Document or section| MG["MERGE_DIRECTORY (ordered .md donors)"]
    D2 -->|Opaque file or missing dir| X
    D3 -->|Exact self-address| N
    V -->|Current slot| N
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

`VfsPath` selects where to edit. Each update takes one `UpdateScope`. To rename a heading and replace its old name in prose, use two steps in one review. Select the renamed heading by its new path in the second step.

| `UpdateScope` | Region | Eligible content |
| - | - | - |
| `ALL` | Document, section subtree, or explicit `@frontmatter.*` leaf | Includes code and can span headings. Preserve heading keys and list placement. Use `HEADING` for renames. Only an explicit metadata path selects raw metadata interior. |
| `BODY` | Document, section, or explicit `@frontmatter.*` leaf | Direct text after frontmatter (`Fragment.PREAMBLE` on `Document`) or heading (`Fragment.BODY` on `Section`) before the first child section or end of record, or raw interior on `@frontmatter.*`. |
| `HEADING` | Selected section's heading | Title text or H1--H6 level (`parent_level < new_level < min_child_level`). Omit `old` for a full ATX/Setext line (e.g. `"### Setup"`); pass `old` for substring replacement (e.g. `old="Installation"`, `new="Setup"`). |
| `PROSE` | Selected document or section subtree | Body text including visible link labels; excludes titles, frontmatter, code blocks, inline code, and link destinations. |
| `FILE_LINK` | Selected document or section subtree | Rewrite the path of a matching local destination. Preserve its query string, fragment and link title. |

Omitting `old` replaces an entire fragment. For `ALL` this requires a document or an explicit frontmatter path. For a section, use `BODY` to replace its direct text or `HEADING` to replace the heading. `PROSE` and `FILE_LINK` always require `old`.

Each path uses the same scope, `old`, `new` and match options against the draft left by the preceding step. With context or `unique=True`, require exactly one match at that path. For replacements that change text, warn if `new` already appears in scope. Its presence alone does not block apply.

Scoped and contextual updates must still match the whole reviewed set on apply or reapplication. Partial satisfaction raises `FILE_CHANGED`. [S11](./architecture-scenarios.md#s11-independently-preview-and-undo-changes-in-one-paragraph) shows how changes to distinct terms in one paragraph remain independent.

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

For literal replacements with `context=None`, zero matches at any path raise `ConflictError(Reason.MISSING)` during preparation and reject the entire edit. Even when `old` equals `new`, check the target, match and requested uniqueness first. Skip a validated identity substitution or an exact whole-fragment replacement that leaves the fragment unchanged.

```py
def parse_v4a(target: VfsPath, patch: str) -> tuple[Update, ...]: ...
```

### Logical changesets and immutable transactions

Each step retains its own `ChangeSet` and fingerprint. The edit has one temporary `CommitCandidate` for publication. [Physical storage and guarded publication](#physical-storage-and-guarded-publication) defines `FileBatch`, `PhysicalEvidence` and `StorageSession`.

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
    replay_mode: ReplayMode = ReplayMode.SCOPED  # EXACT for whole fragments, literal metadata edits, separators, link repairs and V4A hunks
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


@dataclass(frozen=True, slots=True, kw_only=True)
class FrontmatterChange:
    """Own only the top-level keys changed by one merge in this document."""

    document: VfsPath
    keys: tuple[str, ...]
    before: Frontmatter | None
    after: Frontmatter | None


@dataclass(frozen=True, slots=True, kw_only=True)
class SubtreeChange:
    """Preserve both locations, including the gap left by a removed subtree.

    Valid `(before, after)` endpoint pairs:
    - `(PlacedSection, PlacedSection)`: section move or extraction
    - `(PlacedSection, GapEvidence)` / `(GapEvidence, PlacedSection)`: section removal, `Insert`/`copy`, or restoration
    Full-document `Insert` on a vacant headingless `.md` path records `PhysicalChange(action=PhysicalAction.RESTORE, ...)` (inverted to `PhysicalAction.REMOVE`).
    """

    before: PlacedSection | GapEvidence
    after: PlacedSection | GapEvidence
    origin: ChangeOrigin = ChangeOrigin.DIRECT
    restore_gap: GapEvidence | None = None  # Move source slot after detaching the subtree
    final_donor: VfsPath | None = None  # Donor address after this step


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


@dataclass(frozen=True, slots=True, kw_only=True)
class ConsumedDocument:
    """Remove or restore one donor independently of the shape of the appended text."""

    action: PhysicalAction
    path: VfsPath
    text: str
    receiver: VfsPath
    merged_anchors: tuple[AnchorChange, ...] = ()


type Change = TextChange | FrontmatterChange | SubtreeChange | ConsumedDocument | Relocation | PhysicalChange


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
    """Borrow the compiled byte images for one pass. None denotes absence."""

    path: VfsPath
    before: bytes | None = None
    after: bytes | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class BatchPreview:
    """Pure virtual summary input produced by CommitCandidate.batch_preview()."""

    files: tuple[FilePreview, ...] = ()
    relocations: tuple[tuple[VfsPath, VfsPath], ...] = ()
    directory_relocations: tuple[tuple[VfsPath, VfsPath], ...] = ()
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
    """Immutable direct and derived effects of one step."""

    write_set: tuple[Change, ...]
    warnings: tuple[str, ...] = ()
    resolved_moves: tuple[ResolvedMove, ...] = ()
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

    effects: tuple[ChangeSet, ...]
    batch: FileBatch

    @property
    def has_writes(self) -> bool: ...
    def batch_preview(self) -> BatchPreview: ...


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
    )  # Exact byte digests at consumption, after earlier staged edits
    ambiguous_base: Mapping[VfsPath, FileDigest] = field(
        default_factory=frozendict
    )  # Exact byte digests of occurrence-indexed files guarding duplicate-heading ambiguity


@dataclass(frozen=True, slots=True, kw_only=True)
class PendingTransaction:
    """Reviewed forward edit shared by pending and undone rows."""

    steps: tuple[Step, ...]
    effects: tuple[ChangeSet, ...]
    fingerprint: tuple[ReviewFingerprint, ...]

    def revalidate(self, session: StorageSession) -> ValidatedCommit: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class CommittedTransaction:
    """Immutable committed record authorizing write-free retries and guarded undo."""

    steps: tuple[Step, ...]
    effects: tuple[ChangeSet, ...]
    evidence: PhysicalEvidence
    fingerprint: tuple[ReviewFingerprint, ...]
    stats: FileChangeStats
    diff_stats: str  # Actual forward line counts, before filtering or clipping

    def verify_applied(self, session: StorageSession) -> None: ...
    def prepare_undo(self, session: StorageSession) -> ValidatedUndo: ...


type TransactionRecord = PendingTransaction | CommittedTransaction


@dataclass(frozen=True, slots=True, kw_only=True)
class NoopResult:
    """Preparation found no steps to save."""

    warnings: tuple[str, ...]
    status: Literal["noop"] = "noop"


def plan(
    session: StorageSession,
    steps: tuple[Step, ...],
) -> tuple[PendingTransaction, CommitCandidate, tuple[str, ...]] | NoopResult: ...
```

1. Expand path lists and validate the syntax of every step before planning. Require at least one step. A saved edit cannot supply a step.
2. Stage in order on one `VfsDraft`. Resolve the source, destination and placement before detaching a subtree. Enforce containment, vacancy and match rules against the current draft. Check structure and complete required link checks and repairs before the next step sees the result. A later step may overwrite the same key or move a section just created. Revalidate each intermediate value even when only the last one appears in the file diff.
3. After validation, skip an [identical update](#update-examples-and-v4a-translation), a [same-file transfer or current-slot section move](#move-endpoints), or a `remove` whose valid target is already absent. Missing move, copy or update sources, unmatched updates, ambiguity, invalid input, unsafe paths and descendant cycles still fail the entire request. Append `<path> (noop)` for each skipped step in input order to the preparation response only. Exclude these steps and warnings from saved evidence, counts, replay and undo.
4. If every step was skipped, return [`NoopResult`](./query-and-preview.md#skipped-steps) without allocating an ID or registering a review. Otherwise keep `steps[i]`, `effects[i]` and `fingerprint[i]` together in execution order for effective steps only. Each change set owns its replacement count, resolved moves, anchor shifts and automatic repairs, even when the next step revisits the same path. Never rerun a selection query or narrow the review to displayed records.
5. Compare the first image or absence with the final state after repairs. Coalesce physical writes, retaining all predicates needed by surviving effects. A path can be an intermediate destination and then a source. Only the net result reaches storage. Reject the edit before registration if actual changes cancel to an empty net result. Return the skipped-path warnings alongside the registered review's warnings.

Revalidate in the same order on live input. Check each fingerprint against its step's input, including a donor modified by a preceding step. A conflict at any step invalidates the entire candidate. Compile just one guarded batch after all steps pass.

**Step scope.** Call `draft.begin_step(include_ignored_glob=step.include_ignored_glob)` for every step, including steps with no opt-in. Start a fresh change set and scope discovery and backlink scans to that step. Keep the staged tree. Reuse listings or reference bindings only when both the relevant entries and the ignore selection still match. Replay uses the same step boundaries.

**Append evidence.** Record an incoming preamble or headingless body at its actual insertion point. Use `TextChange` for a text splice and `SubtreeChange` for a placed subtree, retaining the original and placed heading levels. Keep owned ranges disjoint. If a later append nests under an earlier one, undo the later append first. Track separators and changed metadata keys separately. A move records one `ConsumedDocument` per donor with the original text, receiving path and moved anchors. A copy needs only the receiver changes and source checks. [S03](./architecture-scenarios.md#s03-merge-sections-with-duplicate-titles) works with zero headings.

**Merge evidence.** `FrontmatterChange` keeps the affected keys and their source blocks. Compare each key's presence and owned text against the expected side, locating it by key even if an unrelated edit moved it. Restore the other side's value or absence. An absent key differs from a YAML null. Retain unrelated keys and comments, including additions to a block the edit created. Remove that block only if it has no independent content. Refuse ambiguous ownership, incompatible formats or a changed owned value. Restore a consumed source block verbatim.

**Reversal.** Visit change sets last to first. Within each one, `ChangeSet.inverse_targets()` reverses the write order and swaps owned endpoints or reverses the action. Verify each step against the tree reconstructed so far. A removal followed by a merge first restores the consumed document without metadata, then restores its removed block. Only the final inverse reaches storage.

The row status distinguishes pending and undone edits. Both use the same immutable forward record, so the engine needs no separate replay flag.

- `SqliteTransactionStore` persists compact validated `JSONB` payloads (details in [Orchestration, stores, and preview](#orchestration-stores-and-preview)):
  - Both record types retain the original step fingerprints and omit the forward `FileBatch`. `ValidatedCommit.commit` takes file and line counts from its actual candidate and records them with the applied effects and fresh physical evidence. Replacement counts and operation warnings come from those effects.
  - `TextSlice.source` values share a per-record deduplicated string table; binary-only `RemovedFile.raw` moves to `payload_blobs`.
  - Deserialization enforces workspace-containment checks on load.
- Only `ValidatedCommit` exposes `commit(evidence)`. Only `CommittedTransaction` exposes `prepare_undo(session)`. The backend enforces the [publication order](#publication-guard) under the workspace lock. Types alone cannot establish where the evidence came from.

### Physical storage and guarded publication

Type ownership across the storage boundary:

- Physical-only types: `FsEntry`, `FileIdentity`, `FileRevision`, `FileTextFormat`, `FileGuard`, `CommittedFile`, `CreatedDirectories`, `DirectoryChange`, `FsMove`, `FileChange`, `WriteDependency`, `FileBatch`, and `PhysicalEvidence`. Upper layers hold `PhysicalEvidence` only as an opaque token.
- Storage-neutral compilation IR (`Engine` -> `StorageSession`): `BatchSpec`, `FileWriteSpec`, `FileRemoveSpec`, and `WriteOrderSpec`. Reuses `Relocation` and `RemovedFile` from `domain/changes.py`, keeps `Change` out of `storage/`, and shares compact value types (`FileDigest`, `FilePreview`, `BatchPreview`, `UndoScope`).
- [`common.py`](../src/mdrefit/common.py) defines the shared [file size and undo limits](#file-size-and-undo-limits).

```py
MAX_FILE_BYTES: int = 5 * 1024 * 1024
MAX_UNDO_PAYLOAD_BYTES: int = 20 * 1024 * 1024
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
    ) -> None: ...  # Raises ConflictError(reason) naming the first mismatched or missing path (used for merge donors and forward ambiguous_base checks)
    def verify_evidence_postimages(
        self, evidence: PhysicalEvidence, paths: Iterable[VfsPath]
    ) -> None: ...  # Raises ConflictError(MODIFIED) if a committed postimage digest (evidence.revisions FileGuard.digest) drifted
    def undo_scope(self, prior: PhysicalEvidence) -> UndoScope: ...


class WorkspaceLock:
    """OS kernel lock under ~/.mdrefit/locks/<sha256(canonical_workspace)>.lock."""

    def __init__(
        self, root: Path, *, timeout: float = 5.0
    ) -> (
        None
    ): ...  # timeout=0 tries once. Contention past the deadline raises WORKSPACE_BUSY.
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

**Encoding and line endings.** For each UTF-8 revision, record whether it has a BOM and whether it uses LF or CRLF.

- Reject undecodable bytes (`DECODE_ERROR`) or mixed line endings (`UNSUPPORTED_LINE_ENDINGS`) when rewriting a file or consuming a merge donor. Unchanged files can move without decoding, even with mixed line endings.
- Keep the receiver's format on merge and the source's format on relocation or single-donor extraction or copy into a vacant `.md` file. Preserve the current format of surviving files. New files otherwise use UTF-8 with LF and no BOM. Preserve the final newline state independently.
- Flush and close normally without `fsync`.

`Remove(directory)` and `Move(directory)` symlink and `.gitignore` checks:

- `Remove(directory)` enumerates with `list_children(..., include_ignored=True, on_skipped=None)` **before** `.gitignore` / `include_ignored_glob` refusal, byte capture, or size-cap checks. Even `.gitignore`d symlinks or junctions fail closed unconditionally with `StorageError(SYMLINK_UNSUPPORTED)` (CLI exit `1`; never bypassed by `include_ignored_glob`).
- `.gitignore` refusal raises `ConflictError(Reason.CONSTRAINT)` naming ignored entries unless `include_ignored_glob` matches them. For `Remove(ignored_dir)`, the glob must match the directory or all entries inside it.
- `Move(directory)` relocates `.gitignore`d `.md` members opaquely without opening or rebasing them unless `include_ignored_glob` matches, emitting the ignored-files preview warning when skipped under `repair_links=True`.
- When `repair_links=True` and an edit explicitly targets an ignored operand without `include_ignored_glob`, warn that link repair skipped ignored files.

Batch compilation and verification:

- `StorageSession.compile(spec: BatchSpec, ...)` emits at most one `FileChange` per path (none for pure renames), copies `prior.created` into the inverse batch's `cleanup`, verifies inverse relocation symmetry when `prior.relocations` is non-empty, and treats a batch with `cleanup` as non-empty (`FileBatch.is_empty() == False`).
- `StorageSession.publish(batch)` verifies every write, relocation, and directory change and returns finalized compact `PhysicalEvidence` directly.
- For pending and undone edits, `Engine` checks original physical inputs through `StorageSession.verify_exact_files(...)`. Verify consumed donors and ambiguous selections created or modified by earlier steps against the appropriate staged revision. Storage has no `Change` dependencies.
- `ValidatedCommit.commit(evidence)` requires non-optional `PhysicalEvidence` (no persistent no-op transactions).
- `CommittedTransaction.verify_applied` and `prepare_undo` call `session.verify_evidence(self.evidence)` to validate strict physical boundaries (absent paths, `CreatedDirectories`, and any relocation member inventories) without breaking `PhysicalEvidence` opacity.

Ordered publication, Windows mechanics, and compensation:

- Preserve file permissions and Windows writability; publish via staged files using atomic replacement (with non-clobber create fallback for new files).
- Order writes as: unmoved referrers and receivers before donors (`WriteDependency` topological ordering) -> relocate -> moved-file writes.
- Pre-replace TOCTOU checks verify expected identity and bytes before writing, and each published file is verified immediately after replacement. Only redundant post-batch re-reads of unrelated non-deleted files are omitted.
- On Windows case-only renames, omit the colliding `None` source key when building `PhysicalEvidence.revisions`.
- Record every visible effect in the completion list before honoring cancellation; finish recording success and committing store state before delivering deferred cancellation.
- Reverse completed steps on `Exception`, `KeyboardInterrupt`, or `anyio` cancellation, retaining the original exception with cleanup diagnostics on failure.
- Raise `CommitError` only when compensation proves the prior state; raise `TransactionError(EDIT_INCOMPLETE, uncertain_paths=...)` whenever ownership or restoration is uncertain.
- Skip replaced or populated parents during directory cleanup and report cleanup issues as `cleanup_warnings` without failing an already-verified commit.

#### File size and undo limits

**Per file.** The 5 MiB limit (`MAX_FILE_BYTES`) applies to reads, text rewrites and files captured for removal. Larger files can still be listed by metadata or relocated unchanged. Check the observed size against the limit, verify the opened file's identity and size, then request `size + 1` bytes and reject any length mismatch.

**Per edit.** All steps share one 20 MiB undo budget (`MAX_UNDO_PAYLOAD_BYTES`). Count raw file bytes directly and measure text in UTF-8 bytes.

| What the edit records | What counts toward the budget |
| - | - |
| Physical files | Each `RemovedFile.raw` in `PhysicalChange.files` |
| Merged documents and transferred sections | Each `ConsumedDocument.text` and each `PlacedSection.source` on either side of a change |
| Text changes | Each distinct `TextSlice.source` once per record, across both `before` and `after` |
| Merged keys | Each distinct saved `Frontmatter` source in `FrontmatterChange`, including delimiters |
| Insertions | `Insert.content` when it contains literal text |
| Updates | `Update.old` when present, `Update.new` and both `UpdateContext.before` and `UpdateContext.after` when supplied |

Exceeding either limit during preparation raises `StorageError(FILE_TOO_LARGE)` before registration. If live changes push the edit over budget during apply, the same error leaves the pending or undone edit intact. See [S30](./architecture-scenarios.md#s30-remove-vfs-entries-in-order) for a removal that fits only as separate edits.

### Orchestration, stores, and preview

```py
DEFAULT_TRANSACTION_TTL: timedelta = timedelta(days=1)
SCHEMA_VERSION: int = 9


class PublicationGuard(Protocol):
    """Scoped store guard managing busy state and post-publication completion."""

    def mark_published(self) -> None:
        """Keep busy set on cancellation after workspace writes succeed."""
        ...

    def complete_commit(self, committed: CommittedTransaction) -> None:
        """Atomically persist CommittedTransaction and clear busy."""
        ...

    def complete_undo(self, pending: PendingTransaction) -> None:
        """Atomically store the forward record, set status to undone and clear busy."""
        ...


class TransactionStatus(StrEnum):
    """Persisted transaction lifecycle status."""

    PENDING = "pending"
    COMMITTED = "committed"
    UNDONE = "undone"


@dataclass(frozen=True, slots=True, kw_only=True)
class TransactionSummary:
    """Public metadata projection for CLI status without exposing internal batches or guards."""

    edit_id: EditId
    workspace_root: str
    status: TransactionStatus
    busy: bool
    incomplete: bool  # Derived for display from the publication flag and workspace lock
    created_at: datetime
    updated_at: datetime
    uncertain_paths: tuple[str, ...] = ()
    diff_stats: str = ""  # Canonical un-truncated "+<added> -<removed>" (distinct from EditResult.diff_stats)


class TransactionStore(Protocol):
    """Persistence port for retained edits with guarded publication and GC."""

    def register(
        self, tx: PendingTransaction, *, diff_stats: str
    ) -> tuple[EditId, tuple[str, ...]]: ...  # Full ID and collection warnings
    def require(self, edit_id: EditId) -> TransactionRecord: ...
    def get_if_present(
        self, edit_id: EditId
    ) -> TransactionRecord | None: ...  # None only when absent across workspaces
    def mark_undone(
        self, edit_id: EditId
    ) -> bool: ...  # True only on pending -> undone
    def publication(
        self, edit_id: EditId
    ) -> AbstractContextManager[PublicationGuard]: ...
    def list_records(
        self, *, workspace_root: str | None = None
    ) -> tuple[
        TransactionSummary, ...
    ]: ...  # created_at DESC, rowid DESC, including old and busy rows
    def sweep_expired(
        self,
        *,
        workspace_root: str | None = None,
        older_than: timedelta | None = None,
        compact: bool = False,
    ) -> int: ...


class View(StrEnum):
    """Shared by preparation and query in common.py."""

    STATS = "stats"
    FILES = "files"
    OPS = "ops"
    TRIMMED = "trimmed"
    DIFF = "diff"
    RAW = "raw"
    OUTLINE = "outline"
    LINKS = "links"
    BACKLINKS = "backlinks"
    BROKEN_LINKS = "broken_links"
    FRONTMATTER = "frontmatter"


@dataclass(frozen=True, slots=True, kw_only=True)
class QueryRoot:
    """A live path or an edit reference with an optional workspace path."""

    ref: EditRef | None = None
    path: VfsPath | None = None

    @classmethod
    def parse(cls, text: str) -> QueryRoot: ...


class PreviewMode(StrEnum):
    """Direction of the selected records and whole-edit counts."""

    PREVIEW = "preview"
    UNDO_PREVIEW = "undo_preview"


class ApplyStatus(StrEnum):
    """Short execution status returned by apply and undo."""

    APPLIED = "applied"
    VERIFIED = "verified"  # Idempotent retry (apply on committed); zeroed stats
    UNDONE = "undone"  # Pending or committed edit transitioned to undone
    NOOP = "noop"  # Already undone or absent full ID


@dataclass(frozen=True, slots=True, kw_only=True)
class FileChangeStats:
    """Shared domain value. Count each file once, with moves taking precedence."""

    modified: int = 0
    added: int = 0
    deleted: int = 0
    moved: int = 0


@dataclass(frozen=True, slots=True, kw_only=True)
class EditResult(QueryPage[object]):
    """Enrich one page with the full identity and unfiltered review totals."""

    edit_id: EditId
    mode: PreviewMode
    warnings: tuple[str, ...]
    stats: FileChangeStats
    replacements: int | None
    diff_stats: str  # "+<added> -<removed> lines"


@dataclass(frozen=True, slots=True, kw_only=True)
class ApplyResult:
    """Compact execution response for apply and undo without diff bodies or verbose file lists."""

    edit_id: EditId
    status: ApplyStatus
    stats: FileChangeStats
    replacements: int | None = None  # Count only replacements actually reversed on undo
    warnings: tuple[
        str, ...
    ] = ()  # Merges (*effects.warnings, *evidence.cleanup_warnings)


class EditBackend(Protocol):
    """Shared entry points for inspection, edits and history."""

    def list_records(
        self, *, all_workspaces: bool = False
    ) -> tuple[
        TransactionSummary, ...
    ]: ...  # created_at DESC, rowid DESC, including old and busy rows
    def sweep_expired(
        self,
        *,
        older_than: timedelta | None = None,
        all_workspaces: bool = False,
        compact: bool = False,
    ) -> int: ...
    def prepare(
        self,
        steps: tuple[Step, ...],
        *,
        view: View = View.FILES,
        max_lines: int | None = None,
        limit: int | None = None,
    ) -> EditResult | NoopResult: ...
    def query(
        self,
        root: QueryRoot,
        *,
        query: VfsQuery = VfsQuery(),
    ) -> QueryPage[object] | EditResult: ...
    def apply(self, ref: EditRef) -> ApplyResult: ...
    def undo(self, ref: EditRef) -> ApplyResult: ...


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
        open_store: Callable[[WorkspaceLock | None], TransactionStore],
        workspace_lock: WorkspaceLock,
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
        | None = DEFAULT_TRANSACTION_TTL,  # None disables automatic age-based collection
    ) -> Backend: ...  # Precedence: explicit (explicit_source) > MCP_WORKSPACE_ROOT ("env") > client (client_source) > cwd ("cwd")
    @classmethod
    def open_workspace_for_roots(
        cls,
        roots: WorkspaceRoots = WorkspaceRoots(),
    ) -> VirtualWorkspace: ...
    def open_workspace(self) -> VirtualWorkspace: ...
    @classmethod
    def resolve_workspace_info(
        cls,
        roots: WorkspaceRoots = WorkspaceRoots(),
    ) -> WorkspaceInfo: ...  # Keeps mcp.py pathlib-free


# `backend.py` re-exports `TransactionSummary`, `TransactionStatus`, `WorkspaceRoots`,
# and `WorkspaceInfo` so adapters never import `persistence/store.py`.
```

#### SQLite storage

- Both CLI and MCP construct `Backend` through `Backend.for_workspace(root)` or `Backend.for_roots(...)`, backed by:
  - `SqliteTransactionStore(db_path, *, clock=..., id_generator=..., ttl=DEFAULT_TRANSACTION_TTL)` at `~/.mdrefit/state.db` (overridable via `MDREFIT_STATE_DIR`).
  - `WorkspaceLock` at `~/.mdrefit/locks/<sha256(canonical_workspace)>.lock`.
- Dispatch a live root through `Backend.open_workspace_for_roots(...)` and `query_vfs` without initializing the store. A backend with an existing root can use `open_workspace()`. Only edit roots require history lookup.
- For an edit pass, call `open_store(held_lock)` inside the backend's lock scope. Status and manual GC call `open_store(None)`. The store borrows the held lock for this call only, including schema checks and automatic collection. Match it by canonical workspace and let the caller release it. Never take a second lock on that root.

SQLite schema and concurrency (`WAL`):

- Requires SQLite `3.46+` (native `JSONB` and `json_pretty`). Configures `PRAGMA journal_mode = WAL`, `PRAGMA busy_timeout = 5000`, and per-connection `PRAGMA foreign_keys = ON`.
- Keep SQLite write transactions brief; never hold them across workspace filesystem I/O.
- `transactions` table columns:
  - `edit_id TEXT PRIMARY KEY`: 8-hex `EditId` unique across all retained rows (retrying only on `edit_id` primary-key collision and raising `StorageError(STORE_ERROR)` if exhausted).
  - `workspace_root TEXT NOT NULL`: canonical path via the shared canonicalizer (case-folded on Windows).
  - `status TEXT NOT NULL`: `pending` and `undone` encode a `PendingTransaction`. Only `committed` encodes a `CommittedTransaction`.
  - `busy INTEGER NOT NULL`: publication guard flag (`0` or `1`).
  - `created_at TEXT NOT NULL` and `updated_at TEXT NOT NULL` are UTC ISO-8601 timestamps initialized together at registration. Only a successful status transition advances `updated_at`. Update the row in place so apply, undo and restart preserve its ID, creation time and position. Break timestamp ties with `rowid DESC`. Positions are relative to the current list. After GC, look up retained edits by full ID. [SQLite compaction](https://www.sqlite.org/lang_vacuum.html) can change implicit row IDs.
  - `uncertain_paths TEXT NOT NULL`: JSON list of paths whose final contents are uncertain. A crash can leave this list empty even for an incomplete edit.
  - `diff_stats TEXT NOT NULL DEFAULT ''` stores the complete `+<added> -<removed>` line delta for `mdrefit status` without decoding `JSONB`. Register the reviewed totals. On commit or reapplication, update this column from the committed forward counts in the same transaction as the payload.
  - `payload BLOB NOT NULL`: SQLite `JSONB`.
- `payload_blobs` child table: `edit_id TEXT NOT NULL`, `ordinal INTEGER NOT NULL`, `data BLOB NOT NULL`, `PRIMARY KEY (edit_id, ordinal)`, `FOREIGN KEY (edit_id) REFERENCES transactions(edit_id) ON DELETE CASCADE`.
  - Stores only binary `RemovedFile.raw` payloads natively and cascades deletes automatically whenever a row is deleted.
  - UTF-8 text (`ConsumedDocument.text`, `PlacedSection.source`, unique `TextSlice.source`, and `operations` strings) stays directly in `JSONB`.

- `transactions_readable` read-only SQLite `VIEW`: formats `created_at`/`updated_at` via `strftime('%Y-%m-%d %H:%M:%S', ..., 'localtime')` and expands `uncertain_paths`/`payload` (`JSONB`) via `json_pretty(...)` ordered by the original `created_at DESC, rowid DESC` for browsing `state.db` in SQLite GUI tools.

ID lookup scoping and read purity:

- Keep reference selection in the backend. `TransactionStore.list_records` returns ordered metadata without probing locks. Use that order for both status and prefix or position lookup. Pass full IDs through unchanged, including for absent-ID undo. Row methods require `^[0-9a-f]{8}$` and reject malformed IDs with `InputError(INVALID_OPERATION)` before matching both `edit_id` and `workspace_root`.
- `require()` and `get_if_present()` read every retained age without refreshing timestamps. Both raise `StorageError(STORE_ERROR)` on corrupt rows or SQLite failures. Under the workspace lock, `busy=1` means the previous publication did not complete cleanly. Raise `TransactionError(EDIT_INCOMPLETE)` with any recorded `uncertain_paths` before using its payload.
- `require()` raises `TransactionError(EDIT_EXPIRED)` on a workspace miss. On the same miss, `get_if_present(edit_id)` performs a single PK lookup, raising `TransactionError(EDIT_EXPIRED, "Transaction belongs to another workspace")` if the ID exists elsewhere and returning `None` only when genuinely absent.
- On `undo()`, a genuinely absent valid full ID returns `ApplyResult(edit_id=edit_id, status=ApplyStatus.NOOP, stats=FileChangeStats(), warnings=())` idempotently.
- Only `Backend.list_records` for status derives `incomplete`. Preserve `status`, `busy` and the recorded paths. For each flagged workspace, try its lock once without waiting. If acquired, recheck the flag in a fresh read snapshot while holding the lock. A still-flagged row has `incomplete=True`. On contention keep `incomplete=False`. [Status output](./cli-mcp-design.md#planned-status-output) distinguishes the two cases without changing the saved lifecycle.

Compact `JSONB` persistence:

- Serializes compact validated `JSONB` payloads (for example via Pydantic v2 `TypeAdapter` with custom leaf serializers/validators or a compact tagged codec, without 1:1 mirror DTO boilerplate).
- Replace `FileRevision.raw` with `FileDigest(size, sha256)`. Validate the payload against the row status. Preserve step order and options. Require one ordered change set and fingerprint per step in both record types. Reject missing or extra entries.
- Omits forward `FileBatch` from `CommittedTransaction` and deduplicates `TextSlice.source` (both `before.source` and `after.source`) into a per-record string table.
- Stores binary `RemovedFile.raw` in `payload_blobs`. These bytes share the [undo budget](#file-size-and-undo-limits) with the text in `JSONB`.
- Validates strict types, rejects unknown fields, and checks every deserialized `VfsPath`, `ReviewFingerprint` path, and `include_ignored_glob` against workspace containment on load (raising `StorageError(STORE_ERROR)` on corrupt rows).

#### History retention and garbage collection

- Only automatic or manual GC removes history during normal operation. Every row remains visible until collection, and every non-busy edit remains usable subject to live checks. Undo retains the content of even a never-applied preview.
- `SqliteTransactionStore` accepts an injectable `clock: Callable[[], datetime]`, `id_generator: Callable[[], EditId]` and `ttl: timedelta | None = DEFAULT_TRANSACTION_TTL`. The default GC age is one day since `updated_at`. Setting `ttl=None` disables automatic age-based collection.
- `register()` opportunistically sweeps old rows in the current workspace first. Use a short or zero wait and defer on `SQLITE_BUSY`. Near the global target of about 1 GiB (roughly 10% variation), estimate retained bytes from the lengths of `transactions.payload` and `payload_blobs.data` across all workspaces. SQLite may reuse freed pages, so the physical database size alone cannot justify pruning.
- Under size pressure, collect age-eligible rows across all workspaces before pruning recent rows in batches, least recently updated first. Warn when removing recent entries. Allow temporary overshoot when publication locks prevent collection. The target requires no hard write limit, per-edit byte counter, background worker or automatic compaction.
- Manual `mdrefit gc` uses the age threshold in the current workspace unless `--all` selects all workspaces. Only manual GC may compact SQLite (`VACUUM` via `compact=True`). Use `mdrefit gc --older-than 0s` to remove all eligible history in the current workspace immediately. Collection removes evidence and never reverses partial workspace changes.
- `Backend.sweep_expired(...)` rejects `older_than < timedelta(0)` with `InputError(INVALID_OPERATION)`; `older_than == timedelta(0)` sweeps immediately.
- Automatic and manual GC use the same age or size criteria for incomplete edits as for other rows. Apply the following lock rules to each batch, including cross-workspace pruning.
  - Unflagged rows need no workspace lock. Keep `busy=0` in the deletion predicate so a concurrent publication can protect its row.
  - For flagged candidates, reuse the workspace lock already held during registration or try that root's lock with `timeout=0` before opening a SQLite write transaction. Skip flagged rows in unavailable workspaces and continue with other candidates.
  - In one short write transaction, recheck scope, current eligibility, ordering and flag before deleting. Delete a flagged row only while holding its workspace lock through commit. Never wait for a workspace lock inside a SQLite write transaction.

#### Store lifecycle edge-case matrix

**Before dispatch.** Acquire the workspace lock for edit-root query, apply and undo. A timeout gives `WORKSPACE_BUSY`. Resolve a reference once under that lock. An ambiguous prefix gives `AMBIGUOUS` and a missing prefix or position gives `EDIT_EXPIRED`. Keep the lock through the action. If collection removes the match, continue only with that full ID.

**Public outcomes for a full ID.** A row in another workspace gives `EDIT_EXPIRED` for all three actions. A local flagged row gives `EDIT_INCOMPLETE` with its recorded paths. These checks take precedence over the stored state.

| Record | Content query | Change query | Apply | Undo |
| - | - | - | - | - |
| Absent globally | `EDIT_EXPIRED` | `EDIT_EXPIRED` | `EDIT_EXPIRED` | `NOOP` |
| Pending | Revalidate and read staged result (`preview`) | Same candidate (`preview`) | Publish and return `APPLIED` | Mark undone and return `UNDONE` |
| Committed | `verify_applied` and read current result (`preview`) | `prepare_undo` and inspect inverse (`undo_preview`) | Verify and return `VERIFIED` | Reverse, retain and return `UNDONE` |
| Undone | Revalidate and read staged result (`preview`) | Same candidate (`preview`) | Reapply and return `APPLIED` | `NOOP` |

**Store operations.** Each single-record method rejects a malformed ID, a foreign workspace or a flagged local record as above. [Listing](#sqlite-storage) includes flagged rows without waiting for a writer.

| Method | Absent globally | Pending | Committed | Undone |
| - | - | - | - | - |
| `require` | `EDIT_EXPIRED` | `PendingTransaction` | `CommittedTransaction` | `PendingTransaction` |
| `get_if_present` | `None` | `PendingTransaction` | `CommittedTransaction` | `PendingTransaction` |
| `mark_undone` | `False` | Update and return `True` | Use the guard instead | `False` |

For a `PendingTransaction`, `Backend.undo` calls `store.mark_undone(edit_id)` without opening a filesystem session. The conditional update matches only this workspace's unflagged pending row. It preserves the encoded review and blobs. Only a transition advances `updated_at`. An already undone or globally absent row returns `False`, so undo returns `NOOP` with zero file counts.

**Collection during committed undo.** [GC](#history-retention-and-garbage-collection) can remove an unflagged record after inverse validation but before [guard entry](#publication-guard). If guard entry raises `EDIT_EXPIRED`, discard the candidate without writing. Recheck that full ID with `get_if_present` under the same workspace lock. Return `NOOP` with zero counts only for global absence. A foreign record still gives `EDIT_EXPIRED`. Never convert an error after publication begins into `NOOP`. See [S22](./architecture-scenarios.md#s22-retry-undo-and-reapply-after-a-restart).

#### Schema reset

The store compares `PRAGMA user_version` with `SCHEMA_VERSION` before using the database.

- Schema 9 adds the ordered steps, their fingerprints and the `undone` status. Reset removes all history across workspaces, including incomplete edits, outstanding previews and undo data. There is no per-row `schema_version` column or migration code.
- On a `PRAGMA user_version` mismatch, identify every distinct workspace with `busy=1`. Reuse held locks and try the remaining locks without waiting before starting a write transaction. If a lock is unavailable, release newly acquired locks and refuse reset with `StorageError(STORE_ERROR)` naming `state.db`.
- Inside `BEGIN IMMEDIATE`, recheck the version and flagged roots. If another process already reset the schema, use it. If any flagged root lacks a held lock, abort the reset. Otherwise hold the locks through commit, drop and recreate the tables, stamp `PRAGMA user_version = SCHEMA_VERSION` and log a warning to `stderr` / Python logging (never MCP `stdout`).

#### Publication guard

`publication(edit_id)` spans publication and recording the outcome.

- Entering runs `UPDATE transactions SET busy = 1 WHERE edit_id = ? AND workspace_root = ? AND busy = 0` inside `BEGIN IMMEDIATE` and verifies `rowcount == 1` before any workspace write. It raises `EDIT_EXPIRED` if GC removed the row or `EDIT_INCOMPLETE` if already `busy=1`.
- Immediately after `publish()` succeeds (still inside deferred signal handling covering `publish()` through completion), `Backend` calls `guard.mark_published()`.
- After reversing workspace files, construct a `PendingTransaction` from the committed steps, applied effects and original fingerprints. Drop stale physical evidence. Undo can succeed even when a fresh forward plan would fail or pick up extra matches.
- `guard.complete_commit(committed)` sets `committed` and `guard.complete_undo(pending)` sets `undone`. Each atomically replaces the payload and associated blobs in the same row, advances `updated_at`, clears `busy` and verifies `rowcount == 1`.
- Exiting on verified non-destructive failure (`CommitError`, `StorageError`, `FILE_CHANGED`, `UNDO_FILE_CHANGED`) or cancellation sets `busy=0` **only while `not published`**.
- Exiting on `EDIT_INCOMPLETE` persists `err.uncertain_paths` into `transactions.uncertain_paths` when SQLite is writable and leaves `busy=1` persisted. Any error or cancellation after `mark_published()` also leaves `busy=1` persisted and raises `EDIT_INCOMPLETE`.

### Preview rendering rules

Use [one record stream](./query-and-preview.md#preview-and-diff-formats) for both preparation and query. `prepare` defaults to `files` and `query` to `outline`. For a fresh edit the same explicit view gives identical records on both paths.

- Validate all options and plan once. Return `NoopResult` immediately if every step was skipped. This bypasses rendering, registration and automatic collection. A failed step or invalid request leaves no row or workspace writes.
- For a candidate, render the requested page before registration. CLI preparation uses `limit=None`. MCP preparation uses the query default of 100 and checks [item size](./query-and-preview.md#structured-preview). Register once, attach the ID and include skipped-path and collection warnings in `EditResult.warnings` for both adapters.
- The backend chooses the direction from the [lifecycle matrix](#store-lifecycle-edge-case-matrix). Build change records from virtual `BatchPreview` and `FilePreview` descriptors without storage or physical path imports. Use `ValidatedUndo.inverse` directly for committed change views. Inspection never registers an edit, writes workspace files, changes status or refreshes `updated_at`.
- `stats` reports totals. `files` and `ops` give one record per net file. Pair a relocation and its repairs once. Mark automatic-only files as derived. Attribute heading shifts, separators, key overwrites and link repairs to their operations. Load `before`, `after`, `trimmed` and `diff` only on demand.
- Name both endpoints and distinguish renaming a file, moving it into a directory and merging into an existing page. Report whether a merge removes the source, which keys it overwrites and any required heading shifts. Label the direction alongside the ID in text review.
- Match path components at either relocation endpoint, a changed file or a directory entry. Expand moved trees into file pairs and empty leaf directory pairs from `FsMove.members`. A parent implied by a child needs no extra row. Show both directory endpoints with trailing slashes, even in a mixed tree. Exclude directories from file statistics.
- Filtering, jq selection, pagination and clipping preserve the entire review's `stats`, `diff_stats`, `replacements` and `warnings`. Count added and removed lines before clipping. Page through records using `next_skip`.
- When a path narrows the change list, warn how many files remain in view and how many apply or undo affects. Count before paging. For arbitrary jq projections that lose file identity, retain the whole-edit total without guessing a match count. See [filtered output](./query-and-preview.md#trimmed-and-full-diffs).
- Only `trimmed` clips inline. Keep one context line. For each run of at least eight additions or deletions, retain three lines at each end and report the omitted count. Use 40 lines by default, `max_lines` in `1..500` and a 40,000-character ceiling. Include headings and separators in the budget. Distinguish excerpts from more pages.
- `diff` retains all changed lines, three context lines, absolute hunk positions, missing final newlines and relocations. Render complete patches from the compiled `FilePreview` byte images. For whole-file `raw`, use the staged after-image or `VirtualWorkspace.read_bytes` at the corresponding live source for unchanged or purely relocated files. Preserve BOM and line endings through CLI output. Normalized draft strings serve parsing and human excerpts.
- CLI `-F patch` implies `diff`. Before emitting any bytes, reject clipping, partial selection, unsupported binary changes (including NUL bytes), explicit directory effects and moves with any empty leaf. A tree whose entries are all implied by the file moves can be exported. Keep diagnostics on stderr. Applying the patch to its base must reproduce the result byte for byte in either direction.
- `apply` and `undo` return compact `ApplyResult` values. Their MCP tools set `idempotent_hint=False` because registration and GC can change relative references.

Contract trade-offs and limits:

- `purejq` and `ruamel.yaml` run in-process without sandboxing under the trusted single-user local PC assumption.
- 8-hex `EditId` gives $2^{32}$ keys (retrying on PK collision and failing with `STORE_ERROR` if exhausted).
- Hold `WorkspaceLock` throughout each `prepare`, edit-root `query`, `apply` or `undo` pass. Release it before returning for review. Live path queries use neither the lock nor `state.db`.
- `BatchSpec` adds one small IR translation layer to keep `storage/` free of `Change` dependencies.

### Read-only VFS query layer

`query_vfs` sees only the read-only `VirtualWorkspace` port. For live paths use the ordinary workspace. For pending or undone edits expose the staged result over the current workspace, including additions, replacements, deletions, directory membership and both ends of moves. Preparation reuses that pass's draft. For committed content verify the applied effects and use live files, even if an occupied restoration gap prevents undo. The overlay lasts one pass. Never persist a workspace copy or expose a mutable draft.

Use the same discovery, ignore, skip, depth and size checks for both trees. Share parsed documents, `Frontmatter.data()` and the pure link resolver. `QueryRoot.parse` follows the [first-component and `./` rules](./cli-mcp-design.md#read-and-inspection). Only the backend handles history.

Pass the same resolved `roots` to traversal and typed or projected queries. The empty tuple means no targets. The default singleton names the workspace. For edit change views, pass the lazy virtual records from `domain/preview.py` as `changes`. Match endpoints before selection, even for deleted paths. With `changes=None` use the live inventory rules. For committed content, read the saved forward statistics without constructing an inverse. For committed change views, count the validated inverse.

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



@dataclass(frozen=True, slots=True, kw_only=True)
class VfsQuery:
    """Standalone read-only VFS query (zero subclass override widening)."""

    view: View = View.OUTLINE
    max_lines: int | None = None  # trimmed only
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
    """Automatic scan diagnostics for broken-link audits."""

    scanned: int
    excluded: tuple[VfsPath, ...]
    skipped: tuple[str, ...]
    total: int


@dataclass(frozen=True, slots=True, kw_only=True)
class QueryPage[T]:
    """One page of selected values with optional scan diagnostics."""

    items: tuple[T, ...]
    truncated: bool
    next_skip: int | None
    meta: QueryMeta | None = None


def walk_vfs(
    workspace: VirtualWorkspace,
    query: VfsQuery = VfsQuery(),
    *,
    roots: tuple[VfsPath, ...] = (VfsPath(),),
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
    roots: tuple[VfsPath, ...] = (VfsPath(),),
    changes: Iterable[Mapping[str, object]] | None = None,
) -> QueryPage[object]: ...
def query_nodes(
    workspace: VirtualWorkspace,
    query: VfsQuery = VfsQuery(),
    *,
    roots: tuple[VfsPath, ...] = (VfsPath(),),
    content: bool = False,
) -> QueryPage[VfsNode]: ...  # Typed outline only, without select
```

Streaming, aggregation (`slurp`), bounds validation, and error translation:

- `query_vfs` rejects invalid bounds (`max_depth < 0`, `heading_depth < 0`, `skip < 0`, or `limit is not None and limit < 1`) with `InputError(InputErrorCode.INVALID_QUERY, ...)`.
- Compiles `select` once via `purejq` (`purejq>=0.3.1`, forwarding `vars` when supplied) and translates `JqParseError`/`JqError` into `InputError(InputErrorCode.INVALID_QUERY, ...)`.
- Streams matches with early-stop I/O when `slurp=False` outside `broken_links`.
- Collects all flat records into one JSON array (`jq -s`) when `slurp=True`. For `broken_links`, `meta.total` counts post-aggregation output values. Apply `skip` and `limit` to the emitted `jq` values (returning `[result]` for a single aggregation).
- When an explicit non-empty `root` does not resolve, raises `ConflictError(Reason.MISSING)` with up to 5 close candidate `VfsPath` suggestions if the owning document exists.

#### Query field loading

`query_vfs` limits loading when the parsed `purejq` expression identifies the fields it needs. A string literal containing `body` does not request that field. `.body_start` needs coordinates only. If a filter returns the whole node or the planner cannot determine which fields it reads, enable all four node flags. Specialized views load their own fields.

| Flag | Automatically enabled when | Notes |
| - | - | - |
| `content=True` | `.body` or `.content` is referenced in `select`, `raw` requests text or `-C` requests outline excerpts | `query_nodes` provides typed outline nodes for the tree renderer |
| `links=True` | `.links` is referenced or a link view is active | Uses the shared pure resolver |
| `frontmatter=True` | `.frontmatter` is referenced or `view="frontmatter"` is active | For a physical listing that needs only frontmatter at depth zero, `Frontmatter.extract` reads the document without parsing headings |
| `line_spans=True` | `.line`, `.end_line`, `.body_start` or `.body_end` is referenced | Reads and parses documents even at `heading_depth == 0`. Coordinates alone do not request `body` or `content` strings. |

- An `outline` directory or document listing at `heading_depth == 0` with no loading flags opens zero Markdown files. A projection of `path`, `kind` and `size` qualifies. Resolving a section or frontmatter root requires its document even at depth zero.
- For a physical listing at `heading_depth == 0` with only `links=True`, documents containing neither `](` nor `]:` skip full Markdown parsing. Reading bytes still enforces UTF-8 and `5 MiB` checks.
- Opaque `FILE` entries and directories are never opened and omit `.content`, `.body`, `.links`, `.line`, `.end_line`, `.body_start`, and `.body_end` (which evaluate to `null` in `jq`).

#### Query views and scan metadata

Only `outline` accepts `heading_depth`. Other views reject an explicit value with `InputError(INVALID_QUERY)`. Resolve the scope once. Feed all matching records to `select` in traversal order, then page the emitted values once across all roots.

| View | Live workspace | Edit without a suffix |
| - | - | - |
| `outline` | Walk the selected path. Keep heading depth independent of filesystem depth. | Read surviving affected files in the forward result, including automatically repaired files. |
| `raw` | Emit each text file or selected virtual fragment once, with its descendants included. | Emit each surviving affected text file once. |
| `links` | Resolve outgoing references once per document, restricted to the subtree for a section. | Inspect the surviving affected documents. Resolve targets anywhere in the resulting workspace. |
| `broken_links` | Use the same scan with completeness metadata. | Audit the entire resulting workspace, including unchanged referrers. |
| `backlinks` | Require a named target. Reject explicit `max_depth`. Resolve even an explicitly ignored target before scanning the workspace. | Scan the whole result once for links to surviving affected files. An empty target set gives no matches. |
| `frontmatter` | Allow `max_depth`. Extract YAML 1.2 or TOML mappings from documents. | Inspect surviving affected documents. |
| `stats`, `files` and `ops` | Inventory the scope. File records have `action="noop"` and `operations=[]`. | Inspect all net changes in the selected direction. |
| `trimmed` and `diff` | Empty result. | Render change records in the selected direction. |

An explicit suffix scopes content to any resulting path, including unchanged documents and sections. A deleted path follows the missing-path rule for content. For changes, use [endpoint matching](#preview-rendering-rules). A bare edit with no surviving affected files yields an empty default outline. For link views, opaque files and metadata yield no outgoing records. Opaque files contribute zero scanned documents. Frontmatter on opaque files, sections or metadata leaves returns no items. Backlinks to a metadata leaf return no items.

Backlinks include self-links. For a document target, `select(.document != .resolved)` removes them. Use the exact slug for a section, including any duplicate suffix. Respect discovery filters and the link pre-filter throughout the scan.

Ordinary queries return `meta=None`. A required read of an unreadable (`IO_ERROR`), invalid-UTF-8 (`DECODE_ERROR`) or oversized (`> 5 MiB`, `FILE_TOO_LARGE`) file raises `StorageError`. All read-only views [skip symlinks](#virtual-workspace-port-and-draft).

The `broken_links` audit scans its full scope even with pagination, supplies `on_excluded` and classifies skipped referenced targets as `LinkStatus.SKIPPED`. Its `meta` report contains these fields.

- `scanned`: count of Markdown documents scanned inside `root`.
- `excluded`: top-most `.gitignore`- or `exclude`-excluded directory or file `VfsPath`s (`no_ignore=True` disables `.gitignore`, still honoring `exclude` and excluding `.git/`).
- `skipped`: `"<vfs_path>: <reason>"` strings (deduplicated by `vfs_path`) covering oversized (`> 5 MiB`), unreadable, invalid-UTF-8, and symlink files (including referenced link targets outside `root`) instead of aborting the stream.
- `total`: count of matched output items before `skip`/`limit` pagination.

#### Query records

The [node fields](./query-and-preview.md#node-fields) and [link fields](./query-and-preview.md#link-fields) define the available data, types and examples. The query layer implements three projections.

- **Outline.** Without `select`, `VfsNode.to_summary()` emits `path` and `kind`. Files and unopened documents add `size`. Opened documents, sections and frontmatter add `line` and `end_line`. CLI `-C` requests excerpts.
- **Node.** With `outline` and `select`, `VfsNode.to_record()` supplies applicable fields and omits `None` values. `select="."` returns every non-null field. Dynamic access must agree with literal access.
- **Other views.** Apply `select` to the [record for the requested view](./query-and-preview.md#query-return-formats-and-examples). `ResolvedLink.to_record()` always emits eight keys, including explicit nulls. Preserve the document line when projecting a link into a section. Use the same [file change fields](./query-and-preview.md#file-change-fields) for live files and net edits. Load text and diff bodies only when requested.

Apply these rules when traversing the workspace and serializing records.

- Serialize `VfsPath` as a canonical string without a trailing slash and enums by value. Keep the actual parent address even when a query starts below it.
- Track `fs_depth` and `heading_depth` independently. A virtual root and all its descendants have `fs_depth=0`. Each child increases heading depth by one even when the Markdown skips a level.
- Use `Document.frontmatter.data()` for a plain mapping. Omit unopened, absent, malformed or non-mapping frontmatter.
- Compute slug suffixes in document order. Count occurrences only among siblings with the same level and title. Keep resolution and slug caches local to the query pass.

## Adapter surface (CLI and MCP)

MCP alone accepts `{"op":"patch","path":"guide.md","patch":"@@\n-old\n+new"}` as a single step. Pass the one path and patch text to [`parse_v4a`](#update-examples-and-v4a-translation) for ordered hunks over the document after frontmatter or the direct section body. CLI `-F patch` [exports a reviewed diff](#preview-rendering-rules).

`common.py` owns `EditId`, `EditRef`, `parse_edit_ref`, `View` and shared size limits. Parse [edit references](./cli-mcp-design.md#edit-references) and [query roots](./cli-mcp-design.md#read-and-inspection) before workspace access. Never inspect file existence to disambiguate.

CLI and MCP pass validated references to the backend. Under the workspace lock `resolve_edit_ref` returns a full `EditId` once for dispatch and response. MCP takes a string. Only the CLI suggests commands.

Resolve prefixes and positions across all retained rows in `created_at DESC, rowid DESC` order, including undone, busy and incomplete edits. A change of state alone cannot redirect a repeated `undo -1` to an older edit. Registration and GC can change the selection.

[CLI and MCP design](./cli-mcp-design.md) defines [workspace precedence](./cli-mcp-design.md#workspace-resolution), [tool signatures and wire types](./cli-mcp-design.md#tool-signatures-and-response-types) and [error formatting and exit codes](./cli-mcp-design.md#error-formatting-and-exit-codes).

## Operations and compensation

| Operation | Read set and apply checks | Net write set | Undo or conflict |
| - | - | - | - |
| Frontmatter | Check source, destination format and owned keys, or absence on insertion | Merge matching blocks, removing the source only on move. A literal insert requires a vacant leaf. | Restore owned keys and any consumed source block while preserving unrelated keys and body edits |
| Insert or copy | Verify parent, slot, and any copy source (section, frontmatter, document, opaque file, or directory) | Fresh subtree, frontmatter block, document/directory merge without donor removal, or `PhysicalChange(RESTORE)` with rebased outbound links | Remove only the intact owned insertion, created files, and empty created directories |
| Remove | Check ownership (any `VfsEntryKind`), separators, inventory, [ignore and symlink rules](#physical-storage-and-guarded-publication) and [file size and undo limits](#file-size-and-undo-limits). | Vacated slot or `PhysicalChange(REMOVE)` plus dangling-link warnings | Restore into a verified gap, restore frontmatter verbatim or use `PhysicalChange(RESTORE)` at a vacant path with exact bytes and format |
| Section move | Verify intact donor and destination slot | One `SubtreeChange` per moved subtree | Return intact subtree to proven gap; reject occupied gaps |
| Extract section | Verify sources and resolved filename vacancy | Create receiver, transfer subtrees and repair links by default | Restore donor gaps and original levels. Remove owned content and delete the receiver only if empty. |
| Merge document | Verify complete donor, affected receiver keys, placement and references | Merge keys, append text and sections, repair links by default and remove donor on move | Verify owned keys and insertions, restore prior values and any consumed donor at its vacant path, preserve unrelated keys |
| Merge folder | Verify ordered direct donors and shared placement | One document merge per donor in one final batch | Preflight all donor paths and owned roots before reversing any transfer |
| Heading update | Check title/level (H1--H6, hierarchy preserved), ancestry, and affected bindings | Title/level `TextChange` and requested repairs | Restore title/level and bindings while preserving unrelated body edits |
| Contextual update & `patch` | Locate exact slice or gap with required hunk constraints | Exact `TextChange`(s) | Verify committed slice or both sides of deletion gap; reject ambiguity (`UNDO_FILE_CHANGED`) |
| Scoped update | Verify reviewed `old` match set unchanged on apply | Only substitutions actually made | Verify each committed occurrence and its local context before reversing; never mutate unrelated rewritten prose |
| Physical move | Verify source ownership, inventory, destination vacancy (preserving case-only renames), and reviewed link bindings | `Relocation` mapping and requested repairs | Verify reverse ownership, vacancy, and absence of unreviewed late links; rebase committed links to canonical relative paths |

For placement and case-only renames, see [move endpoints](#move-endpoints). For changes after preview, see [update scope](#update-scope) and [reference resolution](#reference-resolution).

## Live input checks

`TransactionStore.require` checks ID format, workspace ownership, presence and `busy` state. Immutable transaction states enforce lifecycle rules:

- **Pending or undone inspection and apply.** `PendingTransaction.revalidate(session)` checks each step's fingerprint, effects, context and match counts. A mismatch preserves the row and requires a new review under a new ID to authorize changed matches. Success returns `ValidatedCommit`. Apply publishes and passes fresh `PhysicalEvidence` (including refreshed `FsMove.members` identities for rewritten moved files) to `validated.commit(evidence)`, producing `CommittedTransaction` under the same ID.
- **Committed content and retry.** `CommittedTransaction.verify_applied(session)` verifies committed outcomes without writing or requiring an intact undo gap.
- **Committed changes and undo.** `CommittedTransaction.prepare_undo(session)` constructs `ValidatedUndo` for inspection or publication.
- **Three-way merge rule:** First verify identity and predicates. If live equals base, take proposed; if proposed equals base, keep live. Equality alone cannot authorize removing a donor or overwriting an occupied destination.
- **Drift caveats:** Never overwrite a surviving file with its preview copy. After drift, an occurrence number alone cannot distinguish identical siblings; if a new identical `Notes` appears before a recorded `Notes[2]`, refuse removal unless independent evidence (`GapEvidence`, `ReviewFingerprint.ambiguous_base`, or `TextSlice`) proves ownership.

| Live observation | Decision |
| - | - |
| Required file or section missing | Reject (`FILE_CHANGED` / `UNDO_FILE_CHANGED` with `Reason.MISSING`). Never search for a replacement. |
| Destination expected absent now occupied | Reject (`Reason.OCCUPIED`) before overwriting. |
| Relevant ownership and predicates unchanged | Reuse reviewed selections and compile the validated candidate from live input. |
| Unrelated content changed in the same file | Verify affected evidence and reconstruct the edit against live text, preserving independent edits. |
