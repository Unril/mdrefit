# Repository Guidelines

`mdrefit` refactors Markdown through CLI and MCP adapters. Edits preview by default.

## Project structure

- `src/mdrefit/` holds the Markdown refactoring backend organized into eight acyclic layers (see [module layout](dev-docs/module-layout.md) for the exact package-to-layer mapping):
  - **Pure virtual domain & read queries:**
    - Domain primitives: `VfsPath`, `Document`, `Frontmatter` (`ruamel.yaml` YAML 1.2 + stdlib `tomllib`), CommonMark H1--H6 `ParsedSource`/`ParsedHeading`, unified syntactic `Link` + VFS `ResolvedLinkTarget`, `Operation`, `ChangeSet`, `VfsDraft`, `ReferenceIndex`, staging, inverse replay, and V4A translation.
    - Read-only queries: `query.py` via `purejq`, built-in `QueryTemplate`s (`broken_links`, `links`, `backlinks`, `frontmatter`), and opt-in `QueryMeta`.
    - Speaks `VfsPath` exclusively with zero `pathlib.Path`/`FsEntry`/`FileBatch` dependencies.
  - **Physical storage, publication & persistence (`storage/`, `persistence/`):**
    - Workspace & filesystem: `StorageSession` (`EditWorkspace`) / `FileSystem`, storage-neutral `BatchSpec` IR (`FileWriteSpec`, `FileRemoveSpec`, `WriteOrderSpec`), physical overlay, and `.gitignore` discovery.
    - Safety limits: `Remove(directory)` refuses `.gitignore`d entries unless `include_ignored_glob` matches; symlinks are refused unconditionally in storage with `SYMLINK_UNSUPPORTED` (CLI exit `1`), except read-only `query_vfs`, which always passes `on_skipped`.
    - Encoding & publication: BOM/CRLF encoding (LF default for new files; single-donor EOL inheritance on extract/copy), `FileBatch` compilation, `WorkspaceLock` (`~/.mdrefit/locks/<hash>.lock`, `5.0`s blocking timeout), topologically ordered publication (`WriteDependency`), reverse-order compensation, and opaque `PhysicalEvidence`.
    - Persistence: lock-free `SqliteTransactionStore` + `persistence/codec.py` using global `~/.mdrefit/state.db` (`JSONB` `payload`, binary-only `payload_blobs` with `ON DELETE CASCADE`, unified `20 MiB` cap, single `PRAGMA user_version` reset, `gc`-only `VACUUM`, 1-day default TTL, immediate row/blob deletion on undo and discard, single-workspace `gc --include-busy`). See [architecture contracts](dev-docs/architecture-contracts.md#orchestration-stores-and-preview) for SQLite PRAGMAs and DDL.
  - **Orchestration & preview:**
    - Entry points: `Backend` (`for_roots` / `open_workspace_for_roots` for CLI/MCP, `for_workspace` for direct callers/tests).
    - Lifecycle states: immutable `Transaction` type-states (`PendingTransaction` with compact `ReviewFingerprint` -> `ValidatedCommit` -> `CommittedTransaction` -> `ValidatedUndo`).
    - Preview & results: `prepare` / `preview_transaction(edit_id, preview=PreviewOptions)` (pending re-preview & undo preview via `prepare_edit(edit_id=...)` / `mdrefit prepare EDIT_ID`; never resets `updated_at`), compact `ApplyResult` (`status`: `applied`/`verified`/`undone`/`discarded`/`noop`, files-only single-bucket `FileChangeStats` zeroed on `verified`/`discarded`/`noop`, `replacements`, `warnings`), pure virtual `verification`, and 5-level `DiffMode` (`stats`/`files`/`ops`/`trimmed`/`full`) with separate `summary`/`diff` fields and warnings in all modes. See [preview and diff formats](dev-docs/architecture.md#preview-and-diff-formats).
- `tests/` holds domain (`tests/domain/`), backend (`tests/backend/`), MCP (`tests/mcp/`), CLI (`tests/cli/`, including real-disk `test_integration_cli.py`), benchmark (`tests/benchmarks/`), and installed smoke (`tests/smoke/`, `tests/test_distribution.py`) suites alongside shared `tests/fixtures/`, `tests/conftest.py`, `tests/assertions.py`, `tests/fakes.py`, and `tests/test_workflows.py`.
- `dev-docs/` holds internal architecture, contracts, scenarios, and design documentation.
- `docs/` holds the public Astro Starlight site (`docs/src/content/docs/` contains `index.md`, `guides/`, `concepts/`, and generated `reference/{cli,mcp-tools}.md`, using `astro-mermaid`, `starlight-codeblocks`, `starlight-links-validator`, `starlight-llms-txt`, `starlight-md-txt`, and `starlight-github-alerts`; check/build via `just docs-check` / `just docs-build`). Keep published pages plain `.md` (no `.mdx` or raw HTML/JSX; fenced `mermaid` blocks are supported via `astro-mermaid`), use root-relative `/mdrefit/.../` internal links, consult the [`starlight-codeblocks` reference](https://ewels.github.io/starlight-codeblocks/llms.txt) when writing or updating code examples in `docs/`, and never link into `dev-docs/`.
- `scripts/` holds the reference doc generator (`generate_docs.py`).
- Global runtime state lives under `~/.mdrefit/` (overridable via `MDREFIT_STATE_DIR`): `state.db` (SQLite + `JSONB` for `SqliteTransactionStore`) and `locks/<sha256(canonical_workspace)>.lock` (OS kernel locks for `WorkspaceLock`). No `.mdrefit/` folder or lock file is created inside user workspaces.
- Keep temporary plans and reports under ignored `work/`.

### Architecture boundaries

- Authoritative docs: [use-cases.md](dev-docs/use-cases.md) (workflows), [architecture.md](dev-docs/architecture.md) (layers, invariants, lifecycle, preview/query formats), [architecture-contracts.md](dev-docs/architecture-contracts.md) (protocols, types, unified `MdrefitError` taxonomy, matrices), [architecture-scenarios.md](dev-docs/architecture-scenarios.md) (`S01`--`S30`), [cli-mcp-design.md](dev-docs/cli-mcp-design.md) (interleaved CLI & MCP surface, 5-tool / 5-op lean MCP vs. 6-op CLI schemas, workflows & pipelines), and [module-layout.md](dev-docs/module-layout.md) (concrete module map).
- Derive architectural changes from concrete use cases, evaluating them independently of current code first because existing code may be wrong or overengineered. Update docs first and then sync code to match. Before adding a use case the current architecture does not directly support, pause and discuss whether it is needed, what breaks without it, and how it fits.
- CLI and MCP adapters (`cli/`, `operations.py`, `mcp.py`) pass requests to `Backend` and format public results (`EditResult` / `ApplyResult` / `MdrefitError`). Keep drafts, changesets, physical batches, and `PhysicalEvidence` internal.
- **Lean MCP surface (90/10 split):** MCP tool schemas consume LLM context on every turn, so keep MCP compact to cover ~90% of daily Markdown work:
  - Keep **5 tools**, 8-param `query`, 5-param `prepare_edit`, and **5 lean edit ops** (`move`/`copy`/`insert`/`remove`/`update`).
  - Use terse 1--2 line docstrings, short `Field` descriptions, `$defs`/`$ref` with `dereference_schemas=False`, compact default outputs, and a `tests/mcp/` serialized `tools/list` schema-size ceiling.
  - Keep specialized workflows on the CLI: V4A `patch`, bulk query pipes, `--slurp`/`--no-ignore`/`--exclude`/`--meta`, `--include-ignored`, contextual `update` flags, `--max-lines`, `-F patch`, `status` (default `-n 5`, with `diff_stats`), CLI-only `-1`/`-N` stack refs and 3--7 hex prefixes on `prepare`/`apply`/`undo` (MCP stays strict 8-hex `edit_id`), and `gc`.
- **Operating assumptions:** Single user on a trusted local PC most of the time; concurrent-process consistency is preserved via `WorkspaceLock` + SQLite `WAL` without crash-recovery or distributed machinery, no `fsync`, and a single `PRAGMA user_version` reset with no migrations. Within one pass, assume no concurrent external mutations and cache reads, parses, and derived maps in memory (relying on the OS page cache and lossless `](` / `]:` pre-filtering with no persistent link cache, while keeping live pre-replace TOCTOU checks on publication).
- **Supported MCP clients:** Only the latest versions of Claude CLI/App, Pi CLI, Codex CLI/App, Grok CLI, and Antigravity (AGY) CLI/App. Modern JSON Schema `$defs`/`$ref` (`dereference_schemas=False`) and modern MCP protocol features are assumed without legacy client workarounds.
- Pure virtual domain (`domain/`), read queries (`query.py`), `operations.py`, `mcp.py`, `cli/commands.py`, and `errors.py` use `VfsPath` and domain objects only, with zero `pathlib.Path` or storage-layer imports (layer imports enforced by `pyscn` architecture rules; `cli/context.py` uses `pathlib.Path` only in `read_file_text` for local CLI file arguments). `engine.py` has zero `pathlib.Path` imports and coordinates `StorageSession` and opaque `FileBatch`/`PhysicalEvidence` handles without inspecting physical guards or raw bytes. `backend.py` wires `StorageSession`, `WorkspaceLock`, and `SqliteTransactionStore` (the physical persistence adapter implementing `TransactionStore`, which owns `~/.mdrefit/state.db` with `MDREFIT_STATE_DIR` override). Only `storage/` (`filesystem`, `publication`, `compensation`, `fs_staging`, `locks`, `batch`, `overlay`, `workspace`) and `persistence/` (`store`, `codec`) operate on workspace `pathlib.Path`, `FsEntry`, `FileIdentity`, `FileRevision`, `FileGuard`, `FileTextFormat`, `FsMove`, `WriteDependency`, and `CreatedDirectories`.
- All expected failures inherit from `MdrefitError` (`InputError(InputErrorCode)`, `ConflictError(Reason)`, `StorageError(StorageErrorCode)`, `TransactionError(TransactionCode, reason=...)` + `CommitError`). `Backend` propagates `InputError` directly on every phase; `Backend.prepare` propagates `ConflictError`; `Backend.preview_transaction`, `Backend.apply`, and `Backend.undo` translate `ConflictError` to `TransactionError(FILE_CHANGED / UNDO_FILE_CHANGED, reason=...)`.

## Build, Test, and Development

Use Python 3.15+, `uv` and [just](justfile) from the repository root. Node.js `22.23.4+` is required for Starlight `docs/` checks, builds, and updates (`just check`, `just types`, `just docs-build`). Run `just` to list recipes. Keep normal sync behavior. Set `UV_NO_SYNC=1` only on request or to diagnose an environment issue.

Do not relocate `UV_CACHE_DIR` (external clients such as Codex may rely on its configured location). If `.venv` shows missing wheel files or `py.typed` stubs after a resync (such as `ModuleNotFoundError` inside an installed package or sudden `reportMissingTypeStubs`), ask the user to clean and rebuild the uv cache.

### Stage verification

The coordinator batches shared checks at stage end, after review fixes. Run focused tests serially and earlier only for baselines, reproduction or implementation decisions.

- Run `just check` before final handoff. It runs:
  - **Docs & workflows:** `workflows`, `docs --check`, and `docs-build` (`astro build` + `starlight-links-validator`).
  - **Code quality:** `lint` (Ruff + `dprint check`), `complexity`, `deadcode`, `deps`, and `arch` (`pyscn check src`).
  - **Types & tests:** `types` (`astro check`, `basedpyright`, `uv check`) and `test` (`pytest -n 6` by default; pass `just test -n 0 <path>` for focused serial runs).
- For [Dependabot](.github/dependabot.yml) or any `.github/workflows/*.yml` change (`ci.yml`, `docs.yml`, `deploy-docs.yml`, [codeql.yml](.github/workflows/codeql.yml), [scorecard.yml](.github/workflows/scorecard.yml), `release.yml`), run `just test tests/test_workflows.py` and `just workflows` unless `just check` already covered them (`scorecard.yml` omits `cache-mode: none` while `actionlint` is on `v1.7.12`). See [activation requirements](dev-docs/ci-and-publishing.md#dependency-updates-and-code-scanning).
- Run `just md-check` (or pass specific paths) to lint Markdown with `markdownlint-cli2`, `just format` (Ruff + `dprint`) for formatting, and `uv run --locked mdrefit check-links <path>` for local links.
- Check unstaged whitespace with `git diff --check` and staged whitespace with `git diff --cached --check` as applicable.

Report failures, warnings and skips. Keep verbose logs on disk. Rerun affected checks after fixes.

For long documents use `just outline README.md --context 0` followed by `bat -n -r START:END`. In `mdrefit` MCP use a `VfsPath` from `query` with `prepare_edit`. Refresh ranges after edits.

### Recipe reference

- `just setup` installs locked dependencies. `just update` upgrades locked Python (`uv`), `docs/` (`npm` + interactive `@astrojs/upgrade`), and `dprint` plugins. `just mdrefit` lists CLI commands.
- After editing help in `src/mdrefit/cli/commands.py` or MCP tool schemas in `src/mdrefit/mcp.py`, run `just docs` (`dev-docs/cli-reference.md` and `docs/src/content/docs/reference/{cli,mcp-tools}.md`) and commit the updates. Verify with `just docs --check`. Use `just docs-check`, `just docs-build`, and `just docs-dev` for the Starlight site.
- `just format` runs Ruff across Python and [dprint](https://dprint.dev/install/) across Markdown, JS/TS, JSON, YAML, and TOML files. `just lint` runs Ruff checks/format verification and `dprint check`. `just workflows` requires actionlint and uses ShellCheck when available.
- `just types` runs `just docs-check` (`astro check`), `basedpyright`, and `uv check --preview-features check-command --locked --group test`. `just complexity` checks cognitive complexity. Ruff limits cyclomatic complexity to 10 and complexipy limits cognitive complexity to 14. Try `just complexity --suggest-refactors` before `--fix`. Review edits.
- `just arch` runs `pyscn check src` (included in `just check`). `just audit` combines `just deadcode` (Vulture, 80%), `just deps` (deptry) and `just pyscn` (saves JSON reports to `.pyscn/reports/`). Inspect skipped files in `.pyscn/reports/` and verify dynamic callers before removing code.
- `just test tests/mcp` selects MCP tests. `just coverage` reports line and branch coverage. `just mutate run` runs mutation testing.
- `just fuzz` runs continuous coverage-guided HypoFuzz (`hypothesis[fuzz]` via `--group fuzz`); `just crosshair` runs `@pytest.mark.crosshair` pure-Python property tests under the `hypothesis-crosshair` Z3 symbolic backend. Use `--hypothesis-profile=ci|hypofuzz|crosshair|debug` with `pytest` to switch profiles.
- Use `just benchmark` for [timings](dev-docs/performance.md) in `tests/benchmarks/`. Compare reports with `just benchmark-compare old.json new.json`. Run `just profile` then `just hotspots` to locate slow functions.
- `just build` creates distributions. Opt into `just smoke` to install both outside the checkout and run `tests/test_distribution.py`. Add `--dist-dir dist` to reuse a build.
- `just clean` removes Python and docs build outputs, caches, `docs/node_modules`, and mutation results while keeping `.venv` and `work/` (`_docs-ensure` reinstalls `docs/node_modules` automatically when `docs-check`, `docs-build`, `docs-dev`, `types`, or `check` run). `just mutate-clean` and `just venv-clean` target mutation artifacts and `.venv` respectively.

## Coding Style and Naming

Use four spaces, `snake_case` functions and variables, `PascalCase` types and strict typing. Prefer typed intents, `StrEnum` vocabularies, `kw_only=True` on swap-prone dataclasses, and immutable value types (`frozendict` / `tuple`). Keep behavior with the domain object that owns its rules. Use functions for independent algorithms and coordination.

Prefer existing library capabilities. Add abstractions for concrete needs. Treat analysis scores as review prompts.

Store Markdown bodies as immutable strings and derive lines on demand. Ignore insignificant trailing prose spaces only for matching or duplicate detection. Limit formatting fixes to edited content and its boundaries. Preserve hard breaks, code, indentation, list structure, uncertain whitespace and unrelated bytes. Retain exact source evidence for publication and undo.

Keep previews concise for humans and LLMs following [preview and diff formats](dev-docs/architecture.md#preview-and-diff-formats). Preserve required response fields.

Use lowercase hyphenated Markdown filenames except conventional names like `README.md`. Align list continuations with item text.

## Rollback and undo

- **Rollback.** Discard unpublished drafts. After partial publication, reverse only verified writes. If restoration is uncertain, block replay, keep `busy=1` persisted (exempt from automatic TTL cleanup), and report `MANUAL_RECOVERY` with `uncertain_paths` (inspect via `mdrefit status`, resolve manually, clear via `mdrefit gc --include-busy` for that workspace; `--include-busy --all` is rejected). Never overwrite another writer's changes.
- **Independent undo & expiration.** Undo by transaction ID in any safe order:
  - `undo` on a pending ID discards it immediately (`status="discarded"`, zero disk writes).
  - Committed undo (`guard.complete_undo()`) and pending discard (`store.discard(edit_id)`) immediately delete the row and cascading `payload_blobs` (zero tombstones).
  - Calling `undo` on a genuinely absent valid 8-hex ID returns `ApplyStatus.NOOP` (`status="noop"`, zeroed stats) idempotently; malformed (non-8-hex) IDs raise `InputError(INVALID_OPERATION)`, wrong-workspace valid 8-hex IDs fail fast with `EDIT_EXPIRED`, and `busy=1` rows raise `MANUAL_RECOVERY`.
  - `apply` and `prepare_edit(edit_id=...)` raise `InputError(INVALID_OPERATION)` on malformed IDs and `EDIT_EXPIRED` on absent, expired, or wrong-workspace valid 8-hex IDs.
  - `SqliteTransactionStore` uses a single `PRAGMA user_version` reset (failing closed with `STORE_ERROR` if any `busy=1` row exists) with no migrations.
- **Rewrite conflicts.** Sharing a file alone does not invalidate an edit. Preserve unrelated changes. If ownership or placement is uncertain, or a new unreviewed inbound link requires repair on apply or undo (strict reviewed-only rule across both structural transfers and physical relocations), refuse the entire apply or undo before writing (`FILE_CHANGED` / `UNDO_FILE_CHANGED`) and retain the prior transaction state. Prefer safe refusal over speculative recovery.
- **Scoped and contextual replacements.** Both contextual and scoped undo verify exact committed occurrences and their local context rather than rewriting unrelated newly authored prose. Pending apply rejects with `FILE_CHANGED` if a scoped edit's reviewed `old` match set changed externally (no mid-preview partial satisfaction); committed retries verify idempotently without writing. Independent edits elsewhere in the same paragraph still apply and undo cleanly. Warn in preview about pre-existing destination matches.
- **Extraction undo consistency.** Undoing an extraction deletes the created receiver file only when it contains no independent added content, emitting a dangling-link warning if **file-level** inbound links remain (consistent with forward `remove`; late `#fragment` links targeting the moving section still reject with `UNDO_FILE_CHANGED` under `repair_links=True`).
- **Repeated headings.** Use the full heading path to distinguish names repeated under different parents. For identical sibling names, support undo while the document is unchanged. After an external edit, never rely on occurrence indexes alone. Reject undo if any part of the target path is ambiguous.
- **Link repair.** Structural, heading, insert, copy, and file-move edits default to `repair_links=True` (opt out with `repair_links=False`). Resolve links lazily only when required; skip `ReferenceIndex` on non-structural edits (including `Update(ALL)` / document `patch`, which preserve `heading_key`s) and `repair_links=False` pure relocations, and skip workspace-wide backlink scans on `Insert` / `copy` when no existing anchors shift.
- **CommonMark depth bounds.** Enforce CommonMark H1--H6 heading levels, rejecting moves, merges, normalizations, and updates exceeding H6 with `ConflictError(Reason.CONSTRAINT)`.

Assume the OS and MCP host stay running and the CLI is never forcibly killed mid-edit. Handle Ctrl+C, MCP cancellation and other expected shutdown requests. Flush and close streams normally without `fsync`. Crash recovery is out of scope. Git can restore committed content, but uncommitted edits may be lost.

## Testing

Give each behavior one primary test home and preserve fixtures under `tests/fixtures/`.

- Test engine behavior through `plan()` and immutable transaction states in `tests/backend/` using in-memory `Snapshot`/`FileSystem` inputs, and test guarded publication, locking, TTL/schema-reset, and `Backend`/store lifecycles on real temporary workspaces. Assert observable results and typed `MdrefitError` subclasses (`InputError`/`InputErrorCode`, `ConflictError`/`Reason`, `StorageError`/`StorageErrorCode`, `TransactionError`/`TransactionCode`, `CommitError`) without depending on draft internals or exact preview formatting.
- Exercise splits, merges, moves, link repair and independent undo using `tests/fixtures/workspace/`. Copy fixtures before writing.
- Keep isolated path, frontmatter, heading, text, and section-model invariants in `tests/domain/`.
- Test MCP contracts through `native_client` in `tests/mcp/` and CLI parsing, output and exits through `main(argv)` in `tests/cli/`, substituting shared in-memory `FakeWorkspace`/`FakeBackend` doubles (`tests/fakes.py`) for unit tests and keeping real-disk workflows in `tests/cli/test_integration_cli.py` (matching `tests/mcp/test_workflows.py`).

## Commits and Pull Requests

Use focused, imperative subjects like `Document local setup`. Explain motivation, behavior and checks in pull requests. Link relevant issues and show before-and-after examples for Markdown output changes.
