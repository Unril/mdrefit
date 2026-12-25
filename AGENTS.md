# Repository Guidelines

`mdrefit` refactors Markdown through CLI and MCP adapters. Edits preview by default.

## Project structure

- `src/mdrefit/` holds the Markdown refactoring backend organized into eight acyclic layers (see [module layout](dev-docs/module-layout.md) for the exact package-to-layer mapping):
  - **Pure virtual domain & read queries:** `VfsPath`, `Document`, `Frontmatter` (`ruamel.yaml` YAML 1.2 + stdlib `tomllib`), CommonMark H1--H6 `ParsedSource`/`ParsedHeading`, unified syntactic `Link` + VFS `ResolvedLinkTarget`, `Operation`, `ChangeSet`, `VfsDraft`, `ReferenceIndex`, staging, inverse replay, V4A translation, and unified read-only queries (`query.py` via `purejq`, built-in `QueryTemplate`s `broken_links`/`links`/`backlinks`/`frontmatter`, opt-in `QueryMeta`). Speaks `VfsPath` exclusively with zero `pathlib.Path`/`FsEntry`/`FileBatch` dependencies.
  - **Physical storage, publication & persistence (`storage/`, `persistence/`):** `StorageSession` (`EditWorkspace`) / `FileSystem`, storage-neutral `BatchSpec` IR (`FileWriteSpec`, `FileRemoveSpec`, `WriteOrderSpec`), physical overlay, `.gitignore` discovery (`Remove(directory)` refuses `.gitignore`d entries unless `include_ignored_glob` matches; symlinks refused unconditionally in storage with `SYMLINK_UNSUPPORTED` [CLI exit `1`] except read-only `query_vfs`, which always passes `on_skipped`), BOM/CRLF encoding (LF default for new files; single-donor EOL inheritance on extract/copy), `FileBatch` compilation, `WorkspaceLock` (`~/.mdrefit/locks/<hash>.lock`, `5.0`s blocking timeout), topologically ordered publication (`WriteDependency`), reverse-order compensation, opaque `PhysicalEvidence`, and lock-free `SqliteTransactionStore` + `persistence/codec.py` (global `~/.mdrefit/state.db`, `JSONB` `payload`, binary-only `payload_blobs` with `ON DELETE CASCADE`, unified `20 MiB` cap, single `PRAGMA user_version` reset, `gc`-only `VACUUM`, 1-day default TTL, immediate row/blob deletion on undo and discard, single-workspace `gc --include-busy`; see [architecture contracts](dev-docs/architecture-contracts.md#orchestration-stores-and-preview) for SQLite PRAGMAs and DDL).
  - **Orchestration & preview:** `Backend` (`for_roots` / `open_workspace_for_roots` for CLI/MCP, `for_workspace` for direct callers/tests), immutable `Transaction` type-states (`PendingTransaction` with compact `ReviewFingerprint` -> `ValidatedCommit` -> `CommittedTransaction` -> `ValidatedUndo`), `prepare` / `preview_transaction(edit_id, preview=PreviewOptions)` (pending re-preview & undo preview via `prepare_edit(edit_id=...)` / `mdrefit prepare EDIT_ID`; never resets `updated_at`), compact `ApplyResult` (`status`: `applied`/`verified`/`undone`/`discarded`/`noop`, files-only single-bucket `FileChangeStats` zeroed on `verified`/`discarded`/`noop`, `replacements`, `warnings`), pure virtual `verification`, and 5-level `DiffMode` (`stats`/`files`/`ops`/`trimmed`/`full`) with separate `summary`/`diff` fields and warnings in all modes (see [preview and diff formats](dev-docs/architecture.md#preview-and-diff-formats)).
- `tests/` holds domain (`tests/domain/`), backend (`tests/backend/`), MCP (`tests/mcp/`), CLI (`tests/cli/`), integration (`tests/integration/`), benchmark (`tests/benchmarks/`), and installed smoke (`tests/smoke/`, `tests/test_distribution.py`) suites alongside `tests/fixtures/`, `tests/conftest.py`, and `tests/test_workflows.py`.
- Global runtime state lives under `~/.mdrefit/` (overridable via `MDREFIT_STATE_DIR`): `state.db` (SQLite + `JSONB` for `SqliteTransactionStore`) and `locks/<sha256(canonical_workspace)>.lock` (OS kernel locks for `WorkspaceLock`). No `.mdrefit/` folder or lock file is created inside user workspaces.
- Keep temporary plans and reports under ignored `work/`.

### Architecture boundaries

- Authoritative docs: [use-cases.md](dev-docs/use-cases.md) (workflows), [architecture.md](dev-docs/architecture.md) (layers, invariants, lifecycle, preview/query formats), [architecture-contracts.md](dev-docs/architecture-contracts.md) (protocols, types, unified `MdrefitError` taxonomy, matrices), [architecture-scenarios.md](dev-docs/architecture-scenarios.md) (`S01`--`S30`), [cli-mcp-design.md](dev-docs/cli-mcp-design.md) (interleaved CLI & MCP surface, 5-tool / 5-op lean MCP vs. 6-op CLI schemas, workflows & pipelines), and [module-layout.md](dev-docs/module-layout.md) (concrete module map).
- Derive architectural changes from concrete use cases, evaluating them independently of current code first because existing code may be wrong or overengineered. Update docs first and then sync code to match. Before adding a use case the current architecture does not directly support, pause and discuss whether it is needed, what breaks without it, and how it fits.
- CLI and MCP adapters (`cli/`, `operations.py`, `mcp.py`) pass requests to `Backend` and format public results (`EditResult` / `ApplyResult` / `MdrefitError`). Keep drafts, changesets, physical batches, and `PhysicalEvidence` internal.
- **Lean MCP surface (90/10 split):** Because MCP tool schemas consume LLM context on every turn, keep MCP compact (**5 tools**, 8-param `query`, 5-param `prepare_edit`, **5 lean edit ops** `move`/`copy`/`insert`/`remove`/`update`, terse 1--2 line docstrings & short `Field` descriptions, `$defs`/`$ref` with `dereference_schemas=False`, compact default outputs, and a `tests/mcp/` serialized `tools/list` schema-size ceiling) covering ~90% of daily Markdown work; push V4A `patch`, bulk query pipes, `--slurp`/`--no-ignore`/`--exclude`/`--meta`, `--include-ignored`, contextual `update` flags, `--max-lines`, `-F patch`, `status`, and `gc` to the CLI.
- **Operating assumptions:** Single user on a trusted local PC most of the time; concurrent-process consistency is preserved via `WorkspaceLock` + SQLite `WAL` without crash-recovery or distributed machinery, no `fsync`, and a single `PRAGMA user_version` reset with no migrations. Within one pass, assume no concurrent external mutations and cache reads, parses, and derived maps in memory (relying on the OS page cache and lossless `](` / `]:` pre-filtering with no persistent link cache, while keeping live pre-replace TOCTOU checks on publication).
- **Supported MCP clients:** Only the latest versions of Claude CLI/App, Pi CLI, Codex CLI/App, Grok CLI, and Antigravity (AGY) CLI/App. Modern JSON Schema `$defs`/`$ref` (`dereference_schemas=False`) and modern MCP protocol features are assumed without legacy client workarounds.
- Pure virtual domain (`domain/`), read queries (`query.py`), `operations.py`, `mcp.py`, `cli/commands.py`, and `errors.py` use `VfsPath` and domain objects only, with zero `pathlib.Path` or storage-layer imports (layer imports enforced by `pyscn` architecture rules; `cli/context.py` uses `pathlib.Path` only in `read_file_text` for local CLI file arguments). `engine.py` has zero `pathlib.Path` imports and coordinates `StorageSession` and opaque `FileBatch`/`PhysicalEvidence` handles without inspecting physical guards or raw bytes. `backend.py` wires `StorageSession`, `WorkspaceLock`, and `SqliteTransactionStore` (the physical persistence adapter implementing `TransactionStore`, which owns `~/.mdrefit/state.db` with `MDREFIT_STATE_DIR` override). Only `storage/` (`filesystem`, `publication`, `compensation`, `fs_staging`, `locks`, `batch`, `overlay`, `workspace`) and `persistence/` (`store`, `codec`) operate on workspace `pathlib.Path`, `FsEntry`, `FileIdentity`, `FileRevision`, `FileGuard`, `FileTextFormat`, `FsMove`, `WriteDependency`, and `CreatedDirectories`.
- All expected failures inherit from `MdrefitError` (`InputError(InputErrorCode)`, `ConflictError(Reason)`, `StorageError(StorageErrorCode)`, `TransactionError(TransactionCode, reason=...)` + `CommitError`). `Backend` propagates `InputError` directly on every phase; `Backend.prepare` propagates `ConflictError`; `Backend.preview_transaction`, `Backend.apply`, and `Backend.undo` translate `ConflictError` to `TransactionError(FILE_CHANGED / UNDO_FILE_CHANGED, reason=...)`.

## Build, Test, and Development

Use Python 3.15+, `uv` and [just](justfile) from the repository root. Run `just` to list recipes. Keep normal sync behavior. Set `UV_NO_SYNC=1` only on request or to diagnose an environment issue.

Do not relocate `UV_CACHE_DIR` (external clients such as Codex may rely on its configured location). If `.venv` shows missing wheel files or `py.typed` stubs after a resync (such as `ModuleNotFoundError` inside an installed package or sudden `reportMissingTypeStubs`), ask the user to clean and rebuild the uv cache.

### Stage verification

The coordinator batches shared checks at stage end, after review fixes. Run focused tests serially and earlier only for baselines, reproduction or implementation decisions.

- Run `just check` (covers `workflows`, `cli-docs --check`, `lint`, `complexity`, `deadcode`, `deps`, `types`, and `test`) plus `uv run --locked --group dev pyscn check src`. Use `just test -n 6` for parallel pytest runs.
- For [Dependabot](.github/dependabot.yml) or [CodeQL](.github/workflows/codeql.yml) changes, run `just test tests/test_workflows.py` and `just workflows` unless `just check` already covered them. See [activation requirements](dev-docs/ci-and-publishing.md#dependency-updates-and-code-scanning).
- Run `just md-check` (or pass specific paths) to lint Markdown with `markdownlint-cli2`, `just format` (Ruff + `dprint`) for formatting, and `uv run --locked mdrefit check-links <path>` for local links.
- Check unstaged whitespace with `git diff --check` and staged whitespace with `git diff --cached --check` as applicable.

Report failures, warnings and skips. Keep verbose logs on disk. Rerun affected checks after fixes.

For long documents use `just outline README.md --context 0` followed by `bat -n -r START:END`. In `mdrefit` MCP use a `VfsPath` from `query` with `prepare_edit`. Refresh ranges after edits.

### Recipe reference

- `just setup` installs locked dependencies. `just mdrefit` lists CLI commands.
- After editing help in `src/mdrefit/cli/commands.py`, run `just cli-docs` and include the [generated reference](dev-docs/cli-reference.md) in the change. Verify with `just cli-docs --check`.
- `just format` runs Ruff across the checkout and [dprint](https://dprint.dev/install/) on configuration files. `just workflows` requires actionlint and uses ShellCheck when available.
- `just lint`, `just types` and `just complexity` run individual checks. `just types` (included in `just check`) runs both `basedpyright` and `uv check --preview-features check-command --locked --group test`. Ruff limits cyclomatic complexity to 10 and complexipy limits cognitive complexity to 14. Try `just complexity --suggest-refactors` before `--fix`. Review edits.
- `just audit` combines `just deadcode` (Vulture, 80%), `just deps` (deptry) and `just pyscn`. After `just check`, only pyscn remains. Inspect skipped files in `.pyscn/reports/` and verify dynamic callers before removing code.
- `just test tests/mcp` selects MCP tests. `just coverage` reports line and branch coverage. `just mutate run` runs mutation testing.
- Use `just benchmark` for [timings](dev-docs/performance.md) in `tests/benchmarks/`. Compare reports with `just benchmark-compare old.json new.json`. Run `just profile` then `just hotspots` to locate slow functions.
- `just build` creates distributions. Opt into `just smoke` to install both outside the checkout and run `tests/test_distribution.py`. Add `--dist-dir dist` to reuse a build.
- `just clean` removes builds, caches and mutation results. `just mutate-clean` and `just venv-clean` target mutation artifacts and `.venv` respectively.

## Coding Style and Naming

Use four spaces, `snake_case` functions and variables, `PascalCase` types and strict typing. Prefer typed intents, `StrEnum` vocabularies, `kw_only=True` on swap-prone dataclasses, and immutable value types (`frozendict` / `tuple`). Keep behavior with the domain object that owns its rules. Use functions for independent algorithms and coordination.

Prefer existing library capabilities. Add abstractions for concrete needs. Treat analysis scores as review prompts.

Store Markdown bodies as immutable strings and derive lines on demand. Ignore insignificant trailing prose spaces only for matching or duplicate detection. Limit formatting fixes to edited content and its boundaries. Preserve hard breaks, code, indentation, list structure, uncertain whitespace and unrelated bytes. Retain exact source evidence for publication and undo.

Keep previews concise for humans and LLMs following [preview and diff formats](dev-docs/architecture.md#preview-and-diff-formats). Preserve required response fields.

Use lowercase hyphenated Markdown filenames except conventional names like `README.md`. Align list continuations with item text.

## Rollback and undo

- **Rollback.** Discard unpublished drafts. After partial publication, reverse only verified writes. If restoration is uncertain, block replay, keep `busy=1` persisted (exempt from automatic TTL cleanup), and report `MANUAL_RECOVERY` with `uncertain_paths` (inspect via `mdrefit status`, resolve manually, clear via `mdrefit gc --include-busy` for that workspace; `--include-busy --all` is rejected). Never overwrite another writer's changes.
- **Independent undo & expiration.** Undo by transaction ID in any safe order; `undo` on a pending ID discards it immediately (`status="discarded"`, zero disk writes). Committed undo (`guard.complete_undo()`) and pending discard (`store.discard(edit_id)`) immediately delete the row and cascading `payload_blobs` (zero tombstones). Calling `undo` on a genuinely absent valid 8-hex ID returns `ApplyStatus.NOOP` (`status="noop"`, zeroed stats) idempotently; malformed (non-8-hex) IDs raise `InputError(INVALID_OPERATION)`, wrong-workspace valid 8-hex IDs fail fast with `EDIT_EXPIRED`, and `busy=1` rows raise `MANUAL_RECOVERY`. `apply` and `prepare_edit(edit_id=...)` raise `InputError(INVALID_OPERATION)` on malformed IDs and `EDIT_EXPIRED` on absent, expired, or wrong-workspace valid 8-hex IDs. `SqliteTransactionStore` uses a single `PRAGMA user_version` reset (failing closed with `STORE_ERROR` if any `busy=1` row exists) with no migrations.
- **Rewrite conflicts.** Sharing a file alone does not invalidate an edit. Preserve unrelated changes. If ownership or placement is uncertain, or a new unreviewed inbound link requires repair on apply or undo (strict reviewed-only rule across both structural transfers and physical relocations), refuse the entire apply or undo before writing (`FILE_CHANGED` / `UNDO_FILE_CHANGED`) and retain the prior transaction state. Prefer safe refusal over speculative recovery.
- **Scoped and contextual replacements.** Both contextual and scoped undo verify exact committed occurrences and their local context rather than rewriting unrelated newly authored prose. Pending apply rejects with `FILE_CHANGED` if a scoped edit's reviewed `old` match set changed externally (no mid-preview partial satisfaction); committed retries verify idempotently without writing. Independent edits elsewhere in the same paragraph still apply and undo cleanly. Warn in preview about pre-existing destination matches.
- **Extraction undo consistency.** Undoing an extraction deletes the created receiver file only when it contains no independent added content, emitting a dangling-link warning if **file-level** inbound links remain (consistent with forward `remove`; late `#fragment` links targeting the moving section still reject with `UNDO_FILE_CHANGED` under `repair_links=True`).
- **Repeated headings.** Use the full heading path to distinguish names repeated under different parents. For identical sibling names, support undo while the document is unchanged. After an external edit, never rely on occurrence indexes alone. Reject undo if any part of the target path is ambiguous.
- **Link repair & CommonMark depth bounds.** Structural, heading, insert, copy, and file-move edits default to `repair_links=True` (opt out with `repair_links=False`). Resolve links lazily only when required; skip `ReferenceIndex` on non-structural edits (including `Update(ALL)` / document `patch`, which preserve `heading_key`s) and `repair_links=False` pure relocations, and skip workspace-wide backlink scans on `Insert` / `copy` when no existing anchors shift. Enforce CommonMark H1--H6 heading levels, rejecting moves/merges/normalizations/updates exceeding H6 with `ConflictError(Reason.CONSTRAINT)`.

Assume the OS and MCP host stay running and the CLI is never forcibly killed mid-edit. Handle Ctrl+C, MCP cancellation and other expected shutdown requests. Flush and close streams normally without `fsync`. Crash recovery is out of scope. Git can restore committed content, but uncommitted edits may be lost.

## Testing

Give each behavior one primary test home and preserve fixtures under `tests/fixtures/`.

- Test engine behavior through `plan()` and immutable transaction states in `tests/backend/` using in-memory `Snapshot`/`FileSystem` inputs, and test guarded publication, locking, TTL/schema-reset, and `Backend`/store lifecycles on real temporary workspaces. Assert observable results and typed `MdrefitError` subclasses (`InputError`/`InputErrorCode`, `ConflictError`/`Reason`, `StorageError`/`StorageErrorCode`, `TransactionError`/`TransactionCode`, `CommitError`) without depending on draft internals or exact preview formatting.
- Exercise splits, merges, moves, link repair and independent undo using `tests/fixtures/workspace/`. Copy fixtures before writing.
- Keep isolated path, frontmatter, heading, text, and section-model invariants in `tests/domain/`.
- Test MCP contracts through `native_client` in `tests/mcp/` and CLI parsing, output and exits through `main(argv)` in `tests/cli/`, substituting the backend where useful and keeping real workflows in `tests/integration/`.

## Commits and Pull Requests

Use focused, imperative subjects like `Document local setup`. Explain motivation, behavior and checks in pull requests. Link relevant issues and show before-and-after examples for Markdown output changes.
