# Markdown editing engine architecture

This document defines the conceptual architecture, layer boundaries, invariants, and transaction lifecycle of `mdrefit`. For concrete source module paths, see [module layout](./module-layout.md); for interleaved CLI commands, MCP tools, and flags, see [CLI and MCP design](./cli-mcp-design.md).

Read the companion docs by task:

- [Use cases](./use-cases.md) walks through user and LLM-agent workflows, previews, and deliberate limits.
- [Architecture contracts](./architecture-contracts.md) specifies the authoritative class diagrams, protocols, value types, unified error taxonomy, operation matrices, and live validation rules.
- [Architecture scenarios](./architecture-scenarios.md) traces end-to-end workflows, conflicts, and failure sequences (`S01`--`S30`).
- [CLI and MCP design](./cli-mcp-design.md) covers interleaved CLI commands, MCP tools, discriminated MCP 5-op / CLI 6-op edit schemas, flags, exit codes, output formatting, and shell pipelines.
- [Module layout](./module-layout.md) maps architectural layers onto concrete package modules and test suites.

| Section | Covers |
| - | - |
| [Objective](#objective) | Problem statement and preview-first goal |
| [Approach](#approach) | Ordered-source mental model and fixture workspace |
| [Guiding principles](#guiding-principles-least-surprise-uniformity-and-flexibility) | Least surprise, uniformity, and flexibility |
| [Layered architecture](#layered-architecture) | Eight acyclic layers, single-pass caching, and virtual tree |
| [Database and session concepts](#database-and-session-concepts) | MVCC/OCC analogies, SQLite lessons, and changeset rules |
| [Locating text after edits](#locating-text-after-edits) | Exact local-context matching rules |
| [Operation model](#operation-model) | Logical primitives, `UpdateScope`, and V4A parsing |
| [Immutable transaction lifecycle](#immutable-transaction-lifecycle-apply-undo-and-rollback) | Type-states, `WriteDependency`, and rollback flow |
| [Persistence, expiration, and independent undo](#persistence-expiration-and-independent-undo) | Global `state.db`, TTL, `busy=1`, and concurrent undo |
| [Preview and diff formats](#preview-and-diff-formats) | 5-level `DiffMode`, `files`/`ops`/`trimmed`/`full`, and ceilings |
| [Query return formats and examples](#query-return-formats-and-examples) | `VfsNode`/`ResolvedLink` schemas, templates, and CLI outputs |
| [Formatting, parsing, and workspace invariants](#formatting-parsing-and-workspace-invariants) | CommonMark H1--H6, whitespace, fences, and `.gitignore` |
| [Request boundaries](#request-boundaries) | Moves, removals, merges, lazy link resolution, and execution |
| [Risks and limits](#risks-and-limits) | Trust boundary, caps, and performance guardrails |
| [Design decisions and deliberate non-goals](#design-decisions-and-deliberate-non-goals) | `AD1`--`AD12` rationale and explicit non-goals |

## Objective

Plain file edits break relative links, churn unrelated formatting, drift when line numbers shift, and leave partial changes behind when a multi-file edit fails halfway. `mdrefit` replaces ad hoc rewrites with one virtual tree model behind a shared CLI and MCP surface supporting read-only `VfsQuery` inspection, frontmatter CRUD, literal and V4A (line-number-free diff patch format) text editing, uniform removal, and structural moves, splits, and merges.

A caller describes the desired reorganization once and receives one concise preview. Exact reversal evidence stays inside the transaction. Previews target human reviewers and LLMs: show what changes and where, highlight removals, derived link repairs, wrappers, and warnings when relevant, and include focused excerpts when wording matters.

## Approach

Treat Markdown as ordered, movable pieces of source. Documents and sections both own a direct body and ordered children; only sections have headings, and only documents can own a `Frontmatter` value. A subtree move changes its parent and position once, moving its text and rebasing its relative links to the destination. A file move changes its path, and repaired links and physical edits derive from the final arrangement.

The [Atlas workspace](../tests/fixtures/workspace) (the repository's sample documentation fixture) exercises splits, merges, moves, and link repair. See the [repository constraints](../AGENTS.md#safety-rollback-and-undo-invariants) for rollback and undo rules.

## Guiding principles: least surprise, uniformity, and flexibility

- **Least surprise:** Preserve the author's meaning with the smallest local adjustment. Already-satisfied requests change no bytes; previews show every resolved target and derived effect; exact committed evidence backs undo; conflicts and ambiguities stop before writing.
- **Uniformity:** Apply one set of rules across every VFS node kind and related operation:
  - One `Remove` operation works across sections, frontmatter, documents, opaque files, and directories.
  - Extraction undo deleting a created receiver warns on newly dangling file-level links just like forward `Remove`.
  - Extracting or copying multiple sections into an absent `.md` file uses the same `# <receiver-stem>` wrapper rule as multi-donor empty-receiver merges.
  - Every operation shares one `VfsPath` addressing model.
- **Flexibility:** Use concrete `VfsPath` addresses for targeted edits and destinations (avoiding workspace scans), paired with `VfsQuery` for read-only discovery and CLI pipes (`--from-json`, `--from-lines`) for bulk edits. Keep unique heading paths uncluttered while supporting duplicate sibling headings explicitly.

## Layered architecture

`mdrefit` separates pure virtual Markdown refactoring from physical filesystem mechanics across eight acyclic layers (see [module layout](./module-layout.md) for the exact package-level mapping enforced by static architecture checks):

```mermaid
---
config:
  flowchart:
    curve: basis
---
flowchart TD
    accTitle: mdrefit layered architecture
    accDescr: Acyclic dependencies from thin adapters through backend orchestration, persistence, query, pure virtual domain, and physical storage into core primitives.
    Adapters["Adapters (MCP / CLI)"] --> Backend["Orchestration: Backend"]
    Adapters --> Query["Read Query (walk_vfs / query_vfs / templates / meta)"]
    Adapters --> Virtual["Pure Virtual Domain (VfsDraft / Staging / Replay / References / Model / Frontmatter / V4A / Preview / Verification)"]
    Adapters --> ModelTypes["Core Primitives & Errors"]
    Backend --> Persistence["Persistence Adapter (SqliteTransactionStore)"]
    Backend --> Engine["Orchestration: Engine (Transactions / CommitCandidate)"]
    Backend --> Storage["Physical Storage & Publication (StorageSession / FileSystem / Publication / WorkspaceLock)"]
    Backend --> Virtual
    Backend --> ModelTypes
    Persistence --> Engine
    Persistence --> Storage
    Persistence --> Virtual
    Persistence --> ModelTypes
    Engine --> Storage
    Engine --> Virtual
    Engine --> ModelTypes
    Query --> Virtual
    Query --> ModelTypes
    Storage -->|"implements VirtualWorkspace"| Virtual
    Storage --> ModelTypes
    Virtual --> ModelTypes
```

Read each arrow as "may use". Return values do not introduce reverse dependencies.

| Layer | Owns | Must keep out |
| - | - | - |
| **[Adapters](./cli-mcp-design.md)** (CLI / MCP) | Wire validation (`extra="forbid"`), translating CLI `patch` via pure V4A parsing, calling `Backend` and read queries, formatting `EditResult`/`ApplyResult` and errors. | Draft objects, internal changesets, filesystem discovery, workspace `pathlib.Path`, and publication |
| **Orchestration: Backend** | `WorkspaceLock` scoping, `EditId` lifecycle, phase error translation (`FILE_CHANGED` / `UNDO_FILE_CHANGED`, passing `InputError` through), store guard entry/exit, and invoking `StorageSession.publish`. | Markdown parsing, link repair, direct `os` file writes, and physical guard inspection |
| **Orchestration: Engine** | Immutable `Transaction` type-states, `CommitCandidate`, compact `ReviewFingerprint`, planning, revalidation, and inverse orchestration using `StorageSession` and storage-neutral `BatchSpec` IR. | `pathlib.Path`, raw `FileBatch` bytes on persisted transactions, OS locks, and store SQLite I/O |
| **Persistence Adapter** (`SqliteTransactionStore`) | Global `~/.mdrefit/state.db` SQLite/`JSONB` DTO persistence (`MDREFIT_STATE_DIR` override), `WAL`, `payload_blobs`, TTL, `PRAGMA user_version` reset, and path-containment checks ([store contracts](./architecture-contracts.md#orchestration-stores-and-preview)). | `Backend` orchestration policy, Markdown parsing, and workspace file writes |
| **Read Query** | Lazy virtual traversal, `VfsNode` projection, `jq` filtering (`purejq`), built-in templates (`broken_links`, `links`, `backlinks`, `frontmatter`), and opt-in execution metadata over `VirtualWorkspace`. | `pathlib.Path`, transaction stores, and mutation state |
| **Pure Virtual Domain** | `VfsPath` addressing, CommonMark H1--H6 parsing, YAML/TOML `Frontmatter` parsing and invariants, logical staging, link safety and repairs, logical `ChangeSet`, pure virtual `verification`, and `preview` rendering (`BatchPreview`/`FilePreview`). | `pathlib.Path`, `FsEntry`, `FileIdentity`, `FileRevision`, `FileTextFormat`, `FileBatch`, `CreatedDirectories`, OS casing, `Backend`, and transaction stores |
| **Physical Storage & Publication** | `VfsPath` to workspace-relative `Path` translation, `.gitignore` rules, symlink/junction checks, BOM/CRLF encoding (LF default for new files; single-donor EOL inheritance on extract/copy), compiling `BatchSpec` into guarded `FileBatch`, exact-file digests, TOCTOU (time-of-check to time-of-use) guards, `WriteDependency` publication order, reverse-order compensation, opaque `PhysicalEvidence`, and global OS kernel locks. | `VfsPath` heading internals, Markdown semantics, link repair, `Change` domain types, and orchestration policy |
| **Core Primitives & Errors** | `MdrefitError` hierarchy, typed codes, `EditId`, size constants, and immutability helpers. | Upper-layer imports and filesystem I/O |

**Strict address boundary.** Each layer respects a sharp boundary between virtual addresses and disk paths:

- Pure Virtual Domain (including preview rendering and verification), Read Query, adapter schema/MCP/command logic, and Core Primitives use `VfsPath` exclusively, with zero workspace `pathlib.Path` or physical-storage imports.
- `Engine` has zero `pathlib.Path` imports and passes storage-neutral `BatchSpec` IR (plus opaque `FileBatch`/`PhysicalEvidence` handles) to `StorageSession`, keeping domain `Change` types out of Physical Storage.
- `Backend` coordinates `WorkspaceLock`, `SqliteTransactionStore`, and `StorageSession` (the port interface implemented by `FileSystem`).

For example, `VfsDraft.resolve` passes `docs/guide.md/# Guide/## Setup` as a `VfsPath`. The `VirtualWorkspace` port identifies `docs/guide.md` as a document and returns normalized text while privately caching physical identity and encoding guards. All edits, link bindings, and `ChangeSet` entries stay in `VfsPath`. Only when compiling `BatchSpec` into `FileBatch` does `StorageSession` map final outputs to `Path("docs/guide.md")`; never convert a full virtual address to a disk path or guess the document boundary from a suffix.

**Single-pass sessions and within-pass caching.** Each `prepare`, `preview_transaction`, `apply`, `undo`, or `query` call opens a fresh lazy `StorageSession` (and `VfsDraft` for edits) with no simultaneous whole-filesystem snapshot:

- Files load lazily on demand rather than being copied upfront.
- Within one pass, `mdrefit` assumes no concurrent external mutations during planning, staging, or querying and caches observed facts in memory so nothing is re-read or re-parsed:
  - Physical entries, directory listings, `.gitignore` rules, and file reads.
  - Parsed `Document` trees, `ParsedSource` headings/slugs, syntactic `Link` tuples, VFS `ResolvedLinkTarget` results, and derived address/anchor/occurrence maps for unchanged documents.
- Pass caches are discarded when the pass returns; immutable evidence lives in the transaction record.
- `StorageSession.publish` still runs live pre-replace TOCTOU guard checks before each visible write to catch external editors bypassing `WorkspaceLock`.

**Publishing through storage.** Preview never writes workspace files. On apply or undo, `Backend` revalidates the whole group, opens a scoped store publication guard (`publication(edit_id)`) persisting `busy=1` before any write, and submits the fresh candidate's guarded `FileBatch`:

1. `StorageSession` checks physical guards and creates missing parents, recording only directories it created.
2. `StorageSession` stages text beside each destination, flushes and closes streams, and rechecks ownership before each visible write.
3. `StorageSession` publishes receivers before removing donors (`WriteDependency` topological ordering), runs verified owned-directory cleanup, and returns finalized opaque `PhysicalEvidence` with post-write revisions and compact digests.
   - `Backend` then commits the next immutable state (`guard.complete_commit(committed)`) or deletes the row and cascading `payload_blobs` on undo (`guard.complete_undo()`).
4. On failure or cancellation, `StorageSession` compensates completed writes in reverse order, removes staged files, and deletes verified, empty, owned directories deepest first. It preserves other writers' content and reports `MANUAL_RECOVERY` with uncertain paths if restoration cannot be proven.

This is ordered publication, with no promise of atomic visibility across files or crash durability.

### Virtual filesystem and frontmatter

Each planning or query pass operates on a virtual tree. A `VfsEntry` pairs a `VfsPath` with its `VfsEntryKind`. Children load lazily on demand while physical origins remain private to the storage layer. The empty path names the workspace root.

Solid edges show physical directory entries. Dashed edges show virtual children parsed from one Markdown file:

```mermaid
flowchart TD
    accTitle: Virtual filesystem tree
    accDescr: Physical directories and files connected by solid edges, with virtual frontmatter and nested heading sections connected by dashed edges.
    W["Workspace root"] --> D["docs/"]
    D --> F["installation.md"]
    D --> A["archive.md/"]
    A --> L["image.png"]
    F -.-> M["@frontmatter.yaml"]
    F -.-> I["## Installation"]
    I -.-> N["### Notes"]
    I -.-> E["### Examples"]
```

1. Listing `docs` discovers `installation.md` and `archive.md/`. Storage identifies `archive.md` as a directory despite its suffix and leaves its children unloaded.
2. Resolving `docs/installation.md/## Installation/### Notes` reads and parses only `installation.md`. Its `Frontmatter` and sections have virtual addresses sharing one file. Listing `Installation` returns `Notes` and `Examples` from memory.
3. Listing `docs/archive.md` discovers `image.png`, an opaque leaf whose bytes are never opened during discovery or queries.

A document acts as a root without a heading. Its preamble (`Fragment.PREAMBLE`) is the introduction after frontmatter and before the first heading, or all remaining Markdown in a headingless file. There is no `@preamble` entry.

**Immutable `Frontmatter` value object.** Leading YAML (`---`, closing `---` or `...`) or TOML (`+++`) blocks parse once into `Document.frontmatter: Frontmatter | None`:

- `Frontmatter` owns its delimiter lines, interior text, and LF/premature-closure validation (`with_interior`).
- `data() -> frozendict[str, object] | None` lazily returns deeply frozen data parsed via `ruamel.yaml` (strict YAML 1.2 safe mode) and stdlib `tomllib`.
- Frontmatter is excluded from link discovery and `FILE_LINK` repair. `insert` rejects missing target files (`new.md/@frontmatter.yaml`), and `Move` rejects `@frontmatter.*`.

**Heading addressing.** Use the heading level's hash marks, one space, and the parsed title as the virtual name while preserving Setext or ATX source separately. Follow actual parentage even when levels skip. Count duplicate siblings from one under the same parent (`[1]`/`[2]`), omitting `[1]` for unique headings; after drift, an index alone never proves identity.

Structured `VfsPathPart` values are authoritative, while string notation uses `/` between parts, `[2]` for duplicate siblings, and backslash escapes for literal `/`, `[`, `]`, and `\` (for example, `## Input\/Output`). Multi-line Setext headings cannot be moved or extracted.

Canonical `VfsPath` strings are trailing-slash-free (`docs`, `docs/guide.md`). `VfsPath.parse` accepts and normalizes a single unescaped trailing `/` on physical paths (such as `docs/` -> `docs`) while rejecting:

- Lone `/`, `//`, and trailing `/` on virtual heading or metadata segments.
- Escaped-backslash trailing slashes, malformed escapes, zero occurrences, absolute paths, traversal, empty interior components, and occurrence selectors on physical entries.

Never normalize a heading as a physical path. For the flat `VfsNode` and `.links[]` fields exposed to `jq`, pagination envelopes, and CLI/MCP query output examples, see [query return formats and examples](#query-return-formats-and-examples).

## Database and session concepts

The workspace plays the role of a database and each section is an ordered record. Because Markdown files lack stable primary keys, modeling each section as an ordered record lets the engine track position, ownership, and surrounding gaps instead of fragile line numbers.

The immutable base is inspired by [MVCC snapshots](https://www.postgresql.org/docs/current/transaction-iso.html) without a version chain. [Optimistic concurrency control](https://learn.microsoft.com/en-us/ef/core/saving/concurrency) (OCC) checks assumptions at publication, and as with [conflict ranges](https://apple.github.io/foundationdb/developer-guide.html), negative lookups matter: a newly added duplicate sibling invalidates an unindexed selection.

| Concept | Application |
| - | - |
| Immutable base and private overlay | Each pass edits a private `VfsDraft`. Later steps in the same group see earlier writes. Discarding a draft leaves the workspace untouched. |
| Logical read and write sets | Record only the facts that affected the decision and the net record changes. Reading a file does not make every unrelated line a dependency. |
| Three-way validation | Compare base, proposed, and live values for each affected record. Rebuild physical output against live text. |
| Predicate checks | Recheck uniqueness, absence, placement, and link targets even when selected text is unchanged. Materialize CLI piped selections to concrete `VfsPath`s once at preview. |
| Invertible changesets | Derive the inverse from actual committed effects and exact local context. |
| Deferred constraints | Check final structure and links after the group. Reject unsafe operations such as cycles immediately. |
| Independent transactions | Look up one transaction by workspace and ID. For surviving text edits, a later edit elsewhere in the same file leaves earlier transactions eligible for apply and undo (relocations and consumed merge donors enforce stricter identity/membership checks). |
| Ephemeral secondary index | Bind incoming links once per planning pass in `ReferenceIndex` and discard it with the draft. Uses the OS page cache plus a lossless `](` / `]:` pre-filter and per-`Document` caches keyed by immutable text (no persistent link cache). |
| Operation-specific conflicts | Validate the facts each operation needs. Enforce strict reviewed-only repairs uniformly across both structural transfers and physical relocations (reject newly required unreviewed repairs with `FILE_CHANGED` / `UNDO_FILE_CHANGED`). |
| Ordinary copies first | Copy affected documents privately inside the draft; avoid persistent structural sharing unless benchmarks demand it. Per-record `TextSlice.source` deduplication applies only at serialization. |

### SQLite session lessons

- [Finish selection before mutation](https://sqlite.org/isolation.html): materialize all matches for a substitution or repair pass before splicing so replacing `a` with `aa` visits each original match once.
- [Cooperative workspace lock](https://sqlite.org/lockingv3.html): mutating and preview-by-ID passes (`prepare`, `preview_transaction`, `apply`, `undo`) acquire `~/.mdrefit/locks/<sha256(canonical_workspace)>.lock` (`filelock`, `MDREFIT_STATE_DIR` override) for the duration of the pass.
  - Read-only `query` runs lock-free.
  - Kernel locks auto-release on process crash with no lock files inside user workspaces and are never held across the review pause between `prepare` and `apply`.
  - Pre-replace ownership checks catch external editors that bypass the lock.
- [Alias and saved-input hygiene](https://sqlite.org/howtocorrupt.html): reject two physical names resolving to one affected file when they would defeat ownership checks. Validate deserialized store paths against the current workspace root before use.
- Separate the private in-memory draft, global SQLite state DB (`~/.mdrefit/state.db`), and transient staging files beside targets (removed immediately after publication or verified compensation). Preserve recovery diagnostics in `~/.mdrefit/state.db` when restoration is uncertain.
- Unlike SQLite's [atomic commit](https://sqlite.org/atomiccommit.html), multi-file Markdown publication can be partially visible to outside readers. Promise guarded reverse-order compensation only -- no `fsync`, crash recovery, or workspace-file WAL (distinct from SQLite's own `WAL` journaling inside `state.db`).

### Changeset rules

Borrow [SQLite session changeset semantics](https://sqlite.org/sessionintro.html) for the virtual domain. Because Markdown lacks stable primary keys, use object identity inside a draft and explicit structural/contextual evidence across passes.

| Rule | Meaning |
| - | - |
| First touch and final state | On first modification, capture the record's original value or absence. Compare with final state after repairs, reuse snapshot slices, and omit cancelled net no-ops. |
| Intent vs. net effect | An `Operation` expresses intent; a `Change` describes net effect. Retain requested operations for revalidation without logging intermediate mutations. |
| Symmetric endpoints | Use symmetric before/after endpoints across text, subtree, wrapper, and physical changes. Relocations record source and destination. |
| Scoped validation | Validate only fields read or changed and their predicates. A parent record does not own unrelated descendant edits by default. |
| Unified error taxonomy | Classify expected failures consistently through `MdrefitError` (`InputError(InputErrorCode)`, `ConflictError(Reason)`, `StorageError(StorageErrorCode)`, `TransactionError(TransactionCode)`, and `CommitError`). |
| Direct vs. derived effects | Separate direct edits from derived effects (`wrapper`, `repair links`, `separator`) in previews -- tagged `derived` in `files` mode and listed per file in `ops` mode. Store each effect once; origin never weakens ownership checks. |

**First touch and final state.** Record each value before mutating it (including original placement when detaching a subtree). Never keep a mutable node as its own before-image. Coalesce transitions only within one transaction:

| Draft transitions for one record | Net effect |
| - | - |
| Absent to A to B | Insert B |
| A to B to C | Update A to C |
| A to B to absent | Delete A |
| Absent to A to absent, or A to B to A | None if placement, source, and all other effects return to baseline |

Retain read dependencies needed by surviving effects even if an intermediate write vanished. `ChangeSet.inverse_targets()` reverses write order and swaps owned endpoints so multi-step edits unwind in reverse dependency order.

## Locating text after edits

For both contextual and scoped edits, verify the reviewed before-image on apply and the committed after-image with exact local context on undo. Use `difflib` for preview display only -- never decide ownership by fuzzy similarity or nearest offset.

| Principle | Decision | Rule |
| - | - | - |
| Resolve owner first | Adopt | Resolve the document, ancestor chain, and owning fragment before searching its text. Never fall back to another owner. Whole-document `ALL` replacements retain their reviewed ranges. |
| Exact local context | Adopt | Keep exact source and adjacent local context from the owning fragment on each side of the change, using explicit owner boundaries at edges. |
| Exact committed undo | Adopt | Require exact committed match + local context on undo for both contextual and scoped edits. Never rewrite unrelated newly authored prose containing the same word. |
| Uniform gap representation | Adopt | Represent insert, delete, and update as replacements. An empty side denotes a gap identified by its neighbors, never a search for an empty string. |
| Disjoint splice batching | Adopt | Locate candidates, verify ownership and preconditions, then splice validated disjoint ranges together. |
| Fuzzy error hints | Defer | Consider approximate matches for error diagnostics only if exact conflict messages prove insufficient. |
| Separate read predicates | Adopt | Reuse write-set evidence while keeping independent read predicates (selector uniqueness, vacancy, link bindings). |
| No fuzzy authorization | Reject | Never authorize apply or undo by fuzzy similarity, nearest offset, or automatic indentation guessing. |

For example, deleting `"blue "` (including its trailing space) from `a blue door` leaves `a door`. Undo restores `"blue "` immediately before `door` after verifying both neighbors. If live text reads `a red door`, the gap is occupied; reject undo (`UNDO_FILE_CHANGED`) and preserve the new wording.

## Operation model

| Topic | Decision |
| - | - |
| Primitives and surface | Express backend mutations through the four logical `Operation` primitives (`Move`, `Insert`, `Remove`, `Update`) and expose five lean MCP edit operations (`move`, `copy`, `insert`, `remove`, `update`) plus CLI `patch` (six CLI edit operations). |
| Uniform copy mapping | `copy` maps uniformly to `Insert(content=source_path, ...)` across sections, frontmatter, Markdown documents, opaque files, and directories, keeping inbound links on the untouched source while rebasing outbound relative links inside copied Markdown (preserving intra-copy links). |
| Physical vs. heading rename | Rename a physical entry with `Move`; rename a heading with `Update(scope=HEADING)`. Repair references from final addresses when `repair_links=True`. |
| Scoped and contextual updates | Use `Update` for scoped literal substitutions and contextual text edits (including insertions and deletions). |
| Match cardinality | Omitted `context` selects all eligible matches; explicit empty `UpdateContext()` (zero before/after strings) requires exactly one unique match. |
| Owner and scope | `VfsPath` selects the owner; `UpdateScope` selects eligible content (`ALL`, `PROSE`, `BODY`, `HEADING`, `FILE_LINK` -- see [Update scope](./architecture-contracts.md#update-scope)). |
| V4A parser origin | Adapt only the V4A update parser from OpenAI Agents SDK `apply_diff.py` (retaining its MIT notice, zero SDK dependency). |
| V4A patch translation | `patch` translates one V4A patch into ordered contextual `BODY` `Update` operations against one `Section` owner, or `UpdateScope.ALL` (`Fragment.DOCUMENT`, full post-frontmatter Markdown) against one `Document` owner, before planning; syntax errors raise `InputError(INVALID_OPERATION)` and stale hunks reject the whole request. |
| Concrete selectors & pipes | Use concrete `VfsPath` (`target` or `source`, accepting a single path or list of paths) for all edit selectors and destinations; bulk selection runs via MCP `query(...)` followed by explicit lists, or CLI `mdrefit query` / `fd` / `rg -l` pipes (`--from-json`, `--from-lines`) materialized once at preview (see Predicate checks in [Database and session concepts](#database-and-session-concepts)). |

See [architecture contracts](./architecture-contracts.md#core-signatures) for class diagrams, signatures, [Move endpoints](./architecture-contracts.md#move-endpoints), [Update scope](./architecture-contracts.md#update-scope), [Update examples and V4A translation](./architecture-contracts.md#update-examples-and-v4a-translation), [Operations and compensation](./architecture-contracts.md#operations-and-compensation), and [Live input checks](./architecture-contracts.md#live-input-checks).

## Immutable transaction lifecycle, apply, undo, and rollback

Transactions use **immutable type-states** rather than mutable lifecycle flags or runtime call-order checks. A `ChangeSet` describes a transition; possessing a changeset proves nothing about disk publication.

| Type-state | What it holds | Valid transitions |
| - | - | - |
| `PendingTransaction` | Reviewed concrete `operations`, `effects: ChangeSet`, options (`repair_links`, `include_ignored_glob`), and compact `ReviewFingerprint` (relocation member inventories, merge donor digests, `ambiguous_base`; no `FileBatch` across the review pause) | `.revalidate(session) -> ValidatedCommit` (used by `apply` and read-only pending re-preview via `prepare_edit(edit_id=...)`), or `undo` discards it immediately (deletes the row and cascading `payload_blobs`, returning `status="discarded"` with zeroed stats and zero workspace-file writes). |
| `ValidatedCommit` | Freshly validated `CommitCandidate` (effects + compiled `FileBatch`) tied to this `PendingTransaction` | Publish batch once under store publication guard, then `.commit(evidence) -> CommittedTransaction`. `apply` returns compact `ApplyResult` (`status="applied"`, files-only single-bucket `FileChangeStats`, `replacements`, `warnings`). |
| `CommittedTransaction` | Reviewed `operations`, committed `ChangeSet` (`effects`), and opaque compact `PhysicalEvidence` (no forward `FileBatch`) | `.verify_applied(session) -> None` (write-free retry returning `status="verified"` with zeroed stats) or `.prepare_undo(session) -> ValidatedUndo` (used by `undo` and read-only undo preview via `prepare_edit(edit_id=...)`). |
| `ValidatedUndo` | Freshly validated inverse `CommitCandidate` tied to this `CommittedTransaction` | Publish inverse batch once under store publication guard, then `guard.complete_undo()` deletes the row and cascading `payload_blobs`. `undo` returns compact `ApplyResult` (`status="undone"`, `FileChangeStats`, `warnings`). |

The diagram below depicts persisted transaction states (transient in-memory `ValidatedCommit` and `ValidatedUndo` tokens exist only during one locked pass):

```mermaid
stateDiagram-v2
    accTitle: Transaction lifecycle state machine
    accDescr: Transitions between Pending, Committed, Busy manual-recovery, Expired, and deleted terminal states.
    [*] --> Pending : preview registered
    Pending --> [*] : undo discards (delete row & blobs)
    Pending --> Expired : TTL elapsed (1 day)
    Pending --> Pending : apply rejected or compensated
    Pending --> Committed : published
    Committed --> Committed : verify retry (zeroed stats)
    Committed --> Committed : undo rejected or compensated
    Committed --> [*] : undo succeeded (delete row & blobs)
    Committed --> Expired : TTL elapsed (1 day)
    Expired --> [*] : swept (undo returns noop)
    Pending --> Busy : uncertain apply outcome (MANUAL_RECOVERY)
    Committed --> Busy : uncertain undo outcome (MANUAL_RECOVERY)
    Busy --> [*] : cleared via gc --include-busy
    note right of Busy
        Exempt from automatic TTL cleanup.
        Blocks replay; stores uncertain_paths.
    end note
```

Each `prepare`, `preview_transaction`, `apply`, or `undo` pass runs under `WorkspaceLock` (`~/.mdrefit/locks/<sha256(canonical_workspace)>.lock`), and `prepare_edit(edit_id=...)` never resets `updated_at` or modifies active state. Key ID and retry rules (see the [store lifecycle matrix](./architecture-contracts.md#orchestration-stores-and-preview) for exact error precedence):

- Committed `apply` retry returns `status="verified"` with zeroed stats and zero disk writes.
- Genuinely absent valid 8-hex `undo` returns `ApplyStatus.NOOP` with zeroed stats idempotently (no tombstones). Wrong-workspace IDs raise `EDIT_EXPIRED`, malformed IDs raise `InputError(INVALID_OPERATION)`, and `busy=1` rows raise `MANUAL_RECOVERY`.
- `apply` and `prepare_edit(edit_id=...)` raise `InputError(INVALID_OPERATION)` on malformed IDs and `EDIT_EXPIRED` on absent, expired, or wrong-workspace valid 8-hex IDs.

A rejected or fully compensated attempt leaves the prior transaction state intact and clears `busy`. On `preview_transaction`, `apply`, and `undo`, `Backend` translates logical `ConflictError` into `TransactionError(FILE_CHANGED / UNDO_FILE_CHANGED, reason=...)`; `prepare` propagates `ConflictError` directly, and every phase passes `InputError` through unchanged.

**Strict `FileIdentity` vs. logical validation.** Surviving text files revalidate logically from `ChangeSet` evidence across independent edits and external atomic saves (no cross-transaction guard refreshing). Strict physical `FileIdentity` (OS device/inode identity, distinct from content-hash `FileRevision`) checks apply at four storage boundaries:

1. `StorageSession.publish` live TOCTOU guards
2. `FsMove.members` (recorded entry inventory of a relocated subtree, refreshed in `PhysicalEvidence` after publication rewrites)
3. Absent destinations
4. `CreatedDirectories` cleanup

**Topological receiver-before-donor ordering (`WriteDependency`).** For cross-file text transfers, publication orders unmoved receivers before modifying donors and reverses completed steps on failure so a failed write or cancellation never loses both copies. Pre-replace TOCTOU checks verify identity and bytes before writing, and each published file is verified immediately after replacement; redundant post-batch re-reads of unrelated files are omitted.

```mermaid
flowchart TD
    accTitle: Guarded publication and compensation flow
    accDescr: Validation, scoped busy guard, ordered publication, reverse-order compensation, and manual recovery fallback.
    Start["Revalidate intent or inverse"] --> Valid{"Evidence holds?"}
    Valid -->|No| Drop["Discard draft; keep prior state"]
    Valid -->|Yes| Guard["Enter publication(edit_id) (busy=1)"]
    Guard --> Publish["Publish guarded FileBatch & verify each written file"]
    Publish -->|Failed before visible change| Clear["Clear busy; keep prior state"]
    Publish -->|Files verified| Cleanup["Run owned directory cleanup & collect warnings"]
    Cleanup --> Commit["Guard completion: complete_commit (busy=0) or complete_undo (delete row & blobs)"]
    Publish -->|Late conflict, error, or cancellation after writes| Restore["Compensate completed steps in reverse"]
    Restore -->|Verified| Clear
    Restore -->|Uncertain| Manual["Keep busy=1; raise MANUAL_RECOVERY with paths"]
    Commit -->|Store failure after publication| Manual
```

## Persistence, expiration, and independent undo

Every successful preview registers an immutable `PendingTransaction` in the global `SqliteTransactionStore` (`~/.mdrefit/state.db`, `MDREFIT_STATE_DIR` override; SQLite `3.45+`) and returns an 8-hex `EditId`. No `.mdrefit/` folder or lock file is created inside user workspaces. See [store contracts](./architecture-contracts.md#orchestration-stores-and-preview) for exact PRAGMAs, DDL, DTO fields, and the full lifecycle edge-case matrix.

- **Concurrency and non-blocking sweeps:** SQLite write transactions stay brief and never span workspace filesystem I/O. Opportunistic sweeps inside `register()` target only the active locked workspace and defer silently on `SQLITE_BUSY`; full compaction (`VACUUM`) runs strictly in `mdrefit gc`.
- **Expiration and immediate deletion:** Rows expire after the 1-day default TTL (`DEFAULT_TRANSACTION_TTL`), and both committed `undo` and pending discard delete the row and cascading `payload_blobs` immediately (no tombstones). See the [store lifecycle matrix](./architecture-contracts.md#orchestration-stores-and-preview) for malformed, wrong-workspace, absent-ID `NOOP`, and pure-read rules.
- **Recovery and locked cleanup:** `publication(edit_id)` persists `busy=1` before any write and exempts active recovery rows from TTL sweeps; clear them via single-workspace CLI `mdrefit gc --include-busy` (`--include-busy --all` is rejected; clearing does not undo partial disk changes). See [store contracts](./architecture-contracts.md#orchestration-stores-and-preview).
- **Compact `JSONB` & binary-only `payload_blobs`:** Transactions serialize compact Pydantic DTOs (no `FileBatch` across pauses; deduplicated `TextSlice.source`) into non-null `JSONB`, keeping only binary `RemovedFile.raw` bytes in `payload_blobs` under the unified `20 MiB` cap (`StorageError(FILE_TOO_LARGE)`).
- **Single `PRAGMA user_version` reset:** On version mismatch, `SqliteTransactionStore` fails closed with `StorageError(STORE_ERROR)` if any `busy=1` row exists; otherwise it recreates tables, stamps `PRAGMA user_version`, and logs a warning to `stderr` / Python logging (never MCP `stdout`).

### Independent previews and undo by ID

Creating or applying a second transaction on the same file never invalidates earlier transactions. Each transaction validates its own logical evidence against live text and builds its write against the current file:

| Call in order | `## Installation` | `## Configuration` |
| - | - | - |
| Preview 1 (`b204c18a`): `First text` -> `Longer first text` | First text. | Second text. |
| Preview 2 (`091af32d`): `Second text` -> `Updated second text` | First text. | Second text. |
| Apply `b204c18a` | Longer first text. | Second text. |
| Apply `091af32d` | Longer first text. | Updated second text. |
| Undo `b204c18a` | First text. | Updated second text. |
| Undo `091af32d` | First text. | Second text. |

Both apply orders and both undo orders succeed. If two edits modify the same sentence incompatibly, the second apply (or conflicting undo) rejects (`FILE_CHANGED` / `UNDO_FILE_CHANGED`) without disturbing the other transaction.

## Preview and diff formats

`CommitCandidate.render_preview(preview=PreviewOptions())` returns `Diff(summary, diff, diff_stats)` controlled by `PreviewOptions(diff, files, max_lines, untruncated)`. Line stats use standard **`+A -R`** (added / removed lines, matching `git diff --numstat` and GitHub):

- `Backend.prepare` and `Backend.preview_transaction` return `EditResult` populated from that `Diff` (MCP serializes `PreviewResponse`), with `summary: str` and `diff: str` as separate fields.
- On `PreviewMode.UNDO_PREVIEW`, `ValidatedUndo.inverse` is already inverted and rendered directly without double inversion across all five modes (`summary`, `diff`, `+A -R`, `stats`, `diff_stats`).
- **`warnings` appear in all modes** (written to stderr in CLI `-F patch` so stdout stays a valid patch).
- `apply` and `undo` return compact `ApplyResult` values (`status`, single-bucket `FileChangeStats`, `replacements`, `warnings`) fixed at the `stats` level with no `summary` or `diff`.

### `DiffMode` modes

| Level | `DiffMode` | Wire value | Default for | `summary` | `diff` | Defaults & ceilings |
| - | - | - | - | - | - | - |
| 1 | `STATS` | `"stats"` | `apply` / `undo` (opt-in on `prepare`) | `""` (totals only via `stats`, `replacements`, `diff_stats`, `warnings`) | `""` | Rejects `files` and `max_lines` (`InputError(INVALID_OPERATION)`) |
| 2 | `FILES` | `"files"` | **`prepare` / `prepare_edit`** | One line per touched file from workspace root with `+A -R` and tags, plus `replacements: <N>` when applicable | `""` | Filterable via `files`; rejects `max_lines`; `40,000`-char ceiling |
| 3 | `OPS` | `"ops"` | Opt-in on `prepare` / `prepare_edit` | Per-file paths + `+A -R` + tags plus indented list of logical ops applied to each file | `""` | Filterable via `files`; rejects `max_lines`; `40,000`-char ceiling |
| 4 | `TRIMMED` | `"trimmed"` | Opt-in on `prepare` / `prepare_edit` | Same compact `files` list | Compact per-file unified hunks (`1` context line) with **middle elision** | `3` head + `3` tail lines per contiguous `+`/`-` run (`>= 8` lines elide); default `max_lines=40` (`1..500`); `40,000`-char ceiling |
| 5 | `FULL` | `"full"` | Opt-in on `prepare` / `prepare_edit` | Same compact `files` list (omitted in CLI `-F patch`) | Standard `git apply` / `patch -p1` unified diff (`3` context lines) | Inline default `max_lines=40` (`1..500`), `40,000`-char ceiling; **untruncated** in CLI `-F patch` |

### `files` and `ops` summary layouts

`files` (default for `prepare`) lists one line per touched file with workspace-relative path, `+A -R` line counts, and status tags (`new`, `deleted`, `moved`, `derived`, `binary`, `removed dir`):

```text
guide.md (+0 -18)
tutorials/setup.md (+18 -0, new)
README.md (+1 -1, derived)
```

Other compact forms: `docs/a.md -> archive/a.md (+2 -2, moved)`, `docs/assets/logo.png (binary, -42010 B)`, and `docs/legacy/ (removed dir, 4 files)`.

`ops` adds an indented per-file list of logical operations (moves, merges, inserts, removals, heading renames, updates, wrappers, link repairs, separator adjustments):

```text
guide.md (+0 -18)
  - move: # Guide/## Installation -> tutorials/setup.md/# Installation
tutorials/setup.md (+18 -0, new)
  - insert from move: # Installation
README.md (+1 -1, derived)
  - repair links (1)
```

If a changeset has no writes and the batch is empty, low-level `render_preview()` falls back to `No changes.` (`Backend.prepare` rejects no-op edits before registering a transaction). Links and images rebased inside a moved subtree belong to that subtree's final content without creating overlapping text edits; exact rebased spellings appear in `trimmed` and `full` diffs.

### `trimmed` and `full` diff bodies

`trimmed` uses `1` context line and elides the middle of long contiguous `+` or `-` runs (keeping `3` head and `3` tail lines; runs of `<= 7` lines print in full, `>= 8` lines print `... (N lines omitted) ...`) so multiple touched files stay visible within one preview:

```text
--- guide.md
+++ guide.md
@@ -10,40 +10,1 @@
 # Guide
-## Installation
-Install using uv:
-Run `uv sync`.
-... (33 removed lines omitted) ...
-See the CLI reference for flags.
-Verify with `uv run pytest`.
-Done.

--- /dev/null
+++ tutorials/setup.md
@@ -0,0 +1,40 @@
+# Installation
+Install using uv:
+Run `uv sync`.
+... (34 added lines omitted) ...
+See the CLI reference for flags.
+Verify with `uv run pytest`.
+Done.

--- README.md
+++ README.md
@@ -3,3 +3,3 @@
-See [Install](guide.md#installation).
+See [Install](tutorials/setup.md#installation).
```

`full` emits standard `git apply` / `patch -p1` compatible unified diffs (`3` context lines):

- `diff --git a/<path> b/<path>`, `--- a/<path>`, `+++ b/<path>` (or `/dev/null` for creation/removal).
- `new file mode 100644` / `deleted file mode 100644`, and `rename from <src>` / `rename to <dst>` for relocations (including moves that also edit links inside the moved file).
- Restored absolute `@@` line numbers after margin trimming, and `\ No newline at end of file` when a file lacks a trailing newline.
- Binary file additions, deletions, and changes emit standard `Binary files a/... and /dev/null differ` notices rather than base85 GIT binary payloads; empty file creations and removals emit `(empty file created)` / `(empty file removed)`.
- To save an untruncated patch file on disk, run `mdrefit prepare EDIT_ID -F patch > edit.patch` (`-F patch` implies `--diff full` with `PreviewOptions(diff=DiffMode.FULL, untruncated=True)`; stdout contains pure patch text with no `summary`, ANSI colors even under `--color always`, or line/char cap; warnings go to stderr).

### Filtering, ceilings, and `diff_stats`

- **`files` (`--file PATH`):** Filters displayed entries and diff hunks to matching file paths or directory prefixes across `BatchPreview.files`, `BatchPreview.relocations` (source or destination), and `removed_directories` in `files`, `ops`, `trimmed`, and `full`.
  - `stats`, `diff_stats`, and `warnings` remain full-transaction.
  - Passing `files` with `diff="stats"`, an empty `files=[]`, or a filter matching zero affected files raises `InputError(INVALID_OPERATION)` in `Backend.prepare` before registering a pending transaction.
- **`max_lines` (`--max-lines N`, CLI-only):** Overrides the default `40`-line whole-preview diff cap in `trimmed` and `full` (valid range `1..500`; rejected with `stats`, `files`, `ops`, or `untruncated=True`). Truncated diffs append `... [truncated at <N> lines]`.
- **Character ceiling:** Total inline preview text caps at `40,000` characters, truncating with `... [truncated at 40000 characters]` (not applied to CLI `-F patch`).
- **`diff_stats`:** Always reports complete transaction line counts as `"+<added> -<removed> lines"` (even in `stats`/`files`/`ops` or when truncated), appending `"\nPreview truncated."` whenever an inline line or character cap triggers.

## Query return formats and examples

MCP `query` (8-param daily subset) and CLI `mdrefit query` run over the read-only VFS query layer (`query_vfs`; see [Read-only VFS query layer](./architecture-contracts.md#read-only-vfs-query-layer)). Both expose the same flat `VfsNode` and `ResolvedLink` schemas.

### `VfsNode` and `ResolvedLink` schemas

When `select=None` and no template is active, `query_vfs` emits compact 2--4 key summaries via `VfsNode.to_summary()`:

- `directory`: `{"path": ..., "kind": "directory"}`
- `file` or unopened `document` (`heading_depth=0`): `{"path": ..., "kind": ..., "size": ...}`
- Opened `document`, `frontmatter`, or `section`: `{"path": ..., "kind": ..., "line": ..., "end_line": ...}`

Supplying `select` passes the full non-null `VfsNode.to_record()` object into `jq` (`select="."` returns full non-null records; omitted keys evaluate to `null`). `ResolvedLink` always keeps its fixed 8 keys. `slurp=True` collects objects into one JSON array on read-only queries, and CLI `--arg` / `--argjson` bind `$name` variables.

> **Important (`heading_depth` filter vs. `.heading_depth` field):** On a returned `VfsNode`, `.heading_depth` is **absolute** inside the document (`0` physical entry, `1` frontmatter or root heading, `2+` nested headings). By contrast, the `heading_depth` **query filter** bounds descent **relative** to a `SECTION` root (`heading_depth=0` on a section returns that section alone with no subsections).

| Field | Type | Populated on | Description |
| - | - | - | - |
| `.path` | `string` | All | Canonical trailing-slash-free `VfsPath` (`""` for workspace root). |
| `.kind` | `string` | All | `"directory"`, `"document"`, `"section"`, `"frontmatter"`, or `"file"`. |
| `.name` | `string` | All | Entry name (`"guide.md"`, `"## Setup"`, `"@frontmatter.yaml"`, `"image.png"`, or `""` for root). |
| `.parent` | `string or null` | Non-root | Parent `VfsPath` (`null` on workspace root). |
| `.fs_depth` | `int` | All | Physical directory depth from query `root` (`0` for `root`; bounded by query `max_depth`). |
| `.heading_depth` | `int` | All | Absolute virtual depth inside a document (`0` physical, `1` frontmatter or root heading, `2+` nested headings; see callout above). |
| `.stem` | `string or null` | `document`, `file` | Filename without its final suffix. |
| `.suffix` | `string or null` | `document`, `file` | File extension (for example `".md"`, `".png"`). |
| `.size` | `int or null` | `document`, `file` | Physical byte size on disk. |
| `.document` | `string or null` | `document`, `frontmatter`, `section` | Owning Markdown document `VfsPath`. |
| `.title` | `string or null` | `section` | Parsed heading title without `#` markers. |
| `.slug` | `string or null` | `section` | GitHub-style CommonMark anchor slug (including `-1`, `-2` duplicate suffixes). |
| `.level` | `int or null` | `section` | CommonMark heading depth (`1`--`6`). |
| `.occurrence` | `int or null` | Duplicate `section` | 1-based sibling index when duplicate siblings share title and level (`null` when unique). |
| `.line`, `.end_line` | `int or null` | `document`, `frontmatter`, `section` | 1-based inclusive source line span (populated when the document is opened). |
| `.body_start`, `.body_end` | `int or null` | `document`, `frontmatter`, `section` | 1-based inclusive line span of direct owned body, preamble, or frontmatter interior (`null` when empty or unopened). |
| `.frontmatter` | `object or null` | `document`, `frontmatter` | Parsed YAML 1.2 or TOML mapping (`null` when absent, invalid, non-mapping, or unopened; auto-loads when referenced in `select`, even with `heading_depth=0`). |
| `.content` | `string or null` | `document`, `frontmatter`, `section` | Full rendered document, section subtree, or frontmatter interior (lazy; loaded when referenced in `select`, or implicitly by CLI `-F raw` without `--select` / `-F tree -C > 0`). |
| `.body` | `string or null` | `document`, `frontmatter`, `section` | Direct owned text only -- document preamble, section body before child headings, or frontmatter interior (lazy; loaded when referenced in `select`). |
| `.links` | `array or null` | `document`, `section` | Resolved links in node range -- whole document on `document`, section plus subsections on `section` (lazy; loaded when a link template is active or `.links` is referenced in `select`). |

Each item in `.links[]` (`ResolvedLink`) exposes 8 fields:

| Field | Type | Description |
| - | - | - |
| `.source` | `string` | Owning node `VfsPath`. |
| `.document` | `string` | Owning document `VfsPath`. |
| `.target` | `string` | Raw destination string as written in Markdown. |
| `.resolved` | `string or null` | Resolved workspace `VfsPath` (`null` for external, workspace-escaping, or invalid targets). |
| `.fragment` | `string or null` | Anchor slug without `#` (`null` when absent). |
| `.kind` | `string` | `"link"`, `"image"`, or `"definition"`. |
| `.status` | `string` | `"ok"`, `"broken_file"`, `"broken_fragment"`, `"external"`, or `"skipped"` (referenced target skipped as symlink, `> 5 MiB`, decode error, or `IO_ERROR`). |
| `.line` | `int` | 1-based source line number. |

Opaque `file` entries and directories are never opened and omit `.content`, `.body`, `.links`, `.frontmatter`, and line-span fields (which evaluate to `null` in `jq`).

Example `section` `VfsNode` (with `.content`, `.body`, and `.links` loaded via `select`):

```json
{
  "path": "docs/guide.md/# Guide/## Setup",
  "kind": "section",
  "name": "## Setup",
  "parent": "docs/guide.md/# Guide",
  "fs_depth": 1,
  "heading_depth": 2,
  "document": "docs/guide.md",
  "title": "Setup",
  "slug": "setup",
  "level": 2,
  "line": 7,
  "end_line": 12,
  "body_start": 8,
  "body_end": 12,
  "content": "## Setup\n\nSee [Install](./install.md#linux).\n",
  "body": "See [Install](./install.md#linux).\n",
  "links": [
    {
      "source": "docs/guide.md/# Guide/## Setup",
      "document": "docs/guide.md",
      "target": "./install.md#linux",
      "resolved": "docs/install.md",
      "fragment": "linux",
      "kind": "link",
      "status": "ok",
      "line": 9
    }
  ]
}
```

Example `broken_links` `ResolvedLink` record (emitted by `template="broken_links"`):

```json
{
  "source": "docs/guide.md",
  "document": "docs/guide.md",
  "target": "./missing.md#intro",
  "resolved": null,
  "fragment": "intro",
  "kind": "link",
  "status": "broken_file",
  "line": 14
}
```

### Built-in query templates

Four built-in `QueryTemplate` presets bundle common traversal defaults, lazy loaders, and `jq` filters so callers avoid repeating boilerplate. Supplying `select` alongside any template pipes it after the template (`(base) | (select)`), and passing an explicit `heading_depth` alongside any template fails with `InputError(INVALID_QUERY)`.

| Template | Description | Base query | Implicit params & rules |
| - | - | - | - |
| `broken_links` | Broken local file paths and invalid `#fragment` anchors | Filters `.links[]` to `broken_file` or `broken_fragment` | Sets `heading_depth=0` (`kinds={DOCUMENT}` on dir/doc roots; root section only on `SECTION` roots; empty on `FILE`/`FRONTMATTER` roots, `meta.scanned=0` on `FILE`), `links=True`, `include_meta=True`, link-free pre-filter. Rejects `heading_depth`. Read-only `query` only. |
| `links` | All resolved links, images, and reference definitions | Emits every element of `.links[]` | Same `root`-adaptive scoping, `heading_depth=0`, `links=True`, link-free pre-filter, `include_meta=False` (opt-in). Rejects `heading_depth`. Read-only `query` only. |
| `backlinks` | Inbound workspace links pointing to a target directory, document, opaque file, or exact section anchor | Filters workspace `.links[]` matching resolved target path (and fragment slug on section roots) | Requires non-empty `root` (missing `root` raises `MISSING` with up to 5 suggestions; `@frontmatter.*` emits empty). Auto-opts-in ignored target `root`, then scans workspace `""` with `kinds={DOCUMENT}`, `heading_depth=0`, `links=True`, respecting `no_ignore` and `exclude`, link-free pre-filter. `include_meta=False` (opt-in). Rejects `max_depth` and `heading_depth`. Read-only `query` only. |
| `frontmatter` | Parsed YAML 1.2 or TOML mapping frontmatter for Markdown documents | Selects non-null `.frontmatter` and projects `{path, frontmatter}` | Sets `kinds={DOCUMENT}`, `heading_depth=0` (`Frontmatter.extract()` only, zero heading parsing; empty on `FILE`/`SECTION`/`FRONTMATTER` roots), `include_meta=False`. Permits `max_depth`, rejects `heading_depth`. |

Verbatim `jq` pipeline expressions (with `backlinks` matching the resolved target kind; self-links are included and filterable via `select(.document != .resolved)`):

```jq
# broken_links
.links[] | select(.status == "broken_file" or .status == "broken_fragment")

# links
.links[]

# backlinks (document or opaque file root)
.links[] | select(.resolved == $target_path)

# backlinks (directory root)
.links[] | select(.resolved != null and (.resolved == $target_dir or (.resolved | startswith($target_dir + "/"))))

# backlinks (section root; matches exact anchor slug including -1/-2 duplicate suffixes)
.links[] | select(.resolved == $target_doc and .fragment == $target_slug)

# frontmatter
select(.frontmatter != null) | {path, frontmatter}
```

### Paginated envelope, `slurp`, and opt-in `meta`

Internal `query_vfs` returns `QueryResult(items, truncated, next_skip, meta)`. MCP `query` serializes that envelope as `QueryPage`:

```json
{
  "items": ["docs/guide.md/# Guide/## Setup"],
  "truncated": true,
  "next_skip": 1,
  "meta": null
}
```

With `template="broken_links"` (or `include_meta=True`), `query` scans the full `root` subtree and populates `meta`:

```json
{
  "items": [
    {
      "source": "docs/guide.md",
      "document": "docs/guide.md",
      "target": "./missing.md#intro",
      "resolved": null,
      "fragment": "intro",
      "kind": "link",
      "status": "broken_file",
      "line": 14
    }
  ],
  "truncated": false,
  "next_skip": null,
  "meta": {
    "scanned": 12,
    "excluded": ["docs/drafts"],
    "skipped": ["docs/assets/big.md: file exceeds 5 MiB"],
    "total": 1
  }
}
```

With `slurp=True` (CLI-only `mdrefit query --slurp`; for example `select: "group_by(.document) | map({doc: .[0].document, count: length})"`), `jq -s` emits one JSON array value wrapped as `[result]` (`[[{"doc": "docs/guide.md", "count": 4}]]`, `meta.total == 1`; append `.[]` to unpack top-level elements).

### CLI `query` and `check-links` output formats

CLI `mdrefit query` supports five `-F` / `--output-format` modes. When `-F` is omitted, it defaults to `tree` on a TTY only when `--template`, `--select`, and `--slurp` are all omitted; otherwise it defaults to `json` on a TTY (or `--slurp`), and `ndjson` on pipes. Explicit `-F tree` rejects `--template`, `--slurp`, or non-`VfsNode` `--select` (`ExitCode 2`), and `-C > 0` rejects non-`tree` effective formats.

With `--meta` or `--template broken_links`, execution metadata (`scanned`, `excluded`, `skipped`, `total`) writes to **stderr** so stdout stays pure data for pipelines.

- **`-F tree`:** Renders compact `rich.tree.Tree` outlines covering directories, documents, frontmatter, sections, and opaque files using `VfsNode` `body_start`/`body_end` spans (`L31-52` on leaves, `L10-52 (body 11-30)` on parents with direct bodies).
  - `-C`/`--context 0..3` adds excerpts and loads content when `> 0`.
  - Non-`VfsNode` `--select` projections fail with `ExitCode.INVALID_INPUT` (`2`); use `ndjson`, `json`, or `raw` instead.

  Directory outline (`mdrefit query docs -F tree`):

  ```text
  docs/
  ├── guide.md (84 lines)
  │   ├── @frontmatter.yaml (1-4)
  │   ├── 5:# Guide  L5-84 (body 6-9)
  │   └── 10:## Installation  L10-52 (body 11-30)
  │       └── 31:### Linux  L31-52
  ├── changelog.md (12 lines)
  └── assets/
      └── logo.png (42010 B)
  ```

  Single-file outline with excerpts (`mdrefit query docs/guide.md -F tree -C 1`):

  ```text
  docs/guide.md (84 lines)
  ├── @frontmatter.yaml (1-4)
  ├── 5:# Guide  L5-84 (body 6-9)
  │   │ mdrefit refactors Markdown through CLI and MCP adapters.
  └── 10:## Installation  L10-52 (body 11-30)
      │ Install with uv from Python 3.15+.
      └── 31:### Linux  L31-52
          │ Run `uv sync --locked`.
  ```

- **`-F table`:** Renders flat objects as aligned columns (`mdrefit query docs -s 'select(.kind == "section") | {path, line, end_line}' -F table`). Non-object scalar projections fail with `ExitCode.INVALID_INPUT` (`2`).

  ```text
  path                                   line  end_line
  docs/guide.md/# Guide                     5        84
  docs/guide.md/# Guide/## Installation    10        52
  docs/guide.md/.../### Linux              31        52
  ```

- **`-F ndjson` / `-F json`:** Emits newline-delimited JSON objects or a single JSON array (`[...]`) of matched records directly (no `QueryPage` wrapper). Without `--select` or `--template`, records use the compact 2--4 key `to_summary()` shape (pass `-s '.'` for full non-null `VfsNode` records).

  ```text
  # stdout (mdrefit query docs --heading-depth 0 -F ndjson)
  {"path":"docs/guide.md","kind":"document","size":3120}
  {"path":"docs/changelog.md","kind":"document","size":480}

  # stderr (when --meta is passed)
  meta: scanned=2 excluded=1 skipped=0 total=2
    excluded: docs/drafts
  ```

- **`-F raw`:** Emits unquoted strings (one per line) when `--select` yields strings; non-string JSON values fail with `ExitCode.INVALID_INPUT` (`2`).
  - Without `--select`, `query` auto-loads `.content` for top-level matched roots (`document`, `frontmatter`, `section`) without duplicating nested descendants already emitted under an ancestor.
  - With color enabled, implicit `-F raw` Markdown renders via `Syntax(..., "markdown", theme=_syntax_theme(), word_wrap=True)` (polarity-neutral ANSI 1--6) rather than lossy `rich.markdown.Markdown`.

  Implicit Markdown slice (`mdrefit query "docs/guide.md/# Guide/## Installation" -F raw`):

  ```text
  ## Installation

  Install with uv from Python 3.15+.

  ### Linux

  Run `uv sync --locked`.
  ```

  Explicit string projection (`mdrefit query docs --heading-depth 0 -s 'select(.kind == "document") | .path' -F raw`):

  ```text
  docs/guide.md
  docs/changelog.md
  ```

- **`mdrefit check-links`:** Supports `-F text` (default on TTY) and `-F json` (default on pipes) across directory, document, or section roots (use `mdrefit query --template broken_links` for `table`, `ndjson`, `--select`, or pagination). Under `-F json`, stdout emits a plain JSON array of broken `ResolvedLink` objects (`[]` when zero broken links are found) while execution metadata (`scanned`, `excluded`, `skipped`, `total`) writes to stderr (exiting `5` when `skipped` is non-empty and zero broken links were found).

  ```text
  # stdout (-F text, default on TTY)
  docs/guide.md:14: ./missing.md#intro (broken_file)
  docs/faq.md:27: ./guide.md#legacy (broken_fragment in docs/guide.md)

  # stderr
  meta: scanned=12 excluded=1 skipped=1 total=2
    excluded: docs/drafts
    skipped: docs/assets/big.md: file exceeds 5 MiB
  ```

  ```text
  # stdout (-F json, default on pipes)
  [
    {
      "source": "docs/guide.md",
      "document": "docs/guide.md",
      "target": "./missing.md#intro",
      "resolved": null,
      "fragment": "intro",
      "kind": "link",
      "status": "broken_file",
      "line": 14
    }
  ]

  # stderr
  meta: scanned=12 excluded=1 skipped=1 total=1
    excluded: docs/drafts
    skipped: docs/assets/big.md: file exceeds 5 MiB
  ```

## Formatting, parsing, and workspace invariants

- **CommonMark H1--H6 Markdown parser:** One block parser (`parse_blocks` / `ParsedSource` / `ParsedHeading`) handles standard H1--H6 ATX/Setext headings across all domain, reference, and query paths. Lines with 7+ `#` characters parse as paragraph text; moves, merges, normalizations, and updates exceeding H6 fail with `ConflictError(Reason.CONSTRAINT)` naming the offending heading.
- **Whitespace and hard-break preservation:** Insignificant trailing prose spaces are ignored only for matching and duplicate detection. Two-space hard breaks, tabs, indentation, code, literal data, and unrelated bytes stay untouched, with no whole-document formatter.
- **Open-fence refusal:** Inserting or moving content after an unclosed top-level code fence fails with `ConflictError(Reason.CONSTRAINT)` naming the unclosed fence line rather than auto-closing it.
- **Pre-formatting satisfaction and reparse verification:** Check satisfaction before separator adjustments. Reparse modified documents to verify tree structure, heading keys, frontmatter boundaries, and list-item ownership (`Section.in_list` / `check_body_edits`); structural ops on list-embedded headings fail with `ConflictError(Reason.CONSTRAINT)`.
- **EOF insertion and heading-link invariants:** Contextual EOF text insertions prove shifted offsets when surrounding boundaries hold; structural sibling gaps enforce `left == right` strictly so an occupied former-EOF gap conflicts instead of shifting silently. Link rewrites inside heading titles must never alter the heading's slug (`verify_anchor_slugs` / `anchor_changes`).
- **Ignore matcher and physical filename safety:**
  - Create one `igittigitt` `IgnoreParser` per scan (folding case on Windows), loading ancestor rules first and each directory's rules before descending (for nested directory negation).
  - Always exclude `.git/`, fail closed on unreadable `.gitignore` files, and reject incomplete trailing escapes.
  - Reject Windows reserved device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`--`COM9`, `LPT1`--`LPT9`) and enforce backslash escaping rules on physical path segments.

## Request boundaries

- **Section moves and splits:** Group moves whose sources all resolve to sections, including extractions into new files.
  - One section extracted into a vacant filename promotes its root to H1 (no wrapper); two or more sections synthesize a `# <receiver-stem>` H1 wrapper above them as sibling H2s, matching multi-donor empty-receiver merges.
  - Extracting into an existing directory derives `<slug>.md` automatically; bare missing directories without `.md` are rejected.
  - Donors resolve against original input and destinations against the evolving draft. Across files, donor and receiver sets must be disjoint (excluding chains `A -> B` with `B -> C`).
- **Grouped physical relocations:** Validate all endpoints together against one inventory and final path map, rejecting overlaps, chains, cycles, and same-inode or case-folded aliases (preserving case-only renames).
  - Do not mix relocations with merges or section moves.
  - Directory `move` relocates ignored entries, opaque assets, and empty directories. `.gitignore`d `.md` members move opaquely without opening or rebasing unless `include_ignored_glob` matches (emitting the ignored-files warning under `repair_links=True`).
- **Uniform and grouped removal:** `Remove` operates on every `VfsEntryKind` (`SECTION`, `FRONTMATTER`, `DOCUMENT`, `FILE`, `DIRECTORY`), has no `repair_links` flag (safety checks always run), and accepts non-overlapping targets (rejecting duplicates and ancestor/descendant overlaps).
  - Warns on newly dangling links and enforces the `5 MiB` per-file and unified `20 MiB` per-transaction undo-capture caps.
  - `Remove(directory)` scans with `include_ignored=True, on_skipped=None` before `.gitignore` refusal, byte capture, or size caps: symlinks/junctions (even `.gitignore`d ones) fail closed with `StorageError(SYMLINK_UNSUPPORTED)`, and `.gitignore`d entries refuse at preview (`ConflictError(CONSTRAINT)`, naming them) unless `include_ignored_glob` matches them.
- **Merges, patches, and bulk updates:** Document merge and folder merge each take one request; one CLI-only `patch` applies atomically to one owner; arbitrary mixed operation batches are rejected.
  - Folder merge expands direct eligible Markdown files in ascending filename order inside one draft; an explicitly named `.gitignore`d directory opts in its direct Markdown files while honoring deeper `.gitignore` rules and excluding `.git/`.
  - Donor frontmatter is refused unless `drop_donor_frontmatter=True` (rejected on non-merge `move`).
  - Single-target `Update(context=None)` raises `ConflictError(Reason.MISSING)` on zero matches. Multi-document literal `Update(context=None)` (`PROSE`/`ALL`) runs under one `EditId`, prunes untouched 0-match files at `prepare` (raising `MISSING` only if total matches equal `0`), and rejects the whole group on any single-file conflict.
  - Pending scoped edits reject with `FILE_CHANGED` if the reviewed `old` match set changed externally (no mid-preview partial satisfaction).
- **Link handling:**
  - `repair_links=True` is the default across structural, heading, insert, copy, and relocation edits (`repair_links=False` opts out; on `Update`, applies only to `HEADING`). Editing, moving, or renaming an explicitly targeted `.gitignore`d operand with `repair_links=True` and no `include_ignored_glob` warns that links inside `.gitignore`-excluded files were not scanned.
  - Non-modifying safety checks (dangling-link warnings and silent target-switch refusal blocking removal of a duplicate sibling when an inbound link would silently jump to another sibling) stay active on structural edits (removals, section moves, merges, heading renames, anchor-shifting inserts, and extraction undo) even when `repair_links=False`. Explicit `update(scope="file_link")` has no `repair_links` flag and always rewrites matched destinations.
  - Pre-existing broken local links inside moved, copied, or relocated content still rebase and warn when `repair_links=True`. Extraction undo deleting an empty created receiver warns on newly dangling file-level links consistently with forward `Remove`.
  - Across structural transfers and physical relocations, preview shows the exact modified files and link repairs; any newly required unreviewed repair rejects apply or undo (`FILE_CHANGED` / `UNDO_FILE_CHANGED`). Undo of committed link edits rebases to canonical relative spelling without redundant `./` prefixes.

**Lazy link resolution (do not resolve until required):**

- Read queries never scan or resolve links unless a link template is active or the `purejq` AST references `.links`, opening target documents for heading slugs only when a non-empty `#fragment` targets a `DOCUMENT`.
- Non-structural edits (`Update` on `BODY`, `PROSE`, `ALL`, or `@frontmatter.*`, and `patch`) skip `ReferenceIndex`, never `resolve()`/`stat` links on disk, and emit no warnings for untouched pre-existing broken links (`PROSE` runs pure syntactic scanning only to exclude URLs; `Fragment.DOCUMENT` on `Update(ALL)` and document `patch` preserves `heading_key`s).
- Pure physical relocations with `repair_links=False` stay metadata-only (zero link scan or resolution).
- `Insert` (including `copy`) checks `anchor_changes` in memory and skips workspace-wide backlink scans when empty, binding `ReferenceIndex` only if existing anchors shift (`check_safety()` even when `repair_links=False`, plus `propose_repairs()` when `True`). Cross-file `copy` (`Insert(content=VfsPath)`) with `repair_links=True` rebases only links inside the copied subtree unless destination anchors shift.
- Backlink discovery (and `heading_depth=0` link-only queries) skips full Markdown parsing on non-operand files lacking both `](` and `]:` (while still checking UTF-8 / `5 MiB` and `meta.scanned`). `ParsedSource` and syntactic `Link` tuples cache per `Document` immutable text within a pass (no persistent link cache).

### How one request executes

1. Validate the [request boundary](#request-boundaries). Resolve all donors before mutation; reject aliases, overlaps, cycles, and collisions.
2. Stage the group in one `VfsDraft`. When link checks or repairs are required (see **Lazy link resolution** above), compute final slugs including stationary duplicates, warn on separated reference definitions (link reference definitions whose content stays in the donor when a section moves away) and dangling links, and reject silent target switches; reject headings exceeding H6, headings hidden inside code/HTML/blockquotes, or unclosed top-level code fences.
3. Compile the guarded `CommitCandidate` via `BatchSpec` and `StorageSession` and register `PendingTransaction` (storing compact `ReviewFingerprint`, not raw `FileBatch` bytes). On apply or undo, repeat the [live checks](./architecture-contracts.md#live-input-checks) before publication.

## Risks and limits

- **Trust and lock boundary:** Assumes a single user on a trusted local PC. OS kernel locks coordinate `mdrefit` CLI/MCP processes, not external editors; pre-replace TOCTOU checks catch concurrent writes per file, with no cross-file atomic visibility or `fsync` crash durability. Exclusive `WorkspaceLock` serializes concurrent `prepare` and `preview_transaction` calls on the same workspace (acceptable single-user trade-off; read-only queries run lock-free).
- **File-size and undo-capture caps:** `5 MiB` per-file cap applies to reads, text rewrites, and undo-capture deletions (unchanged files above `5 MiB` can still be moved/renamed and listed with `heading_depth=0`). A unified `20 MiB` per-transaction undo-capture cap covers `RemovedFile.raw`, `ConsumedDocument.text`, `PlacedSection.source`, unique deduplicated `TextSlice.source` entries, and `operations` strings (`Insert.content`, `Update.old`, `Update.new`).
- **Preview and memory ceilings:** See [preview and diff formats](#preview-and-diff-formats) for `DiffMode`, `files` filtering, `max_lines`, and the `40,000`-character ceiling. `slurp=True` (read-only `query` only) buffers matched records in memory.
- **Parser, query, and scan cost:** Backlink discovery scans non-ignored workspace Markdown files (`O(N)` file reads from the OS page cache, skipping full Markdown parsing on link-free files via the lossless `](` / `]:` pre-filter and avoiding persistent link-cache staleness). `purejq` and `ruamel.yaml` define query and YAML 1.2 parsing limits; syntactically invalid or non-mapping frontmatter yields `null` in queries.
- **Recovery sweep caveat:** `mdrefit gc --include-busy` clears `busy=1` recovery rows so subsequent operations are unblocked; it does **not** undo partial disk changes.

### Performance guardrails and hotspot catches

Use [performance benchmarks](./performance.md) (`just benchmark`, `just profile`, `just hotspots`) to verify timing changes. Keep these concrete traps in mind during implementation so simple oversights do not introduce avoidable `O(N^2)` loops or repeated parsing:

| Hotspot / catch | Failure mode if overlooked | Required guardrail |
| - | - | - |
| Uncached `Document` / `ReferenceIndex` re-parsing | Repeating `Document` parsing or calling `Document.links()` across all loaded documents at `ReferenceIndex.bind()`, `propose_repairs()`, and `verify()` reparses untouched workspace files 6--7x per pass (18--21x across `prepare` -> `apply` -> `undo`). | Cache `ParsedSource` and syntactic `Link` tuples keyed by `Document`'s immutable markdown string (invalidated on mutation) within a pass, and re-scan only modified documents in `ReferenceIndex`. |
| Parsing link-free files or resolving links on non-structural edits | Running `Document.parse()` on every `.md` file during backlink discovery, or building `ReferenceIndex` and `stat`ing links on plain `BODY`/`PROSE`/`@frontmatter.*`/`patch` edits, wastes CPU/syscalls and emits unrelated pre-existing broken-link warnings. | Skip `ReferenceIndex` on non-structural edits and `repair_links=False` pure relocations; skip full Markdown parsing on non-operand files lacking both `](` and `]:`; resolve `#fragment` target slugs lazily and cache per pass. |
| Linear tree walks inside per-match / per-section loops | Collecting full-draft address maps or scanning document section offsets inside per-match / per-section loops turns multi-match updates or multi-section moves in large files into quadratic time. | Hoist draft address-map collection outside loops and refresh only when a heading path changes; compute offsets in one forward pass for grouped operations. |
| Fixed-ceiling `5 MiB + 1` file reads | Requesting `MAX_FILE_BYTES + 1` bytes on every revision read doubled a 100-referrer rename benchmark in prior measurements. | Check `stat().st_size <= MAX_FILE_BYTES` first, read `size + 1` bytes, and reject any length mismatch. |
| Rebuilding `.gitignore` parsers or redundant `stat()` calls | Re-instantiating `igittigitt` `IgnoreParser` per directory or re-statting paths already observed in `VirtualWorkspace` / `VirtualOverlay` inflates NTFS/POSIX syscall and regex cost. | Share one ignore-rule cache and observed physical-entry cache per pass, loading ancestor rules once and each directory's rules before descending. |
| Eager document loading or naive substring triggers in `query` | Opening opaque `file` entries, parsing Markdown when `heading_depth=0` without requested fields, or checking `".body" in select` (false-matching `.body_start`) defeats lazy pruning. | Never open opaque `file` entries; inspect the parsed `purejq` AST to enable `.content`/`.body`/`.links`/`.frontmatter`; keep default `query` streaming with early-stop I/O unless `slurp=True` or `include_meta=True`. |
| Blocking SQLite sweeps, long write transactions, or per-read DB access | Holding SQLite transactions across workspace file I/O, waiting the full `busy_timeout` on opportunistic `register()` sweeps, running `VACUUM` outside `gc`, or touching `state.db` in read-only `query` stalls concurrent work and adds disk churn. | Keep read-only `query` free of `state.db`, keep write transactions brief, defer `register()` sweeps immediately on `SQLITE_BUSY`, and run `VACUUM` only in `mdrefit gc`. |
| Eager heavy imports on CLI cold start | Importing `rich`, `pydantic`, `ruamel.yaml`, `igittigitt`, `markdown_it`, `filelock`, `anyio`, or `fastmcp` eagerly adds >150 ms to every piped CLI call (`ndjson`/`json`/`raw`). | Keep heavy dependencies in PEP 810 `__lazy_modules__`, defer `mdrefit.mcp` inside `mdrefit mcp`, and cache Rich themes/highlighters via `@cache`. |

## Design decisions and deliberate non-goals

| ID | Decision | Rationale | Rejected option(s) / trade-off |
| - | - | - | - |
| `AD1` | Separate Pure Virtual Domain, Physical Storage (via `BatchSpec` IR), and Orchestration via `VirtualWorkspace` and opaque `PhysicalEvidence` | Keeps `Path`/`FsEntry`/`FileBatch` out of domain logic, keeps `Change` out of `storage/`, and makes domain tests purely virtual. | Passing domain `Change` directly into `StorageSession.compile` couples storage to domain churn; one small IR translation layer avoids that coupling. |
| `AD2` | Retain source slices and ordered children rather than a fully rendered AST | Preserves untouched formatting and keeps coordinates local to moved pieces. | Full AST re-rendering churns unrelated bytes; global offsets invalidate later coordinates on every move. |
| `AD3` | Bind references once per pass and resolve final paths after the group | Eliminates intermediate-state churn and duplicate movement logic in the link index. | Updating links incrementally per move duplicates logic and causes cascading intermediate rewrites. |
| `AD4` | Immutable `Transaction` type-states and scoped `TransactionStore.publication(edit_id)` guard | Eliminates runtime call-order coupling across revalidation, busy state, and persistence. | Mutable status flags permit illegal call sequences. |
| `AD5` | Concrete `VfsPath` selectors + lean 5-tool / 5-op MCP + CLI pipes (`--from-json`, `--from-lines`) | Keeps MCP context footprint small (~90% daily coverage) and targeted edits scan-free, while CLI handles bulk pipes, `patch`, and audit flags. | Nested edit queries duplicate `query` inside edit schemas and bloat MCP `tools/list`. |
| `AD6` | Immutable `Frontmatter` value type with `ruamel.yaml` (YAML 1.2 safe) and stdlib `tomllib` | Centralizes delimiter/closure invariants and enables safe structured frontmatter queries without sentinel strings. | Raw string slicing or empty-string sentinels scatter delimiter bugs and lose safe YAML 1.2 semantics. |
| `AD7` | Exact committed undo and consistent extraction-undo warnings | Avoids surprising rewrites of newly authored prose and keeps forward `Remove` and extraction-undo deletion consistent. | Fuzzy/offset undo risks corrupting new edits; hard-blocking extraction undo on inbound links contradicts forward `Remove`. |
| `AD8` | Single global `~/.mdrefit/state.db` (`WAL`, workspace-scoped non-blocking sweeps) | Avoids per-workspace `.mdrefit/` clutter, allows concurrent readers during brief writes across workspaces, and lets CLI inspect/sweep MCP transactions in one place. | Rollback journaling blocks concurrent cross-workspace readers behind writers; per-workspace `.mdrefit/` folders clutter repos; sharded DBs complicate `status --all` / `gc --all`. |
| `AD9` | Non-null SQLite `JSONB` payload + binary-only `payload_blobs` child table + `ReviewFingerprint` + unified `20 MiB` cap | Avoids ~33% base64 overhead on binary deletes, keeps pending transactions small across review pauses, and caps deletions, merges, moved sections, multi-document `TextSlice.source`, and `operations` strings uniformly. | Base64 inside `JSONB` bloats binary deletes; retaining raw `FileBatch` bytes across review pauses duplicates memory/disk cost; omitting `TextSlice.source` lets multi-doc `Update` exceed the `20 MiB` cap. |
| `AD10` | Hidden OS kernel locks (`~/.mdrefit/locks/<hash>.lock` via `filelock`) | Auto-release on process crash with zero abandoned locks and zero lock files inside user workspaces. | SQLite lease rows require abandoned-lock detection and manual unlock commands. |
| `AD11` | Immediate row/blob deletion on undo and discard + `ApplyStatus.NOOP` on absent valid 8-hex `undo` | Eliminates tombstones, `ClosedTransaction`, and nullable `payload` while keeping `undo` idempotent like deleting a missing file. | Metadata-only tombstones add an extra state/status and retain stale rows until TTL; `apply` and `prepare_edit(edit_id=...)` still reject absent IDs with `EDIT_EXPIRED`. |
| `AD12` | Single `PRAGMA user_version` reset (fail closed if `busy=1` exists) | Eliminates per-row version columns and raw-SQLite status fallback parsers while protecting `busy=1` recovery rows. | Maintaining migrations adds dead complexity pre-release. |

**Deliberate non-goals:**

- No index-addressed block selectors, arbitrary mixed operation batches, automatic link-label restyling, or nested edit queries.
- No `fsync`, crash recovery, workspace-file WAL, cross-file atomic visibility, or persistent external heading IDs for Markdown publication.
- No cross-workspace transactions, no `.mdrefit/` directory or lock file inside user workspaces, and no raw HTML, `[[wiki-link]]`, or footnote rewriting.
- No backward-compatibility migrations for older on-disk transaction schema versions.
