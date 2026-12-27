# Module layout and package boundaries

Use this map to locate the modules and tests responsible for each [architecture layer](./architecture.md#layered-architecture). Module paths are relative to [`src/mdrefit/`](../src/mdrefit). The [contracts](./architecture-contracts.md) define the types exchanged between layers.

> This map describes the target layout. Ordered edits, frontmatter merges, shared views and retained history still need implementation and tests.

## Layer-to-module mapping

### Primitives (package root)

| Module | Ownership |
| - | - |
| `__init__.py` | Package marker docstring |
| `_compat.py` | Python 3.15 compatibility helper (`freeze` -> `frozendict`) |
| `common.py` | Full `EditId`, unresolved `EditRef`, `parse_edit_ref`, shared size limits and the `View` enum. Syntax checks require no workspace access. |
| `errors.py` | `MdrefitError` hierarchy and typed error codes ([error taxonomy](./architecture-contracts.md#unified-error-taxonomy)) |

### Pure virtual domain (`src/mdrefit/domain/`)

Domain modules use virtual addresses and domain objects. Keep physical paths, file identities, encoding, OS casing rules and orchestration outside this package.

| Module | Ownership |
| - | - |
| `domain/edits.py` | `CharOffset`, `Edit`, `Edits`, `shift_offset`, `inverse`, and `compose` |
| `domain/text.py` | `Span`, line splitting/offsets, blank separators, and span merging helpers |
| `domain/frontmatter.py` | `FrontmatterFormat` and immutable `Frontmatter`, YAML and TOML parsing, source-preserving shallow merge and reversal of touched keys ([frontmatter](./architecture-contracts.md#virtual-addresses-document-model-and-frontmatter)) |
| `domain/paths.py` | `VfsPath`, `VirtualWorkspace`/`EditWorkspace` ports, `VfsView`, and glob/escape helpers ([addresses & ports](./architecture-contracts.md#virtual-addresses-document-model-and-frontmatter)) |
| `domain/markdown.py` | CommonMark H1--H6 `parse_blocks`, `ParsedHeading`, `ParsedSource`, and `LineIndex` |
| `domain/links.py` | Unified syntactic CommonMark `Link` model and pure `rebase_spelling` helper ([reference resolution](./architecture-contracts.md#reference-resolution)) |
| `domain/intents.py` | `Move`, `Insert`, `Remove`, `Update` intents, `Step` and its options, `UpdateScope` and target/backlink predicates ([operations](./architecture-contracts.md#operations)) |
| `domain/documents.py` | `Document`, `Sections`, `Section`, `Heading` (H1--H6), `Fragment`, cached `ParsedSource`/`Link` tuples ([document model](./architecture-contracts.md#virtual-addresses-document-model-and-frontmatter)) |
| `domain/changes.py` | `ChangeSet`, `FileChangeStats`, `BatchPreview`, `UndoScope`, symmetric delta records and `reverse_endpoints` ([changesets](./architecture-contracts.md#logical-changesets-and-immutable-transactions)) |
| `domain/v4a.py` | V4A patch parser (`parse_v4a`, `resolve_hunks`, `anchor_context`; MIT notice retained) ([V4A translation](./architecture-contracts.md#update-examples-and-v4a-translation)) |
| `domain/link_checks.py` | Shared pure link/anchor resolver (`LinkStatus`, `ResolvedLinkTarget`), slugs, and merge-definition checks ([reference resolution](./architecture-contracts.md#reference-resolution)) |
| `domain/references.py` | `ReferenceIndex` (lossless `](` / `]:` pre-filter), `check_safety`, and `propose_repairs` ([reference resolution](./architecture-contracts.md#reference-resolution)) |
| `domain/virtual_overlay.py` | `VirtualOverlay` tracking virtual creations, removals, relocations, and ignore-aware DFS |
| `domain/vfs.py` | `VfsDraft` pure virtual overlay (`VfsView`), loading, `MISSING` suggestions, and splice ledger ([virtual draft](./architecture-contracts.md#virtual-workspace-port-and-draft)) |
| `domain/updates.py` | `apply_update` and `match_update` for metadata, body, scoped, and contextual updates |
| `domain/matching.py` | Pure scope-aware literal and contextual text-slice matching and postimage checks |
| `domain/restore.py` | Section placement, required level shifts, owned-gap binding, subtree reversal and separator postimages |
| `domain/transfer_finalizer.py` | `TransferFinalizer` tracking placements, donor tails and separator postimages for each step |
| `domain/merges.py` | `DocumentMerger`, body placement and ordered document/folder merges using the shared frontmatter rule |
| `domain/transfers.py` | `TransferTracker` for inserts, removals, moves, extractions and copies ([operations](./architecture-contracts.md#operations-and-compensation)) |
| `domain/staging.py` | `StagedDraft`, `stage()` (lazy `ReferenceIndex` skipping), V4A patching, and repair splicing ([request boundaries](./architecture.md#request-boundaries)) |
| `domain/replay.py` | `stage_inverse` verifies and reverses steps from last to first ([operations & compensation](./architecture-contracts.md#operations-and-compensation)) |
| `domain/verification.py` | Virtual checks for reviewed context, patch hunks, physical removals and text effects ([live input checks](./architecture-contracts.md#live-input-checks)) |
| `domain/preview.py` | Combine logical changes and `BatchPreview` into one record per file, including repairs on relocated files. Count changes, mark omissions in excerpts and check full diff representability. |

### Read-only query layer (`src/mdrefit/query.py`)

| Module | Ownership |
| - | - |
| `query.py` | `QueryRoot` (live path or edit reference with optional subpath), `VfsQuery`, `QueryMeta`, `QueryPage`, `VfsNode`/`ResolvedLink`, `walk_vfs`, `query_vfs` and `query_nodes`. Project lazy [views](./query-and-preview.md#views-and-scope) over live or staged data and run `purejq` selection before paging. |

### Physical storage and publication (`src/mdrefit/storage/`)

Storage alone maps workspace addresses to `pathlib.Path`, discovers `.gitignore` rules and handles symlinks and junctions. It locates the state and lock directories under `~/.mdrefit/` or `MDREFIT_STATE_DIR`.

On publication, storage preserves BOM and line endings (LF by default for new files), checks ownership immediately before replacement, orders writes by dependency and reverses completed steps in reverse order on failure.

| Module | Ownership |
| - | - |
| `storage/workspace.py` | Canonical root checks, `path_to_vfs`/`vfs_to_path`, `~/.mdrefit/` paths, `FileIdentity`/`FileRevision`, and `IgnoreCache` ([storage](./architecture-contracts.md#physical-storage-and-guarded-publication)) |
| `storage/batch.py` | `BatchSpec` IR, `FileBatch`/`PhysicalEvidence`, `FsEntry`/`FileGuard`/`WriteDependency`, and UTF-8 decoding ([storage](./architecture-contracts.md#physical-storage-and-guarded-publication)) |
| `storage/overlay.py` | `PhysicalOverlay`, relocation-pair validation, and `walk_entries` behind `StorageSession` |
| `storage/locks.py` | `WorkspaceLock` and cancellation/compensation helpers (lazy `anyio` and `filelock` imports) |
| `storage/fs_staging.py` | `StagedFile`, `DirectoryTracker`, `defer_sigint`, staging writes, guards, and owned-dir cleanup ([storage](./architecture-contracts.md#physical-storage-and-guarded-publication)) |
| `storage/compensation.py` | `CompletedStep` records, `CompensationHost`, and `BatchCompensator` rollback & `EDIT_INCOMPLETE` ([compensation](./architecture-contracts.md#operations-and-compensation)) |
| `storage/publication.py` | `BatchPublisher` and `publish_batch` for topologically ordered writes under `defer_sigint()` ([storage](./architecture-contracts.md#physical-storage-and-guarded-publication)) |
| `storage/filesystem.py` | `Snapshot`, `StorageSession` (`compile`/`publish`/`verify_evidence`), and concrete `FileSystem` ([storage](./architecture-contracts.md#physical-storage-and-guarded-publication)) |

### Physical persistence (`src/mdrefit/persistence/`)

| Module | Ownership |
| - | - |
| `persistence/__init__.py` | Shared `normalize_utc` helper keeping `store.py` and `codec.py` acyclic |
| `persistence/codec.py` | Validated [SQLite payloads](./architecture-contracts.md#sqlite-storage), `TextSlice.source` deduplication, blob ordinals and path containment |
| `persistence/store.py` | `SCHEMA_VERSION` and [schema reset](./architecture-contracts.md#schema-reset), ordered history, `PublicationGuard` and `SqliteTransactionStore` with [guarded state changes](./architecture-contracts.md#publication-guard) and [retention](./architecture-contracts.md#history-retention-and-garbage-collection) |

### Orchestration (package root)

| Module | Ownership |
| - | - |
| `engine.py` | [Immutable transactions](./architecture-contracts.md#logical-changesets-and-immutable-transactions), ordered staging via `plan`, `NoopResult` when every step skips, `ReviewFingerprint` retained through commit and undo, `CommitCandidate`, verification of committed effects and `CommittedTransaction.prepare_undo` for reversal |
| `backend.py` | `EditBackend`, `Backend.query`, `EditResult`/`ApplyResult`, reference resolution under `WorkspaceLock`, live or staged view selection, pending undo, guarded publication, reapplication and error translation ([orchestration](./architecture-contracts.md#orchestration-stores-and-preview)) |

### Adapter layer (`operations.py`, `mcp.py`, `src/mdrefit/cli/`)

Both adapters parse references with `parse_edit_ref` and send complete requests to the backend. The backend resolves a reference once under the same lock as the action. Adapters format the returned page after selection. See [CLI and MCP design](./cli-mcp-design.md) for the public interface.

| Module | Ownership |
| - | - |
| `operations.py` | Pydantic v2 discriminated unions `CliEditOperation` (five operations) and `McpEditOperation` (the same five plus `patch`). Expand each path list into ordered steps. A patch keeps its hunks together in one step. |
| `mcp.py` | Five-tool FastMCP stdio server, `create_server` factory, `WorkspaceState` and structured responses |
| `cli/__init__.py` | Re-exports `ExitCode`, `app`, and `main` for entry points (`pyproject.toml`, `scripts/generate_docs.py`, `__main__.py`) |
| `cli/context.py` | Stream I/O, lazy `rich.*` rendering, `CliContext`, `ExitCode.from_error` and stdin/argument parsers |
| `cli/commands.py` | Cyclopts v5 commands and suggestions. Split `prepare` on standalone `+`, parse all steps with existing subcommands and submit once. Other commands are `query`, `check-links`, `apply`, `undo`, `status`, `gc` and `mcp`. |
| `__main__.py` | Module entry point (`python -m mdrefit`) delegating to `cli.main()` |

## Intra-package dependency graph

```mermaid
flowchart TD
    accTitle: mdrefit intra-package import graph
    accDescr: Acyclic dependency flow from adapters through backend orchestration into pure domain, query, storage, and persistence subpackages.
    Adapters["cli/ / mcp.py / operations.py"] --> Backend["backend.py"]
    Adapters --> Query["query.py"]
    Backend --> Query
    Adapters --> Domain["domain/"]
    Backend --> Persistence["persistence/"]
    Backend --> Engine["engine.py"]
    Backend --> Storage["storage/"]
    Backend --> Domain
    Backend --> Primitives
    Persistence --> Engine
    Persistence --> Storage
    Persistence --> Domain
    Engine --> Storage
    Engine --> Domain
    Query --> Domain
    Storage --> Domain
    Domain --> Primitives["_compat.py / common.py / errors.py"]
    Storage --> Primitives
    Persistence --> Primitives
    Engine --> Primitives
    Query --> Primitives
    Adapters --> Primitives
```

[`pyscn` rules](../.pyscn.toml) check the implemented dependencies. They currently forbid the diagram's backend-to-query import. Allow that edge when `Backend.query` starts using the shared query engine. The [architecture test](../tests/test_architecture.py) checks for `pathlib` imports in selected modules. Review call sites to verify who publishes writes and which objects cross each boundary.

- Eight layers match the package layout directly: `primitives`, `domain`, `storage`, `engine`, `persistence`, `backend`, `query`, and `adapters`.
- `persistence/` implements `TransactionStore` without importing `backend.py`. Shared identifiers and errors live in the primitives layer.
- Pure virtual modules (`domain/`, `query.py`), `operations.py`, `mcp.py`, `cli/commands.py`, `common.py` and `errors.py` exclude `pathlib` and `storage/`. The CLI context can read local file arguments.
- `engine.py` excludes `pathlib`. It counts captured bytes for the undo budget, requests batch previews and checks whether relocation evidence exists. Storage verifies physical identities and file contents.
- `domain/preview.py` consumes the ordered `ChangeSet` values and one net `BatchPreview`. The engine supplies virtual values so query and preview need no engine or storage imports.
- `domain/staging.py` and `domain/replay.py` are independent siblings under `engine.py`; `domain/updates.py` separates `Update` execution from `VfsDraft`.
- `domain/transfers.py` -> `domain/merges.py` -> `domain/transfer_finalizer.py` -> `domain/restore.py` and `storage/publication.py` -> `storage/compensation.py` -> `storage/fs_staging.py` -> `storage/locks.py` are strictly acyclic.
- `backend.py` is the only orchestration module that triggers `StorageSession.publish()`.

## Test and fixture layout

| Path | Scope |
| - | - |
| [`tests/domain/`](../tests/domain) | Isolated value-type, `VfsPath`, `Frontmatter`, heading, text, and section-model invariants |
| [`tests/backend/`](../tests/backend) | Virtual planning and immutable transactions with `FileSystem(Snapshot(...))`, plus real-disk publication, locking, identity, schema reset and `Backend` lifecycle. Target cases include ordered replay, late failure, frontmatter restoration, live and staged queries, retained history, reapplication and GC. |
| [`tests/fixtures/markdown/`](../tests/fixtures/markdown) | Curated single-file Markdown edge-case corpus (BOM, CRLF, Setext, frontmatter, quotes, code fences, duplicates, list-owned headings, H6/H7, complex links, escapes) protected by `.gitattributes` and `.nofixmd` |
| [`tests/fixtures/workspace/`](../tests/fixtures/workspace) | Shared Atlas Markdown fixture workspace exercising splits, merges, moves, link repair, and undo (always copied before writing) |
| [`tests/mcp/`](../tests/mcp) | FastMCP contract, query, workflow, cross-restart persistence, recovery, and serialized `tools/list` schema-size ceiling tests via `Client(mcp)` |
| [`tests/cli/`](../tests/cli) | Isolated CLI unit tests (`test_cli_{query,edits,errors}.py`) via `main(argv, deps=CliDependencies(...))` with shared `FakeWorkspace`/`FakeBackend` doubles, plus real-disk workflows, pipeline composition, CLI+MCP shared-store interop, and `python -m mdrefit` smoke test (`test_integration_cli.py`) |
| [`tests/assertions.py`](../tests/assertions.py) | Shared `raises_*` typed error context managers (`__tracebackhide__ = True`, `mdrefit.errors` only) and `snapshot_tree()` |
| [`tests/fakes.py`](../tests/fakes.py) | Shared in-memory `FakeWorkspace` and `FakeBackend` doubles for CLI and MCP unit tests |
| [`tests/benchmarks/`](../tests/benchmarks) | Opt-in workflow timing benchmarks (`workflows.py`) and cProfile hotspot summary helper (`hotspots.py`) |
| [`tests/smoke/`](../tests/smoke) | Installed stdio MCP smoke harness exercising all five tools and six MCP edit operations, including `patch`, outside the checkout |
| [`tests/test_distribution.py`](../tests/test_distribution.py) | Opt-in wheel and sdist installation checks covering the CLI and stdio MCP entry points (`--installed`) |
