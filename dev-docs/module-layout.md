# Module layout and package boundaries

Use this map to locate the modules and tests responsible for each [architecture layer](./architecture.md#layered-architecture). Module paths are relative to [`src/mdrefit/`](../src/mdrefit). The [contracts](./architecture-contracts.md) explain what each layer guarantees to callers.

## Layer-to-module mapping

### Primitives (package root)

| Module | Ownership |
| - | - |
| `__init__.py` | Package marker docstring |
| `_compat.py` | Python 3.15 compatibility helper (`freeze` -> `frozendict`) |
| `_json.py` | Reusable `jsonyx` compact encoder/decoder (`dumps`, `loads`) and `DECODE_ERRORS` |
| `common.py` | Full `EditId`, unresolved `EditRef`, `EditRef.parse`, shared size limits |
| `errors.py` | Typed exceptions and their shared CLI and MCP diagnostics ([error taxonomy](./architecture-contracts.md#unified-error-taxonomy)) |

### Pure virtual domain (`src/mdrefit/domain/`)

Domain modules use virtual addresses and domain objects. Keep physical paths, file identities, encoding, OS casing rules and orchestration outside this package.

| Module | Ownership |
| - | - |
| `domain/edits.py` | `CharOffset`, `Edit`, `Edits`, `shift_offset`, `inverse`, and `compose` |
| `domain/text.py` | Shared UTF-8 decoding and `FileTextFormat` for staged and stored bytes, `Span`, line splitting/offsets, blank separators, and span merging helpers |
| `domain/frontmatter.py` | `FrontmatterFormat` and immutable `Frontmatter`, YAML and TOML parsing, source-preserving shallow merge and reversal of touched keys ([frontmatter](./architecture-contracts.md#virtual-addresses-document-model-and-frontmatter)) |
| `domain/paths.py` | `VfsPath`, path parts, destinations, `filename_key`, escaping and glob matching ([address syntax](./architecture-contracts.md#virtual-addresses-document-model-and-frontmatter)) |
| `domain/workspace.py` | `VfsEntry`, `resolve_virtual_path`, vacant destinations, listing and discovery, `VirtualWorkspace` and `EditWorkspace` ([workspace contracts](./architecture-contracts.md#virtual-workspace-port-and-draft)) |
| `domain/markdown.py` | CommonMark blocks, `ParsedSource` coordinates, heading hierarchy, ranges and closing reference spans |
| `domain/links.py` | `LinkScan`, protected spans, relative URL spelling, decoded path validation and Markdown link formatting ([reference resolution](./architecture-contracts.md#reference-resolution)) |
| `domain/intents.py` | `Move`, `Insert`, `Remove`, `Update`, `Patch` intents, `Step` (`payload_bytes` and options), `UpdateScope` and target/backlink predicates ([operations](./architecture-contracts.md#operations)) |
| `domain/documents.py` | Editable tree, source reuse, fragment traversal and address collection ([document model](./architecture-contracts.md#virtual-addresses-document-model-and-frontmatter)) |
| `domain/changes.py` | `ChangeSet` aggregates ordered effects and computes undo costs. `Relocation.apply` maps one subtree. `DraftOutputs.moved_cleanup_dirs` and `surviving_restored_files` track owned paths through successive moves. See the structural evidence ([changesets](./architecture-contracts.md#logical-changesets-and-immutable-transactions)) |
| `domain/v4a.py` | V4A patch parser (`parse_v4a`, `resolve_hunks`, `anchor_context`; MIT notice retained) ([V4A translation](./architecture-contracts.md#update-examples-and-v4a-translation)) |
| `domain/link_checks.py` | Resolve workspace targets, canonicalize document fragments, spell heading fragments and check shared merge definitions ([reference resolution](./architecture-contracts.md#reference-resolution)) |
| `domain/references.py` | `ReferenceIndex` binds links, plans forward repairs and checks unchanged links during reversal ([reference resolution](./architecture-contracts.md#reference-resolution)) |
| `domain/virtual_overlay.py` | `VirtualOverlay` tracks file and directory membership across steps, cancels renames of deleted trees before paths can be reused and supplies current paths to `DraftWorkspace` for filtered reads and empty-directory cleanup |
| `domain/draft.py` | `VfsDraft` owns the [editable workspace](./architecture-contracts.md#virtual-workspace-port-and-draft), staged files, document mutations and retries. |
| `domain/binding.py` | `DraftBindings` resolves paths and destinations, loads documents and binds owners for the current step. |
| `domain/ledger.py` | `StepChanges` records one operation and completes deferred evidence in order. |
| `domain/updates.py` | Shared scope and prose exclusions for counting and applying text updates |
| `domain/matching.py` | Pure scope-aware literal and contextual text-slice matching and postimage checks |
| `domain/restore.py` | Bind restoration gaps, detect later edits that block structural undo and reverse subtrees |
| `domain/transfer_finalizer.py` | Fit and place incoming sections, trim donor tails and verify separators after link repair |
| `domain/merges.py` | `DocumentMerger` selects and validates donors for moves and copies, merges content and records consumed documents |
| `domain/transfers.py` | `Transfer` binds endpoints and direct folder merge donors for the current staging attempt before link indexing. A plain rename goes straight to the draft. `TransferTracker` keeps the work needed after link repair for other transfers. |
| `domain/staging.py` | `stage()` applies one ordered step to a draft and returns its `ChangeSet`. Build the reference index only when needed ([request boundaries](./architecture.md#request-boundaries)) |
| `domain/replay.py` | `stage_inverse` reverses one committed step, including saved destination edits before a physical move back ([operations & compensation](./architecture-contracts.md#operations-and-compensation)) |
| `domain/verification.py` | Check reviewed context and patch hunks before applying. Verify each committed step against the draft during retry, including section ownership, text, anchors and links ([live input checks](./architecture-contracts.md#live-input-checks)). |
| `domain/preview.py` | `PreviewMode` and `Review` combine logical changes and `BatchPreview` into file and directory records, cache diffs and counts and check patch representability. Keep deletion and restoration at the same path distinct. |
| `domain/diff.py` | Render Git patches and trimmed excerpts. Count added and removed lines before clipping. |

### Read-only query layer

| Module | Ownership |
| - | - |
| `query.py` | Resolve [query roots](./query-and-preview.md#views-and-scope) and evaluate VFS and review queries (`query_vfs`, `query_review`). `VfsQuery` validates options, compiles the filter and pages results. `GeneratedContent` reuses filters across steps while reading fresh draft data. |
| `source.py` | Presentation hints (`CodeBlock`, `SourceString`) carrying source code and language metadata for terminal display outside the JSON data model. |
| `jq/selection.py` | Compile and evaluate one expression with bindings and shared Markdown helpers. |
| `jq/records.py`, `jq/nodes.py`, `jq/links.py`, `jq/edits.py` | Expose records to jq. `jq/_field_types.py` supplies types generated from [types.yaml](../docs-source/jq/types.yaml). Keep purejq registration in `jq/_compat.py`. |

### Physical storage and publication (`src/mdrefit/storage/`)

Storage alone maps workspace addresses to `pathlib.Path`, discovers `.gitignore` rules and handles symlinks and junctions. It locates the state and lock directories under `~/.mdrefit/` or `MDREFIT_STATE_DIR`.

On publication, storage preserves BOM and line endings (LF by default for new files), checks ownership immediately before replacement, orders writes by dependency and reverses completed steps in reverse order on failure.

| Module | Ownership |
| - | - |
| `storage/roots.py` | Default workspace discovery, `WorkspaceSource`/`WorkspaceInfo`, explicit directory validation, canonical root keys, and `~/.mdrefit/` state/lock paths ([storage](./architecture-contracts.md#physical-storage-and-guarded-publication)) |
| `storage/ignores.py` | `IgnoreCache` for ancestor and per-directory `.gitignore` rules over disk roots (using a fixed synthetic root for snapshots) |
| `storage/workspace.py` | `path_to_vfs`/`vfs_to_path`, reserved component and symlink/junction checks, `resolve_rename_path`, disk casing helpers, and `FileIdentity`/`FileRevision` reads ([storage](./architecture-contracts.md#physical-storage-and-guarded-publication)) |
| `storage/batch.py` | `FileBatch` verifies published results and finalizes `PhysicalEvidence`. `FsMove` and `physical_origin` map paths in both directions. `FileChange` and `DirectoryChange` check their observed results. See the batch and format contracts ([storage](./architecture-contracts.md#physical-storage-and-guarded-publication)) |
| `storage/projection.py` | Reuse indexed moves and writes for projected query roots. Derive committed roots from publication evidence. |
| `storage/relocations.py` | `compile_relocations` reduces move chains, validates endpoints and captures surviving moves. Redirect deletions to their original sources. |
| `storage/locks.py` | Acquire and release `WorkspaceLock` and probe whether a workspace is busy. |
| `storage/signals.py` | Defer interrupts during publication, detect cancellation and determine when to compensate. |
| `storage/fs_staging.py` | `StagedFile`, `DirectoryTracker`, staging writes, guards, and owned-dir cleanup ([storage](./architecture-contracts.md#physical-storage-and-guarded-publication)) |
| `storage/compilation.py` | Assemble a `FileBatch` from compiled moves, directory changes and encoded files. Trace changes to their original guards and guard unchanged files. |
| `storage/evidence.py` | Capture file digests and verify physical guards, created files and published revisions before retry or undo. |
| `storage/publication_session.py` | `PublicationSession` owns verified writes and renames, file identities and completed actions for one publication attempt |
| `storage/compensation.py` | `BatchCompensator` reverses verified actions and reports [incomplete restoration](./architecture-contracts.md#operations-and-compensation) |
| `storage/publication.py` | `BatchPublisher` follows `FileBatch.order` for [guarded disk writes](./architecture-contracts.md#physical-storage-and-guarded-publication) under `defer_sigint()`. Snapshot tests consume the same order. |
| `storage/filesystem.py` | `Snapshot`, `FileSystem` and its `Workspace` adapter. Each projection has independent ignore rules and shares physical observations. The [storage boundary](./architecture-contracts.md#physical-storage-and-guarded-publication) owns publication. |

### Physical persistence (`src/mdrefit/persistence/`)

| Module | Ownership |
| - | - |
| `persistence/__init__.py` | `TransactionStore`, `PublicationGuard`, transaction status and summaries, retention defaults and UTC normalization |
| `persistence/codec.py` | Validated [SQLite payloads](./architecture-contracts.md#sqlite-storage), `FragmentSource` (`TextChange.source`) deduplication, blob ordinals and path containment |
| `persistence/store.py` | `SCHEMA_VERSION` and [schema reset](./architecture-contracts.md#schema-reset), ordered history and `SqliteTransactionStore` with [guarded state changes](./architecture-contracts.md#publication-guard) and [retention](./architecture-contracts.md#history-retention-and-garbage-collection) |

### Orchestration (package root)

| Module | Ownership |
| - | - |
| `engine.py` | [Immutable transactions](./architecture-contracts.md#logical-changesets-and-immutable-transactions). `plan` returns `NoopResult` when no net writes remain. Each `ReviewedStep` keeps the step, effects and fingerprint together through commit, verification and undo. |
| `backend.py` | `EditBackend`, `dispatch_query` (routing live reads directly to `query_vfs` without opening history and saved edits through `Backend.query`), `EditResult`/`ApplyResult`, reference resolution under `WorkspaceLock`, live or projected reads and separate review totals, pending undo, guarded publication, reapplication and error translation ([orchestration](./architecture-contracts.md#orchestration-stores-and-preview)) |

### Adapter layer

Both adapters use one query dispatcher. Live reads open only the workspace. Saved edits open the backend, which resolves the reference once under the same lock as the action. Adapters format selected pages and share structured error serialization. See [CLI and MCP design](./cli-mcp-design.md) for the public interface.

| Module | Ownership |
| - | - |
| `operations.py` | The five shared operation models and ordered step expansion. |
| `cli/operations.py` | `CliEditOperation` and its five CLI models, including ignore globs and update context. Reuse shared intent conversion. |
| `mcp/server.py` | `create_server`, stdio startup, skill registration and tool dispatch. Import the factory and `run_server` from `mdrefit.mcp`. |
| [`skills/mdrefit/`](../src/mdrefit/skills/mdrefit/SKILL.md) | Portable CLI and MCP instructions and references, shipped as [MCP resources](./cli-mcp-design.md#agent-skill). |
| `mcp/workspace.py` | Request metadata, scoped overrides, workspace precedence and injected dependencies. Storage checks the winning directory. |
| `mcp/operations.py` | `McpEditOperation` and the MCP-only patch request. Keep all hunks in one step. |
| `mcp/responses.py` | Tool response schemas, audit samples and validation errors. |
| `cli/__init__.py` | Re-exports `ExitCode`, `app`, and `main` for entry points (`pyproject.toml`, `scripts/docs/cli.py`, `__main__.py`) |
| `cli/context.py` | Stream I/O, console theme, configuration, `CliContext`, `ExitCode.from_error` and ownership of stdin |
| `cli/inputs.py` | Parse CLI input independently of terminal streams and formatting |
| `cli/rendering.py` | Rich layouts, summaries and tables |
| `cli/output.py` | Select and emit query, review and transaction results using the configured streams |
| `cli/commands.py` | Cyclopts app, dispatch, `query`, `apply`, `undo`, `status`, `gc` and `mcp`. |
| `cli/prepare.py` | Split `prepare` on standalone `+`, parse all steps with their subcommands and submit once. |
| `__main__.py` | Module entry point (`python -m mdrefit`) delegating to `cli.main()` |

### Documentation tooling

[Documentation sources](../docs-source/) contain the executable jq and workflow catalogues and templates for the README, public pages and portable skill. [Developer guides](./agent-reference.md) describe the contracts. [Starlight](../docs/src/content/docs/) publishes the public pages.

[generate.py](../scripts/docs/generate.py) writes or checks all outputs. In [scripts/docs](../scripts/docs/), `cli.py` reads Cyclopts help, `mcp.py` reads the server schemas, `jq.py` renders the catalogue, skill, runtime field types and lazy `cli/_jq_help.py` topics, and `workflows.py` renders saved CLI examples. `markdown.py` fills single-line placeholders.

## Intra-package dependency graph

```mermaid
flowchart TD
    accTitle: mdrefit intra-package import graph
    accDescr: Acyclic dependency flow from adapters through backend orchestration into pure domain, query, storage, and persistence subpackages.
    Adapters["cli/ / mcp/ / operations.py"] --> Backend["backend.py"]
    Adapters --> Query["query.py / source.py / jq/"]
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
    Engine --> Query
    Engine --> Domain
    Query --> Domain
    Storage --> Domain
    Domain --> Primitives["_compat.py / _json.py / common.py / errors.py"]
    Storage --> Primitives
    Persistence --> Primitives
    Engine --> Primitives
    Query --> Primitives
    Adapters --> Primitives
```

[`pyscn` rules](../.pyscn.toml) check the implemented dependencies. The [architecture test](../tests/test_architecture.py) checks that every source module maps to a configured `pyscn` layer and that `pathlib` imports stay outside the virtual layers. Review call sites to verify who publishes writes and which objects cross each boundary.

- Eight layers match the package layout directly: `primitives`, `domain`, `storage`, `engine`, `persistence`, `backend`, `query`, and `adapters`.
- `persistence/` implements `TransactionStore` without importing `backend.py`. Shared identifiers and errors live in the primitives layer.
- Pure virtual modules (`domain/`, `query.py`, `source.py`, `jq/`), `operations.py`, `mcp/`, `cli/{commands,inputs,operations,output,prepare,rendering}.py`, `_json.py`, `common.py` and `errors.py` exclude `pathlib` and `storage/`. The CLI context can read local file arguments.
- `engine.py` excludes `pathlib`. It evaluates generated inputs through the read-only query layer on the current projection, enforces the undo budget and pairs verified effects with batch previews. Storage verifies physical identities and file contents.
- `domain/preview.py` consumes the ordered `ChangeSet` values and one net `BatchPreview`. The engine supplies virtual values so query and preview need no engine or storage imports.
- `domain/staging.py` and `domain/replay.py` are independent siblings under `engine.py`; `domain/updates.py` separates `Update` execution from `VfsDraft`.
- Transfers depend on merges, then transfer finalization and restoration. Publication and compensation both use the same publication session. Neither the session nor the staging primitives import their callers.
- `backend.py` is the only orchestration module that triggers `FileSystem.publish()`.

## Test and fixture layout

| Path | Scope |
| - | - |
| [Documentation checks](../tests/docs/) | Generation, references and portable skill checks. CLI end-to-end tests run [jq terminal examples](../tests/cli/e2e/test_documented_queries.py) on the reference samples, [skill commands](../tests/cli/e2e/test_documented_skill.py) in temporary workspaces and [workflows](../tests/cli/e2e/test_documented_workflows.py) on isolated copies of Atlas. |
| [Site checks](../docs/tests/) | Built HTML, navigation, copy buttons and Markdown exports. |
| [`tests/domain/`](../tests/domain) | Isolated value-type, `VfsPath`, `Frontmatter`, heading, text, and section-model invariants |
| [`tests/backend/`](../tests/backend) | Virtual planning and immutable transactions with `FileSystem(Snapshot(...))`, plus real-disk publication, locking, identity, schema reset and `Backend` lifecycle. Covers ordered replay, late failure, frontmatter restoration, live and staged queries, retained history, reapplication and GC. |
| [`tests/fixtures/markdown/`](../tests/fixtures/markdown) | Curated single-file Markdown edge-case corpus (BOM, CRLF, Setext, frontmatter, quotes, code fences, duplicates, list-owned headings, H6/H7, complex links, escapes) protected by `.gitattributes` and `.nofixmd` |
| [`tests/fixtures/workspace/`](../tests/fixtures/workspace) | Shared Atlas Markdown fixture workspace exercising splits, merges, moves, link repair, and undo (always copied before writing) |
| [`tests/mcp/`](../tests/mcp) | Unit tests for operations and workspace selection, FastMCP integration tests for dispatch and schema budgets, and end-to-end workflows for persistence, recovery and edits |
| [`tests/cli/`](../tests/cli) | Unit tests for parsing and formatting, integration tests through `main(argv, deps=...)`, and end-to-end workflows for pipelines, CLI and MCP interoperability and `python -m mdrefit` |
| [`tests/conftest.py`](../tests/conftest.py) | Shared pytest options (`--installed`, `--dist-dir`), Hypothesis profiles, `atlas_source` and `atlas_dir` fixtures and autouse `MDREFIT_STATE_DIR` isolation |
| [`tests/assertions.py`](../tests/assertions.py) | Shared `raises_*` typed error context managers (`__tracebackhide__ = True`, `mdrefit.errors` only) and `snapshot_tree()` |
| [`tests/fakes.py`](../tests/fakes.py) | CLI and MCP integration fixtures. `snapshot_workspace` uses the real reader over in-memory files. `FakeBackend` records calls and supplies results or failures. |
| [`tests/op_strategies.py`](../tests/op_strategies.py) | Shared Hypothesis strategies for Markdown text and CLI/MCP edit operation payloads |
| [`tests/benchmarks/`](../tests/benchmarks) | Opt-in workflow timing benchmarks (`workflows.py`) and cProfile hotspot summary helper (`hotspots.py`) |
| [`tests/evals/`](../tests/evals) | Opt-in live Codex evaluation cases (`just eval`), result checks and offline trace-reader tests |
| [`tests/smoke/`](../tests/smoke) | Fresh-process CLI runner (`cli.py`) and installed stdio MCP smoke harness (`installed_mcp.py`) exercising `--workspace-tool`, `--skill` and all six MCP edit operations, including `patch`, outside the checkout |
| [`tests/`](../tests) root suites | Repository and packaging checks: [`test_architecture.py`](../tests/test_architecture.py) (layer mapping and `pathlib` boundaries), [`test_check_all.py`](../tests/test_check_all.py) (local check runner), [`test_wsl.py`](../tests/test_wsl.py) (WSL test runner), [`test_github_workflows.py`](../tests/test_github_workflows.py) (release and CI wiring), [`test_hotspots.py`](../tests/test_hotspots.py) (benchmark profile selection) and [`test_distribution.py`](../tests/test_distribution.py) (opt-in wheel and sdist `--installed` checks) |
