# Module layout and package boundaries

This document maps the abstract architectural layers in [engine architecture](./architecture.md) and the contracts in [architecture contracts](./architecture-contracts.md) onto concrete modules in [`src/mdrefit/`](../src/mdrefit) and test suites in [`tests/`](../tests). Keeping concrete filenames here lets the core architecture docs stay independent of file reorganization. It reflects the architecture defined in `dev-docs/architecture*.md`.

## Layer-to-module mapping

### Primitives (package root)

| Module | Ownership |
| - | - |
| `__init__.py` | Package marker docstring |
| `_compat.py` | Python 3.15 compatibility helper (`freeze` -> `frozendict`) |
| `errors.py` | `MdrefitError` hierarchy, typed error codes, `EditId`, and size cap constants ([error taxonomy](./architecture-contracts.md#unified-error-taxonomy)) |

### Pure virtual domain (`src/mdrefit/domain/`)

Modules in this subpackage speak `VfsPath` and domain objects exclusively, with **zero imports** of `pathlib.Path`, `FsEntry`, `FileIdentity`, `FileRevision`, `FileTextFormat`, `FileBatch`, `CreatedDirectories`, `engine`, or OS casing helpers (enforced by `.pyscn.toml`).

| Module | Ownership |
| - | - |
| `domain/edits.py` | `CharOffset`, `Edit`, `Edits`, `shift_offset`, `inverse`, and `compose` |
| `domain/text.py` | `Span`, line splitting/offsets, blank separators, and span merging helpers |
| `domain/frontmatter.py` | `FrontmatterFormat` and immutable `Frontmatter` (`ruamel.yaml` / `tomllib` parsers) ([frontmatter](./architecture-contracts.md#virtual-addresses-document-model-and-frontmatter)) |
| `domain/paths.py` | `VfsPath`, `VirtualWorkspace`/`EditWorkspace` ports, `VfsView`, and glob/escape helpers ([addresses & ports](./architecture-contracts.md#virtual-addresses-document-model-and-frontmatter)) |
| `domain/markdown.py` | CommonMark H1--H6 `parse_blocks`, `ParsedHeading`, `ParsedSource`, and `LineIndex` |
| `domain/links.py` | Unified syntactic CommonMark `Link` model and pure `rebase_spelling` helper ([reference resolution](./architecture-contracts.md#reference-resolution)) |
| `domain/intents.py` | `Move`, `Insert`, `Remove`, `Update` intents, `UpdateScope`, and target/backlink predicates ([operations](./architecture-contracts.md#operations)) |
| `domain/documents.py` | `Document`, `Sections`, `Section`, `Heading` (H1--H6), `Fragment`, cached `ParsedSource`/`Link` tuples ([document model](./architecture-contracts.md#virtual-addresses-document-model-and-frontmatter)) |
| `domain/changes.py` | `ChangeSet`, `BatchPreview`, `UndoScope`, symmetric delta records, and `reverse_endpoints` ([changesets](./architecture-contracts.md#logical-changesets-and-immutable-transactions)) |
| `domain/v4a.py` | V4A patch parser (`parse_v4a`, `resolve_hunks`, `anchor_context`; MIT notice retained) ([V4A translation](./architecture-contracts.md#update-examples-and-v4a-translation)) |
| `domain/link_checks.py` | Shared pure link/anchor resolver (`LinkStatus`, `ResolvedLinkTarget`), slugs, and merge-definition checks ([reference resolution](./architecture-contracts.md#reference-resolution)) |
| `domain/references.py` | `ReferenceIndex` (lossless `](` / `]:` pre-filter), `check_safety`, and `propose_repairs` ([reference resolution](./architecture-contracts.md#reference-resolution)) |
| `domain/virtual_overlay.py` | `VirtualOverlay` tracking virtual creations, removals, relocations, and ignore-aware DFS |
| `domain/vfs.py` | `VfsDraft` pure virtual overlay (`VfsView`), loading, `MISSING` suggestions, and splice ledger ([virtual draft](./architecture-contracts.md#virtual-workspace-port-and-draft)) |
| `domain/updates.py` | `apply_update` and `match_update` for metadata, body, scoped, and contextual updates |
| `domain/matching.py` | Pure scope-aware literal and contextual text-slice matching and postimage checks |
| `domain/restore.py` | Section placement, owned-gap binding, subtree reversal, separator postimages, and wrapper creation |
| `domain/transfer_finalizer.py` | `TransferFinalizer` tracking placements, donor tails, extraction runs, and separator postimages |
| `domain/merges.py` | `DocumentMerger` and document/folder merge validation (`drop_donor_frontmatter`) |
| `domain/transfers.py` | `TransferTracker` facade for inserts, removals, moves, extractions, and multi-slot copies ([operations](./architecture-contracts.md#operations-and-compensation)) |
| `domain/staging.py` | `StagedDraft`, `stage()` (lazy `ReferenceIndex` skipping), V4A patching, and repair splicing ([request boundaries](./architecture.md#request-boundaries)) |
| `domain/replay.py` | `stage_inverse` (`repair_links=True`), extraction restore runs, and wrapper cleanup ([operations & compensation](./architecture-contracts.md#operations-and-compensation)) |
| `domain/verification.py` | Pure virtual group, reviewed-context/hunk, physical-removal, and text-effect checks ([live input checks](./architecture-contracts.md#live-input-checks)) |
| `domain/preview.py` | 5-level `DiffMode`, `PreviewOptions`, `Diff`, and `render_preview` over `BatchPreview` ([preview formats](./architecture.md#preview-and-diff-formats)) |

### Read-only query layer (`src/mdrefit/query.py`)

| Module | Ownership |
| - | - |
| `query.py` | `VfsQuery`, 4 `QueryTemplate`s, `QueryMeta`, `VfsNode`/`ResolvedLink`, `walk_vfs`, `query_vfs` (`purejq`), and `query_nodes` ([query layer](./architecture-contracts.md#read-only-vfs-query-layer)) |

### Physical storage and publication (`src/mdrefit/storage/`)

Sole owner of workspace-relative `pathlib.Path`, `.gitignore` discovery, global `~/.mdrefit/` state/lock directory helpers (`MDREFIT_STATE_DIR` override), OS symlinks/junctions, BOM/CRLF encoding (LF default for new files), TOCTOU (time-of-check to time-of-use) guards, topologically ordered publication, and reverse-order compensation.

| Module | Ownership |
| - | - |
| `storage/workspace.py` | Canonical root checks, `path_to_vfs`/`vfs_to_path`, `~/.mdrefit/` paths, `FileIdentity`/`FileRevision`, and `IgnoreCache` ([storage](./architecture-contracts.md#physical-storage-and-guarded-publication)) |
| `storage/batch.py` | `BatchSpec` IR, `FileBatch`/`PhysicalEvidence`, `FsEntry`/`FileGuard`/`WriteDependency`, and UTF-8 decoding ([storage](./architecture-contracts.md#physical-storage-and-guarded-publication)) |
| `storage/overlay.py` | `PhysicalOverlay`, relocation-pair validation, and `walk_entries` behind `StorageSession` |
| `storage/locks.py` | `WorkspaceLock` and cancellation/compensation helpers (lazy `anyio` and `filelock` imports) |
| `storage/fs_staging.py` | `StagedFile`, `DirectoryTracker`, `defer_sigint`, staging writes, guards, and owned-dir cleanup ([storage](./architecture-contracts.md#physical-storage-and-guarded-publication)) |
| `storage/compensation.py` | `CompletedStep` records, `CompensationHost`, and `BatchCompensator` rollback & `MANUAL_RECOVERY` ([compensation](./architecture-contracts.md#operations-and-compensation)) |
| `storage/publication.py` | `BatchPublisher` and `publish_batch` for topologically ordered writes under `defer_sigint()` ([storage](./architecture-contracts.md#physical-storage-and-guarded-publication)) |
| `storage/filesystem.py` | `Snapshot`, `StorageSession` (`compile`/`publish`/`verify_evidence`), and concrete `FileSystem` ([storage](./architecture-contracts.md#physical-storage-and-guarded-publication)) |

### Physical persistence (`src/mdrefit/persistence/`)

| Module | Ownership |
| - | - |
| `persistence/__init__.py` | Shared `normalize_utc` helper keeping `store.py` and `codec.py` acyclic |
| `persistence/codec.py` | Validated `JSONB` transaction codec (`TextSlice.source` dedup, blob ordinals, path-containment checks) ([store contracts](./architecture-contracts.md#orchestration-stores-and-preview)) |
| `persistence/store.py` | `SCHEMA_VERSION`, `TransactionStore`/`PublicationGuard` protocols, and lock-free `SqliteTransactionStore` ([PRAGMAs & DDL](./architecture-contracts.md#orchestration-stores-and-preview)) |

### Orchestration (package root)

| Module | Ownership |
| - | - |
| `engine.py` | Immutable `Transaction` type-states, `ReviewFingerprint`, `CommitCandidate`, and `propose`/`undo_*`/`plan` (zero `pathlib`) ([transactions](./architecture-contracts.md#logical-changesets-and-immutable-transactions)) |
| `backend.py` | `EditBackend`, `Backend`, `EditResult`/`ApplyResult`, `WorkspaceLock` scoping, guard wiring, and error translation ([orchestration](./architecture-contracts.md#orchestration-stores-and-preview)) |

### Adapter layer (`operations.py`, `mcp.py`, `src/mdrefit/cli/`)

| Module | Ownership |
| - | - |
| `operations.py` | Pydantic v2 discriminated edit unions: lean 5-op `McpEditOperation` and 6-op `CliEditOperation` ([CLI and MCP design](./cli-mcp-design.md)) |
| `mcp.py` | Lean 5-tool FastMCP stdio server, `create_server` DI factory, and `WorkspaceState` ([CLI and MCP design](./cli-mcp-design.md)) |
| `cli/__init__.py` | Re-exports `ExitCode`, `app`, and `main` for entry points (`pyproject.toml`, `scripts/cli_docs.py`, `__main__.py`) |
| `cli/context.py` | Stream I/O, lazy `rich.*` rendering, `CliContext`, `ExitCode.from_error`, and stdin/arg parsers ([CLI and MCP design](./cli-mcp-design.md)) |
| `cli/commands.py` | Cyclopts v5 CLI (`query`, `check-links`, `prepare`, `apply`, `undo`, `status`, `gc`, `mcp`) over `EditBackend` ([CLI and MCP design](./cli-mcp-design.md)) |
| `__main__.py` | Module entry point (`python -m mdrefit`) delegating to `cli.main()` |

## Intra-package dependency graph

```mermaid
flowchart TD
    accTitle: mdrefit intra-package import graph
    accDescr: Acyclic dependency flow from adapters through backend orchestration into pure domain, query, storage, and persistence subpackages.
    Adapters["cli/ / mcp.py / operations.py"] --> Backend["backend.py"]
    Adapters --> Query["query.py"]
    Adapters --> Domain["domain/ (edits, text, frontmatter, paths, markdown, links, intents, documents, changes, v4a, link_checks, references, virtual_overlay, vfs, updates, matching, restore, transfer_finalizer, merges, transfers, staging, replay, verification, preview)"]
    Backend --> Persistence["persistence/ (store.py, codec.py)"]
    Backend --> Engine["engine.py"]
    Backend --> Storage["storage/ (workspace, overlay, batch, locks, fs_staging, compensation, publication, filesystem)"]
    Backend --> Domain
    Persistence --> Engine
    Persistence --> Storage
    Persistence --> Domain
    Engine --> Storage
    Engine --> Domain
    Query --> Domain
    Storage --> Domain
    Domain --> Primitives["_compat.py / errors.py"]
    Storage --> Primitives
    Persistence --> Primitives
    Engine --> Primitives
    Query --> Primitives
    Adapters --> Primitives
```

Key dependency rules (enforced by `.pyscn.toml` with `fail_on_violations = true`):

- Eight layers match the package layout directly: `primitives`, `domain`, `storage`, `engine`, `persistence`, `backend`, `query`, and `adapters`.
- `persistence/` (`store.py`, `codec.py`) never imports `backend.py` (`EditId` and `TransactionError` live in `errors.py`) and acts as the physical persistence adapter implementing `TransactionStore`.
- Pure virtual modules (`domain/`, `query.py`), `operations.py`, `mcp.py`, `cli/commands.py`, and `errors.py` have zero `pathlib` imports and never import `storage/` (`cli/context.py` uses `pathlib.Path` only in `read_file_text` for local CLI file arguments). `engine.py` has zero `pathlib` imports and coordinates `StorageSession`, `BatchSpec`, and opaque `FileBatch`/`PhysicalEvidence` handles without inspecting physical guards or raw bytes.
- `domain/preview.py` operates strictly on `ChangeSet` and `BatchPreview` with zero `engine.py` imports; `CommitCandidate.render_preview()` lives on `engine.py`.
- `domain/staging.py` and `domain/replay.py` are independent siblings under `engine.py`; `domain/updates.py` separates `Update` execution from `VfsDraft`.
- `domain/transfers.py` -> `domain/merges.py` -> `domain/transfer_finalizer.py` -> `domain/restore.py` and `storage/publication.py` -> `storage/compensation.py` -> `storage/fs_staging.py` -> `storage/locks.py` are strictly acyclic.
- `backend.py` is the only orchestration module that triggers `StorageSession.publish()`.

## Test and fixture layout

| Path | Scope |
| - | - |
| [`tests/domain/`](../tests/domain) | Isolated value-type, `VfsPath`, `Frontmatter`, heading, text, and section-model invariants |
| [`tests/backend/`](../tests/backend) | Virtual planning & immutable transaction tests over in-memory `FileSystem(Snapshot(...))`, plus real-disk publication, locking, identity, TTL, schema-wipe, and `Backend` lifecycle tests |
| [`tests/fixtures/markdown/`](../tests/fixtures/markdown) | Curated single-file Markdown edge-case corpus (BOM, CRLF, Setext, frontmatter, quotes, code fences, duplicates, list-owned headings, H6/H7, complex links, escapes) protected by `.gitattributes` and `.nofixmd` |
| [`tests/fixtures/workspace/`](../tests/fixtures/workspace) | Shared Atlas Markdown fixture workspace exercising splits, merges, moves, link repair, and undo (always copied before writing) |
| [`tests/mcp/`](../tests/mcp) | FastMCP contract, query, workflow, cross-restart persistence, recovery, and serialized `tools/list` schema-size ceiling tests via `Client(mcp)` |
| [`tests/cli/`](../tests/cli) | Isolated CLI unit tests (`test_cli_{query,edits,errors}.py`) via `main(argv, deps=CliDependencies(...))` with shared `FakeWorkspace`/`FakeBackend` doubles, plus real-disk workflows, pipeline composition, CLI+MCP shared-store interop, and `python -m mdrefit` smoke test (`test_integration_cli.py`) |
| [`tests/assertions.py`](../tests/assertions.py) | Shared `raises_*` typed error context managers (`__tracebackhide__ = True`, `mdrefit.errors` only) and `snapshot_tree()` |
| [`tests/fakes.py`](../tests/fakes.py) | Shared in-memory `FakeWorkspace` and `FakeBackend` doubles for CLI and MCP unit tests |
| [`tests/benchmarks/`](../tests/benchmarks) | Opt-in workflow timing benchmarks (`workflows.py`) and cProfile hotspot summary helper (`hotspots.py`) |
| [`tests/smoke/`](../tests/smoke) | Installed stdio MCP smoke harness exercising all 5 tools and 5 lean MCP edit operations (plus CLI `patch`) outside the checkout |
| [`tests/test_distribution.py`](../tests/test_distribution.py) | Opt-in wheel and sdist installation checks covering the CLI and stdio MCP entry points (`--installed`) |
