# Module layout and package boundaries

This document maps the abstract architectural layers in [engine architecture](./architecture.md) and the contracts in [architecture contracts](./architecture-contracts.md) onto concrete modules in [`src/mdrefit/`](../src/mdrefit) and test suites in [`tests/`](../tests). Keeping concrete filenames here lets the core architecture docs stay independent of file reorganization. It reflects the authoritative target architecture from `dev-docs/architecture*.md` (code sync follows doc review).

## Layer-to-module mapping

### Primitives (package root)

| Module | Ownership |
| - | - |
| `__init__.py` | Package marker docstring |
| `_compat.py` | Python 3.15 compatibility helper (`freeze` -> `frozendict`) |
| `errors.py` | `MdrefitError`, `InputErrorCode` (`INVALID_PATH`, `INVALID_GLOB`, `INVALID_QUERY`, `INVALID_OPERATION`), `InputError`, `Reason`, `ConflictError`, `StorageErrorCode`, `StorageError`, `TransactionCode`, `TransactionError`, `CommitError`, `EditId`, `MAX_FILE_BYTES`, `MAX_FILE_SIZE_MESSAGE`, `MAX_UNDO_PAYLOAD_BYTES` |

### Pure virtual domain (`src/mdrefit/domain/`)

Modules in this subpackage speak `VfsPath` and domain objects exclusively, with **zero imports** of `pathlib.Path`, `FsEntry`, `FileIdentity`, `FileRevision`, `FileTextFormat`, `FileBatch`, `CreatedDirectories`, `engine`, or OS casing helpers (enforced by `.pyscn.toml`).

| Module | Ownership |
| - | - |
| `domain/edits.py` | `CharOffset`, `Edit`, `Edits`, `shift_offset`, `inverse`, `compose` |
| `domain/text.py` | `Span`, `source_lines`, `split_lines_keepends`, `line_offsets`, `missing_blank_separator`, `contains_offset`, `merge_overlapping_spans` |
| `domain/frontmatter.py` | `FrontmatterFormat`, `Frontmatter` (`create`, `parse`, `extract`, `with_interior`, `data` via private `ruamel.yaml` / `tomllib` parsers) |
| `domain/paths.py` | `VfsPath` (`has_occurrence`, trailing `/` normalization on physical inputs), `VfsPathPart`, `VirtualTail`, `VfsDestination`, `VfsEntry` (with byte `size`), `VfsEntryKind`, `VacantDestination`, `ResolvedDestination`, `VirtualWorkspace` (5 read-only methods), `EditWorkspace` (4 staging predicates), `VfsView`, `walk_filtered_tree`, `glob_matches_parts`, `glob_may_match_under_parts`, `has_drive_prefix`, `validate_glob`, `valid_disk_part`, `escape_part`, `address_parts` |
| `domain/markdown.py` | CommonMark H1--H6 `parse_blocks`, `ParsedHeading`, `ParsedSource` (cached `_tokens`, `code_block_spans`, `crosses_list_item`, `in_list`), `LineIndex`, `LineNumber` |
| `domain/links.py` | Unified syntactic CommonMark `Link` (`LinkKind`, `target`, `spelling`, `query`, `fragment`, `angle`, `start`, `end`, `line`, `signature`) and `rebase_spelling` returning `(spelling, use_angle)` using `parseLinkDestination`/`parseLinkTitle`, `markdown.parse_blocks`, and pure `posixpath` |
| `domain/intents.py` | `MoveKind`, `ResolvedMove`, `Move` (`drop_donor_frontmatter`), `Insert`, `Remove` (`target`), `UpdateScope`, `HunkConstraints`, `UpdateContext`, `Update` (optional `old`), `Operation`, `is_hunk_group`, `needs_backlinks`, `operation_targets` |
| `domain/documents.py` | `Fragment`, `Heading` (shared `_validate_level` for H1--H6 bounds, optional level updates), `MarkdownText`, `Sections`, `Section`, `Document` (caches `ParsedSource` and syntactic `Link` tuples keyed by its immutable markdown string, invalidated on mutation, within a pass), `Owner`, `TextSplice`, `markdown_input`, `walk`, `paths`, `occurrences`, `trailing_hash_closer`, `end_line`, `equivalent` (LF-only), `replace_document` |
| `domain/changes.py` | `FileDigest`, `FilePreview`, `BatchPreview`, `UndoScope` (incl. `cleanup_dirs`), `ChangeOrigin`, `DerivedKind`, `ReplayMode`, `WrapperAction`, `WrapperChange`, `TextSlice`, `TextChange` (derived `origin`, `replay_mode`, `retry_owner`), `GapEvidence`, `PlacedSection`, `ConsumedDocument`, `SubtreeChange`, `Relocation`, `RemovedFile`, `PhysicalAction`, `PhysicalChange`, `Change`, `AnchorTarget`, `AnchorChange`, `ChangeSet` (`resolved_moves`, `target_counts: Mapping[VfsPath, int]`, optional int `replacements`), `reverse_endpoints` (`assert_never`) |
| `domain/v4a.py` | V4A patch parser (`parse_v4a`, `resolve_hunks`, `anchor_context`; MIT notice retained from OpenAI Agents SDK `apply_diff.py`) |
| `domain/link_checks.py` | Read-only link, anchor, and merge-definition checks (`LinkStatus`, `ResolvedLinkTarget`, shared pure link-resolution helper used by both `ReferenceIndex` and `query.py`, `ReferenceDocuments`, `DefinitionTarget`, `Occurrence`, `collect_addresses`, `collect_anchors`, `compute_anchor_changes`, `anchor_slug`, `offset_in_fragment`, `document_occurrences`, `link_occurrences`, `verify_link_destinations`, `verify_anchor_slugs`, `definition_target`, `effective_definitions`, `verify_definitions`, `shared_merge_definitions`, `project_definition_target`, `verify_merge_definitions`) |
| `domain/references.py` | `ReferenceIndex` (`merge_anchors`, lossless `](` / `]:` backlink pre-filter skipping full Markdown parsing on link-free non-operand files), `ReferenceEdit`, `LinkRepairs`, `RepairPlan`, `FragmentOffsets`, `check_safety`, `propose_repairs` |
| `domain/virtual_overlay.py` | Public `VirtualOverlay` tracking virtual creations, removals, relocations, cached workspace lookups, and ignore-aware DFS via `walk_filtered_tree` |
| `domain/vfs.py` | `ChangeSlot`, `VfsDraft` (pure virtual document overlay implementing `VfsView`, document loading, `format_sources`, heading `MISSING` candidate suggestions, splice ledger, `record_replacements`) |
| `domain/updates.py` | `apply_update`, `match_update` (metadata, whole-fragment, scoped, and contextual `Update` execution with hoisted address resolution) |
| `domain/matching.py` | Pure scope-aware literal and contextual text-slice matching (`replacement_starts`, `context_position`, `exact_position`, `scoped_position`, `drifted_edits`, `merge_insertions`, `verify_postimage`, `substitution_edits`, `change_groups`) |
| `domain/restore.py` | `BoundDestination`, `BoundGap`, `section_placement`, `resolve_owned`, `verify_wrapper_effect`, `bind_restore_gap`, `restore_at`, `restore`, `reverse_subtree`, `separate_section` (returning all derived separator slots), `normalize_subtree`, `separator_postimage`, `create_stem_wrapper` |
| `domain/transfer_finalizer.py` | Public `TransferFinalizer` tracking placements, donor tails, extraction runs, and all separator postimages |
| `domain/merges.py` | Public `DocumentMerger` and document/directory merge validation and donor helpers (`drop_donor_frontmatter`) |
| `domain/transfers.py` | `TransferTracker` facade for inserts (single-parse full-doc creation), removals (`Remove.target`, refusing `.gitignore`d entries unless `include_ignored_glob` matches; symlinks refused unconditionally in storage), moves, extractions, and multi-slot copy reconciliation |
| `domain/staging.py` | `StagedDraft`, `stage()` (`repair_links=True` default; skips `ReferenceIndex` binding and VFS link resolution for non-structural edits: `BODY`/`PROSE`/`@frontmatter.*`/section `patch`, `Update(ALL)`/document `patch` (`heading_key`-preserving), non-shifting literal `Insert`, and `repair_links=False` pure relocations), `stage_draft()`, V4A body/document patching, reference safety & repair splicing |
| `domain/replay.py` | Inverse staging (`stage_inverse`, `repair_links=True` default), `target_counts`, extraction restore runs, merge vacancy checks, wrapper cleanup, consistent extraction-undo dangling warnings |
| `domain/verification.py` | Pure virtual group validation (`validate_group`), reviewed-edit and indexed-path checks (`verify_reviewed_context`, `verify_reviewed_hunks`, `verify_hunk_position`, `indexed_paths`), `verify_physical_removal`, `verify_text_effect` |
| `domain/preview.py` | Pure virtual 5-level `DiffMode` (`STATS`, `FILES`, `OPS`, `TRIMMED`, `FULL`), `PreviewOptions` (`diff`, `files`, `max_lines`, `untruncated`), `Diff(summary, diff, diff_stats)`, `render_preview(effects, batch, preview)` over `BatchPreview`/`FilePreview` (see [preview and diff formats](./architecture.md#preview-and-diff-formats)) |

### Read-only query layer (`src/mdrefit/query.py`)

| Module | Ownership |
| - | - |
| `query.py` | Standalone `VfsQuery` (`max_depth`, `no_ignore`, `exclude`), `QueryTemplate` (`broken_links`, `links`, `backlinks`, `frontmatter`), `QueryMeta`, generic `QueryResult[T]`, `VfsNode` (`to_summary`, `to_record`, `size`, `suffix`, `slug`, lazy `content`/`body`/`links`), `ResolvedLink`, `walk_vfs` (`frontmatter`, `line_spans`), `query_vfs` (`purejq`, opt-in `include_meta`), `query_nodes` (typed `VfsNode` results for CLI `-F tree` / implicit `-F raw`) |

### Physical storage and publication (`src/mdrefit/storage/`)

Sole owner of workspace-relative `pathlib.Path`, `.gitignore` discovery, global `~/.mdrefit/` state/lock directory helpers (`MDREFIT_STATE_DIR` override), OS symlinks/junctions, BOM/CRLF encoding (LF default for new files), TOCTOU guards, topologically ordered publication, and reverse-order compensation.

| Module | Ownership |
| - | - |
| `storage/workspace.py` | Canonical root checks, `path_to_vfs`/`vfs_to_path`, global state/lock directory resolution (`~/.mdrefit/`, `MDREFIT_STATE_DIR`), `FileIdentity`, `FilePermissions`, `FileRevision`, cached `IgnoreCache` (`igittigitt`), case-insensitive FS helpers |
| `storage/batch.py` | Storage-neutral compilation IR (`FileWriteSpec`, `FileRemoveSpec`, `WriteOrderSpec`, `BatchSpec` reusing `RemovedFile`/`Relocation`), `decode_utf8_text`, physical batch value types & opaque `FileBatch` operations (`UNTRACKED`, `FsEntry`, `FileGuard`, `CommittedFileAction`, `CommittedFile`, `FileTextFormat`, `FsInventory`, `CreatedDirectories` mapping alias, `DirectoryAction`, `DirectoryChange`, `FileChange.matches_observed`, `FsMove.map_parts`, `FsMove.refresh_identities`, `WriteDependency`, `FileBatch` with `is_empty`/`to_preview`, `PhysicalEvidence`, `matches_entry`) |
| `storage/overlay.py` | Physical overlay & relocation validation helpers (`PhysicalOverlay`, `validate_relocation_pairs`, `occupied_path`, `walk_entries`; reuses `domain/paths.py` glob helpers) behind `StorageSession` |
| `storage/locks.py` | `WorkspaceLock`, `check_cancellation`, `is_cancellation`, `is_compensable` (owns lazy `anyio` and `filelock` imports) |
| `storage/fs_staging.py` | `StagedFile`, `DirectoryTracker`, `defer_sigint`, `exclusive_open`, `write_contents`, `verify_publication`, `stage_file`, `cleanup_directories`, `check_windows_writable`, `raise_compensated_or_manual`, `link_or_exclusive_create`, `matches_current_revision`, `verify_guards`, `order_unmoved_files`, `scan_live_tree`, `remap_move_keys` |
| `storage/compensation.py` | `CompletedFileWrite`, `CompletedRelocation`, `CompletedDirCreate`, `CompletedDirRemove`, `CompletedStep`, `CompensationHost` protocol, and `BatchCompensator` reverse-order rollback & `MANUAL_RECOVERY` |
| `storage/publication.py` | Public `BatchPublisher` and `publish_batch` coordinating topologically ordered forward batch execution (`WriteDependency` receiver-before-donor ordering) under `defer_sigint()` and delegating rollback to `BatchCompensator` |
| `storage/filesystem.py` | `Snapshot`, `StorageSession` (`compile(spec: BatchSpec, ...)`, `publish`, `verify_evidence`, `capture_exact_files`, `verify_exact_files`, `verify_evidence_postimages`, `undo_scope`, `paths_overlap`), `FileSystem` (batch compilation methods, `verify_physical_guards`, `verify_fs_relocation`, `compile`, `publish`, `verify_evidence`) |

### Physical persistence (`src/mdrefit/persistence/`)

| Module | Ownership |
| - | - |
| `persistence/__init__.py` | Shared `normalize_utc` helper keeping `store.py` and `codec.py` acyclic |
| `persistence/codec.py` | Compact validated `JSONB` transaction serializer/deserializer (deduplicated `TextSlice.source` string table, binary `payload_blobs` ordinals, strict type checks, and workspace path-containment hardening) |
| `persistence/store.py` | `SCHEMA_VERSION`, `TransactionStatus`, `TransactionSummary`, lock-free `TransactionStore` and `PublicationGuard` (`mark_published()`, `complete_commit()`, `complete_undo()`) protocols (`publication(edit_id)`, pure-read `require`/`get_if_present` with zero lazy `DELETE`s and `EDIT_EXPIRED` on wrong-workspace IDs, `InputError(INVALID_OPERATION)` on malformed IDs, `discard`, symmetric `list_records`/`sweep_expired` accepting `workspace_root`, `compact`), `SqliteTransactionStore` (`~/.mdrefit/state.db` with `JSONB` `payload`, binary-only `payload_blobs` with `ON DELETE CASCADE`, single `PRAGMA user_version = SCHEMA_VERSION` reset, `gc`-only `VACUUM`, workspace-scoped non-blocking `register()` sweeps, globally unique 8-hex `EditId`, injectable `clock`/`id_generator`, 1-day default TTL, immediate row/blob deletion on undo and discard, wrong-workspace `undo` raising `EDIT_EXPIRED`; see [architecture contracts](./architecture-contracts.md#orchestration-stores-and-preview) for PRAGMAs and DDL) |

### Orchestration (package root)

| Module | Ownership |
| - | - |
| `engine.py` | Immutable `ReviewFingerprint` (`relocation_inventories`, `merge_donor_digests`, `ambiguous_base`), `PendingTransaction` (owning `_revalidate_*` methods, no `FileBatch` across review pause), `ValidatedCommit` (non-optional `evidence`), `CommittedTransaction` (no forward `FileBatch`), `ValidatedUndo` (`committed`, `inverse`), `TransactionRecord`, `CommitCandidate` (`render_preview`), `propose()`, `undo_logical()`, `undo_relocation()`, `plan()` (zero `pathlib` imports) |
| `backend.py` | `EditBackend` protocol (with contract docstrings), re-exported `TransactionSummary`/`TransactionStatus`, `WorkspaceRoots`, `WorkspaceInfo`, `Backend` (`for_workspace`, `for_roots(roots, ttl=...)`, `open_workspace_for_roots(roots)`, `resolve_workspace_info(roots)` returning `WorkspaceInfo`, `open_workspace`, `list_records`, `sweep_expired` with `compact`, rejecting `include_busy=True, all_workspaces=True` and locking single-workspace `busy=1` cleanup, `prepare`, `preview_transaction(..., preview=PreviewOptions)`, `apply`, `undo` returning `ApplyStatus.NOOP` on genuinely absent valid 8-hex ID), `FileChangeStats`, `PreviewMode` (`PREVIEW`, `UNDO_PREVIEW`), `ApplyStatus` (`applied`/`verified`/`undone`/`discarded`/`noop`), `EditResult` (`mode`, `summary`, `diff`, `stats`, `to_dict`), `ApplyResult`, lock coordination, `guard.mark_published()` inside deferred signal scope with `guard.complete_commit` / `guard.complete_undo`, pre-publication `check_cancellation()`, `ConflictError` -> `TransactionError(FILE_CHANGED / UNDO_FILE_CHANGED)` translation, `InputError` pass-through |

### Adapter layer (`operations.py`, `mcp.py`, `src/mdrefit/cli/`)

| Module | Ownership |
| - | - |
| `operations.py` | Discriminated Pydantic v2.14 edit unions (`extra="forbid"`): lean 5-op `McpEditOperation` (`move`, `copy`, `insert`, `remove`, `update`; zero nested edit queries, `PatchOp`, `include_ignored_glob`, `CopyOp.items`, or contextual `UpdateOp` fields) and 6-op `CliEditOperation` (peer models adding `PatchOp`, `include_ignored_glob`, `CliCopyOp` with `items`, `CliUpdateOp` with `before_context`/`after_context`/`unique`), shared `TransferItem`, polymorphic `to_intents`/`preview_options`, `prepare_operation()`, and `parse_v4a` routing |
| `mcp.py` | Lean FastMCP stdio server exposing 5 tools (`workspace`, 8-param `query`, 5-param `prepare_edit` over 5-op `McpEditOperation` accepting `operation` or read-only idempotent `edit_id` plus `diff`/`files`, `apply_edit` returning compact `ApplyResponse`, idempotent `undo_edit` returning compact `ApplyResponse` and discarding pending IDs; all read/edit tools accept optional per-call `workspace`; terse docstrings & `$defs`/`$ref` schema budget), `create_server(deps=...)` DI factory (`McpDependencies`), `WorkspaceState` keyed by `antigravity.google/conversation_id`, shared `_run_tool`, Codex metadata root discovery, and `run_server(...)` |
| `cli/__init__.py` | Re-exports `ExitCode`, `app`, and `main` for entry points (`pyproject.toml`, `scripts/cli_docs.py`, `__main__.py`) |
| `cli/context.py` | Stream I/O (UTF-8 pipes vs Rich TTY/color), lazy `rich.*` via `__lazy_modules__` and `@cache` theme/highlighter factories, `CliContext` methods, `ExitCode.from_error`, duration/jq-var/`--from-json`/`--from-lines` parsing, single-stdin-consumer checks, and `tree`/`table`/`raw`/`patch` rendering |
| `cli/commands.py` | Cyclopts v5 CLI adapter (`Inspect`, `Edit`, `Transactions`, `Server` command/parameter groups) exposing `query` (TTY `-F` auto-default: `tree` only when `--template`/`--select`/`--slurp` omitted; `-d`/`--max-depth`, `-I`/`--no-ignore`, `-E`/`--exclude`, `-C`/`--context`, 4 templates, `--meta` to stderr; missing explicit `ROOT` raises `MISSING`), `check-links` (`-I`, `-E`), `prepare` (`--from-json`, `--from-lines`, `--include-ignored`, 6 edit subcommands incl. `patch` & contextual `update` flags + default `EDIT_ID` re-preview with `--diff`, `--file`, `--max-lines`, `-F patch`), `apply`, `undo`, `status`, `gc`, and `mcp` over `EditBackend` / `VirtualWorkspace` with shared `Annotated` option aliases and injectable `CliDependencies` |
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
| [`tests/cli/`](../tests/cli) | Isolated CLI unit tests via `main(argv, deps=CliDependencies(...))` with in-memory `FakeWorkspace`/`FakeBackend` doubles |
| [`tests/integration/`](../tests/integration) | End-to-end real-disk CLI workflows, pipeline composition, CLI+MCP shared-store interop, and `python -m mdrefit` smoke test |
| [`tests/benchmarks/`](../tests/benchmarks) | Opt-in workflow timing benchmarks (`workflows.py`) and cProfile hotspot summary helper (`hotspots.py`) |
| [`tests/smoke/`](../tests/smoke) | Installed stdio MCP smoke harness exercising all 5 tools and 5 lean MCP edit operations (plus CLI `patch`) outside the checkout |
| [`tests/test_distribution.py`](../tests/test_distribution.py) | Opt-in wheel and sdist installation checks covering the CLI and stdio MCP entry points (`--installed`) |
