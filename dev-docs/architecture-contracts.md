# Markdown editing engine contracts

This document is the authoritative specification for `mdrefit`'s layer protocols, value types, unified error taxonomy, Mermaid class diagrams, operation matrices, and live validation rules. It is organized by architectural layer rather than concrete source filenames.

**Upgrade warning.** Upgrading to schema 17 resets all history, including incomplete edits, once the store rules out active publication.

Companion docs:

- [Engine architecture](./architecture.md): conceptual invariants and lifecycle rules ([objective](./architecture.md#objective), [design decisions and deliberate non-goals](./architecture.md#design-decisions-and-deliberate-non-goals), [risks and limits](./architecture.md#risks-and-limits))
- [Use cases](./use-cases.md): user-facing workflows
- [Architecture scenarios](./architecture-scenarios.md): component sequences (`S01`--`S30`)
- [Query, jq and output formats](./query-and-preview.md) defines query roots, jq fields and helpers, output formats, previews and examples.
- [CLI and MCP design](./cli-mcp-design.md) covers CLI/MCP commands, workspace resolution, tool signatures, shared operations, MCP patch input, history, exit codes and pipelines.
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
| Errors & IDs | [`EditRef`, `EditId`](../src/mdrefit/common.py), `MdrefitError`, `Reason`, `ConflictError`, `InputError` (`InputErrorCode`), `StorageError` (`StorageErrorCode`), `TransactionError` (`TransactionCode`), `CommitError` | [Unified error taxonomy](#unified-error-taxonomy) |
| Domain & frontmatter | `Fragment`, `VfsPathPart`, `VirtualTail`, [`VfsPath`](../src/mdrefit/domain/paths.py), `FrontmatterFormat`, `Frontmatter`, `Heading`, `Sections`, `Section`, [`Document`](../src/mdrefit/domain/documents.py) | [Virtual addresses, document model, and frontmatter](#virtual-addresses-document-model-and-frontmatter) |
| Coordinates & evidence | `CharOffset`, `LineIndex`, `LineNumber`, `Span`, `Edit`, `TextSlice`, `GapEvidence`, `PlacedSection` | [Source coordinates and logical evidence](#source-coordinates-and-logical-evidence) |
| Virtual workspace & draft | `VfsEntryKind`, `VfsEntry`, `VirtualWorkspace`, `EditWorkspace`, `VfsDraft` | [Virtual workspace port and draft](#virtual-workspace-port-and-draft) |
| References & links | `LinkKind`, `Link`, `Occurrence`, `TextSplice`, `LinkRepairs`, `RepairPlan`, `ReferenceIndex`, `verify_anchor_slugs` | [Reference resolution](#reference-resolution) |
| Operations & V4A | `Step`, `VfsDestination`, `Move`, `Insert`, `Remove`, `UpdateScope`, `UpdateContext`, `Update`, `PatchHunk`, `Patch`, `MoveKind`, `ResolvedMove`, `parse_v4a` | [Operations](#operations), [Move endpoints](#move-endpoints), [Update scope](#update-scope), [Update examples and V4A translation](#update-examples-and-v4a-translation) |
| Changes and transaction states | `TextChange`, `FrontmatterChange`, `ConsumedDocument`, `SubtreeChange`, `Relocation`, `PhysicalChange`, `ChangeSet`, `CommitCandidate`, `ReviewFingerprint`, `PendingTransaction`, `ValidatedCommit`, `CommittedTransaction`, `ValidatedUndo`, `plan` | [Logical changesets and immutable transactions](#logical-changesets-and-immutable-transactions) |
| Physical storage and publication | `MAX_FILE_BYTES`, `MAX_UNDO_PAYLOAD_BYTES`, `BatchSpec`, `WriteOrderSpec`, `FileTextFormat`, `FileGuard`, `FileRevision`, `FsMove`, [`FileBatch`](../src/mdrefit/storage/batch.py), `PhysicalEvidence`, `Workspace`, `WorkspaceLock`, [`FileSystem`](../src/mdrefit/storage/filesystem.py) | [Physical storage and guarded publication](#physical-storage-and-guarded-publication) |
| Backend, SQLite store & preview | `DEFAULT_TRANSACTION_TTL`, `SCHEMA_VERSION`, `PublicationGuard`, `TransactionStore`, `SqliteTransactionStore`, `ApplyStatus`, `FileChangeStats`, `EditResult`, `PreparedEdit`, `ApplyResult`, `EditBackend`, `Backend` | [Orchestration, stores, and preview](#orchestration-stores-and-preview) |
| Read-only queries | `QueryRoot`, `LinkStatus`, `ResolvedLinkTarget`, `VfsQuery`, `VfsNode`, `QueryMeta`, `QueryPage`, `query_vfs` | [Read-only VFS query layer](#read-only-vfs-query-layer) |

## Class diagrams

Composition shows ownership. Dashed arrows show use or protocol implementation. Shared virtual values (`VfsPath`, `Operation`, `Frontmatter`, `EditResult`) are safe across boundaries; live drafts and physical storage guards stay encapsulated inside their owning layers.

### Pure virtual domain and operations

```mermaid
classDiagram
    accTitle: Pure virtual domain and operation contracts
    accDescr: VirtualWorkspace port, VfsDraft, Document with Frontmatter, Sections, ReferenceIndex, and the five backend operations.
    class VirtualWorkspace {
        <<interface>>
        +resolve(path, on_skipped)
        +list_children(path, options)
        +is_ignored(path)
        +read_text(path)
        +read_bytes(path)
    }
    class EditWorkspace {
        <<interface>>
        +is_same_entry(first, second)
        +occupied_entry(path)
        +encode_text(text, format_source)
        +path_key(path)
    }
    EditWorkspace --|> VirtualWorkspace
    class Staging {
        <<module>>
        +stage(draft, step)
    }
    class Replay {
        <<module>>
        +stage_inverse(draft, effects)
    }
    class V4A {
        <<module>>
        +parse_v4a(target, patch)
    }
    class Engine {
        <<module>>
        +plan(session, steps)
    }
    VfsDraft : +resolve_physical(path)
    VfsDraft : +resolve(path)
    DraftWorkspace : +list_physical(path, options)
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
    Document : +str body
    Document *-- Sections : children
    Document *-- "0..*" Link : syntactic links
    Sections *-- "0..*" Section : ordered
    Section *-- Heading
    Section : +str body
    Section *-- Sections : children
    Section *-- "0..*" Link : syntactic links
    VfsDraft *-- VirtualOverlay : namespace
    VfsDraft *-- DraftWorkspace : view
    DraftWorkspace --> VirtualOverlay : lookup
    DraftWorkspace ..|> VirtualWorkspace
    VirtualOverlay --> EditWorkspace : backing entries
    VfsDraft *-- "0..*" Document : opened docs
    Engine ..> BatchSpec : builds from VfsDraft + ChangeSet
    Engine ..> Staging : stages forward
    Engine ..> Replay : stages inverse
    Staging ..> VfsDraft : orchestrates
    Staging ..> TransferTracker : defers placement and merge work
    Staging ..> ReferenceIndex : checks & repairs
    Replay ..> VfsDraft : orchestrates inverse
    ReferenceIndex ..> VfsEntry : checks physical lookup result
    ReferenceIndex ..> RepairPlan : consumes
    ReferenceIndex ..> LinkRepairs : proposes
    Operation <|.. Move
    Operation <|.. Insert
    Operation <|.. Remove
    Operation <|.. Update
    Operation <|.. Patch
    Patch --> "1..*" PatchHunk
    Move --> VfsPath : source
    Move --> VfsDestination
    Insert --> VfsDestination
    Insert --> "0..1" VfsPath : copy source
    Remove --> VfsPath : target
    Update --> VfsPath : target
    Update --> UpdateScope
    Update --> "0..1" UpdateContext
    V4A ..> Patch : translates patch
```

Index links in document preamble, section bodies and closing definitions, and exclude YAML and TOML frontmatter from reference discovery and `FILE_LINK` repair even when a metadata value looks like a Markdown link.

- `Staging` binds transfer endpoints against the current draft once per step. A physical rename updates the namespace directly. Plain renames bypass placement and merge bookkeeping. Finish link repairs and verification through the shared step path.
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
        +begin_undo()
        +publication()
        +list_records()
        +sweep_expired()
    }
    class FileSystem {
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
    Backend --> FileSystem : publishes
    Engine --> FileSystem : verifies evidence
    TransactionStore ..> PublicationGuard : guards one record
    FileSystem *-- Workspace : workspace
    Workspace ..|> EditWorkspace
```

The [transaction types](#logical-changesets-and-immutable-transactions) separate the evidence kept across calls from the candidate compiled for one pass. Each candidate pairs logical effects with a temporary [file batch](#physical-storage-and-guarded-publication).

```mermaid
classDiagram
    accTitle: Review and publication evidence
    accDescr: Pending and committed edits retain a fingerprint and logical changes. Only committed edits keep physical evidence. A validated action supplies a temporary candidate.
    PendingTransaction *-- ReviewedStep : ordered preview
    ReviewedStep *-- Step
    ReviewedStep *-- ChangeSet
    ReviewedStep *-- ReviewFingerprint
    PendingTransaction ..> ValidatedCommit : revalidate
    ValidatedCommit ..> CommittedTransaction : commit
    CommittedTransaction *-- ReviewedStep : applied effects
    CommittedTransaction *-- PhysicalEvidence
    CommittedTransaction ..> ValidatedUndo : prepare undo
    ValidatedCommit --> CommitCandidate
    ValidatedUndo --> CommitCandidate : inverse
    CommitCandidate --> ChangeSet
    CommitCandidate --> FileBatch
```

`TransactionRecord`, `Operation` and `Change` are Python unions. They require no runtime base classes. The virtual domain never inspects physical evidence. See [store and preview signatures](#orchestration-stores-and-preview) for the full methods and [publication guard](#publication-guard) for the order of writes.

## Unified error taxonomy

`EditRef.parse` accepts three to eight lowercase hexadecimal characters or a negative stack position such as `-1`. Malformed input raises `InputError`. A full eight-character ID needs no prefix search. Resolve prefixes and stack positions against retained IDs under the workspace lock. A missing match raises `EDIT_EXPIRED` and multiple matches raise `ConflictError(Reason.AMBIGUOUS)`.

```py
class EditRef(str):
    """Workspace-local edit reference, including a prefix or recent position."""

    @classmethod
    def parse(cls, text: str) -> EditRef: ...
    def resolve(self, ids: Sequence[EditId]) -> EditId:
        """Resolve against retained IDs ordered newest first."""
        ...

    @staticmethod
    def is_valid(text: str) -> bool: ...


class EditId(EditRef):
    """Full eight-character ID. No history search is required."""

    @classmethod
    def parse(cls, text: str) -> EditId: ...
    @staticmethod
    def is_valid(text: str) -> bool: ...
```

Expected domain, storage and transaction errors share `MdrefitError`. Use the typed `StrEnum` code to classify failures independently of the message.

```py
class MdrefitError(Exception):
    """Root exception for all expected mdrefit domain, storage, and transaction failures."""

    def to_dict(self) -> dict[str, object]: ...
    def to_json(self) -> str: ...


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
    detail: str  # Original diagnostic without the error code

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
    detail: str  # Original diagnostic without the error code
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
    REFERENCES = "references"

    def read(self, owner: Owner) -> str: ...
```

**Paths.** A `VfsPath` combines physical components with an optional address inside a Markdown document.

```py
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
    """Select a heading chain or a document block."""

    parts: tuple[VfsPathPart, ...] = ()

    @property
    def metadata_format(self) -> FrontmatterFormat | None: ...
    @property
    def is_metadata(self) -> bool: ...
    @property
    def is_references(self) -> bool: ...
    def __bool__(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class VfsPath:
    """Address any workspace entry without requiring callers to know its kind."""

    parts: tuple[VfsPathPart, ...] = ()

    @classmethod
    def parse(cls, text: str) -> VfsPath: ...
    @classmethod
    def parse_read(cls, text: str) -> VfsPath: ...
    @classmethod
    def from_posix(cls, text: str) -> VfsPath: ...
    @property
    def is_external(self) -> bool: ...
    @property
    def has_physical_spelling(self) -> bool: ...
    def physical_parts(self) -> tuple[str, ...]: ...
    def as_posix(self) -> str: ...
    def child(self, part: VfsPathPart | str) -> VfsPath: ...
    @property
    def parent(self) -> VfsPath: ...
    @property
    def is_metadata(self) -> bool: ...
    @property
    def is_references(self) -> bool: ...
    def has_prefix(self, prefix: VfsPath) -> bool: ...
    def rebased(self, root: VfsPath, *, onto: VfsPath) -> VfsPath: ...
    def relocated(self, mapping: Mapping[VfsPath, VfsPath]) -> VfsPath: ...
    def owning_file(self, known: frozenset[VfsPath]) -> VfsPath: ...
    def split_virtual(self, *, start: int = 1) -> tuple[VfsPath, VirtualTail]: ...
    def matches_glob(self, pattern: str, *, case_insensitive: bool = False) -> bool: ...
    def glob_may_match_under(
        self, pattern: str, *, case_insensitive: bool = False
    ) -> bool: ...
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
    @classmethod
    def leading(cls, source: str) -> Frontmatter | None: ...
    @property
    def end(self) -> int: ...  # Exclusive character offset of the leading block
    def with_interior(self, interior: str) -> Frontmatter: ...
    def merge_into(self, receiver: Frontmatter | None) -> FrontmatterMerge: ...
    def render(self) -> str: ...
    def data(self) -> frozendict[str, object] | None: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class FrontmatterMerge:
    block: Frontmatter
    keys: tuple[str, ...]
    overwritten: tuple[str, ...]


type HeadingStyle = Literal["atx", "setext", "mixed"]


@dataclass(frozen=True, slots=True, kw_only=True)
class Heading:
    """Keep the original spelling, parsed title, and CommonMark H1-H6 depth consistent."""

    source: str
    title: str
    level: int

    @classmethod
    def atx(cls, title: str, level: int = 1) -> Heading: ...
    @property
    def name(self) -> str: ...
    def with_source(
        self, source: str, *, allow_level_change: bool = False
    ) -> Heading: ...
    def regions(self) -> tuple[tuple[int, int], tuple[int, int]]: ...
    @property
    def style(self) -> Literal["atx", "setext"]: ...
    def conform(self, style: HeadingStyle | None) -> Heading: ...
    def at_level(self, level: int) -> Heading: ...


class Sections:
    """Resolve and order sibling sections without persistent external IDs."""

    @classmethod
    def from_source(
        cls, parsed: ParsedSource, *, final_end: LineIndex | None = None
    ) -> Sections: ...
    def check_structure(self, parsed: Sections) -> None: ...
    def select(self, part: VfsPathPart) -> Section: ...
    def find(self, part: VfsPathPart) -> Section | None: ...
    def index(self, section: Section) -> int: ...
    def addressed(self) -> Iterator[tuple[VfsPathPart, Section]]: ...
    def insert(self, index: int, section: Section) -> None: ...
    def remove(self, section: Section) -> None: ...
    def walk(self) -> Iterator[Section]: ...
    def render(self) -> str: ...
```

**Sections and documents.** A section owns its heading, direct body and children. The document owns the preamble, top-level sections, frontmatter and closing definitions.

```py
@dataclass(eq=False, slots=True)
class Section:
    """Keep a movable subtree together as its virtual address changes."""

    heading: Heading
    body: str
    children: Sections = field(default_factory=Sections)
    in_list: bool = False

    @staticmethod
    def parse(source: str) -> Section: ...
    def fragments(self) -> Iterator[tuple[Owner, Fragment, str]]: ...
    def render(self) -> str: ...
    def clone(self) -> Section: ...
    def contains(self, section: Section) -> bool: ...
    def normalize_levels(
        self, level: int, *, style: HeadingStyle | None = None
    ) -> None: ...
    def check_subtree(self) -> None: ...
    def set_heading(self, new: Heading) -> None: ...
    def separate_from_next(self) -> None: ...


@dataclass(eq=False, slots=True)
class Document:
    """Render optional Frontmatter, introductory preamble, and ordered sections into one file."""

    body: str
    children: Sections
    frontmatter: Frontmatter | None = None
    references: str = ""

    @property
    def heading_style(self) -> HeadingStyle | None: ...
    @classmethod
    def parse(cls, source: str) -> Document: ...
    @classmethod
    def from_markdown(
        cls, source: str, *, frontmatter: Frontmatter | None = None
    ) -> Document: ...
    def clone(self) -> Document: ...
    def last_body(self) -> Owner: ...
    def reparse(self, rendered: str) -> Document: ...
    def validate_reparse(self, reparsed: Document, *, structural: bool) -> str: ...
    def apply_splice(
        self,
        owner: Owner,
        fragment: Fragment,
        edits: Edits,
        *,
        allow_level_change: bool = False,
    ) -> str | None: ...
    def replace_markdown(self, result: str) -> None: ...
    def markdown(self) -> str: ...
    def analysis(self) -> LinkScan: ...
    def prose_exclusions(self) -> ProseExclusions: ...
    def render(self) -> str: ...
    def check_body_edits(self, section: Section, edits: Edits, result: str) -> None: ...
    def fragments(self) -> Iterator[tuple[Owner, Fragment, str]]: ...
    def fragment_offsets(self) -> Iterator[tuple[Owner, Fragment, str, CharOffset]]: ...
```

Key document and parsing invariants:

- `VfsPath.parse` uses POSIX-style `/` separators on all platforms, including Windows:
  - `""` represents the workspace root, and a single unescaped trailing `/` on physical paths is normalized away.
  - Literal `/`, `\`, `[`, and `]` characters escape as `\/`, `\\`, `\[`, and `\]`. In a multiline Setext heading, each soft or hard line break contributes a space to the visible title. Use that title in selectors. Generate the link anchor from the title using the usual slug rules.
  - `VfsPath.parse_read` accepts slash-separated absolute paths (such as `/home/me/notes.md` or `C:/notes/guide.md`) and leading `../` components for query roots, generated inputs and copy sources. `VfsPath.parse` keeps mutation targets workspace-relative, including both ends of a move. Reject empty interior components, `.`, interior `..`, malformed escapes, zero occurrences and trailing separators on virtual entries. Each ordinary physical segment decodes to one filename without slashes or backslashes.
  - Address headings by level markers, one space and parsed title. Follow the actual ancestor chain across skipped levels and preserve the original ATX or Setext spelling separately. Number siblings of the same title and level from one. Physical segments reject occurrence indexes. Resolve `before` as a single sibling segment, including a one-based selector such as `## Setup[2]`. Operation sources, destinations and MCP patch targets accept a leading `./`. A root spelling of `.` or `./` still has to be valid for the operation.
  - Untitled headings remain in the Markdown tree and count toward slug numbering. They have no path, so address listings and suggestions omit their branches. Unrelated named sections remain editable. If an edit needs an address inside an untitled branch for replay or placement evidence, reject it with `CONSTRAINT`.
  - Heading segments and the document leaves `@frontmatter.yaml`, `@frontmatter.toml` and `@references` are virtual. Physical entries have no virtual segment.
  - `VfsEntryKind.for_file(path)` classifies regular files by the current case-insensitive `.md` suffix. Directories keep their observed kind.
  - Match each physical component exactly. A missing query root or update target raises `MISSING`. Suggest an unambiguous case correction when available. Removing a missing path skips that step.
  - Reuse the exact `path` from [query](./query-and-preview.md#node-fields). For example, the unique heading `## Input/Output` under `# Guide` is `guide.md/# Guide/## Input\/Output`. In a JSON string the escaped slash becomes `Input\\/Output`. Only duplicate siblings receive occurrence suffixes in query results. Adding `[1]` to a unique heading can make lookup fail.
- `ParsedSource.from_body` disables frontmatter detection after extraction. Character offsets start at zero in the unmodified body. This immutable revision defines the preamble, heading parents, direct bodies, whole subtrees and closing definitions for both queries and editable trees. Slice text on demand and keep the last line even without a newline.

**Closing definitions.** Use the existing block tokens and their source ranges to find the final run of top-level `definition` blocks with only blank lines between them and after them. Leave embedded definitions, fenced examples, list and quote contents where written. The optional document child `@references` owns the run through EOF. Exclude it from every enclosing section and preamble. Preserve the source in raw document reads, link scans and serialization. Append sections before this child. Use the same boundaries in outline ranges, editing, verification and undo.

**Step boundaries.** Keep node identities stable through placement and link repair. Compare the rendered result with the input to this step, even when the result matches the original workspace text. Check the frontmatter boundary in the complete file. Reuse an existing full analysis only when its Markdown matches the resulting body exactly. Validate heading structure, list ownership and closing definitions before adopting the parsed tree for the next step. Only a structural edit can expose a suffix of the last body ahead of the existing closing definitions.

**Undo.** Record the former owner and newly exposed prefix in `ChangeSet.exposed_definitions`. Before verifying or reversing that step, check that the owner still ends the document and the prefix still matches. Return just that prefix to its body. Later changes to unrelated definitions survive. Parse a saved subtree with `Section.parse`. Its source already excludes document-level definitions, so the final body extends through the end of the supplied text. Literal insertions still use document parsing to detect a separate closing block.

Share definition checks for literal and generated inserts, copies, moves and document merges. Compare normalized labels and effective targets after resolving relative paths from each source. Skip equivalent incoming definitions and reject conflicts. Preserve unrelated spelling, order and titles. Rebase transferred links. A merge appends the donor body before the combined definitions. Explicit updates can change targets or labels. Warn when removing, moving or editing definitions leaves unresolved uses in a surviving document, including its preamble.

- Structural queries skip inline processing. Require full tokens for slugs, inline exclusions and editing. A structural parse must never supply invented slugs or list ownership.
- Lines with 7+ `#` characters parse as plain paragraph text.
- A requested [placement](#move-endpoints) or heading update outside H1-H6 fails with `ConflictError(Reason.CONSTRAINT)` naming the offending heading.
- `Frontmatter` parsing and mutations stay isolated at the document boundary:
  - `Frontmatter.extract(source)` splits leading YAML (`---`, closing `---` or `...`) or TOML (`+++`) once after any BOM before parsing Markdown with frontmatter detection disabled. Never detect frontmatter on body fragments, even when they start with thematic breaks.
  - `Frontmatter.with_interior()` enforces LF before the closing delimiter for nonempty interiors, preserves closing newline state, and validates delimiter closure only (no full YAML/TOML syntax rejection on `Insert`/`Update`).
  - `Frontmatter.data()` reads YAML 1.2 with safe `ruamel.yaml` and TOML with `tomllib`. It freezes nested mappings and sequences and returns `None` for invalid or non-mapping input.
  - `incoming.merge_into(receiver)` returns the merged block, incoming keys and overwritten keys in donor order under the [shallow merge rules](#move-endpoints). Reuse the parsed mappings for review and validation. Preserve comments, key spelling, order and whitespace outside changed values. Respect significant trailing lines in YAML block scalars and include all subtables of a replaced TOML key. Reparse the result and verify values and types at every depth.
  - Add the removed frontmatter line prefix back when reporting 1-based document line positions.
  - Frontmatter has no sibling position, so reject `before`. For insertion, supply the interior without delimiters. For transfers, follow [move endpoints](#move-endpoints). Relocating a document preserves its frontmatter verbatim. Extracting a section creates no frontmatter.
- Resolve the update target once. Traverse `Document.fragments()` or `Section.fragments()` in source order and keep the current owner through matching and splicing. Convert to paths for diagnostics and replay evidence. Verification counts the same matches without building replacement edits.
  - `BODY` selects the document preamble or the section's direct body. `PROSE` skips headings and protected spans. A document-wide `ALL` match may span fragments.
  - For a prose replacement, bind all matches to the same input revision. Apply independent fragment edits together and record protection spans from the input and final revisions. Retry checks all matches against the same live revision. Undo checks the owned matches before reversing them together, preserving unrelated text. Keep sequential changes to the same fragment, link repairs and separate operations in their original order.
- Preamble and section bodies are immutable LF-normalized strings. Preserve final newline distinctions. Use the same ordered fragment offsets for placement, prose protection and link binding.
- Ignore insignificant trailing prose spaces only for matching and duplicate detection. Preserve two-space hard breaks, tabs, indentation, code, literal data and unrelated bytes. Check whether an edit is already satisfied before adjusting separators.
- Reject insertion or transfer after an unclosed top-level code fence with `ConflictError(Reason.CONSTRAINT)` naming the opening line. A heading swallowed by code, HTML or a blockquote fails structural validation.
- Resolve `before` to a direct child before detaching anything. Adjust the insertion index for a move within one parent, then call `Sections.insert(index, section)`. Implicit append at EOF infers the enclosing parent from the last shallower heading. Reject `before` on physical relocations and new files.
- `VfsDraft` owns the mutable `Document` and `Section` tree. Only domain operations mutate it. Two revisions can have identical text and different section objects, for example after removal and reinsertion. Bind source spans to the current owners on each traversal.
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
FragmentSource = NewType("FragmentSource", str)
type ProseExclusions = dict[tuple[Owner, Fragment], tuple[Span, ...]]


@dataclass(frozen=True, slots=True, kw_only=True)
class Edit:
    """Half-open character range and replacement text in one source string."""

    start: CharOffset
    end: CharOffset
    text: str


type Edits = tuple[Edit, ...]


class TextSplice(NamedTuple):
    """Apply one batch to a live fragment during a step."""

    owner: Owner
    fragment: Fragment
    edits: Edits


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
- `TextSlice` is a temporary view of one occurrence for matching. Its value must equal `source[start:end]` within the fragment. Persist the original fragment and ordered edits once per splice.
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
    REFERENCES = "references"
    FILE = "file"

    @property
    def is_physical(self) -> bool:
        """Directories, documents and opaque files have physical workspace entries."""
        ...

    @classmethod
    def for_file(cls, path: VfsPath) -> VfsEntryKind: ...


@dataclass(frozen=True, slots=True)
class VfsEntry:
    """Report a virtual path, its kind, and physical byte size without retaining live draft nodes."""

    path: VfsPath
    kind: VfsEntryKind
    size: int | None = None  # Byte size on DOCUMENT/FILE; None otherwise

    def with_staged_size(self, raw: bytes | None) -> VfsEntry:
        """Use the staged byte count when available, including zero for an empty file."""
        ...


type LinkPolicy = Literal["read", "skip", "reject"]


@dataclass(frozen=True, slots=True, kw_only=True)
class ListingOptions:
    """Keep visibility rules and diagnostics local to a single traversal."""

    include_ignored: bool = False
    links: LinkPolicy = "read"
    opt_in: VfsPath | None = None
    include_ignored_glob: str | None = None
    exclude_globs: tuple[str, ...] = ()
    on_skipped: Callable[[VfsPath, str], None] | None = None
    on_excluded: Callable[[VfsPath], None] | None = None
    shadowed: Callable[[VfsPath], bool] | None = None

    def for_base(
        self,
        staged: Container[VfsPath],
        removed: Container[VfsPath],
        *,
        origin_of: Callable[[VfsPath], VfsPath | None] | None = None,
    ) -> ListingOptions:
        """Hide shadowed live entries before probing them. Keep staged entries eligible."""
        ...


class VirtualWorkspace(Protocol):
    """Read-only physical-entry seam (DIRECTORY/DOCUMENT/FILE only; zero Markdown parsing)."""

    def resolve(
        self,
        path: VfsPath,
        *,
        on_skipped: Callable[[VfsPath, str], None] | None = None,
    ) -> VfsEntry | None: ...
    def list_children(
        self, path: VfsPath, options: ListingOptions = ...
    ) -> tuple[VfsEntry, ...]: ...
    def is_ignored(self, path: VfsPath) -> bool: ...
    def read_text(self, path: VfsPath) -> str: ...
    def read_bytes(self, path: VfsPath) -> bytes: ...
    def relative_input(self, path: VfsPath) -> VfsPath | None:
        """Return a lexical read path relative to the workspace, or None across drives."""
        ...


class EditWorkspace(VirtualWorkspace, Protocol):
    """Staging predicate seam extending VirtualWorkspace for mutation checks."""

    @property
    def case_insensitive(self) -> bool: ...
    def for_projection(self, view: VirtualWorkspace) -> EditWorkspace: ...
    def is_read_only_input(self, path: VfsPath) -> bool: ...
    def is_ignored(
        self,
        path: VfsPath,
        *,
        is_dir: bool | None = None,
        opt_in: VfsPath | None = None,
    ) -> bool: ...
    def encode_text(self, text: str, *, format_source: VfsPath | None) -> bytes: ...
    def is_same_entry(self, first: VfsPath, second: VfsPath) -> bool: ...
    def occupied_entry(self, path: VfsPath) -> VfsEntry | None: ...
    def path_key(self, path: VfsPath) -> tuple[str, ...]: ...


class VfsDraft:
    """One mutable workspace for an ordered edit. All mutations use virtual addresses."""

    namespace: VirtualOverlay
    view: DraftWorkspace
    step: StepChanges

    def __init__(self, workspace: EditWorkspace) -> None: ...
    def begin_step(self, *, include_ignored_glob: str | None) -> None: ...
    def resolve_physical(self, path: VfsPath) -> VfsEntry | None: ...
    def resolve(
        self, path: VfsPath, *, require_heading: bool = False
    ) -> VfsEntry | None: ...
    def read_text(self, path: VfsPath) -> str: ...
    def bind_owner(self, path: VfsPath) -> BoundOwner: ...
    def restore_definition_owners(self, effects: ChangeSet) -> None: ...
    def changes(self) -> ChangeSet: ...  # Effects of the current step
    def unchanged_origins(self, indexed: set[VfsPath]) -> dict[VfsPath, VfsPath]: ...
    def outputs(self) -> DraftOutputs: ...


def stage(draft: VfsDraft, step: Step) -> ChangeSet: ...
```

`FileSystem.workspace` provides live reads through `Workspace`. `DraftWorkspace` and `ProjectedWorkspace` expose the same `VirtualWorkspace` contract for edits in progress and saved previews.

- `resolve` and `list_children` operate strictly on physical workspace entries (`DIRECTORY`, `DOCUMENT`, `FILE`) with zero Markdown parsing, heading resolution, or frontmatter awareness.
- `list_children` omits `.git` at every depth before converting a child to a virtual path or calling scan callbacks. For other entries it applies `.gitignore` (when `not include_ignored`), any explicit non-blank `include_ignored_glob`, and any `exclude_globs`:
  - Matched ignored candidates from `include_ignored_glob` must still satisfy discovery scope, and live membership is rechecked before apply.
  - Passing `include_ignored=True` exposes all safe non-excluded entries for occupancy/relocation checks or read-only `--no-ignore` queries. Never treat an ignored destination as vacant.
  - An explicitly named non-empty `.gitignore`d `root` on read-only `query` and folder-merge source directories is auto-opted in (still honoring deeper `.gitignore` rules inside that directory and always excluding `.git/`); `root=""` and tracked directories keep full `.gitignore` enforcement. Pass the root only to that traversal, including projected reads. Checking one path must never change a later scan. An excluded directory copy fails with a `.gitignore` diagnostic naming `include_ignored_glob`.
- Discover only the exact filename `.gitignore` in both live and projected directories. Apply its rules and `exclude_globs` before following links. Excluded entries go to `on_excluded`. They never cause an incomplete scan.
- Query and copy read regular files and directories through symlinks and junctions, including external targets during scans. Preserve the requested path and treat hard links as ordinary files. Stop cycles along the current traversal branch. Report unreadable links and cycles in audit diagnostics. A copy must never silently omit a required source.
- Only workspace entries can be changed. Reject mutation through a symlink or junction with `SYMLINK_UNSUPPORTED`. Keep external and linked inputs out of the set of writable backlink owners. Recheck copy inputs on replay. Undo affects the independent copy.
- Scope `IgnoreCache` to one scan. Reuse `igittigitt.IgnoreParser` for the same inherited rules, folding case on Windows. Load ancestors first and each directory's rules before descending so deeper negations take effect. Reject unreadable or invalid UTF-8 ignore files and incomplete trailing escapes in non-comment rules with `StorageError(IO_ERROR)`. Treating the rules as empty could expose excluded files.
- `include_ignored_glob` and `exclude_globs` share one glob dialect: workspace-relative POSIX `/` separators supporting `*`, `**`, `?`, and `[seq]`, case-folded on Windows matching `.gitignore` (`igittigitt`). Blank, leading `/`, drive-prefixed, backslash-separator, `..`-escaping, or malformed patterns raise `InputError(InputErrorCode.INVALID_GLOB)`.
- `read_text` decodes document UTF-8 LF text; `read_bytes` reads raw file bytes within `MAX_FILE_BYTES`. Both raise `StorageError(IO_ERROR)` on missing, unreadable, or directory paths, and `StorageError(FILE_TOO_LARGE)` above `MAX_FILE_BYTES`. `read_text` also raises `StorageError(DECODE_ERROR)` on invalid UTF-8.
- `resolve` checks exact spelling. When a parent permits traversal but denies listing, a read may use the known name accepted by the filesystem. Writes still require verified spelling. `occupied_entry` returns the actual entry reached by the filesystem, including its original spelling. A case-folded string match alone cannot prove occupancy. Reuse directory names within a read pass and check live names again at publication. The `case_insensitive` flag controls glob matching and listing order.
- For names that do not exist yet, use the parent directory's case behavior and a common lowercase comparison for each component. Keep distinct spellings such as `Straße.md` and `STRASSE.md` separate. This estimate guides planning only. On disk, verify the actual spelling and identity and create new entries exclusively.
- `is_same_entry` compares physical identities. Collapse consecutive renames of the same entry. Reject overlapping physical moves, including relocating a directory and independently relocating one of its members. Updates and removals inside the moved directory still apply. Verify subtree membership before publication in either direction. Upper layers never inspect physical paths or file identities.
- Each query root supplies its own immutable `ListingOptions`. Draft and preview listings omit removed or replaced physical children before filtering or reporting diagnostics. Only the projected entry can count as scanned, skipped or excluded. A renamed file takes its kind from the destination suffix. Directories remain directories regardless of their name. Read nested `.gitignore` files from the projection and apply rules to the destination path and kind. Preserve live workspace order.

- An explicit ignored folder opts in at its current address, including after a change of depth. Its own ignore file still filters children. Traverse an excluded parent when the include glob can reach a matching descendant. Yield the parent only when it also qualifies.
- Use surviving relocation destinations for implicit directories. A path used only between two moves disappears from later lookups and listings. Keep the ordered moves for original-address lookup, replay and undo.
- A new file or directory can reuse a removed name. Retain the removal behind that replacement. If the replacement moves away, publish the original deletion and the new contents at their final path. Never rename the old physical entry on behalf of its replacement.

#### Draft ownership

- Select writable link owners before each move, including an inverse move. Keep that selection through repair even when the destination is ignored. Undo also checks every recorded repair. If a previously excluded link is now visible and would need an unreviewed rewrite, refuse undo. Include the source in the original review to cover such links.
- Discover backlinks for subsequent steps using the staged names, file kinds and nested ignore files visible to a query at that step. Keep original paths for reading bytes, verifying identity and undo. Respect explicit operands and each step's own ignore opt-in.
- Bind the document and selected owner together for matching. Resolve again after mutation when checking resulting counts or anchors. The draft restores text operands and resets step-local state together on a retry. Preserve earlier steps. Bind a new physical root with its creation evidence, then capture its members after repairs. Complete deferred donor evidence through the step journal.

- `VfsDraft` owns its read view, `DraftWorkspace`. Visibility checks require only paths and kinds. Compute staged byte sizes when producing query entries. `VirtualOverlay` tracks which files and directories exist after creation, removal, restoration and relocation. `VfsDraft` owns document trees, raw bytes, file formats and receivers created in the current step. Removing an entry preserves its step input for verification. The engine builds a storage-neutral [`BatchSpec`](#physical-storage-and-guarded-publication) from the draft and `ChangeSet`.
- Each operation or retry starts with fresh `StepChanges`. It owns the ordered changes, splices, moves, warnings and replacement count. A pending placement reserves its position in that order. Capture its original gap before insertion and its final content, address and neighbors once after link repair. Only the resulting immutable changes survive the step.
- Each immutable `DraftFile` pairs staged text or exact bytes with its format source. A shallow snapshot keeps step inputs available after removal. Keep parsed documents separate so opening a document for link checks creates no write. Retain newly created empty files. Compilation compares final and original bytes to omit net-zero writes.

- Use the draft view to list and walk directories. Use query traversal for Markdown children. Bind a selected section with its parent and document for the current revision. Capture placement and restoration gaps from the affected documents and refresh addresses after detaching a section.
- A copy owns an independent tree. Bind links in the donor and map original owners to their clones without rendering and reparsing the document. Exclude read-only inputs from repair targets even when a later step reuses cached documents. For a physical copy, record the created paths after repairs and verify ownership before undo. The copy needs no second copy of the output bytes in history. For external donors, keep links between copied files within the copy and rebase remaining relative links from the new location.
- `GapEvidence.capture` and `PlacedSection.capture` read neighbors from the same address map. Reuse the receiving document and parent while inserting donor content. Rebuild the map when section ownership, titles or numbering change.
- `VfsDraft.resolve` looks up edit operands, including headings and blocks inside documents. It returns `None` for an absent leaf when allowed. A missing intermediate heading or an address inside an opaque file raises `ConflictError(Reason.MISSING)`.
- `VfsDraft.read_text` reads a document, rendered section subtree, frontmatter interior or closing definitions. It refuses directories and opaque files.

Single-pass caching assumes no concurrent external mutations during one `prepare`, `apply`, `undo` or `query` pass. Invalidate affected cached entries between steps:

- Reuse the selected documents while membership and visibility are unchanged. Skip anchor verification when no anchor changed. Reuse filesystem observations, directory listings, ignore rules, file reads and parsed documents within the pass. Text equality permits reuse of syntax and decoded metadata. Address maps, anchor owners and resolved targets depend on the current tree and workspace.
- Discard all caches when the pass returns. `FileSystem.publish`'s live pre-replace time-of-check to time-of-use (TOCTOU) checks guard visible writes (see [performance guardrails and hotspot catches](./architecture.md#performance-guardrails-and-hotspot-catches)).

### Reference resolution

Reuse full CommonMark tokens for the same source revision. Enable MarkdownIt's `store_labels` and `inline_definitions` options. Match normalized use labels to definition IDs, accounting for first-definition precedence. Check section moves and copies against definitions travelling with them. Use the same evidence for links and images left behind. Avoid reparsing isolated sections to infer uses from counts.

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
    signature: str  # Source spelling of the whole link or definition
    label: str

    def shifted(self, delta: int) -> Link: ...
    def after_edits(self, edits: Edits) -> Link | None: ...
    def after_splices(self, splices: Sequence[Edits]) -> Link | None: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class Occurrence:
    """Parsed supported link with its owning node, fragment, and document path."""

    owner: Owner
    fragment: Fragment
    document: VfsPath
    link: Link
    resolved_posix: str
    target: VfsPath | None = None

    @property
    def key(self) -> tuple[Owner, Fragment, CharOffset]: ...
    def destination(
        self, origin: VfsPath, target: VfsPath | None, fragment: str
    ) -> str: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class LinkRepairs:
    """Keep edits, warnings and verification evidence together for one proposal."""

    edits: tuple[TextSplice, ...] = ()
    warnings: tuple[str, ...] = ()
    expected: tuple[_Expected, ...] = ()  # Internal post-edit link expectations

    def verify(self, documents: ReferenceDocuments) -> None: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class RepairPlan:
    """Parameter object grouping transfer state needed for link safety checks and repairs."""

    documents: ReferenceDocuments
    path_mapping: Mapping[VfsPath, VfsPath] = field(default_factory=frozendict)
    splices: Sequence[TextSplice] = ()
    clone_sources: Mapping[Owner, Owner] = field(default_factory=frozendict)
    copy_mappings: Mapping[Owner, Mapping[VfsPath, VfsPath]] = field(
        default_factory=frozendict
    )
    merged: Mapping[VfsPath, MergedDocument] = field(default_factory=frozendict)
    appends: Mapping[tuple[VfsPath, Fragment], AppendedFragment] = field(
        default_factory=frozendict
    )
    retired_sections: tuple[Section, ...] = ()
    inverse: bool = False


type PhysicalLookup = Callable[[VfsPath], VfsEntry | None]


class ReferenceIndex:
    """Bind incoming links once per pass and propose safe repairs from final addresses."""

    def __init__(
        self, lookup: PhysicalLookup, documents: ReferenceDocuments
    ) -> None: ...
    def explicit(
        self,
        documents: ReferenceDocuments,
        owner: Owner,
        old: VfsPath,
        new: VfsPath,
        *,
        target_is_references: bool = False,
    ) -> tuple[TextSplice, ...]: ...
    def evaluate(
        self, lookup: PhysicalLookup, plan: RepairPlan, *, repair_links: bool
    ) -> LinkRepairs: ...
    def prior_links(
        self, moves: tuple[Relocation, ...]
    ) -> tuple[tuple[VfsPath, Fragment, str], ...]: ...
    def check_relocation_undo(
        self,
        lookup: PhysicalLookup,
        plan: RepairPlan,
        prior_links: tuple[tuple[VfsPath, Fragment, str], ...],
    ) -> tuple[str, ...]: ...


def verify_anchor_slugs(
    documents: ReferenceDocuments, targets: Iterable[AnchorTarget]
) -> None: ...
```

Key reference rules:

`Link` values on `Document`/`Section` stay purely syntactic, and VFS link resolution runs lazily only when required:

| Case | Reference resolution behavior |
| - | - |
| A query evaluates `.backlinks`, `.audit` or `.resolved_links`, including via a computed key or whole-object export | Resolve VFS links. Open target documents for slugs only on non-empty `#fragment` targets of `DOCUMENT` entries. |
| Section moves, extractions, merges, removals and heading updates | Binds `ReferenceIndex` for safety checks even if repairs are off |
| Physical relocation with `repair_links=True` | Binds `ReferenceIndex` for inbound links and rebasing |
| Literal `Insert` | Compare existing slugs in the receiver. If a slug shifts, restore the pre-step text and retry with backlink discovery. |
| `copy` | Discover backlinks before copying into an existing document or section. Such a transfer can merge several owners. For a vacant receiver, resolve the operands and their fragment targets without scanning unrelated documents. |
| `Update(FILE_LINK)` | Uses lexical matching via `explicit()` (`update(scope="file_link")` has no `repair_links` flag and always rewrites matched destinations) |
| Pure `BODY`/`PROSE`/`@frontmatter.*`, `Update(ALL)`, document/section-body `patch`, non-shifting literal `Insert`, `repair_links=False` pure relocation | Skips `ReferenceIndex` binding and VFS `resolve()` checks entirely; emits no unrelated pre-existing broken-link warnings |

Additional reference rules:

- `Fragment.DOCUMENT` preserves `heading_key`s, so `Update(ALL)` and document `patch` skip workspace-wide backlink scans; `PROSE` performs syntactic link scanning only for exclusion spans.
- Reuse `ParsedSource` and a lazy `LinkScan` per immutable source. Bound inline labels, backticks, destinations and titles to the same Markdown block. A multiline label can continue within a paragraph but cannot cross a heading or fence. Keep offsets relative to the original source.
- Bind reference uses inside image descriptions, including nested images. Explicit file-link edits reuse the step's bindings and target only selected writable owners. Recheck repaired text against the resulting workspace.
- Split destinations into paths, queries and fragments only on demand. Only the workspace can resolve targets. Query and backlink discovery skip link parsing unless the text contains `]:` or `](` followed by a later `)`. Prose still protects code in link-free text and titles across quoted continuation lines.
- `ReferenceIndex.evaluate()` checks target existence through the staged physical lookup on removals, section moves, merges, heading renames, anchor-shifting inserts and extraction undo even when `repair_links=False`.
  - Emits dangling-link warnings on deleted sections, documents, directories, or removed extraction receivers.
  - Rejects silent target switches when deleting one of identical sibling headings would retarget an inbound link to a remaining sibling (`ConflictError(Reason.AMBIGUOUS)`).
- Both safety checks and repairs warn when a section using reference-style links moves or is copied into another document. The definition may remain in the source. See [the split in S02](./architecture-scenarios.md#s02-split-mutually-linked-sections).
- On a document merge, bind links to the donor file itself to the receiving document, or to the explicit destination section. Map links to donor headings by their actual final slugs. After repairs, verify shared definitions for both copies and moves. For moves, collect final heading addresses and slugs once across all consumed donors. Keep each donor's evidence in original heading order, including an empty sequence for a heading-free donor. During undo reverse only the reviewed repairs. A pre-existing link to the receiver must keep its target. A copy keeps inbound links pointing to the original.
- Ordinary links and shared definitions preserve fragment spelling when the decoded slug still matches. When a slug changes, percent-encode its replacement if the original fragment used percent encoding. A link without a fragment gains one when its donor root moves into a section.
- With `repair_links=True`, evaluation also proposes repairs.
  - Plan edits for originals, copies and appended fragments together against the same staged text. Apply those edits once, then call `LinkRepairs.verify()` on that proposal. A later evaluation cannot replace its evidence.
  - Computes canonical relative destinations from final addresses, including rebasing missing local links inside moved, copied, or relocated content with warnings while leaving remote URLs and raw HTML tags untouched.
  - Supports titled inline links and angle-bracket destinations via `markdown-it-py`'s `parseLinkDestination`/`parseLinkTitle`, wrapping rebased paths containing spaces or parentheses in `<...>`.
  - Verifies heading-title link edits do not change heading slugs (`verify_anchor_slugs`).
- Reject encoded separators before URL decoding. Check the decoded relative path before and after normalization. A parent segment can reach a sibling directory. If the normalized path still escapes the workspace, keep its spelling and report `LinkStatus.EXTERNAL` with `resolved=None` without opening it.
- **Relocation undo.** Restore the exact destination tokens that the move changed, including redundant `./` prefixes, queries and fragments. Retry, undo and reapplication accept label-only edits when the owner address is unchanged and the destination identifies one link in that fragment. Changing a label in a heading can rename its section and invalidate that address. Refuse missing, replaced or ambiguous repairs. Never substitute a link in another section.
- **Previously dangling links.** Record links that already pointed into the vacant destination, keyed by their original owner, fragment and link syntax, including repeats. On reversal, compare the remaining links against these original addresses. A matching link can become dangling again without being rewritten. See [S08](./architecture-scenarios.md#s08-relocate-a-directory-with-assets-and-reject-unreviewed-late-links).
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

    @classmethod
    def parse(cls, path: str, *, before: str | None = None) -> VfsDestination: ...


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


@dataclass(frozen=True, slots=True, kw_only=True)
class Insert:
    """Insert new Markdown/frontmatter content or uniformly copy any addressed VfsPath node."""

    content: str | VfsPath | QuerySource  # Only before staging can this be a query.
    destination: VfsDestination


@dataclass(frozen=True, slots=True, kw_only=True)
class Remove:
    """Remove a section, frontmatter, closing definitions, document, opaque file or directory."""

    target: VfsPath


class UpdateScope(StrEnum):
    """Limit which parts of the selected Markdown an update may change."""

    ALL = "all"
    PROSE = "prose"
    BODY = "body"
    HEADING = "heading"
    FILE_LINK = "file_link"


@dataclass(frozen=True, slots=True, kw_only=True)
class UpdateContext:
    """Constrain a single edit occurrence or insertion gap."""

    before: str = ""
    after: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class Update:
    """Replace eligible matches (or whole fragment when old is None) with optional context."""

    target: VfsPath
    scope: UpdateScope
    old: str | None = None
    new: str | QuerySource = ""
    context: UpdateContext | None = None


@dataclass(frozen=True, slots=True)
class PatchHunk:
    """One line-oriented V4A patch hunk with optional anchors and EOF pin."""

    old: str
    new: str
    anchors: tuple[str, ...] = ()
    eof: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class Patch:
    """Atomic sequence of V4A patch hunks sharing one target."""

    target: VfsPath
    hunks: tuple[PatchHunk, ...]


type Operation = Move | Insert | Remove | Update | Patch


@dataclass(frozen=True, slots=True, kw_only=True)
class QuerySource:
    root: VfsPath
    select: str


@dataclass(frozen=True, slots=True, kw_only=True)
class Step:
    """Pair one operation with its step options."""

    operation: Operation
    include_ignored_glob: str | None = None
    repair_links: bool = True

    @property
    def query_source(self) -> QuerySource | None: ...
    def with_generated_text(self, text: str) -> Step: ...


class MoveKind(StrEnum):
    """Distinguish reviewed move semantics that must never be reinterpreted on apply."""

    RELOCATE = "relocate"
    MOVE_SECTION = "move_section"
    EXTRACT_SECTION = "extract_section"
    MERGE_DOCUMENT = "merge_document"
    MERGE_DIRECTORY = "merge_directory"
    MOVE_FRONTMATTER = "move_frontmatter"
    MOVE_REFERENCES = "move_references"

    @classmethod
    def for_endpoints(
        cls, source: VfsEntry, destination: ResolvedDestination
    ) -> MoveKind: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class ResolvedMove:
    """Pin the reviewed move kind, destination, and ordered directory donors at preview."""

    kind: MoveKind
    source: VfsPath
    destination: VfsDestination
    donors: tuple[VfsPath, ...] = ()

    def destination_paths(self) -> list[VfsPath]: ...
```

### Move endpoints

`mdrefit prepare move a.md --to b.md` and `mdrefit prepare move a.md b.md` mean the same thing. If `b.md` is absent, rename `a.md`. If it exists as a document, append the body of `a.md` after the existing body of `b.md` and merge their frontmatter at the top. Warn once per transfer that appends. Name the source and destination and state whether applying removes the source (move) or keeps it (copy). Pin this classification at review so a newly occupied destination can never turn a rename into a merge.

| Source | Destination | Result |
| - | - | - |
| Document, opaque file, or directory | Directory or vacant physical name | Relocate/copy under original basename or target path (rejecting opaque-binary -> `.md` copies) |
| Section | Existing document or section | Transfer, reorder, or copy the subtree at the requested position |
| Section | Directory or vacant Markdown filename | Extract/copy the subtree into a new document (`<dir>/<slug>.md` for an existing directory) |
| Document | Another document or its section | Merge (or merge-copy) the source into the receiver (`move` removes the donor in the same batch) |
| Directory | Document or section | Merge the direct Markdown files in filename order, keeping the originals on copy |
| Frontmatter | Matching-format leaf in an existing document | Adopt the block if absent or merge its keys. Move removes the source block. Copy keeps it. |
| Closing references (`@references`) | Existing document or `@references` leaf | Append closing definitions without retargeting labels (skipping identical targets, rejecting conflicts). Move removes the source block; copy keeps it. |

Rules:

- Move and copy share endpoint classification and dispatch. Resolve each step against the current draft. After validating the endpoints and placement, [skip](#logical-changesets-and-immutable-transactions) a transfer of an existing file to its exact path. Also skip a section move that preserves its current slot. A missing source still raises `ConflictError(Reason.MISSING)`.
- Transfer handling supplies a `RepairPlan` with the affected documents and source mappings. Trim donor tails before repair. Physical transfers account for captured bytes and record created Markdown from the repaired result so undo verifies exactly what was published. Keep forward separator creation and verification with placement. The merger supplies the mappings used for repairs.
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
  - Verify the rendered tree, including the previous and next siblings. Reject an impossible placement, a shift outside H1-H6 or a structural edit to a list-owned heading with `CONSTRAINT`. Set heading levels before choosing spelling. Preserve Setext between H1 and H2 and use ATX for H3-H6.
  - Cross-document section transfers and merges use the receiver's [heading style](./jq.yaml) before insertion. Convert incoming H1/H2 only for an unambiguous preference and only when meaning survives. Preserve original spelling for a mixed or absent preference, same-document moves and explicit Markdown input. Leave existing neighbors unchanged. Show conversions in the preview and restore original spelling on undo.
  - A [heading update](#update-scope) explicitly changes the selected heading. It must preserve the hierarchy.
- Merge receivers, drift, and donor frontmatter:
  - `DocumentMerger` selects and validates the full donor list before appending content. Record the ordered donor paths for a folder, even when it contains one eligible file. An individual document already has an explicit source path. A supplied clone map, even an empty one, means copy. A move consumes the original documents.
  - Keep closing definitions separate from the last paragraph, including when a later donor contributes only prose. Preserve a blank line at that boundary so Markdown still recognizes the definitions.
  - Pin the document end for a file append, including empty and multi-root documents. Resolve a `before` sibling once for the whole folder so a matching donor heading cannot replace it. Verify the parent, insertion gap and required shifts before replay.
  - Folder merges expand direct eligible Markdown files (case-insensitive `.md` suffix) in ascending filename order, leaving the folder, subdirectories, ignored files, and assets in place (rejecting an empty folder or a receiver inside the source folder). Bind these same donors before indexing links so relative links resolve from the donor and are rewritten for the receiver. An explicitly named `.gitignore`d source directory auto-opts in its direct Markdown files while still honoring deeper `.gitignore` rules inside it and always excluding `.git/`; non-ignored source folders still exclude `.gitignore`d files unless `include_ignored_glob` matches.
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
    S -->|Closing references| DR{"Resolved destination"}
    DR -->|Exact self-address| N
    DR -->|Document or references| MR["MOVE_REFERENCES"]
    DR -->|Other| X
    D4 -->|Exact self-address| N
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
    MR --> F
    F --> B["Compile guarded candidate"]
```

### Update scope

`VfsPath` selects where to edit. Each update takes one `UpdateScope`. To rename a heading and replace its old name in prose, use two steps in one review. Select the renamed heading by its new path in the second step.

| `UpdateScope` | Region | Eligible content |
| - | - | - |
| `ALL` | Document, section subtree, `@frontmatter.*` or `@references` | Includes code and can span headings. Preserve heading keys and list placement. Use `HEADING` for renames. Only an explicit metadata path selects raw metadata interior. An explicit `@references` path selects only the closing definitions. |
| `BODY` | Document, section, `@frontmatter.*` or `@references` | Direct text after frontmatter (`Fragment.PREAMBLE` on `Document`) or heading (`Fragment.BODY` on `Section`) before the first child section or end of record. `@frontmatter.*` selects the raw metadata interior. `@references` selects the closing definitions. |
| `HEADING` | Selected section's heading | Title text or H1-H6 level (`parent_level < new_level < min_child_level`). Omit `old` for a plain title in the current style or an explicit ATX/Setext heading (e.g. `"### Setup"`); pass `old` for substring replacement (e.g. `old="Installation"`, `new="Setup"`). |
| `PROSE` | Selected document or section subtree | Body text including visible link labels. Exclude headings, frontmatter, code, link destinations, titles and complete reference definitions, even those with empty destinations. |
| `FILE_LINK` | Document, section subtree or `@references` | Rewrite the path of a matching local destination. Preserve its query string, fragment and link title. An explicit `@references` path limits rewrites to closing definitions. |

Omitting `old` replaces an entire fragment. For `ALL` this requires a document or an explicit frontmatter or references path. For a section, use `BODY` to replace its direct text or `HEADING` to replace the heading. `PROSE` and `FILE_LINK` always require `old`.

Each path uses the same scope, `old`, `new` and match options against the draft left by the preceding step. With context or `unique=True`, require exactly one match at that path. For replacements that change text, warn if `new` already appears in scope. Its presence alone does not block apply.

Scoped and contextual updates must still match the whole reviewed set on apply or reapplication. Partial satisfaction raises `FILE_CHANGED`. [S11](./architecture-scenarios.md#s11-independently-preview-and-undo-changes-in-one-paragraph) shows how changes to distinct terms in one paragraph remain independent.

### Update examples and V4A translation

`UpdateContext` selects one exact occurrence or gap within eligible content. `None` replaces all eligible matches; empty `UpdateContext()` requires exactly one match.

`Patch` and `PatchHunk` are produced by `parse_v4a`. A bare `@@` starts a hunk without an anchor; named headers give ordered exact lines in the selected body. Each hunk enforces nonempty complete LF-terminated lines and advances the patch cursor independently of `UpdateContext`.

```diff
@@ Windows
@@ PowerShell
-install old
+install new
*** End of File
```

`parse_v4a` parses the line-oriented V4A patch syntax (adapted from OpenAI Agents SDK `apply_diff.py`) into an atomic `Patch` of ordered `PatchHunk` entries:

- **Hunk grammar:** Optional `@@` (unanchored) or `@@ <anchor>` header lines (one or more consecutive anchor headers before a hunk; subsequent hunks require a header), followed by lines prefixed with `" "` (context; an empty line counts as blank context), `"-"` (remove), or `"+"` (add), and an optional trailing `*** End of File`.
- **Normalization and syntax errors:** Normalizes `\r\n` to `\n` and never falls back to whitespace-insensitive matching. Raises `InputError(INVALID_OPERATION)` on empty patches, lone `\r`, git headers (`---`/`+++`), outer envelopes (`*** Begin Patch` / `*** Update File:`), empty hunks, hunks after `*** End of File`, and unsupported directives.
- **Target scope.** A document patch covers its Markdown after frontmatter (`Fragment.DOCUMENT`). A section patch covers its direct body (`Fragment.BODY`). An explicit `@references` patch covers the closing definitions (`Fragment.REFERENCES`).
- **Replay.** Revalidate every direct hunk against its reviewed anchor or line context. For a document patch, check ownership across the entire matched block, including context lines. For example, changing a code fence can turn a literal `# Other` into a heading halfway through a hunk. Reject the entire edit before writing if placement is ambiguous or has changed. Unrelated text outside the reviewed context may change.
- **Anchor and cursor matching:** In the example above, `parse_v4a` records `PatchHunk(..., anchors=("Windows", "PowerShell"), eof=True)`. Locate anchor lines in order from the previous hunk's cursor (never replacing anchors), require the exact old block after them and at the end of the target fragment when `eof=True`, or require a unique match in the remaining search region otherwise.
- **Pure insertions and conflicts:** For an insertion without old lines, an anchor marks the gap immediately after it and EOF marks the final gap. Hunk-not-found or ambiguous placement raises `ConflictError`.

| Old | New | `UpdateContext` | Result |
| - | - | - | - |
| `pip` | `uv` | `UpdateContext(before="Install using ", after=".")` | Change only the unique matching instruction |
| `""` | `"recommended "` | `UpdateContext(before="Install the ", after="package.")` | Insert at the gap in `Install the package.` |
| `"recommended "` | `""` | Same neighbors | Delete the word and its space; keep the gap for undo |
| `pip` | `uv` | `UpdateContext()` | Reject two eligible occurrences |
| `pip` | `uv` | `None` | Replace both occurrences |

`FILE_LINK` parses `old` and `new` as escaped workspace-root virtual file addresses. It matches supported local destinations resolving to `old` and preserves relative spelling style where possible, leaving remote URLs and code examples untouched. Passing a non-`None` `Update.context` (`UpdateContext(before=..., after=...)` or `UpdateContext()`, supplied by CLI-only `CliUpdateOp` fields `before_context`, `after_context`, `unique=True`) or `old=""` raises `InputError(INVALID_OPERATION)`. Note that `Update.context` is CLI-only (MCP uses `Patch` for contextual line edits).

For literal replacements with `context=None`, zero matches at any path raise `ConflictError(Reason.MISSING)` during preparation and reject the entire edit. Even when `old` equals `new`, check the target, match and requested uniqueness first. Skip a validated identity substitution or an exact whole-fragment replacement that leaves the fragment unchanged.

```py
def parse_v4a(target: VfsPath, patch: str) -> Patch: ...
```

### Logical changesets and immutable transactions

Each step retains its own `ChangeSet` and fingerprint. The edit has one temporary `CommitCandidate` for publication. [Physical storage and guarded publication](#physical-storage-and-guarded-publication) defines `FileBatch`, `PhysicalEvidence` and `FileSystem`.

```py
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
    """Keep the original fragment and all edits made in one revision."""

    owner: VfsPath
    final_owner: VfsPath
    fragment: Fragment
    source: FragmentSource
    edits: Edits
    excluded: tuple[Span, ...] = ()
    final_excluded: tuple[Span, ...] = ()
    derived_kind: DerivedKind | None = None
    replay_mode: ReplayMode = ReplayMode.SCOPED  # EXACT for whole fragments, literal metadata edits, separators, link repairs and V4A hunks
    scope: UpdateScope | None = None
    context: UpdateContext | None = None
    retry_owner: VfsPath | None = None

    def before_slice(self, edit: Edit) -> TextSlice: ...
    def after_slices(
        self, *, retry: bool = False
    ) -> Iterator[tuple[Edit, TextSlice]]: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class FrontmatterChange:
    """Own only the top-level keys changed by one merge in this document."""

    document: VfsPath
    keys: tuple[str, ...]
    before: Frontmatter | None
    after: Frontmatter | None

    def inverse(self) -> FrontmatterChange: ...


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
    restore_gap: GapEvidence | None = (
        None  # Move source slot after detaching the subtree
    )
    final_donor: VfsPath | None = None  # Donor address after this step

    def inverse(self) -> SubtreeChange: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class Relocation:
    """Keep resolved virtual entry addresses for reversal before mapping to storage."""

    source: VfsPath
    destination: VfsPath

    def overlaps_subtree(self, other: Relocation) -> bool: ...
    def apply(self, path: VfsPath) -> VfsPath: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class RemovedFile:
    """Capture exact raw file bytes for reversible physical removal."""

    path: VfsPath
    raw: bytes


@dataclass(frozen=True, slots=True, kw_only=True)
class CreatedFile:
    """Verify a replayed creation without storing bytes that undo only deletes."""

    path: VfsPath
    digest: FileDigest


class PhysicalAction(StrEnum):
    """Explicitly remove or restore a physical file, document, or directory subtree."""

    REMOVE = "remove"
    RESTORE = "restore"

    def inverse(self) -> PhysicalAction: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class PhysicalChange:
    """Record reversible removal or restoration of a physical file, document, or directory subtree."""

    action: PhysicalAction
    path: VfsPath
    is_directory: bool
    files: tuple[RemovedFile | CreatedFile, ...] = ()
    directories: tuple[VfsPath, ...] = ()

    def inverse(self) -> PhysicalChange: ...
    def paths(self) -> Iterator[VfsPath]:
        """Yield the root once, then descendant directories and files for vacancy checks."""
        ...


@dataclass(frozen=True, slots=True, kw_only=True)
class ConsumedDocument:
    """Remove or restore one donor independently of the shape of the appended text."""

    action: PhysicalAction
    path: VfsPath
    text: str
    receiver: VfsPath
    merged_anchors: tuple[AnchorChange, ...] = ()

    def inverse(self) -> ConsumedDocument: ...


type Change = (
    TextChange
    | FrontmatterChange
    | SubtreeChange
    | ConsumedDocument
    | Relocation
    | PhysicalChange
)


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
    """Text images or binary sizes. Both absent on a side means no file."""

    path: VfsPath
    before: str | None = None
    after: str | None = None
    before_binary_bytes: int | None = None
    after_binary_bytes: int | None = None

    @staticmethod
    def decode_side(raw: bytes | None) -> tuple[str | None, int | None]: ...
    @property
    def is_creation(self) -> bool: ...
    @property
    def is_deletion(self) -> bool: ...
    @property
    def is_binary(self) -> bool: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class BatchPreview:
    """Virtual review input produced by FileBatch.to_preview()."""

    files: tuple[FilePreview, ...] = ()
    relocations: tuple[Relocation, ...] = ()
    directory_relocations: tuple[Relocation, ...] = ()
    created_directories: tuple[VfsPath, ...] = ()
    removed_directories: tuple[VfsPath, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class UndoScope:
    """Absence guards and owned directories for the entire inverse batch."""

    absent_paths: tuple[VfsPath, ...]
    cleanup_dirs: tuple[VfsPath, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class ChangeSet:
    """Immutable direct and derived effects of one step."""

    write_set: tuple[Change, ...]
    warnings: tuple[str, ...] = ()
    resolved_moves: tuple[ResolvedMove, ...] = ()
    target_counts: Mapping[VfsPath, int] = field(default_factory=frozendict)
    exposed_definitions: tuple[tuple[VfsPath, str], ...] = ()
    prior_links: tuple[tuple[VfsPath, Fragment, str], ...] = ()
    replacements: int | None = (
        None  # Total direct literal/contextual/scoped/patch substitutions (None for non-replacement operations)
    )
    anchor_changes: tuple[AnchorChange, ...] = ()

    @classmethod
    def summarize(cls, effects: tuple[ChangeSet, ...]) -> ChangeSet: ...
    def file_transfers(
        self, known: frozenset[VfsPath]
    ) -> Iterator[tuple[VfsPath, VfsPath]]: ...
    def restore_paths(self) -> tuple[VfsPath, ...]: ...
    def with_direct_replacements(self) -> ChangeSet: ...
    def undo_bytes(self) -> int: ...
    def text_changes(self) -> Iterator[TextChange]: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class CommitCandidate:
    """Pair logical effects with the storage layer's compiled publication batch."""

    effects: ChangeSet
    batch: FileBatch

    @property
    def has_writes(self) -> bool: ...
    def review(self, workspace: VirtualWorkspace) -> Review: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class ValidatedCommit:
    """Type-state token authorizing one publication of a revalidated PendingTransaction."""

    pending: PendingTransaction
    candidate: CommitCandidate
    stats: FileChangeStats
    diff_stats: str

    def commit(self, evidence: PhysicalEvidence) -> CommittedTransaction: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class ValidatedUndo:
    """Type-state token authorizing one publication of a validated inverse."""

    committed: CommittedTransaction
    inverse: CommitCandidate


@dataclass(frozen=True, slots=True, kw_only=True)
class ReviewFingerprint:
    """Compact preview verification fingerprint paired with effects on PendingTransaction (no FileBatch across review pause)."""

    source: QuerySource | None = None  # Regenerate the reviewed text on forward replay.
    created_receivers: tuple[
        VfsPath, ...
    ] = ()  # Distinguish a new file from a pre-existing empty one, even if a later step consumes it.
    relocation_inventories: Mapping[VfsPath, tuple[VfsPath, ...]] = field(
        default_factory=frozendict
    )  # Reviewed member paths under each relocated source root (detects added/removed children)
    merge_donor_digests: Mapping[VfsPath, FileDigest] = field(
        default_factory=frozendict
    )  # Exact byte digests at consumption, after earlier staged edits
    ambiguous_base: Mapping[VfsPath, FileDigest] = field(
        default_factory=frozendict
    )  # Keyed by the actual step input file, including literal selector-like directory names.

    @classmethod
    def capture(
        cls, draft: VfsDraft, effects: ChangeSet, source: QuerySource | None
    ) -> ReviewFingerprint: ...

    def verify_input(self, draft: VfsDraft) -> None: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class ReviewedStep:
    step: Step
    effects: ChangeSet
    fingerprint: ReviewFingerprint

    def replay(self, draft: VfsDraft, generation: GeneratedContent) -> ReviewedStep: ...
    def reverse(self, draft: VfsDraft, scope: UndoScope) -> ChangeSet: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class PendingTransaction:
    """Reviewed forward edit shared by pending and undone rows."""

    steps: tuple[ReviewedStep, ...]

    def compile(
        self,
        draft: VfsDraft,
        fs: FileSystem,
        indexed_origins: set[VfsPath] | None = None,
    ) -> CommitCandidate: ...
    def replay(self, live: Snapshot | FileSystem) -> CommitCandidate: ...
    def revalidate(self, live: Snapshot | FileSystem) -> ValidatedCommit: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class CommittedTransaction:
    """Immutable committed record authorizing write-free retries and guarded undo."""

    steps: tuple[ReviewedStep, ...]
    evidence: PhysicalEvidence
    stats: FileChangeStats
    diff_stats: str  # Actual forward line counts, before filtering or clipping

    def as_pending(self) -> PendingTransaction: ...
    def verify_applied(self, live: Snapshot | FileSystem) -> None: ...
    def prepare_undo(self, live: Snapshot | FileSystem) -> ValidatedUndo: ...


type TransactionRecord = PendingTransaction | CommittedTransaction


def review_inputs(
    record: TransactionRecord,
) -> Iterator[tuple[Step, QuerySource | None]]:
    """Pair each reviewed forward step with the query that supplied its text."""
    ...


@dataclass(frozen=True, slots=True, kw_only=True)
class NoopResult:
    """Preparation found no steps to save."""

    warnings: tuple[str, ...]
    status: Literal["noop"] = "noop"


def plan(
    base: Snapshot | FileSystem,
    steps: tuple[Step, ...],
) -> tuple[PendingTransaction, CommitCandidate, tuple[str, ...]] | NoopResult: ...
```

1. Expand path lists and validate the syntax of every step before planning. Require at least one step. A saved edit cannot supply a step.
2. Stage in order on one `VfsDraft`. Resolve the source, destination and placement before detaching a subtree. Enforce containment, vacancy and match rules against the current draft. Check structure and complete required link checks and repairs before the next step sees the result. A later step may overwrite the same key or move a section just created. Revalidate each intermediate value even when only the last one appears in the file diff.
3. After validation, skip an [identical update](#update-examples-and-v4a-translation), a [transfer onto the same file, metadata block or reference block or current-slot section move](#move-endpoints), or a `remove` whose valid target is already absent. Missing move, copy or update sources, unmatched updates, ambiguity, invalid input, unsafe paths and descendant cycles still fail the entire request. Append `<path> (noop)` for each skipped step in input order to the preparation response only. Exclude these steps and warnings from saved evidence, counts, replay and undo.
4. If every step was skipped, return [`NoopResult`](./query-and-preview.md#skipped-steps) without allocating an ID or registering a review. Otherwise retain one `ReviewedStep` per effective step in execution order. Each change set owns its replacement count, resolved moves, anchor shifts and automatic repairs, even when the next step revisits the same path. Keep target paths fixed and review all effects, including records omitted from the display.
5. Compare the initial state with the final state after repairs. Coalesce physical writes, retaining all predicates needed by surviving effects. A path can be an intermediate destination and then a source. If the compiled batch is empty, return `noop` without an ID or history. Steps that cancel were executed, so do not report them as skipped. Revalidation of an existing review must still match its saved effects. Report identical unresolved references once in first-seen order and preserve other warnings.

Revalidate in the same order on live input. Check each fingerprint against its step's input, including a donor modified by a preceding step. A conflict at any step invalidates the entire candidate. Compile just one guarded batch after all steps pass.

**Step scope.** Planning and replay call `draft.begin_step(include_ignored_glob=step.include_ignored_glob)` before inspecting each step's inputs, including steps with no opt-in. This starts a fresh change set and scopes discovery and backlink scans to that step while keeping the staged tree. Reuse listings or reference bindings only when both the relevant entries and the ignore selection still match. A retry that expands backlink discovery resets the step after restoring its inputs.

**Indexed headings.** Bind each occurrence to its physical document in that step. A folder named `# Notes` or `@references` remains a directory. Pin the full extraction destination for vacancy checks. At retry and undo, trace surviving documents through later renames to the committed file before comparing its digest. Keep that digest even if intermediate text edits cancel and only a rename or another file changes on disk. Reject revision drift before selecting an indexed sibling. A deleted file or a replacement at a reused name cannot supply proof for the original.

**Generated input.** Resolve query-valued insert and update inputs at the step boundary. Selected copy is an insert with its source as the query root. Query the current draft through a read-only workspace view. Compile repeated expressions once per pass, evaluate against each step's current data and compile the publication batch only after staging. Follow the [generated string rules](./query-and-preview.md#generate-a-contents-list). Retain the resolved step and put its query in the review fingerprint. Regenerate on forward inspection, apply and reapply. Reject differing output before publication. Undo uses saved effects.

**Text evidence.** Each `TextChange` owns one ordered batch of non-overlapping edits in a fragment's input coordinates. Derive the result and occurrence offsets from the original text and edits. Keep protection spans once per side. Count individual substitutions and link repairs, even when they share one record. A missing `derived_kind` denotes a direct edit. Preserve separate records for sequential revisions, including appends followed by repairs.

**Placement.** The draft tracks each placed section once with its ledger entry and optional donor parent. Retain the original gap for undo. A text splice records its input address and the address immediately after that splice (`final_owner`). If later changes in the step shift sibling numbering or rename a parent, record the resulting address as `retry_owner` after link repairs. Sequential undo visits the intermediate addresses in reverse order. A relocation binds its repairs together at the final addresses.

**Append evidence.** Keep owned ranges disjoint. Use `TextChange` for prose appended to an existing receiver. A section placed in this step already owns its final text, including later donor prose and repaired links. Record that text only in its `SubtreeChange` and retain the original and placed heading levels. Undo nested placements in reverse order. Track independent separators and changed metadata keys separately. A move records one `ConsumedDocument` per donor with the original text, receiving path and moved anchors. A copy needs only the receiver changes and source checks. [S03](./architecture-scenarios.md#s03-merge-sections-with-duplicate-titles) works with zero headings.

**Merge evidence.** `FrontmatterChange` keeps the affected keys and their source blocks. Locate each key even if an unrelated edit moved it. Check its presence, value and nested types before retry or undo. An absent key differs from a YAML null, and `true`, `1` and `1.0` are distinct. Refuse to overwrite or remove independently reformatted TOML arrays within an affected key. Compare comments by key so moving a comment onto a key cannot silently lose it during undo.

Restore the other side's value or absence. Retain unrelated keys and comments, including additions to a block the edit created. Remove that block only if it has no independent content. Refuse ambiguous ownership, incompatible formats, a changed owned value or restoration that would lose a new comment. Restore a consumed source block verbatim.

**Reversal.** Visit steps in reverse order and replay recorded changes against the reconstructed tree. Retry and undo share occurrence matching, including protection, contextual constraints and link destinations. Retry verifies the applied state without requiring the first step's restoration gap. Undo checks that gap and preserves the order of adjacent deletions. A removal followed by a merge first restores the consumed document without metadata, then restores its removed block. Only the final inverse reaches storage.

Reversal also needs vacant intermediate names. If a copy to `b.md` followed by a move to `c.md` leaves only `c.md` on disk, a new, independent `b.md` blocks undo. Return `UNDO_FILE_CHANGED` before writing. Hiding the new file would change how links resolve during the inverse move.

For a physical move, bind all repaired fragments at their final step addresses before any heading changes. Verify the destinations together, reverse their splices, then relocate the entry back. Check unchanged links for target changes in both directions, including relative links inside the moved tree. Keep the metadata-only path when repairs are disabled, still marking any empty created directories for cleanup without scanning workspace links.

The row status distinguishes pending and undone edits. Both use the same immutable forward record, so the engine needs no separate replay flag.

- `SqliteTransactionStore` persists compact validated `JSONB` payloads (details in [Orchestration, stores, and preview](#orchestration-stores-and-preview)):
  - Both record types retain the original step fingerprints and omit the forward `FileBatch`. `ValidatedCommit.commit` takes file and line counts from its actual candidate and records them with the applied effects and fresh physical evidence. Replacement counts and operation warnings come from those effects.
  - Intern each `FragmentSource` once per record. Keep binary `RemovedFile.raw` in `payload_blobs`.
  - Deserialization enforces workspace-containment checks on load.
- Only `ValidatedCommit` exposes `commit(evidence)`. Only `CommittedTransaction` exposes `prepare_undo(session)`. The backend enforces the [publication order](#publication-guard) under the workspace lock. Types alone cannot establish where the evidence came from.

### Physical storage and guarded publication

Type ownership across the storage boundary:

- Physical-only types: `FsEntry`, `FileIdentity`, `FileRevision`, `FileGuard`, `CommittedFile`, `CreatedDirectories`, `DirectoryChange`, `FsMove`, `FileChange`, `WriteDependency`, `FileBatch`, and `PhysicalEvidence`. Upper layers hold `PhysicalEvidence` only as an opaque token. `FileTextFormat` (including `FileTextFormat.decode`) lives in `domain/text.py`. Relative storage paths use case-exact `PurePosixPath` across `storage/` and `persistence/codec.py`, joining onto canonical `root: Path` only at OS syscalls.
- The engine passes path-keyed writes, raw restores and optional deletion digests in `BatchSpec`. Keep the logical `Change` types out of storage. Preserve relocation order, format donors, absence guards and publication dependencies.
- [`common.py`](../src/mdrefit/common.py) defines the shared [file size and undo limits](#file-size-and-undo-limits).

```py
MAX_FILE_BYTES: int = 5 * 1024 * 1024
MAX_UNDO_PAYLOAD_BYTES: int = 20 * 1024 * 1024
FilePermissions = NewType(
    "FilePermissions", int
)  # POSIX permission mode bits / Windows writability mask


@dataclass(frozen=True, slots=True, kw_only=True)
class WriteOrderSpec:
    """Order unmoved receiver publication before donor removal."""

    donor: VfsPath
    receiver: VfsPath


@dataclass(frozen=True, slots=True, kw_only=True)
class BatchSpec:
    """Storage-neutral compilation IR decoupling storage/ from domain Change types."""

    writes: frozendict[VfsPath, str]
    format_sources: frozendict[VfsPath, VfsPath]
    removals: frozendict[VfsPath, FileDigest | None]
    restores: frozendict[VfsPath, bytes]
    relocations: tuple[Relocation, ...] = ()
    created_directories: tuple[VfsPath, ...] = ()
    removed_directories: tuple[VfsPath, ...] = ()
    cleanup_dirs: tuple[VfsPath, ...] = ()
    absent_guards: tuple[
        VfsPath, ...
    ] = ()  # Paths that must remain absent on apply/undo (distinct from the removal digest, which guards existing files being deleted)
    write_dependencies: tuple[WriteOrderSpec, ...] = ()


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Immutable test tree. Storage infers parent directories and preserves stored names."""

    files: Mapping[PurePosixPath, bytes]
    directories: frozenset[PurePosixPath] = frozenset()
    identities: Mapping[PurePosixPath, FileIdentity] = field(default_factory=frozendict)
    case_insensitive: bool = field(default_factory=lambda: os.name == "nt")


@dataclass(frozen=True, slots=True)
class FsEntry:
    """Identity and kind observed at lookup for physical ownership checks."""

    path: PurePosixPath
    identity: FileIdentity
    is_directory: bool

    def as_vfs(self, path: VfsPath, *, size: int | None) -> VfsEntry:
        """Use the requested address for reads and the actual spelling for occupancy."""
        ...

    def matches_observed(
        self, revised: FsEntry | FileRevision | FileGuard | None
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class FileTextFormat:
    """Reproduce observed UTF-8 BOM and line endings on write."""

    bom: bool = False
    newline: Literal["\n", "\r\n"] = "\n"

    @staticmethod
    def detect_newline(raw: bytes) -> Literal["lf", "crlf", "cr", "mixed"] | None: ...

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

    path: PurePosixPath
    action: CommittedFileAction
    format: FileTextFormat  # Original format for a deletion, written format otherwise


@dataclass(frozen=True, slots=True)
class FileIdentity:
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
    PurePosixPath, FileIdentity
]  # Empty parent dirs created by this publication, eligible for cleanup


class DirectoryAction(StrEnum):
    """Explicitly create or remove a workspace directory."""

    CREATE = "create"
    REMOVE = "remove"


@dataclass(frozen=True, slots=True, kw_only=True)
class DirectoryChange:
    """Typed directory transition without impossible boolean pairs."""

    path: PurePosixPath
    action: DirectoryAction

    def matches_observed(
        self, rev: FsEntry | FileRevision | FileGuard | None
    ) -> bool: ...


type LiveInventory = Mapping[PurePosixPath, FsEntry | FileRevision | None]
type StoredInventory = Mapping[PurePosixPath, FsEntry | FileGuard | None]


@dataclass(frozen=True, slots=True, kw_only=True)
class FsMove:
    """Map a physical subtree with its observed member inventory."""

    source: PurePosixPath
    destination: PurePosixPath
    members: tuple[FsEntry, ...]

    def map_path(self, path: PurePosixPath) -> PurePosixPath: ...
    def original_path(self, path: PurePosixPath) -> PurePosixPath: ...
    def inverse(self) -> FsMove: ...
    def is_inverse_of(self, move: FsMove) -> bool: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class FileChange:
    """Byte-exact physical write; None distinguishes absence from an empty file."""

    path: PurePosixPath
    before: bytes | None
    after: bytes | None
    format: FileTextFormat = FileTextFormat()

    def matches_observed(
        self, rev: FsEntry | FileRevision | FileGuard | None
    ) -> bool: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class WriteDependency:
    """Publish a receiver before changing its donor."""

    donor: PurePosixPath
    receiver: PurePosixPath
```

**Publication order.** A batch groups the physical effects and their guards for one publication attempt.

```py
type PathKey = Callable[[PurePosixPath], PurePosixPath]


@dataclass(frozen=True, slots=True)
class FileBatch:
    """Guarded physical effects and the order in which storage publishes them."""

    files: tuple[FileChange, ...] = ()
    relocations: tuple[FsMove, ...] = ()
    dependencies: tuple[WriteDependency, ...] = ()
    guards: LiveInventory = field(default_factory=frozendict)
    directories: tuple[DirectoryChange, ...] = ()
    cleanup: CreatedDirectories = field(default_factory=frozendict)
    vacate: tuple[
        PurePosixPath, ...
    ] = ()  # Verified replacements to remove before inverse renames
    unchanged: Mapping[PurePosixPath, FileGuard] = field(
        default_factory=frozendict
    )  # Indexed survivors with no byte write, keyed by final path.
    path_key: InitVar[PathKey] = PurePosixPath
    order: tuple[FileChange | DirectoryChange | FsMove, ...] = field(init=False)

    def is_empty(self) -> bool: ...
    def written_paths(self) -> set[PurePosixPath]:
        """Collect exact file and directory spellings that override relocated entries."""
        ...

    def file_change_counts(self) -> FileChangeStats: ...
    def to_preview(self) -> BatchPreview: ...
    def verify_result(self, revisions: LiveInventory | StoredInventory) -> None: ...
    def finalize_evidence(
        self,
        revisions: LiveInventory,
        *,
        created: CreatedDirectories,
        cleanup_warnings: tuple[str, ...],
    ) -> PhysicalEvidence: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class PhysicalEvidence:
    """Post-publication evidence used to verify ownership and derive undo scope.

    `revisions` stores only `FileGuard | FsEntry | None` (never ephemeral `FileRevision`),
    so in-memory and reloaded `CommittedTransaction` instances verify identically.
    """

    revisions: StoredInventory = field(default_factory=frozendict)
    created: CreatedDirectories = field(default_factory=frozendict)
    relocations: tuple[FsMove, ...] = ()
    cleanup_warnings: tuple[str, ...] = ()
    files: tuple[CommittedFile, ...] = ()
    absent_guards: tuple[PurePosixPath, ...] = ()

    def replacements(
        self, move: FsMove, *, path_key: PathKey
    ) -> dict[PurePosixPath, FsEntry | FileGuard]: ...
```

**Filesystem access.** Open a fresh pass for each operation that must observe the current disk state.

```py
class FileSystem:
    """One pass over a disk root or snapshot, including verification and publication."""

    workspace: Workspace  # Implements EditWorkspace for the engine and live queries.

    def publish(
        self, batch: FileBatch
    ) -> PhysicalEvidence: ...  # Verifies every write/relocation/dir and returns finalized compact PhysicalEvidence
    def verify_evidence(
        self, evidence: PhysicalEvidence
    ) -> (
        UndoScope
    ): ...  # Check guards and derive cleanup from verified directory identities.
    def capture_exact_files(
        self, paths: Iterable[VfsPath]
    ) -> frozendict[VfsPath, FileDigest]: ...
    def verify_created_files(
        self, evidence: PhysicalEvidence, paths: Iterable[VfsPath]
    ) -> None: ...
    def guard_unchanged(
        self,
        batch: FileBatch,
        originals: Mapping[VfsPath, VfsPath],
        *,
        restored: Iterable[VfsPath] = (),
    ) -> FileBatch: ...
    def verify_evidence_postimages(
        self,
        evidence: PhysicalEvidence,
        paths: Iterable[VfsPath],
        *,
        reason: Reason,
        message: str,
    ) -> None: ...  # Raises ConflictError(reason, message) if a committed postimage digest (evidence.revisions FileGuard.digest) drifted
    def folds_case_at(self, directory: PurePosixPath) -> bool: ...
    def path_key(self, path: PurePosixPath) -> PurePosixPath: ...


class WorkspaceLock:
    """OS kernel lock under ~/.mdrefit/locks/<sha256(canonical_workspace)>.lock."""

    def __init__(
        self, root: Path, *, timeout: float = 5.0
    ) -> (
        None
    ): ...  # timeout=0 tries once. Contention past the deadline raises WORKSPACE_BUSY.
    def __enter__(self) -> Self: ...
    def __exit__(self, *args: object) -> None: ...


# FileSystem(source: Path | Snapshot) uses the same physical observations for
# compilation and all workspace views. Ignore rules belong to each view.
```

Global state directory, path safety, and OS kernel locks:

- No `.mdrefit/` folder, `.gitignore`, or lock file is created inside user workspaces, and workspaces do not reserve `.mdrefit/`. Global runtime state lives under `~/.mdrefit/` (overridable via `MDREFIT_STATE_DIR`).
- Windows reserved device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`--`COM9`, `LPT1`--`LPT9`) and trailing dots/spaces raise `StorageError(PATH_RESERVED)`. Write paths outside the workspace raise `StorageError(PATH_OUTSIDE_WORKSPACE)`. Queries and copy sources can read outside the workspace.
- Both `WorkspaceLock` filename hashing and `state.db`'s `workspace_root` column share one canonicalizer helper (case-folded on Windows).
- `WorkspaceLock(root, timeout=5.0)` acquires an OS kernel lock at `~/.mdrefit/locks/<sha256(canonical_workspace)>.lock` (via `filelock`: `LockFileEx` on Windows, `flock` on POSIX) using a blocking poll that checks AnyIO cancellation and raises `TransactionError(WORKSPACE_BUSY)` on timeout. Crashes auto-release immediately with zero abandoned locks and zero manual unlock commands; 0-byte lock files remain persistent anchors (never unlinked during `gc` to avoid POSIX `flock` races).
- `FileSystem(snapshot).publish()` raises `RuntimeError` (programming/test misuse, distinct from user-facing workspace errors).
- Both inventories distinguish an unobserved path (missing key) from verified absence (`None`). Publication needs live revisions with bytes. Retained evidence uses compact file guards.
- Raw and text reads share a revision within one session. Decode only on demand. A cached revision never replaces the live check before writing.

**Encoding and line endings.** For each UTF-8 revision, record whether it has a BOM and whether it uses LF or CRLF.

- Decode UTF-8 before interpreting line endings. Invalid bytes raise `DECODE_ERROR`. Decoded reads, rewrites and merge donors reject mixed endings and bare CR with `UNSUPPORTED_LINE_ENDINGS`. Metadata queries and unchanged relocations need no decoding.
- Normalize CRLF to LF in literal and generated Markdown, matches and context. Reject a remaining CR with `INVALID_OPERATION`. Ignore an initial UTF-8 BOM on inserted Markdown. Preserve unrelated whitespace and hard breaks.
- Keep the receiver's format on merge and the source's format on relocation or single-donor extraction or copy into a vacant `.md` file. Preserve the current format of surviving files. New files otherwise use UTF-8 with LF and no BOM. Preserve the final newline state independently.
- Flush and close normally without `fsync`.

`Remove(directory)` and `Move(directory)` symlink and `.gitignore` checks:

- `Remove(directory)` enumerates with `ListingOptions(include_ignored=True, links="reject")` **before** `.gitignore` / `include_ignored_glob` refusal, byte capture, or size-cap checks. Even ignored symlinks or junctions fail with `StorageError(SYMLINK_UNSUPPORTED)` (CLI exit `1`).
- `.gitignore` refusal raises `ConflictError(Reason.CONSTRAINT)` naming ignored entries unless `include_ignored_glob` matches them. For `Remove(ignored_dir)`, the glob must match the directory or all entries inside it.
- `Move(directory)` relocates `.gitignore`d `.md` members opaquely without opening or rebasing them unless `include_ignored_glob` matches, emitting the ignored-files preview warning when skipped under `repair_links=True`.
- When `repair_links=True` and an edit explicitly targets an ignored operand without `include_ignored_glob`, warn that link repair skipped ignored files.

Batch compilation and verification:

- `compile_batch(fs: FileSystem, spec: BatchSpec, *, prior: PhysicalEvidence | None = None)` (`storage/compilation.py`) emits at most one `FileChange` per path (none for pure renames), copies `prior.created` into the inverse batch's `cleanup`, verifies inverse relocation symmetry when `prior.relocations` is non-empty, and treats a batch with `cleanup` as non-empty (`FileBatch.is_empty() == False`).
- `compile_relocations` collapses consecutive renames, resolves the endpoints once and checks the whole group for occupied or overlapping paths. Use the checked paths to capture each surviving `FsMove`. Capture and verification both use `FileSystem.walk_entries` to include ignored files and empty directories. Publication still checks the live tree immediately before renaming.
- Removing a moved file or directory cancels its rename and deletes the original tree. Another move can reuse the vacant name. Undo restores the deleted bytes separately from reversing the surviving move. Reject any remaining duplicate destination with `CONSTRAINT` before registration. Never move files added independently below a created directory during undo. Preserve them in place or refuse before publication.
- A later deletion cannot legitimize overlapping moves into or out of a relocated directory. Copies and inserts may change its contents. When deleting the tree, discard staged directory creations and retain only explicit or originally present directories for restoration. Implicit parents exist only while their children need them. Removing a directory and inserting a child under it retains the required parent directories. The removed children stay absent unless recreated.
- Each forward physical rename needs a vacant destination, a spelling change of the same entry or a differently spelled occupant scheduled for removal first. Reject an exact occupied destination before registration. An inverse rename may target a verified replacement created in that same edit. Check the replacement and the archive against the committed evidence.
- Resolve preimages by physical origin for rewritten and removed files. Reuse an exact revision or read one. Establish vacancy for creations. A name-only observation cannot establish an absent file. Keep pure moves free of content reads. Share physical observations across projections and isolate ignore decisions per view. Collect final guards after format reads. Undo uses the committed format for deleted files and for CRLF files that lost their last newline. Respect an explicit current line ending on surviving files.
- `FileSystem.publish(batch)` verifies every write, relocation, and directory change and returns finalized compact `PhysicalEvidence` directly. Forward publication and rollback share one in-memory `PublicationSession` with verified file transitions, rename identities and completed actions. Rollback reverses only proven effects, including an interrupted rename whose completion can be verified. Record a completed forward file write in the same operation that performs the transition, including a deletion that vacates a replacement. Compensation must never append a new forward action.
- For pending and undone edits, the engine checks each consumed donor and ambiguous selection against the input bytes for that step. This includes changes staged earlier in the edit. Only storage checks the exact bytes of committed replacements at vacated move sources.
- `ValidatedCommit.commit(evidence)` requires non-optional `PhysicalEvidence` (no persistent no-op transactions).
- `CommittedTransaction.verify_applied` and `prepare_undo` call `FileSystem.verify_evidence` to check absent paths, created directories and relocation inventories. `PhysicalEvidence` derives the undo scope from the verified directories. A missing directory needs no cleanup. A replaced directory blocks reversal.
- Match inverse moves by their exact endpoints and member identities. Interleaved chains can finish in a different order during undo. Publication still observes the physical dependencies.

Ordered publication, Windows mechanics, and compensation:

- Preserve file permissions and Windows writability; publish via staged files using atomic replacement (with non-clobber create fallback for new files). If exclusive creation fails during a write, remove the partial file only when identity and contents still match what this write produced. Preserve uncertain results for inspection.
- Compile one publication order for disk and the [snapshot test helper](../tests/backend/support.py). Write receivers before donors where possible. Ignore self-dependencies and relax reciprocal ordering only for swaps between surviving in-place rewrites. Compensate a failed swap from the verified preimages. Always enforce parent creation, child removal, relocation and name reuse constraints. Reject remaining cycles during planning.
- On undo, clear verified replacements before inverse renames. An owned directory that blocks a restored spelling must be empty after scheduled deletions and moves out. Inspect all direct names, including ignored entries and links, without following them. A foreign child blocks undo before publication. Other owned directories still receive best-effort cleanup.
- After rollback, a removed spelling may resolve to the original entry under a different spelling. Accept that lookup only when the observed entry matches the verified restoration or the original guarded identity. A foreign occupant still makes recovery uncertain.
- Pre-replace TOCTOU checks verify expected identity and bytes before writing, and each published file is verified immediately after replacement. Only redundant post-batch re-reads of unrelated non-deleted files are omitted.
- For case-only renames, record the destination and omit the separate source absence key. Verify the destination inventory and reject any new occupant at the old name unless the lookup returns the renamed entry itself.
- Record a successful directory removal before checking the vacated name. If another writer reuses it, preserve their entry. If a directory was created but its identity cannot be established, leave it in place. Both cases require `EDIT_INCOMPLETE` with the affected path.
- Record visible effects before honoring cancellation. Finish recording success and committing store state before delivering deferred cancellation.
- Record each acknowledged `FsMove` directly in the completion log. Keep an attempted rename separate until the session knows whether it took effect. Reverse completed steps on `Exception`, `KeyboardInterrupt` or `anyio` cancellation, retaining the original exception with cleanup diagnostics on failure.
- Before reversing a directory rename, remove any still-owned empty parents created inside the moved tree. Verify the original member set with the current identities of entries restored by compensation. A recreated directory has a fresh identity. A file created and then removed by the edit is absent. Never adopt unexpected children from a live directory scan.
- Raise `CommitError` only when compensation proves the prior state; raise `TransactionError(EDIT_INCOMPLETE, uncertain_paths=...)` whenever ownership or restoration is uncertain.
- Skip replaced or populated parents during directory cleanup and report cleanup issues as `cleanup_warnings` without failing an already-verified commit.

#### File size and undo limits

**Per file.** Budget about 5 MiB (`MAX_FILE_BYTES`) for reads, text rewrites and files captured for removal. Use file metadata or the length of bytes already available. Avoid extra serialization to estimate storage overhead. Larger files can still be listed by metadata or relocated unchanged. Warn on oversized relocations using known metadata. Independently verify the opened file's identity and size and reject a short or growing read.

**Per edit.** All steps share an approximate 20 MiB undo budget (`MAX_UNDO_PAYLOAD_BYTES`). Estimate retained inputs and restoration data from available sizes. Avoid charging a created document twice or retaining its contents solely for accounting.

| What the edit records | What counts toward the budget |
| - | - |
| Physical files | Exact bytes for removals. Created files retain ownership evidence without their output bytes. |
| Merged documents and transferred sections | Each `ConsumedDocument.text` and each `PlacedSection.source` on either side of a change |
| Text changes | Count each distinct input and resulting fragment (plus `ChangeSet.exposed_definitions` prefixes) once across the transaction |
| Generated queries | `QuerySource.select` UTF-8 bytes when a step uses generated content |
| Previously dangling links | Each saved link signature for a relocation |
| Merged keys | Each distinct saved `Frontmatter` source in `FrontmatterChange`, including delimiters |
| Insertions | `Insert.content` when it contains literal text |
| Updates | `Update.old` when present, `Update.new` and both `UpdateContext.before` and `UpdateContext.after` when supplied |
| Patches | `PatchHunk.old`, `PatchHunk.new` and `PatchHunk.anchors` for each hunk in `Patch.hunks` |

Exceeding either limit during preparation raises `StorageError(FILE_TOO_LARGE)` before registration. If live changes push the edit over budget during apply, the same error leaves the pending or undone edit intact. See [S30](./architecture-scenarios.md#s30-remove-vfs-entries-in-order) for a removal that fits only as separate edits.

### Orchestration, stores, and preview

```py
DEFAULT_TRANSACTION_TTL: timedelta = timedelta(days=1)
SCHEMA_VERSION: int = 17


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

    @classmethod
    def parse(cls, raw: str) -> TransactionStatus: ...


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
    diff_stats: str = ""  # Canonical un-truncated "+<added> -<removed>"


class TransactionStore(Protocol):
    """Persistence port for retained edits with guarded publication and GC."""

    @property
    def workspace_root(self) -> str: ...

    def register(
        self, tx: PendingTransaction, *, diff_stats: str
    ) -> tuple[EditId, tuple[str, ...]]: ...  # Full ID and collection warnings
    def require(
        self, edit_id: EditId
    ) -> tuple[TransactionStatus, TransactionRecord]: ...
    def get_if_present(
        self, edit_id: EditId
    ) -> TransactionRecord | None: ...  # None only when absent across workspaces
    def begin_undo(self, edit_id: EditId) -> TransactionStatus | None: ...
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
    """Keep the full identity and diagnostics for the requested page."""

    edit_id: EditId
    mode: PreviewMode
    warnings: tuple[str, ...]
    patch_error: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class PreparedEdit(EditResult):
    stats: FileChangeStats
    replacements: int | None
    diff_stats: str  # "+<added> -<removed>"


@dataclass(frozen=True, slots=True, kw_only=True)
class ApplyResult:
    """Compact execution response for apply and undo without diff bodies or verbose file lists."""

    edit_id: EditId
    status: ApplyStatus
    stats: FileChangeStats = field(default_factory=FileChangeStats)
    replacements: int | None = (
        None  # Populated on APPLIED, VERIFIED, and UNDONE (reversals); None on NOOP and pending UNDONE
    )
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
        select: str | None = None,
        patch: bool = False,
        max_lines: int | None = None,
        limit: int | None = None,
        max_page_bytes: int | None = None,
        max_noop_examples: int
        | None = None,  # Cap skipped-step warnings (MCP passes 5; CLI passes None)
    ) -> PreparedEdit | NoopResult: ...
    def query(
        self, ref: EditRef, *, path: VfsPath | None = None, query: VfsQuery
    ) -> EditResult: ...
    def apply(self, ref: EditRef) -> ApplyResult: ...
    def undo(self, ref: EditRef) -> ApplyResult: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class McpWorkspace:
    """mcp/workspace.py selects the winning input before storage validates it."""

    argument: str | None = None
    override: str | None = None
    server: str | None = None
    client_roots: tuple[str, ...] = ()

    def resolve(self) -> WorkspaceInfo: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkspaceInfo:
    """A checked directory and the selection rule reported by the workspace tool."""

    root: Path
    source: WorkspaceSource


def explicit_workspace(
    path: str,
    *,
    source: ExplicitWorkspaceSource,
    require_absolute: bool = False,
    label: str = "workspace",
) -> WorkspaceInfo: ...
def discover_workspace(client_roots: tuple[str, ...] = ()) -> WorkspaceInfo: ...
def resolve_cli_workspace(argument: str | None) -> WorkspaceInfo: ...
def open_live_workspace(info: WorkspaceInfo) -> VirtualWorkspace: ...


class Backend:
    """Implement EditBackend with WorkspaceLock coordination, error translation, and guarded publication."""

    def __init__(
        self,
        open_session: Callable[[], FileSystem],
        store: TransactionStore,
        workspace_lock: AbstractContextManager[object],
    ) -> None: ...
    @classmethod
    def for_workspace(
        cls, root: Path, *, ttl: timedelta | None = DEFAULT_TRANSACTION_TTL
    ) -> Backend: ...
```

[Workspace selection](./cli-mcp-design.md#workspace-resolution) keeps raw arguments and client URIs as text until storage checks them. The selected root stays a `Path` until the adapter emits it. The CLI has no client or scope. MCP collects its inputs on the event loop, resolves them once in a worker and opens only the resources the request needs. The backend re-exports these types and the history summaries for both adapters.

#### SQLite storage

- Both CLI and MCP construct `Backend` through `Backend.for_workspace(root)`, backed by:
  - `SqliteTransactionStore(root, db_path=None, *, clock=..., id_generator=..., ttl=DEFAULT_TRANSACTION_TTL, held_lock=lock)` at `~/.mdrefit/state.db` (overridable via `MDREFIT_STATE_DIR`).
  - `WorkspaceLock` at `~/.mdrefit/locks/<sha256(canonical_workspace)>.lock`.
- Dispatch a live root through `open_live_workspace(info)` and `query_vfs` without initializing the store. Only edit roots require history lookup.
- The backend and store share one `WorkspaceLock` instance. During schema checks or collection, reuse it only while held for the matching canonical root. Probe any other required locks without waiting. The caller releases its own lock.

SQLite schema and concurrency (`WAL`):

- Requires SQLite `3.46+` (native `JSONB` and `json_pretty`). Configures `PRAGMA journal_mode = WAL`, `PRAGMA busy_timeout = 5000`, and per-connection `PRAGMA foreign_keys = ON`.
- Keep SQLite write transactions brief; never hold them across workspace filesystem I/O.
- `transactions` table columns:
  - `edit_id TEXT PRIMARY KEY`: 8-hex `EditId` unique across all retained rows (retrying only on `edit_id` primary-key collision and raising `StorageError(STORE_ERROR)` if exhausted).
  - `workspace_root TEXT NOT NULL`: canonical path via the shared canonicalizer (case-folded on Windows).
  - `status TEXT NOT NULL`: `pending` and `undone` encode a `PendingTransaction`. Only `committed` encodes a `CommittedTransaction`.
  - `busy INTEGER NOT NULL`: publication guard flag (`0` or `1`).
  - `created_at TEXT NOT NULL` and `updated_at TEXT NOT NULL` are UTC ISO-8601 timestamps initialized together at registration. Only a successful status transition advances `updated_at`. Update the row in place so apply, undo and restart preserve its ID, creation time and position. Break timestamp ties with `rowid DESC`. Positions are relative to the current list. After GC, look up retained edits by full ID. [SQLite compaction](https://www.sqlite.org/lang_vacuum.html) can change implicit row IDs.
  - `uncertain_paths TEXT NOT NULL`: JSON list of paths whose final contents are uncertain. A crash can leave this list empty even for an incomplete edit. In that case, inspect every file involved in the edit before clearing diagnostics. See [Incomplete edits](../docs/src/content/docs/concepts/safety-and-transactions.md#incomplete-edits).
  - `diff_stats TEXT NOT NULL DEFAULT ''` stores the complete `+<added> -<removed>` line delta for `mdrefit status` without decoding `JSONB`. Register the reviewed totals. On commit or reapplication, update this column from the committed forward counts in the same transaction as the payload.
  - `payload BLOB NOT NULL`: SQLite `JSONB`.
- `payload_blobs` child table: `edit_id TEXT NOT NULL`, `ordinal INTEGER NOT NULL`, `data BLOB NOT NULL`, `PRIMARY KEY (edit_id, ordinal)`, `FOREIGN KEY (edit_id) REFERENCES transactions(edit_id) ON DELETE CASCADE`.
- Reject duplicate decoded mapping keys, nonbinary blob data and gaps in zero-based blob ordinals as `STORE_ERROR` before replay. Never renumber surviving blobs.
  - Stores only binary `RemovedFile.raw` payloads natively and cascades deletes automatically whenever a row is deleted.
  - UTF-8 text (`ConsumedDocument.text`, `PlacedSection.source`, unique `TextChange.source`, and `operations` strings) stays directly in `JSONB`.

- `transactions_readable` read-only SQLite `VIEW`: formats `created_at`/`updated_at` via `strftime('%Y-%m-%d %H:%M:%S', ..., 'localtime')` and expands `uncertain_paths`/`payload` (`JSONB`) via `json_pretty(...)` ordered by the original `created_at DESC, rowid DESC` for browsing `state.db` in SQLite GUI tools.

ID lookup scoping and read purity:

- `TransactionStore.list_records` returns ordered metadata without probing locks. The backend preserves that order for both the status command and the IDs supplied to `EditRef.resolve`. Pass full IDs through unchanged, including for absent-ID undo. Row methods require `^[0-9a-f]{8}$` and reject malformed IDs with `InputError(INVALID_OPERATION)` before matching both `edit_id` and `workspace_root`.
- `require()` and `get_if_present()` read every retained age without refreshing timestamps. Both raise `StorageError(STORE_ERROR)` on corrupt rows or SQLite failures. Under the workspace lock, `busy=1` means the previous publication did not complete cleanly. Raise `TransactionError(EDIT_INCOMPLETE)` with any recorded `uncertain_paths` before using its payload.
- `require()` reads status and payload in one snapshot so a concurrent GC cannot change the status seen by an in-flight query. A workspace miss raises `TransactionError(EDIT_EXPIRED)`. On the same miss, `get_if_present(edit_id)` performs a single PK lookup, raising `TransactionError(EDIT_EXPIRED, "Transaction belongs to another workspace")` if the ID exists elsewhere and returning `None` only when genuinely absent.
- On `undo()`, a genuinely absent valid full ID returns `ApplyResult(edit_id=edit_id, status=ApplyStatus.NOOP, stats=FileChangeStats(), warnings=())` idempotently.
- Only `Backend.list_records` for [status output](./cli-mcp-design.md#status-output) derives `incomplete`. For each flagged workspace, try its lock once without waiting. If acquired, recheck the flag in a fresh read snapshot while holding the lock. A still-flagged row has `incomplete=True`. On contention keep `incomplete=False`.

Compact `JSONB` persistence:

- Use the [tagged codec](../src/mdrefit/persistence/codec.py) to serialize validated payloads as SQLite JSONB.
- Replace `FileRevision.raw` with `FileDigest(size, sha256)`. Validate the payload against the row status. Decode a nonempty sequence of complete `ReviewedStep` records in order. Check step options and patch invariants during construction. Physical evidence covers the whole published batch.
- Omit the forward `FileBatch`. Encode `TextChange.source` using the shared source table. Validate edit order, bounds and protection spans when decoding.
- Stores binary `RemovedFile.raw` in `payload_blobs`. These bytes share the [undo budget](#file-size-and-undo-limits) with the text in `JSONB`.
- Validate types, fields, path syntax and `include_ignored_glob` on load. A copy source or generated input can refer outside the workspace. Write targets and physical change paths must stay workspace-relative. Report corrupt rows as `StorageError(STORE_ERROR)`.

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

**Before dispatch.** Acquire the workspace lock for edit-root query, apply and undo. A timeout gives `WORKSPACE_BUSY`. Resolve a reference once under that lock. An ambiguous prefix raises `ConflictError(Reason.AMBIGUOUS)` directly (bypassing `FILE_CHANGED`/`UNDO_FILE_CHANGED` translation), and a missing prefix or position raises `TransactionError(TransactionCode.EDIT_EXPIRED)`. Keep the lock through the action. If collection removes the match, continue only with that full ID.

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
| `begin_undo` | `None` | Mark undone and return `PENDING` | Return `COMMITTED` | Return `UNDONE` |

`begin_undo` checks ownership and incomplete status and returns the previous state in one metadata transaction. Only a pending row changes, advancing `updated_at` and retaining the encoded review and blobs. Already undone and globally absent edits return `NOOP` with zero file counts. Only a committed undo loads the payload and opens a filesystem session. If GC has removed the record before that read, return `NOOP`.

**Collection during committed undo.** [GC](#history-retention-and-garbage-collection) can remove an unflagged record after inverse validation but before [guard entry](#publication-guard). If guard entry raises `EDIT_EXPIRED`, discard the candidate without writing. Recheck that full ID with `get_if_present` under the same workspace lock. Return `NOOP` with zero counts only for global absence. A foreign record still gives `EDIT_EXPIRED`. Never convert an error after publication begins into `NOOP`. See [S22](./architecture-scenarios.md#s22-retry-undo-and-reapply-after-a-restart).

#### Schema reset

The store compares `PRAGMA user_version` with `SCHEMA_VERSION` before using the database.

- Schema 17 stores each effective step (including first-class `Patch` operations) with its effects and original review fingerprint. Reset removes all history across workspaces, including incomplete edits, outstanding previews and undo data. There is no per-row `schema_version` column or migration code.
- On a `PRAGMA user_version` mismatch, identify every distinct workspace with `busy=1`. Reuse held locks and try the remaining locks without waiting before starting a write transaction. If a lock is unavailable, release newly acquired locks and refuse reset with `StorageError(STORE_ERROR)` naming `state.db`.
- Inside `BEGIN IMMEDIATE`, recheck the version and flagged roots. If another process already reset the schema, use it. If any flagged root lacks a held lock, abort the reset. Otherwise hold the locks through commit, drop and recreate the tables, stamp `PRAGMA user_version = SCHEMA_VERSION` and log a warning to `stderr` / Python logging (never MCP `stdout`).

#### Publication guard

`publication(edit_id)` spans publication and recording the outcome.

- Entering runs `UPDATE transactions SET busy = 1 WHERE edit_id = ? AND workspace_root = ? AND busy = 0` inside `BEGIN IMMEDIATE` and verifies `rowcount == 1` before any workspace write. It raises `EDIT_EXPIRED` if GC removed the row or `EDIT_INCOMPLETE` if already `busy=1`.
- Immediately after `publish()` succeeds (still inside deferred signal handling covering `publish()` through completion), `Backend` calls `guard.mark_published()`.
- After reversing workspace files, construct a `PendingTransaction` from the committed steps, applied effects and original fingerprints. Drop stale physical evidence. Undo can succeed even when a fresh forward plan would fail or pick up extra matches.
- `guard.complete_commit(committed)` sets `committed` and `guard.complete_undo(pending)` sets `undone`. Each atomically replaces the payload and associated blobs in the same row, advances `updated_at`, clears `busy` and verifies `rowcount == 1`.
- If undo fails and compensation recreates owned entries, keep the edit committed. Record only the new identities verified during restoration by calling `guard.mark_published()` and `guard.complete_commit(refreshed)` on the same guard with the original review. Report the compensated write failure. Retrying undo must still check the restored tree. Failure to save the refreshed evidence leaves the edit incomplete.
- Exiting on verified non-destructive failure (`CommitError`, `StorageError`, `FILE_CHANGED`, `UNDO_FILE_CHANGED`) or cancellation sets `busy=0` **only while `not published`**.
- Exiting on `EDIT_INCOMPLETE` persists `err.uncertain_paths` into `transactions.uncertain_paths` when SQLite is writable and leaves `busy=1` persisted. Any error or cancellation after `mark_published()` also leaves `busy=1` persisted and raises `EDIT_INCOMPLETE`.

### Preview rendering rules

[One edit object](./query-and-preview.md#preview-and-diff-formats) supplies preparation and subsequent review. Without a selector, return concise summaries. The same selection on an unchanged forward review yields the same data.

- Check expression syntax and bounds before registration. Plan once. An all-skipped edit returns `NoopResult` without history. A failed operation leaves no row or workspace writes.
- Register one effective edit. If evaluation or paging then fails, identify the retained edit by full ID so callers can retry with a narrower selection. Keep the workspace unchanged.
- The backend chooses the direction from the [lifecycle matrix](#store-lifecycle-edge-case-matrix). Build change records from virtual `BatchPreview` and `FilePreview` descriptors without storage or physical path imports. Use `ValidatedUndo.inverse` directly for committed reviews. Inspection never registers an edit, writes workspace files, changes status or refreshes `updated_at`.
- Pair a relocation with its repairs when compiling [change entries](./query-and-preview.md#file-change-entries-changes). Attribute heading shifts, separators, key overwrites and link repairs to their operations. Load operation notes, text images and rendered diffs only when the default output or projection needs them. A path-only selection can skip rendering.
- Derive [forward operation descriptions](./query-and-preview.md#file-change-fields) from the reviewed step and its fingerprint. An inserted path identifies a direct copy. The fingerprint retains the root of generated text even after staging replaces the expression with literal content. Display the workspace root as `.`.
- Name both endpoints and distinguish renaming a file, moving it into a directory and merging into an existing page. Report whether a merge removes the source, which keys it overwrites and any required heading shifts. Label the direction alongside the ID in text review.
- Attribute operation notes and automatic repairs to the longest matching physical file prefix at each step, including intermediate names collapsed in the final batch. A directory can literally be named `# Notes` or `@references`. Its spelling alone cannot identify a document boundary.
- Expand moved trees into file pairs and empty leaf directory pairs from `FsMove.members`. A parent implied by a child needs no extra row. Show both directory endpoints with trailing slashes, even in a mixed tree. Exclude directories from file statistics.
- Retain identity, direction and relevant warnings on edit queries. Preparation adds whole-edit totals independently of paging. Count lines before clipping. The CLI text footer for a saved edit sums the file rows already displayed and labels a partial page `Shown`. Warn when a page hides changes. Page through records using `next_skip`.
- Apply the [excerpt limits](./query-and-preview.md#trimmed-and-full-diffs) per file. Mark omissions within an excerpt independently of page truncation. Preserve absolute hunk positions, missing final newlines and relocations in complete diffs.
- Render complete patches from the compiled `FilePreview` byte images. For whole-file `raw`, use the staged after-image or `VirtualWorkspace.read_bytes` at the corresponding live source for unchanged or purely relocated files. Preserve BOM and line endings through CLI output. Normalized draft strings serve parsing and human excerpts.
- CLI `-F patch` implies `diff`. Before emitting any bytes, reject clipping, partial selection, unsupported binary changes (including NUL bytes), explicit directory effects and moves with any empty leaf. A tree whose entries are all implied by the file moves can be exported. Keep diagnostics on stderr. Applying the patch to its base must reproduce the result byte for byte in either direction.
- `apply` and `undo` return compact `ApplyResult` values. Their MCP tools set `idempotent_hint=False` because registration and GC can change relative references.

Contract trade-offs and limits:

- `purejq` and `ruamel.yaml` run in-process without sandboxing under the trusted single-user local PC assumption.
- 8-hex `EditId` gives $2^{32}$ keys (retrying on PK collision and failing with `STORE_ERROR` if exhausted).
- Hold `WorkspaceLock` throughout each `prepare`, edit-root `query`, `apply` or `undo` pass. Release it before returning for review. Live path queries use neither the lock nor `state.db`.
- `BatchSpec` adds one small IR translation layer to keep `storage/` free of `Change` dependencies.

### Read-only VFS query layer

`query_vfs` sees only the read-only `VirtualWorkspace` port. For live paths use the ordinary workspace. For pending or undone edits, `ProjectedWorkspace` overlays the compiled batch on current files, including directory membership and both ends of moves. For committed content verify the applied effects and use live files, even if an occupied restoration gap prevents undo. The overlay lasts one pass. Never persist a workspace copy or expose a mutable draft.

An edit ID alone identifies a review. A suffix selects the corresponding node, even outside the affected set. Use `-1/.` for the projected root. Use `.changes` for deleted entries and old names.

Use the same discovery, ignore, skip and size checks for both trees. Query a source snapshot and its heading ranges without building mutable `Document` or `Section` objects. `QueryRoot.parse` follows the [first-component and `./` rules](./query-and-preview.md#views-and-scope). Only the backend handles history.

Give jq exactly one object per invocation. Directory children and change lists are arrays. Page the output values after jq. A selected array counts as one value.

```py
# Defined in jq/links.py:
class LinkStatus(StrEnum):
    """Classify VFS-resolved link target status (shared pure resolver used by queries and link checks)."""

    OK = "ok"
    BROKEN_FILE = "broken_file"
    BROKEN_FRAGMENT = "broken_fragment"
    EXTERNAL = "external"
    SKIPPED = "skipped"  # Target was unreadable, oversized or part of a directory cycle


@dataclass(frozen=True, slots=True, kw_only=True)
class ResolvedLinkTarget:
    """VFS-layer resolution of a Link target string (cached during traversal)."""

    status: LinkStatus
    resolved: VfsPath | None = (
        None  # None when external (URI scheme or workspace-escaping relative path like ../outside.md) or invalid
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class VfsQuery:
    """Select and page values from one resolved root."""

    patch: bool = False
    max_lines: int | None = None  # trimmed only
    select: str | None = None  # Optional jq filter expression (via purejq)
    vars: Mapping[str, object] | None = (
        None  # CLI --arg / --argjson jq variables (omitted on MCP query)
    )
    no_ignore: bool = False  # Disable .gitignore (.git/ always excluded; CLI-only)
    exclude: tuple[str, ...] = ()
    skip: int = 0
    limit: int | None = None
    max_page_bytes: int | None = None  # Compact UTF-8 JSON items array, after jq
    selection: Selection | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        """Validate options and compile any selection once before reading the workspace."""
        ...

    def paginate(self, items: Iterator[object]) -> QueryPage[object]: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class VfsNode:
    """Structural data for one visited entry. Compute query fields separately."""

    path: VfsPath
    kind: VfsEntryKind
    name: str
    parent: VfsPath | None
    depth_fs: int
    stem: str | None = None
    suffix: str | None = None
    n_bytes: int | None = None
    title: str | None = None
    document: VfsPath | None = None
    level: int | None = None
    occurrence: int | None = None
    line: LineNumber | None = None
    end_line: LineNumber | None = None
    body_start: LineNumber | None = None
    body_end: LineNumber | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class QueryMeta:
    """Automatic scan diagnostics for broken-link audits."""

    scanned: int
    excluded: tuple[VfsPath, ...]  # Each path once in first-seen order across roots.
    skipped: tuple[str, ...]
    total: int


@dataclass(frozen=True, slots=True, kw_only=True)
class QueryPage[T]:
    """One page of selected values with optional scan diagnostics."""

    items: tuple[T, ...]
    truncated: bool
    next_skip: int | None
    meta: QueryMeta | None = None


def query_vfs(
    workspace: VirtualWorkspace,
    query: VfsQuery = VfsQuery(),
    *,
    root: VfsPath = VfsPath(),
) -> QueryPage[object]: ...
```

- Validate exclusions, limits, patch restrictions and excerpt size before use. Patch export rejects every paging option, including `max_page_bytes`, before preparing or loading an edit. Compile the expression once with its variable bindings. Preserve ordering, duplicates and jq errors.
- Reject jq `halt` and `halt_error`, including code zero, with `INVALID_QUERY`. Report the jq code without exposing its payload or terminating the host. A halted scan cannot certify a complete audit.
- Reject non-finite numbers anywhere in an emitted JSON result with `INVALID_QUERY`. Filters can still transform non-finite inputs into valid JSON values.
- When an explicit non-empty `root` does not resolve, raise `ConflictError(Reason.MISSING)`. For headings in an existing document, match the requested title independently of its ancestors and return up to five close, fully qualified paths with occurrence indices. Suggest only another frontmatter format for a missing frontmatter block.

#### Query field loading

The [jq adapter](./purejq-lazy-fields.md) implements the types, loading rules and functions in [jq.yaml](./jq.yaml). Each lookup uses the same value whether the key is literal or computed. Avoid guessing field usage by parsing jq syntax. Whole-object export may request every key. Return ordinary JSON without parser handles or loaders.

- Use the same child ordering, visibility rules and jq helpers for live, projected and draft nodes.
- List a directory directly from its filtered entries. Listing names, depths and `n_bytes` with `walk_fs` needs no document state. Allocate that state on first use and compute `n_chars` and `n_lines` from cached normalized text without Markdown parsing. Opening a heading tree needs source ranges but no metadata decode or target resolution.
- Inspect the selected file's bytes for `bom`, `newline` and `final_newline` only on demand. Share line-ending detection with `FileTextFormat.decode`. Expose mixed endings and bare CR for inspection while keeping normalized reads strict. A file without line breaks has no observed style, even though a rewrite defaults to LF.
- Use the workspace-relative spelling for lookups when an absolute input names a path inside the workspace. Apply the same rule to drafts, projected entries, link resolution, audits and backlink keys. Preserve the requested spelling and depth origin on returned nodes. Do not follow symlinks to decide path identity or expand write permissions.
- Bind the receiving file's path components once per generated step, including replay. A cached filter can write to several destinations. `md_link` and `toc` use the receiving file as their link origin. Validate explicit [link origins](./query-and-preview.md#built-in-jq-helpers) when jq evaluates them.
- Use the same heading addresses for traversal and direct link ownership. Share each written occurrence across link fields and resolve its target only on demand. Share successful results and the exact-target backlink index within one query. A skipped probe during an audit cannot mask a later required read.
- Render diffs and counts for requested rows. Reuse line work within a review. Load saved-edit operations and file statistics only when selected. Preparation still returns its required totals.

#### Query views and scan metadata

A backlink matches the exact canonical destination. Include self-links and repeated occurrences. Distinguish files from their fragments and directories from their members. Traverse descendants explicitly to aggregate links. These display rules do not narrow relocation or undo checks.

Ordinary queries return `meta=None`. A required read of an unreadable (`IO_ERROR`), invalid-UTF-8 (`DECODE_ERROR`) or oversized (`> 5 MiB`, `FILE_TOO_LARGE`) file raises `StorageError`. All queries [follow readable links](#virtual-workspace-port-and-draft).

Aggregate [audit metadata](./query-and-preview.md#audit-metadata-and-mcp-pagination) by source occurrence across evaluated scopes. Two links to the same target count separately, even on one line. A skipped target has `LinkStatus.SKIPPED`. Collect diagnostics as follows.

- Record only the topmost excluded `VfsPath`. With `no_ignore=True`, bypass `.gitignore` while honoring `exclude` and still excluding `.git/`.
- Deduplicate `"<vfs_path>: <reason>"` diagnostics by path. Cover oversized, unreadable or invalid-UTF-8 files, broken filesystem links and directory cycles, including referenced targets outside `root`.

#### Query records

Follow the [field catalogue](./jq.yaml) when choosing between an omitted key and an explicit null. Checking `has("frontmatter")` must work before the field is read.

- Serialize `VfsPath` as a canonical string without a trailing slash and enums by value. Keep the actual parent address even when a query starts below it.
- Preserve the full ancestry of a directly selected section. Compute TOC indentation relative to the query root.
- Register a loader on the document and its frontmatter node. Share the result of `Frontmatter.data()`, including `None`. Reading the outline needs only the block boundaries.
- Compute slug suffixes in document order. Count occurrences only among siblings with the same level and title. Keep resolution and slug caches local to the query pass.

## Adapter surface (CLI and MCP)

MCP alone accepts `{"op":"patch","path":"guide.md","patch":"@@\n-old\n+new"}` as a single step. Target the document after frontmatter, a direct section body or `@references`. Use `update` for frontmatter. Pass the path and patch text to [`parse_v4a`](#update-examples-and-v4a-translation). CLI `-F patch` [exports a reviewed diff](#preview-rendering-rules).

`common.py` owns `EditId`, `EditRef`, `EditRef.parse` and shared size limits. Parse [edit references](./cli-mcp-design.md#edit-references) and [query roots](./query-and-preview.md#views-and-scope) before workspace access. Never inspect file existence to disambiguate.

CLI and MCP pass validated references to the backend. Under the workspace lock the backend uses full IDs directly and calls `EditRef.resolve` on retained IDs for prefixes and positions. Dispatch and response share the resolved ID. MCP takes a string. Only the CLI suggests commands.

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
| Heading update | Check title/level (H1-H6, hierarchy preserved), ancestry, and affected bindings | Title/level `TextChange` and requested repairs | Restore title/level and bindings while preserving unrelated body edits |
| Contextual update & `patch` | Locate exact slice or gap with required hunk constraints | Exact `TextChange`(s) | Verify committed slice or both sides of deletion gap; reject ambiguity (`UNDO_FILE_CHANGED`) |
| Scoped update | Verify reviewed `old` match set unchanged on apply | Only substitutions actually made | Verify each committed occurrence and its local context before reversing; never mutate unrelated rewritten prose |
| Physical move | Verify source ownership, inventory, destination vacancy (preserving case-only renames), and reviewed link bindings | `Relocation`, exact repairs and prior destination links | Restore repaired tokens, reverse the move and reject any [newly required repair](#reference-resolution) |

For placement and case-only renames, see [move endpoints](#move-endpoints). For changes after preview, see [update scope](#update-scope) and [reference resolution](#reference-resolution).

## Live input checks

`TransactionStore.require` checks ID format, workspace ownership, presence and `busy` state. Immutable transaction states enforce lifecycle rules:

- **Pending or undone inspection and apply.** `PendingTransaction.replay(session)` checks fingerprints, effects, context and match counts. A mismatch preserves the row and requires a new review to authorize changed matches. For apply, `revalidate(session)` also captures totals before publication. Apply passes fresh `PhysicalEvidence` (including refreshed `FsMove.members` identities for rewritten moved files) to `validated.commit(evidence)`, producing `CommittedTransaction` under the same ID.
- **Committed content and retry.** `CommittedTransaction.verify_applied(session)` checks post-images without publishing. For ordered edits, reverse later steps in the draft to verify earlier results. Stop before restoring the first step's original gap. Undo needs every gap.
- **Committed changes and undo.** `CommittedTransaction.prepare_undo(session)` constructs `ValidatedUndo` for inspection or publication.
- **Three-way merge rule:** First verify identity and predicates. If live equals base, take proposed; if proposed equals base, keep live. Equality alone cannot authorize removing a donor or overwriting an occupied destination.
- **Drift caveats:** Never overwrite a surviving file with its preview copy. After drift, an occurrence number alone cannot distinguish identical siblings; if a new identical `Notes` appears before a recorded `Notes[2]`, refuse removal unless independent evidence (`GapEvidence`, `ReviewFingerprint.ambiguous_base`, or `TextSlice`) proves ownership.

| Live observation | Decision |
| - | - |
| Required file or section missing | Reject (`FILE_CHANGED` / `UNDO_FILE_CHANGED` with `Reason.MISSING`). Never search for a replacement. |
| Destination expected absent now occupied | Reject (`Reason.OCCUPIED`) before overwriting. |
| Relevant ownership and predicates unchanged | Reuse reviewed selections and compile the validated candidate from live input. |
| Unrelated content changed in the same file | Verify affected evidence and reconstruct the edit against live text, preserving independent edits. |
