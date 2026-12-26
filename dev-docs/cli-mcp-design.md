# CLI and MCP design

This document specifies both the command-line interface (CLI) and Model Context Protocol (MCP) adapters for `mdrefit`. Corresponding CLI commands and MCP tools are interleaved section by section so both surfaces can be compared side by side against the shared backend contracts in [architecture contracts](./architecture-contracts.md).

See [use cases](./use-cases.md) for user workflows, [engine architecture](./architecture.md) for invariants, [preview and diff formats](./architecture.md#preview-and-diff-formats), and [query return formats and examples](./architecture.md#query-return-formats-and-examples), [architecture scenarios](./architecture-scenarios.md) for runnable MCP and CLI sequences (`S01`--`S30`), and [module layout](./module-layout.md) for concrete package mapping.

## CLI vs. MCP surface overview

| Area | CLI command | MCP tool | Notes |
| - | - | - | - |
| Workspace | `-W PATH` / `--workspace PATH` | `workspace` (plus per-call `workspace`) | MCP scopes overrides per conversation on Antigravity |
| Read & inspect | `mdrefit query [ROOT]` | `query` | Unified read tool with `jq` and built-in templates (CLI adds `--meta`) |
| Broken-link audit | `mdrefit check-links [ROOT]` | `query(template="broken_links")` | CLI adds exit codes `4`/`5` and writes `meta` to stderr |
| Prepare / re-preview | `mdrefit prepare <op>`, `prepare EDIT_ID`, `prepare --from-json` | `prepare_edit` | Separate from apply; returns `EditResult` / `PreviewResponse` |
| Apply & undo | `mdrefit apply EDIT_ID` / `-N`, `mdrefit undo EDIT_ID` / `-N` | `apply_edit`, `undo_edit` | Compact idempotent `ApplyResult` / `ApplyResponse` (CLI-only `-N` stack refs) |
| Maintenance & server | `mdrefit status`, `mdrefit gc`, `mdrefit mcp` | _(CLI-only)_ | Keeps the MCP surface lean at 5 tools |

The MCP surface exposes **5 tools** (`workspace`, `query`, `prepare_edit`, `apply_edit`, `undo_edit`) and **5 lean edit operations** (`move`, `copy`, `insert`, `remove`, `update`), while the CLI exposes all **6 edit operations** (adding `patch`, bulk pipes, audit/ignore flags, and maintenance commands).

## Design principles

- **Lean MCP surface (90/10 MCP-vs-CLI split):** Every registered tool's JSON Schema and docstrings consume LLM context on every turn.
  - Keep MCP compact (5 tools, minimal parameters and union branches, terse 1--2 line docstrings and short `Field` descriptions, `$defs`/`$ref` with `dereference_schemas=False`, compact default outputs) covering ~90% of daily interactive Markdown work.
  - Push bulk query pipes, audit/export flags, ignored-tree sweeps, V4A `patch`, contextual `update` flags, `--max-lines`, `-F patch`, `status` (default `-n 5` in table mode), CLI-only `-1`/`-N` stack refs, and `gc` to the CLI.
  - Enforce a serialized `tools/list` schema-size ceiling in `tests/mcp/`.
- **Thin adapters over the backend:** Every mutating command and tool delegates to `Backend.prepare`, `Backend.preview_transaction`, `Backend.apply`, and `Backend.undo`. Adapters never access draft objects, internal changesets, filesystem discovery internals, or physical publication batches directly.
- **Separate prepare from apply:** Edit operations live exclusively under `mdrefit prepare <op>` and `prepare_edit(operation=...)` (no `--apply` flag) and return an 8-hex `edit_id` without modifying workspace files.
  - Re-previewing a pending transaction or previewing a committed transaction's reversed undo diff uses `mdrefit prepare EDIT_ID` / `prepare_edit(edit_id=...)`.
  - Applying and undoing take `EDIT_ID` (plus CLI-only `-1`/`-N` stack refs; MCP `edit_id` stays strict 8-hex) and return compact `ApplyResult` / `ApplyResponse`.
  - Generated CLI help prints `EDIT-ID`; prose and Python examples use `EDIT_ID` / `edit_id` interchangeably.
- **Modern MCP clients only:** Supported MCP clients are the latest versions of Claude CLI/App, Pi CLI, Codex CLI/App, Grok CLI, and Antigravity (AGY) CLI/App. Modern JSON Schema `$defs`/`$ref` (`dereference_schemas=False`) and modern MCP protocol features are assumed without legacy client workarounds.
- **Separate stdout data from stderr diagnostics (CLI):** Structured output, diffs, and raw Markdown slices go to stdout; warnings, error messages, and progress notices go to stderr so shell pipelines remain clean.
- **Fast cold start (CLI):** Use `__lazy_modules__ = [...]` (verified under [PEP 810](https://peps.python.org/pep-0810/) and compatible with `pyscn`) in `cli/commands.py` and `cli/context.py` for heavy dependencies (`rich`, `pydantic`, `mdrefit.operations`, `mdrefit.query`), keeping `mdrefit.mcp` deferred inside the `mcp` command and `@cache` factories for Rich themes/highlighters.
- **Windows-safe pipe I/O and color output (CLI):** Non-TTY pipes write raw UTF-8 bytes to `sys.stdout.buffer` so Windows never falls back to an ANSI code page, and ANSI styling uses a polarity-neutral terminal ANSI 1--6 theme. See [CLI implementation notes](#cli-implementation-notes) for the full rendering pipeline and `NO_COLOR` precedence.

### Typical MCP workflows (90% daily coverage)

These daily interactive tasks belong in the lean 5-tool / 5-op MCP surface:

- **Inspect structure and line ranges:** List workspace trees, heading outlines, and `.line`/`.end_line`/`.body_start`/`.body_end` spans via `query`, then edit via MCP or the agent's built-in edit tool.
- **Search by frontmatter, heading, or content:** Filter Markdown docs with `template="frontmatter"`, heading title/slug, or lazy `.content`/`.body` matching in `select`.
- **Audit broken links and find backlinks:** Run `template="broken_links"` (auto-enables `meta`), `template="backlinks"`, or `template="links"` before deleting, splitting, or renaming, and read exact CommonMark `.slug`s instead of guessing anchors.
- **Move or rename documents and directories:** Relocate files or directories via `move` with automatic bidirectional link repair (or `repair_links=False` for metadata-only renames).
  - **Directory rename with backlink updates:** Rename a directory in place (`source="docs/tutorials"`, `destination="docs/guides"`) or move it to a vacant path (`destination="learning"`) with prefix-based backlink repair covering links to the directory itself, nested documents, `#fragment` anchors, and opaque assets, plus outbound relative-link rebasing inside moved Markdown files and case-only renames. (Targeting an existing directory relocates under its basename; targeting an existing `.md` document merges direct Markdown files instead.)
- **Merge docs/folders or split a doc atomically:** Merge several documents or a folder into one (`move` + `drop_donor_frontmatter`), or split one document into several linked files atomically (`move` + `items`).
- **Move or reorder sections without re-emitting text:** Move sections within or between documents (`move` + `before`) without regenerating prose verbatim.
- **Rename or relevel headings with `#anchor` repair:** Update heading titles or H1--H6 levels (`update(scope="heading")`) and automatically update cross-file `#fragment` links.
- **Insert sections, create docs, and manage frontmatter:** Insert subsections before a sibling heading, create vacant `.md` files, and create/update/remove YAML or TOML metadata on `@frontmatter.*` (`insert`, `update`, `remove`).
- **Delete nodes with link safety:** Remove obsolete sections, frontmatter, docs, opaque files, or directories (`remove`) with dangling-link warnings and duplicate-sibling safety checks.
- **Multi-file term and link-target renames:** Replace literal terms across prose or whole docs (`update(target=[...], scope="prose" | "all")`) or rewrite explicit workspace-root local link destinations (`update(scope="file_link")`).
- **Copy reusable sections:** Clone a section subtree into another document or vacant `.md` file (`copy`) with relative-link rebasing.

Intentionally CLI-only (`mdrefit`): V4A `patch`, bulk query pipes (`--from-json`, `--from-lines`), `--slurp`/`--no-ignore`/`--exclude`/`--meta`, `--include-ignored`, contextual `--before-context`/`--after-context`/`--unique`, `--max-lines`, `-F patch`, `status` (`-n` / `diff_stats`), `-1`/`-N` stack refs on `prepare`/`apply`/`undo`, and `gc`.

## Transaction persistence

Read-only inspection commands (`query`, `check-links`, and MCP `query`) open a workspace view through `Backend.open_workspace_for_roots(WorkspaceRoots(...))` without instantiating `SqliteTransactionStore` or creating state files on disk. Mutating and lifecycle commands (`prepare`, `apply`, `undo`, `status`, `gc`) and MCP edit tools obtain their `Backend` via `Backend.for_roots(WorkspaceRoots(...))`, wiring `SqliteTransactionStore` and `WorkspaceLock` without exposing storage or store imports to the adapters.

- **Global state directory (no workspace clutter):** Runtime state lives under `~/.mdrefit/` (overridable via `MDREFIT_STATE_DIR`). No `.mdrefit/` folder, `.gitignore`, or lock file is created inside user repositories. OS kernel locks (`~/.mdrefit/locks/<sha256(canonical_workspace)>.lock`) auto-release on process crash with no manual unlock command.
- **Shared between CLI and MCP:** Both adapters share `~/.mdrefit/state.db`, strictly scoped by `(edit_id, workspace_root)`. See [Orchestration, stores, and preview](./architecture-contracts.md#orchestration-stores-and-preview) for SQLite PRAGMAs, table DDL, and binary-only `payload_blobs` layout. Humans can inspect, apply, undo, or sweep agent transactions from the CLI, and `MANUAL_RECOVERY` (`busy=1`) persists across MCP restarts.
- **Expiration, immediate deletion, and compaction:**
  - Pending and committed rows expire after 1 day (`timedelta(days=1)`) of inactivity and are swept opportunistically on new registrations (scoped to the active locked workspace and deferred silently on `SQLITE_BUSY`).
  - Read lookups treat expired non-busy rows as expired/absent without deleting them (`EDIT_EXPIRED` on `apply` / `prepare_edit`; malformed non-8-hex IDs raise `InputError(INVALID_OPERATION)`).
  - Successful `undo` or pending discard immediately deletes the row and cascading `payload_blobs` (no tombstones). Absent valid 8-hex IDs return `status="noop"` on `undo` / `undo_edit`; wrong-workspace valid 8-hex IDs raise `EDIT_EXPIRED`.
  - SQLite compaction (`VACUUM`) runs strictly during `mdrefit gc`.
- **`MANUAL_RECOVERY` protection:** Rows marked `busy=1` after an uncertain publication, compensation failure, or post-publish SQLite failure stay exempt from automatic TTL cleanup so `uncertain_paths` diagnostics are never silently lost.
  - Inspect affected paths with `mdrefit status` and repair files manually.
  - Clear rows with `mdrefit gc --include-busy` for the affected workspace (`--include-busy --all` is rejected with `InputError(INVALID_OPERATION)`; pass `-W PATH`).
  - Without `--older-than`, `--include-busy` clears `busy=1` rows immediately under that workspace's `WorkspaceLock` while preserving the 1-day TTL for non-busy rows. Clearing does not undo partial disk changes.
- **Single `PRAGMA user_version` reset:** On version mismatch, if any `busy=1` row exists, `SqliteTransactionStore` fails closed with `StorageError(STORE_ERROR)` naming `state.db`. Otherwise it drops and recreates the tables, stamps `PRAGMA user_version`, and logs a warning to `stderr` / Python logging (never MCP `stdout`).

## Workspace resolution

### CLI global options and workspace selection

- `--workspace PATH` / `-W PATH`: Workspace root. Resolution precedence is `--workspace` / `-W` > `MCP_WORKSPACE_ROOT` > `cwd`.
- `--error-format human|json`: Format diagnostics on stderr as human-readable prose (default) or structured JSON matching the shared MCP error schema (see [Error formatting and exit codes](#error-formatting-and-exit-codes)).
- `--color auto|always|never`: Control ANSI styling on TTY output (`always` overrides `NO_COLOR`; `auto` disables color on non-TTY or non-empty [`NO_COLOR`](https://no-color.org/); `never` always disables color). Uncolored machine outputs (including `-F patch`) remain uncolored even under `--color always`.

### MCP `workspace` tool and per-call override

Every MCP read and edit tool accepts an optional per-call `workspace: str | None = None` override (absolute directory or `~`-expanded). The `workspace` tool inspects, sets, or resets a session-scoped default inside FastMCP's `lifespan_context`, keyed by `antigravity.google/conversation_id` when present in MCP request `_meta` (falling back to `"default"`). Precedence is:

1. Per-call `workspace` argument (`"argument"`).
2. Active scoped `workspace(path=...)` override (`"override"`).
3. Explicit server startup workspace (`"server"`).
4. `MCP_WORKSPACE_ROOT` environment variable (`"env"`).
5. Standard MCP client context: `x-codex-turn-metadata.workspaces` from MCP request `_meta` with `file://` URI decoding (`"client"` for workspace list entries; `"client_cwd"` for fallback client cwd).
6. Server process `cwd` (`"cwd"`).

Calling `workspace()` with no arguments returns `workspace=None, source="unresolved", error=...` rather than raising when resolution fails. Passing both `path` and `reset=True` fails with `InputError(INVALID_OPERATION)`.

```py
class WorkspaceResponse(TypedDict):
    """Response for inspecting, setting, or resetting the scoped workspace."""

    workspace: str | None
    source: str
    override_active: bool
    scope: str
    error: str | None


def workspace(
    path: str | None = None,
    reset: bool = False,
) -> WorkspaceResponse: ...
```

## Read and inspection

Both CLI `mdrefit query` and MCP `query` run over the read-only VFS query layer (`walk_vfs`, `query_vfs`; see [Read-only VFS query layer](./architecture-contracts.md#read-only-vfs-query-layer)). See [query return formats and examples](./architecture.md#query-return-formats-and-examples) for the 22-field `VfsNode` schema, 8-field `ResolvedLink` schema, `QueryPage` envelope, `slurp` / `meta` JSON examples, and CLI `-F` output layouts (`tree`, `ndjson`, `json`, `table`, `raw`).

### CLI `mdrefit query [ROOT]`

| Flag | Purpose |
| - | - |
| `-d N` / `--max-depth N` | Bound filesystem recursion (`0` root only, `1` direct children, omitted for unlimited) |
| `--heading-depth N` | Bound heading traversal relative to root (see rules below) |
| `-I` / `--no-ignore` | Disable `.gitignore` rules (`.git/` is still excluded) |
| `-E GLOB` / `--exclude GLOB` | Repeatable workspace-relative exclusion glob evaluated before symlink probing (see [single glob dialect](./architecture-contracts.md#virtual-workspace-port-and-draft)) |
| `--template NAME` | Built-in query preset: `broken_links`, `links`, `backlinks`, or `frontmatter` (see [Built-in query templates](./architecture.md#built-in-query-templates)) |
| `--meta` | Scan full `ROOT` subtree (or workspace `""` for `backlinks`) and emit `scanned`, `excluded`, `skipped`, and `total` to stderr |
| `--select EXPR` / `-s EXPR` | Standard [`jq`](https://jqlang.org/manual/) expression via [`purejq`](https://github.com/adam2go/purejq); defaults to 2--4 key `to_summary()` records (pass `-s '.'` for full non-null `VfsNode`s) |
| `--slurp` | Collect flat `VfsNode` records into one JSON array (`jq -s` equivalent) for cross-record aggregations |
| `--arg NAME VALUE` | Bind a string variable for the `jq` expression (repeatable) |
| `--argjson NAME JSON` | Bind a parsed JSON variable for the `jq` expression (repeatable) |
| `-F FORMAT` / `--output-format FORMAT` | Output format: `tree`, `ndjson`, `json`, `table`, or `raw` (see format defaults and restrictions below) |
| `-C N` / `--context N` | Context excerpt lines (`0` to `3`) per heading in `tree` outline mode (default `0`; loads document content when `> 0`) |
| `--limit N` | Cap emitted records with early-stop I/O in streaming mode (`--limit >= 1`; MCP `query` also supports `skip`) |
| `-e` / `--exit-status` | Exit with `ExitCode.CONFLICT` (`3`) when zero records match |

Key flag rules:

- **`--heading-depth N`:** Value `0` skips heading parsing on directory/document roots when no template or `select` field requests `.content`, `.body`, `.links`, or `.frontmatter`; on `SECTION` roots it returns only the root section. Value `1` adds frontmatter and root headings on directory/document roots, or direct child headings on `SECTION` roots. Omit for all headings.
- **`--template`:** Cyclopts displays `QueryTemplate.BROKEN_LINKS` as `broken-links` in `--help` while accepting both `broken-links` and `broken_links`. Piping `--select` filters template output.
- **`-F FORMAT` defaults and restrictions:** On a TTY, `tree` is the default only when `--template`, `--select`, and `--slurp` are all omitted; otherwise the default is `json`. On pipes, the default is `ndjson` (or `json` when `--slurp` is set). Explicit `-F tree` rejects `--template`, `--slurp`, or non-`VfsNode` `--select` with `ExitCode.INVALID_INPUT` (`2`). Setting `-C > 0` rejects non-`tree` effective formats. See [CLI `query` and `check-links` output formats](./architecture.md#cli-query-and-check-links-output-formats).
- **`.gitignore` handling:** Explicitly naming a `.gitignore`d `ROOT` automatically traverses it, matching `fd` and `rg`. Deeper `.gitignore` rules inside `ROOT` still apply, and `.git/` is always excluded.
- **Built-in help:** `--help` prints the `VfsNode` field schema alongside copy-paste `jq` examples.

### MCP `query` tool

The MCP `query` tool (`read_only_hint=True`; no file export parameter) exposes the lean **8-parameter** daily subset of `mdrefit query`: `root`, `max_depth`, `heading_depth`, `template`, `select`, `skip`, `limit`, and `workspace`. CLI-only audit/aggregation controls (`slurp`, `no_ignore`, `exclude`, manual `include_meta`, and `--arg`/`--argjson` `vars`) stay off MCP to preserve context budget.

- **Envelope and default output:** Returns a paginated `QueryPage` envelope (see [Paginated envelope, `slurp`, and opt-in `meta`](./architecture.md#paginated-envelope-slurp-and-opt-in-meta)). When `select=None` and `template=None`, `items` uses compact 2--4 key `to_summary()` records (pass `select="."` for full non-null `VfsNode` records).
- **`.gitignore` and missing `root`:** Explicitly naming a `.gitignore`d `root` automatically traverses it (still honoring deeper `.gitignore` rules inside `root` and excluding `.git/`). Explicit non-empty missing `root` raises `ConflictError(Reason.MISSING)` with up to 5 close heading suggestions.
- **Template auto-loading:**
  - `template="broken_links"` enables link resolution and `meta` automatically.
  - `template="links"`, `template="backlinks"`, and referencing `.links` in `select` auto-enable link resolution.
  - `template="frontmatter"` extracts frontmatter only with zero heading parsing.
  - See [Built-in query templates](./architecture.md#built-in-query-templates) for full template semantics.

```py
class QueryMetaResult(TypedDict):
    """Execution completeness metadata (populated automatically by template="broken_links")."""

    scanned: int
    excluded: list[str]
    skipped: list[str]
    total: int


class QueryPage(TypedDict):
    """Paginated query wire response with optional execution metadata."""

    items: list[object]
    truncated: bool
    next_skip: int | None
    meta: QueryMetaResult | None


def query(
    root: str = "",
    max_depth: int | None = None,
    heading_depth: int | None = None,
    template: QueryTemplate | None = None,
    select: str | None = None,
    skip: int = 0,  # >= 0
    limit: int = 100,  # 1 <= limit <= 1000
    workspace: str | None = None,
) -> QueryPage: ...
```

### CLI `mdrefit check-links [ROOT]`

Thin CLI convenience shortcut over `query_vfs(template="broken_links")` (MCP equivalent: `query(root=..., template="broken_links")`) that prints broken local file paths and invalid heading fragments to stdout and writes execution metadata (`scanned`, `excluded`, `skipped`, `total`) to stderr.

- **Scope and flags:** Works uniformly across directory, document, and section `ROOT`s. Explicitly naming a `.gitignore`d `ROOT` automatically traverses it (matching `fd` and `rg`). Supports `-I`/`--no-ignore`, `-E`/`--exclude GLOB`, and `-F`/`--output-format` (`text` default on TTY, `json` default on pipes). Use `mdrefit query --template broken_links` for `table`, `ndjson`, `--select`, or pagination.
- **JSON output:** Under `-F json`, stdout emits a plain JSON array of broken `ResolvedLink` objects (matching `mdrefit query -F json`, not a wrapper dict) while `meta` goes to stderr.
- **Exit codes:** `ExitCode.BROKEN_LINKS` (`4`) takes precedence when broken links are found. `ExitCode.INCOMPLETE_SCAN` (`5`) is returned when zero broken links are found _and_ `meta.skipped` is non-empty.

## Preparing and previewing edits

### Discriminated edit operation schemas (MCP 5-op vs. CLI 6-op)

Both adapters share strict Pydantic v2.14 discriminated unions (`extra="forbid"`) over concrete `VfsPath` selectors, with no nested edit query selector (in MCP call `query(...)` first and pass explicit lists, and in CLI pipe `mdrefit query`, `fd`, or `rg -l` via `--from-json -` / `--from-lines -`):

```py
type McpEditOperation = Annotated[
    MoveOp | CopyOp | InsertOp | RemoveOp | UpdateOp,
    Field(discriminator="op"),
]  # Lean 5-op MCP union (`extra="forbid"`; no PatchOp, include_ignored_glob, CopyOp.items, or contextual UpdateOp fields)

type CliEditOperation = Annotated[
    CliMoveOp | CliCopyOp | CliInsertOp | CliRemoveOp | CliUpdateOp | PatchOp,
    Field(discriminator="op"),
]  # Full 6-op CLI union for `mdrefit prepare --from-json` (peer models, never widening subclass overrides)
```

- **Shared selector shape:** Every edit operation uses concrete `VfsPath` (`target` or `source`, accepting a single path or list of paths; `MoveOp` and `CliCopyOp` also accept `items: list[TransferItem]` where `TransferItem` is `{source: VfsPath, destination: VfsPath, before?: VfsPathPart}`).
  - `CliMoveOp`, `CliCopyOp`, `CliInsertOp`, `CliRemoveOp`, and `CliUpdateOp` add CLI-only `include_ignored_glob: str | None = None` (`--include-ignored GLOB`).
  - `CliUpdateOp` adds CLI-only `before_context`, `after_context`, and `unique`.
  - When `repair_links=True` modifies, moves, or renames an explicitly targeted `.gitignore`d operand without `include_ignored_glob`, preview emits a warning noting that links inside `.gitignore`-excluded files were not scanned for repairs.
- **Empty selectors, mixed kinds, and multi-target `update`:**
  - Empty `source=[]`, `items=[]`, or `target=[]` fail with `InputError(INVALID_OPERATION)`.
  - Explicit `target=[...]` lists (and CLI `mdrefit prepare remove --from-json` / `--from-lines`, which materialize into explicit `target=[...]`) allow mixed-kind grouped `"remove"`.
  - Multi-target `"update"` is limited to `DOCUMENT` + `PROSE`/`ALL`.
  - Single-target `Update(..., context=None)` raises `ConflictError(Reason.MISSING)` on zero matches. Multi-target `Update(..., context=None)` skips individual 0-match documents and prunes untouched documents from `PendingTransaction.operations` / `target_counts` at `prepare` (so unpreviewed files never block `apply` with `FILE_CHANGED`), raising `ConflictError(Reason.MISSING)` only when total matches across all targets is `0`.
- **`update` validation:**
  - Omitting `old` is rejected for `scope="prose"` and `scope="file_link"`, and cannot combine with `before_context`, `after_context`, or `unique=True`.
  - Passing `old=""` requires non-empty `before_context` or `after_context` (`unique=True` alone is rejected) and is rejected on `scope="file_link"`.
  - Supplying `before_context`, `after_context`, or `unique=True` on `scope="file_link"` fails with `InputError(INVALID_OPERATION)`. Supplying `before_context` or `after_context` implies a unique match.
  - Passing `old == new` is rejected with `InputError(INVALID_OPERATION)` (identical whole-fragment replacement raises `ConflictError(Reason.CONSTRAINT)`).
  - Supplying `repair_links` explicitly when `scope != "heading"` fails with `InputError(INVALID_OPERATION)` (`repair_links: bool | None = None` defaults to `True` on `HEADING`).
  - Internal domain `Update.context: UpdateContext | None` stays unchanged for matching and V4A hunks.
- **Duplicates and grouped section copies:** Duplicate `source` on `"move"` or duplicate `(source, destination, before)` on `"copy"` raises `ConflictError(AMBIGUOUS)`. Two or more section copies targeting the same vacant `.md` file create a `# <receiver-stem>` H1 wrapper (consistent with grouped section extraction), while a single copy into a vacant `.md` file promotes to H1.

CLI translates `"patch"` via pure `parse_v4a(target, patch)` and both adapters route all edits through `Backend.prepare`.

| `op` | Surface | Target selector | Fields |
| - | - | - | - |
| `"move"` | MCP & CLI | `source: VfsPath` (or `list[VfsPath]`) with `destination: VfsPath`, `before?: VfsPathPart`; or paired `items: list[TransferItem]` | `repair_links: bool = True`, `drop_donor_frontmatter: bool = False` (+ CLI `include_ignored_glob?: str`) |
| `"copy"` | MCP & CLI | `source: VfsPath` (or `list[VfsPath]`) with `destination: VfsPath`, `before?: VfsPathPart` (CLI `CliCopyOp` adds `items: list[TransferItem]`). Uniform across sections, frontmatter, documents, opaque files, and directories | `repair_links: bool = True`, `drop_donor_frontmatter: bool = False` (+ CLI `include_ignored_glob?: str`) |
| `"insert"` | MCP & CLI | _(destination only)_ | `destination: VfsPath`, `before?: VfsPathPart`, `content: str` (section, full document on vacant `.md`, or raw YAML/TOML frontmatter interior), `repair_links: bool = True` (+ CLI `include_ignored_glob?: str`) |
| `"remove"` | MCP & CLI | `target: VfsPath` (or `list[VfsPath]`) | _(no `repair_links` flag; safety checks always run)_ (+ CLI `include_ignored_glob?: str`) |
| `"update"` | MCP & CLI | `target: VfsPath` (or `list[VfsPath]`, `DOCUMENT` with `PROSE`/`ALL` only for lists) | `scope: UpdateScope` (`@frontmatter.*` accepts `body` or `all`), `old?: str` (omit for whole-fragment replacement on `body`/`all`/`heading`), `new: str`, `repair_links?: bool` (default `True` on `heading`; rejected elsewhere) (+ CLI `before_context?: str`, `after_context?: str`, `unique: bool = False`, `include_ignored_glob?: str`) |
| `"patch"` | CLI-only | `target: VfsPath` (`Section` body or full post-frontmatter `Document`) | `patch: str` (atomic V4A patch; no `include_ignored_glob`) |

Example shapes:

```json
{"op": "move", "source": "guide.md/# Guide/## Installation", "destination": "tutorials/setup.md"}
{"op": "move", "items": [{"source": "docs/ops.md/## A", "destination": "docs/a.md"}, {"source": "docs/ops.md/## B", "destination": "docs/b.md"}]}
{"op": "copy", "source": "docs/guide.md/# Guide/## Prerequisites", "destination": "docs/prereqs.md"}
{"op": "insert", "destination": "guide.md/@frontmatter.yaml", "content": "title: Guide\nstatus: draft\n"}
{"op": "update", "target": "docs/index.md/# Index/## Links", "scope": "file_link", "old": "docs/legacy.md", "new": "docs/current.md"}
{"op": "update", "target": "guide.md/# Guide/## Setup", "scope": "body", "old": "foo", "new": "bar", "after_context": " bar"}
{"op": "patch", "target": "guide.md", "patch": "@@ ## Installation\n-pip\n+uv\n"}
```

(The last two examples use CLI-only fields/`op` via `mdrefit prepare --from-json`.)

### CLI `mdrefit prepare`

Passing a full discriminated `CliEditOperation` JSON object uses `mdrefit prepare --from-json FILE|-`, while re-previewing a pending transaction or previewing a committed transaction's reversed undo diff uses the default `prepare` command (`@prepare_app.default`):

```text
mdrefit prepare EDIT_ID|-N [--diff stats|files|ops|trimmed|full] [--file PATH]... [--max-lines N] [-F text|json|patch]
mdrefit prepare --from-json FILE|- [--diff stats|files|ops|trimmed|full] [--file PATH]... [--max-lines N] [-F text|json|patch]
```

`EDIT_ID` (shown as `EDIT-ID` in generated CLI help) and `--from-json` are mutually exclusive: passing neither or both fails with `ExitCode.INVALID_INPUT` (`2`). On the CLI, `prepare`, `apply`, and `undo` accept a stable 8-hex `edit_id`, a unique CLI-only 3--7 lowercase hex prefix (e.g. `2e5` or `2e50`), or a CLI-only relative stack index `-1`, `-2`, ... referring to the current workspace's live and `busy=1` transactions ordered by `updated_at DESC, rowid DESC` (expired non-busy rows are excluded, matching `mdrefit status`):

- Direct 8-hex IDs bypass `list_records()`.
- Short hex prefixes match strict `^[0-9a-f]{3,7}$` against the current workspace's `list_records(all_workspaces=False)`: 1 match resolves to that full 8-hex `EditId` (including `busy=1` rows, which surface `MANUAL_RECOVERY`); 0 matches fail with `TransactionError(EDIT_EXPIRED)` (`ExitCode.CONFLICT` `3`, including on `undo`); 2+ matches fail with `ConflictError(Reason.AMBIGUOUS)` (`ExitCode.CONFLICT` `3`) listing matching IDs.
- Cyclopts keeps default `allow_leading_hyphen=False` on `EDIT_ID` so negative numeric literals (`-1`, `-2`, `-0`) parse as positional refs while `-W PATH` after subcommands keeps working and unknown options (`--bogus`) fail with Cyclopts `UnknownOptionError` (`ExitCode.INVALID_INPUT` `2`, no subcommand hint).
- Stack refs match strict `^-([1-9][0-9]*)$` (rejecting `-0`, `-01`, `-0x1`, `-1.5` as `InputError(INVALID_OPERATION)` / exit `2`).
- Out-of-range `-N` (including on an empty workspace) fails with `TransactionError(EDIT_EXPIRED)` (`ExitCode.CONFLICT` `3`).
- Malformed positional refs (`-0`, `-01`, `mov`, `<3`-char or non-lowercase-hex tokens) raise `InputError(INVALID_OPERATION)` (`ExitCode.INVALID_INPUT` `2`); when `@prepare_app.default` receives one (such as a mistyped subcommand `mdrefit prepare mov`), it appends a hint listing the valid subcommands (`move`, `copy`, `insert`, `remove`, `update`, `patch`), an 8-hex `EDIT_ID` (or 3+ hex prefix), or a recent stack index (`-1`).
- `-N` and short prefixes are interactive convenience only (use stable 8-hex `EDIT_ID` in scripts or concurrent MCP sessions; `apply -N` updates `updated_at`, promoting that row to `-1`).
- MCP (`prepare_edit`, `apply_edit`, `undo_edit`), `Backend`, and `SqliteTransactionStore` accept strict 8-hex `EditId` only (zero MCP schema changes).

| Command | Backend operation | Primary target input |
| - | - | - |
| `mdrefit prepare move` | `move` | `SOURCE DESTINATION`, `SOURCE... --to DESTINATION`, `--from-json`, or `--from-lines` (requires `--to`) |
| `mdrefit prepare copy` | `copy` | `SOURCE DESTINATION`, `SOURCE... --to DESTINATION`, `--from-json`, or `--from-lines` (requires `--to`; uniform across sections, frontmatter, documents, files, and directories) |
| `mdrefit prepare insert` | `insert` | Positional `DESTINATION` + `--content TEXT` / `--content-file PATH` (or piped stdin) |
| `mdrefit prepare remove` | `remove` | Positional target `VfsPath`(s), `--from-json` (allows mixed kinds), or `--from-lines` |
| `mdrefit prepare update` | `update` | Positional `VfsPath`(s), `--from-json` (path records only), or `--from-lines` + `--scope` + optional `--old` + `--new` (see rules below) |
| `mdrefit prepare patch` | `patch` | Positional target `VfsPath` + `--patch TEXT` / `--patch-file PATH` (or V4A patch from piped stdin when neither is passed) |

Subcommand target rules:

- **`move` / `copy`:** Pass two positionals (`SOURCE DESTINATION`) when `--to` is omitted, or `1+` positionals with `--to DESTINATION` (required for `2+` positionals, `--from-lines`, and path-only `--from-json`). Both work uniformly across sections, frontmatter, Markdown documents, opaque files, and directories. For both `move` and `copy`, extracting a single section into an existing directory derives `<slug>.md`, a single section into a vacant `.md` promotes to H1, and 2+ sections targeting one vacant `.md` wrap under `# <receiver-stem>`.
- **`remove`:** `--from-json` and `--from-lines` materialize piped path records as explicit `target=[...]`, allowing mixed kinds.
- **`update`:** Requires `--scope` (`prose`, `all`, `heading`, `body`, `file_link`). Pass `--old TEXT` / `--old-file PATH` (omit both for whole-fragment replacement; mutually exclusive with `--before-context`, `--after-context`, `--unique`) and `--new TEXT` (allows `""`) / `--new-file PATH` (or piped stdin only when stdin is not consumed by `--from-json -`, `--from-lines -`, or another `-` flag). Providing `--old` without context/`--unique` performs scoped multi-match replacement (`context=None`).

Shared `mdrefit prepare` flags (no `--apply` flag; run `mdrefit apply EDIT_ID` after reviewing):

- **Single-stdin-consumer rule:** Across all CLI commands, stdin may have at most one consumer. Combining `--from-json -`, `--from-lines -`, or any `*-file -` with another `-` argument or an implicit piped-stdin fallback (omitted `--new`, `--content`, or `--patch`) fails immediately with `ExitCode.INVALID_INPUT` (`2`) instead of reading EOF `""`.
- `--diff stats|files|ops|trimmed|full`: Preview detail mode (default `files`; see [preview and diff formats](./architecture.md#preview-and-diff-formats)).
- `--file PATH`: Repeatable exact file or directory prefix filter for displayed entries and diff hunks (rejected with `--diff stats`; see [preview and diff formats](./architecture.md#preview-and-diff-formats)).
- `--max-lines N`: Override whole-preview default diff line cap (`1..500`; valid only with `--diff trimmed` or `--diff full`, rejected on `stats`, `files`, and `ops`, and rejected with `-F patch`; see [preview and diff formats](./architecture.md#preview-and-diff-formats)).
- `-F text|json|patch` / `--output-format text|json|patch`: Preview output format:
  - `text` (default): human-readable preview.
  - `json`: structured `EditResult` JSON (`edit_id`, `mode`, `summary`, `diff`, `warnings`, `stats`, `replacements`, `diff_stats`).
  - `patch`: pure untruncated `git apply` / `patch -p1` unified diff text. Implies `--diff full` (`PreviewOptions(diff=DiffMode.FULL, untruncated=True)`) when `--diff` is omitted, rejects explicit `--diff stats|files|ops|trimmed` and `--max-lines` with `ExitCode.INVALID_INPUT` (`2`), writes `warnings` to stderr, and stays uncolored even under `--color always`.
- `--to DESTINATION`: Explicit destination `VfsPath` for `move`/`copy` when passing `1+` positional sources (required for `2+` positional sources, `--from-lines`, and path-only `--from-json`; rejected when `--from-json` supplies `{source, destination, before?}` item objects).
- `--before PART`: Sibling anchor `VfsPathPart` (for `move`, `copy`, `insert`; rejected when `--from-json` supplies `{source, destination, before?}` item objects).
- `--before-context TEXT` / `--after-context TEXT` / `--unique`: Flat contextual match selectors for `mdrefit prepare update`.
  - Supplying `--before-context` or `--after-context` implies a unique match; omitting all three replaces all eligible matches.
  - Passing `--old ""` requires non-empty `--before-context` or `--after-context` (`--unique` alone is rejected).
  - Rejected on `scope="file_link"` and cannot combine with omitted `--old`.
- `--no-repair-links`: Opt out of automatic inbound and rebased link repair (applies to `move`, `copy`, `insert`, and `update` for `HEADING`; rejected on other `update` scopes; default on).
- `--drop-donor-frontmatter`: Allow `mdrefit prepare move` and `mdrefit prepare copy` merges to discard donor frontmatter with a warning (restored verbatim on `move` undo; rejected on non-merge `move`; default off).
- `--include-ignored GLOB`: Opt into matching `.gitignore`-excluded entries for `Backend.prepare` discovery and backlink scans on `move`, `copy`, `insert`, `remove`, and `update` (maps to `include_ignored_glob`; **not** `mdrefit prepare patch`). Omitting it when editing, moving, or renaming an ignored operand with `repair_links=True` emits a preview warning.
- `--from-lines -` / `--from-lines FILE`: Read one `VfsPath` per non-empty line (ignoring blank lines; no JSON parsing) on `move`, `copy`, `remove`, and `update` (not `insert`, `patch`, or top-level `prepare`).
  - Mutually exclusive with positional targets and `--from-json`. `move` and `copy` require `--to DESTINATION`.
  - An empty/whitespace-only stream raises `ConflictError(Reason.MISSING)`.
  - On Windows, pass `--path-separator /` to `fd` or `rg -l` because `\` is the `VfsPath` escape character.
- `--from-json -` / `--from-json FILE`: Strictly valid JSON (except an empty/whitespace-only stream on subcommand NDJSON inputs raises `ConflictError(Reason.MISSING)` rather than `JSONDecodeError`), separated cleanly by command:
  - On `mdrefit prepare --from-json`: expects a **single JSON object** matching `CliEditOperation` (`extra="forbid"`).
  - On `mdrefit prepare move|copy|remove|update --from-json`: expects a **JSON array** or **NDJSON stream** of `VfsNode` / `VfsPath` records (or `{source, destination, before?}` objects for `move`/`copy` without `--to`/`--before`) piped from `mdrefit query`, `fd`, `rg`, `jq`, etc. `insert` and `patch` do not accept `--from-json`.

### MCP `prepare_edit` tool

In `prepare_edit`, `operation` and `edit_id` are mutually exclusive (supplying neither or both fails with `InputError(INVALID_OPERATION)`):

- Supplying `operation` plans and registers a new `PendingTransaction` returning `mode="preview"`.
- Supplying `edit_id` calls `Backend.preview_transaction(edit_id, preview=PreviewOptions(...))` to re-preview a pending transaction (`mode="preview"`) or preview a committed transaction's reversed undo diff (`mode="undo_preview"`) without resetting `updated_at` or modifying active transaction state, raising `InputError(INVALID_OPERATION)` on malformed (non-8-hex) IDs and `EDIT_EXPIRED` when a valid 8-hex ID is absent, expired, or wrong-workspace.

`files` rejects empty lists (`files=[]`), `diff="stats"`, or non-empty filters matching zero affected files (`InputError(INVALID_OPERATION)`). `max_lines` (`1..500`) and untruncated patch export (`untruncated=True`) are CLI-only (`--max-lines`, `-F patch`).

```py
class FileChangeStatsDict(TypedDict):
    """Typed single-bucket file change counts for MCP responses."""

    modified: int
    added: int
    deleted: int
    moved: int


class PreviewResponse(TypedDict):
    """Public response for prepare_edit."""

    edit_id: str
    mode: Literal["preview", "undo_preview"]
    summary: str
    diff: str
    warnings: list[str]
    stats: FileChangeStatsDict
    replacements: int | None
    diff_stats: str


def prepare_edit(
    operation: McpEditOperation | None = None,
    edit_id: str | None = None,
    diff: DiffMode = DiffMode.FILES,
    files: list[str] | None = None,
    workspace: str | None = None,
) -> PreviewResponse: ...
```

## Applying and undoing edits

Both CLI and MCP return compact `ApplyResult` / `ApplyResponse` payloads (`edit_id`, `status`, files-only single-bucket `stats`, `replacements`, `warnings`) with no diff bodies or file lists. Re-preview or preview undo via `mdrefit prepare EDIT_ID` / `prepare_edit(edit_id=...)`.

### CLI `mdrefit apply` and `mdrefit undo`

| Command | Action |
| - | - |
| `mdrefit apply EDIT_ID` / `-N` (`-F FORMAT`) | Revalidate and publish a pending ID/ref (`status="applied"`), or verify a committed ID/ref without writing (`status="verified"`, zeroed counts) |
| `mdrefit undo EDIT_ID` / `-N` (`-F FORMAT`) | Reverse a committed ID/ref (`status="undone"`), discard a pending ID/ref without writing (`status="discarded"`), or return `status="noop"` on an absent valid 8-hex ID |

Both commands accept `-F text` (default) or `-F json` (`ApplyResult`: `edit_id`, `status`, `stats`, `replacements`, `warnings`). Neither accepts `--dry-run`, `--diff`, or `-F patch`.

- On `undo`, a committed reversal deletes the transaction row and cascading `payload_blobs`. Malformed (non-3..8-hex, non-`-N`, or `-0`) refs raise `InputError(INVALID_OPERATION)`, unmatched prefixes / out-of-range `-N` / wrong-workspace valid 8-hex IDs raise `EDIT_EXPIRED`, ambiguous prefixes raise `ConflictError(Reason.AMBIGUOUS)`, and `busy=1` rows raise `MANUAL_RECOVERY`.

### MCP `apply_edit` and `undo_edit` tools

Both tools carry `idempotent_hint=True` and mirror the CLI lifecycle semantics verbatim:

```py
class ApplyResponse(TypedDict):
    """Compact execution response for apply_edit and undo_edit (no diffs or file lists)."""

    edit_id: str
    status: ApplyStatus
    stats: FileChangeStatsDict
    replacements: int | None
    warnings: list[str]


def apply_edit(edit_id: str, workspace: str | None = None) -> ApplyResponse: ...


def undo_edit(edit_id: str, workspace: str | None = None) -> ApplyResponse: ...
```

## Maintenance and server commands (CLI-only)

State inspection, garbage collection, and server startup remain CLI-only to keep the MCP surface lean at 5 tools.

| Command | Action |
| - | - |
| `mdrefit status [-n N] [--all] [-F FORMAT]` | List recent live and `MANUAL_RECOVERY` (`busy`) transactions in `~/.mdrefit/state.db` (`table` on TTY default `-n 5`, `json` on pipes default all; `-n 0` for all) |
| `mdrefit gc [--all] [--older-than DURATION] [--include-busy] [-F FORMAT]` | Sweep expired rows from `~/.mdrefit/state.db` and run `VACUUM` (`text` or `json`: `{"removed": N}`) |
| `mdrefit mcp` | Start the [FastMCP](https://gofastmcp.com/) stdio server with `mcp.run(show_banner=False)` |

Maintenance and server flag details:

- **`mdrefit status`:** Calls `Backend.list_records(all_workspaces=...)` (ordered by `updated_at DESC, rowid DESC`, excluding expired non-busy rows while retaining `busy=1`) and limits output via `-n` / `--limit` (`>= 0`; defaults to `5` in `table` mode and `0` [all] in `json` mode when omitted; negative values fail with `ExitCode.INVALID_INPUT` `2`).
  - `busy=1` rows beyond `-n` are always retained in output (preserving their true `-N` stack index in single-workspace mode). When `table` output omits non-busy rows, a one-line notice is printed to stderr (`Showing X of Y transaction(s). Use -n 0 to show all.`).
  - Table output (`-F table`, TTY default) shows compact columns `ref` (`-1`, `-2`, ...; omitted when `--all` is set), `edit_id`, `status` (`pending`/`committed`, or `busy (pending)`/`busy (committed)`), `updated_at` (`YYYY-MM-DD HH:MM:SSZ`), and `changes` (canonical un-truncated `diff_stats`, e.g. `+16 -16`). It adds `workspace_root` only with `--all`, and `uncertain_paths` only when any displayed row has non-empty `uncertain_paths`.
  - JSON output (`-F json`, pipe default) includes `ref` (`"-1"`, `"-2"`, ... or `null` with `--all`), `edit_id`, `workspace_root`, `status`, `busy`, `diff_stats` (canonical `"+<added> -<removed>"`), `created_at`, `updated_at`, and `uncertain_paths`.
- **`mdrefit gc`:** Calls `Backend.sweep_expired(older_than=..., include_busy=..., all_workspaces=..., compact=True)`.
  - Default retention is `1d` for non-busy rows. `--older-than` accepts `<N>s`, `<N>m`, `<N>h`, `<N>d`; negative durations fail with `InputError(INVALID_OPERATION)`.
  - `--include-busy` is strictly single-workspace under its `WorkspaceLock` (`--include-busy --all` fails with `InputError(INVALID_OPERATION)`; pass `-W PATH`).
  - Without `--older-than`, `--include-busy` clears `busy=1` rows immediately while keeping the 1-day TTL for non-busy rows. Explicit `--older-than` gates both busy and non-busy rows. Clearing does not undo partial disk changes.
  - Text output prints `Removed N expired transaction(s).`.
- **`mdrefit mcp`:** Propagates explicit `--workspace` / `-W` as the server startup default (`"server"`), subordinate to per-call `workspace` and `workspace(path=...)` overrides (see [workspace resolution](#workspace-resolution) for full precedence).

## Error formatting and exit codes

Both MCP tool errors and CLI `--error-format json` (stderr) serialize `MdrefitError` through one shared adapter formatter producing structured JSON:

- `error`: `"InputError"`, `"ConflictError"`, `"StorageError"`, `"TransactionError"`, or `"CommitError"`.
- `code`: `InputErrorCode`, `Reason`, `StorageErrorCode`, or `TransactionCode`.
- `message`: human-readable description.
- Optional fields: `reason` (`Reason`), `path` and `cleanup_warnings` (on `CommitError`), and `uncertain_paths` (on `MANUAL_RECOVERY`).

The CLI maps `MdrefitError` outcomes to stable scriptable exit codes:

| `ExitCode` | Value | Meaning |
| - | - | - |
| `SUCCESS` | `0` | Command succeeded (or committed retry verified) |
| `FAILURE` | `1` | Unexpected I/O error, `CommitError` (`WRITE_FAILED`), `TransactionCode.MANUAL_RECOVERY`, or filesystem/store `StorageError` (`SYMLINK_UNSUPPORTED`, `DECODE_ERROR`, `IO_ERROR`, `FILE_TOO_LARGE`, `UNSUPPORTED_LINE_ENDINGS`, `STORE_ERROR`) |
| `INVALID_INPUT` | `2` | `CycloptsError`, invalid CLI flag/JSON/output-format combinations, `InputError` (`INVALID_PATH`, `INVALID_GLOB`, `INVALID_QUERY`, `INVALID_OPERATION`, including malformed `edit_id`, V4A syntax errors, and `--include-busy --all`), or path/root `StorageError` (`PATH_OUTSIDE_WORKSPACE`, `PATH_RESERVED`, `INVALID_WORKSPACE` on bad root) |
| `CONFLICT` | `3` | `ConflictError` (including missing explicit `ROOT` on `query` with heading suggestions), `FILE_CHANGED`, `UNDO_FILE_CHANGED`, `EDIT_EXPIRED`, `WORKSPACE_BUSY`, or empty `-e` query match |
| `BROKEN_LINKS` | `4` | `check-links` found one or more broken local targets or fragments (takes precedence over `INCOMPLETE_SCAN`) |
| `INCOMPLETE_SCAN` | `5` | `check-links` found zero broken links _and_ skipped oversized (`> 5 MiB`), unreadable, invalid-UTF-8, or symlink files during scanning |
| `INTERRUPTED` | `130` | `KeyboardInterrupt` / `SIGINT` cancellation (after verified cleanup/compensation) |

## Composable JSON pipelines and CLI workflows

Because `mdrefit query` embeds `purejq` and emits flat `VfsNode` records (loading `.content`/`.body`/`.links`/`.frontmatter` automatically when referenced in `--select` or `-F raw`) while edit commands accept `--from-json -` payloads matching `CliEditOperation` (on `prepare --from-json`) or `VfsNode` / `VfsPath` / `TransferItem` records (on subcommand `--from-json`), shell workflows compose cleanly with `fd`, `rg`, `jq`, `yq`, `mq`, `bat`, `pandoc`, or small Python scripts (use `fd` for path-only matching and `rg` for simple text matching without opening Markdown ASTs):

```sh
# 1. Inspect matching section slices in bat or transform with mq (auto-loads .content for the matched section)
mdrefit query "docs/guide.md/# Guide/## API" -F raw | bat -l md

# 2. Built-in purejq query piped directly into prepare move (no external jq needed)
mdrefit query docs --template frontmatter \
  -s 'select(.frontmatter.status == "draft") | {source: .path, destination: ("archive/" + (.path | split("/") | last))}' \
  | mdrefit prepare move --from-json -

# 3. Zero-jq line pipe from rg -l or fd (on Windows pass --path-separator / to fd/rg)
rg -l 'OldTool' docs \
  | mdrefit prepare update --from-lines - --scope prose --old OldTool --new mdrefit

# 4. Compose external tools (such as fd + jq) into a prepare batch
fd -e md . docs \
  | jq -R '{source: ., destination: ("moved/" + (split("/") | last))}' \
  | mdrefit prepare move --from-json - --diff trimmed
```

At prepare time, the CLI materializes the concrete `VfsPath` targets and operation payloads once, validates them through `Backend.prepare`, shows every resolved target in the preview, and pins those exact inputs inside the returned `edit_id` for deterministic apply and undo.

The examples below mirror the core workflows in [architecture scenarios](./architecture-scenarios.md) using the CLI surface:

```sh
# 1. Discovery, size/frontmatter/link/backlink queries, and broken-link check (S20)
mdrefit query docs --template broken_links
mdrefit query docs --template links --select 'select(.kind == "image") | {source, target}'
mdrefit query "docs/guide.md/# Guide/## Setup" --template backlinks
mdrefit query docs --template frontmatter
mdrefit query docs --heading-depth 0 --select 'select(.kind == "file" and .size <= 5242880) | {path, size}'
mdrefit check-links docs
mdrefit check-links -E 'tests/fixtures/**'
mdrefit check-links "docs/guide.md/# Guide/## Setup"

# 2. Split sections or move queried sections into a new file (S02, S21)
mdrefit query docs -s 'select(.kind == "section" and .title == "FAQ")' \
  | mdrefit prepare move --from-json - --to docs/faq.md

# 3. Merge a folder into an empty or existing receiver, dropping donor frontmatter (S03)
mdrefit prepare move docs/notes handbook.md --drop-donor-frontmatter

# 4. Copy a reusable section into a new file (S05)
mdrefit prepare copy "docs/guide.md/# Guide/## Setup" docs/tutorials/setup.md

# 5. Insert a section, update document preamble, and manage YAML frontmatter (S23, S25)
printf '### Tips\n\nUse uv.\n' | mdrefit prepare insert "guide.md/# Guide/## Setup" --before "### Steps"
mdrefit prepare update guide.md --scope body --old "draft handbook" --new "operations handbook"
printf 'title: Guide\nstatus: draft\n' | mdrefit prepare insert guide.md/@frontmatter.yaml
mdrefit prepare update guide.md/@frontmatter.yaml --scope all --old "status: draft" --new "status: published"
mdrefit prepare remove guide.md/@frontmatter.yaml

# 6. Workspace-wide scoped replacement, contextual edit, and atomic V4A patch (S10, S12, S26, S27)
mdrefit query docs --heading-depth 0 -s 'select(.kind == "document")' \
  | mdrefit prepare update --from-json - --scope prose --old OldTool --new mdrefit
mdrefit prepare update "guide.md/# Guide/## Setup" --scope body --old foo --new bar --after-context " bar"
printf '@@ ## Installation\n-pip\n+uv\n' | mdrefit prepare patch guide.md

# 7. Grouped removal filtering out files above the 5 MiB undo cap (S30)
mdrefit query docs/assets --heading-depth 0 -s 'select(.kind == "file" and .size <= 5242880)' \
  | mdrefit prepare remove --from-json -

# 8. Re-preview, save an untruncated patch, multi-workspace targeting, and MANUAL_RECOVERY resolution
mdrefit prepare a1b2c3d4 --diff full --file docs/guide.md --max-lines 80
mdrefit prepare a1b2c3d4 -F patch > edit.patch
mdrefit -W ~/notes status
mdrefit status --all
# After repairing any reported uncertain_paths manually:
mdrefit -W ~/notes gc --include-busy
```

## Internal adapter architecture

Both CLI (`src/mdrefit/cli/`) and MCP (`src/mdrefit/mcp.py`) live in the `adapters` layer enforced by [`.pyscn.toml`](../.pyscn.toml) (see [module layout](./module-layout.md#adapter-layer-operationspy-mcppy-srcmdrefitcli)): they may import `adapters` (`operations.py`, `mcp.py`), `backend.py`, `query.py`, `domain/` (`paths.py`, `intents.py`, `v4a.py`), and `primitives` (`errors.py`), and are forbidden from importing `persistence`, `engine`, or `storage`.

```mermaid
flowchart TD
    accTitle: Internal CLI and MCP adapter architecture
    accDescr: Acyclic control and data flow from Cyclopts v5 CLI and FastMCP server through shared operations validation, read-only queries, Backend orchestration, and adapter output/error formatting.
    Argv["CLI argv / stdin"] --> Meta["Cyclopts App.meta (global flags, parse_mode=fallthrough)"]
    Meta --> Ctx["Frozen CliContext (ContextVar)"]
    Ctx --> CliRead["CLI read (query, check-links)"]
    Ctx --> CliPrep["CLI prepare (subcommands, --from-json, --from-lines)"]
    Ctx --> CliTx["CLI lifecycle (prepare EDIT_ID, apply, undo, status, gc)"]
    Ctx --> CliMcp["CLI server (mdrefit mcp)"]
    CliMcp --> FastMcp["FastMCP server (WorkspaceState, _run_tool)"]
    McpReq["MCP stdio request"] --> FastMcp
    FastMcp --> McpWs["MCP workspace tool"]
    FastMcp --> McpRead["MCP query tool"]
    FastMcp --> McpPrep["MCP prepare_edit (operation)"]
    FastMcp --> McpTx["MCP lifecycle (prepare_edit edit_id, apply_edit, undo_edit)"]
    CliRead --> OpenWs["Backend.open_workspace_for_roots(WorkspaceRoots(...)) (no state writes)"]
    McpRead --> OpenWs
    OpenWs --> QueryLayer["query.py (walk_vfs, query_vfs, query_nodes, templates, meta)"]
    CliPrep --> Ops["operations.py (McpEditOperation / CliEditOperation Pydantic unions + prepare_operation)"]
    McpPrep --> Ops
    Ops --> Backend["Backend.for_roots(WorkspaceRoots(...)) (SqliteTransactionStore + WorkspaceLock)"]
    CliTx --> Backend
    McpTx --> Backend
    McpWs --> ResolveWs["Backend.resolve_workspace_info(WorkspaceRoots(...))"]
    QueryLayer --> Out["Output router (UTF-8 pipe bytes / Rich TTY / QueryPage)"]
    Backend --> Out
    ResolveWs --> Out
    QueryLayer --> Err["Shared error formatter -> ExitCode + stderr / MCP JSON"]
    Ops --> Err
    Backend --> Err
    ResolveWs --> Err
```

### CLI implementation notes

- **Cyclopts v5 app setup:** Configure `App(name="mdrefit", result_action="return_value", exit_on_error=False, print_error=False, suppress_keyboard_interrupt=False)` (see [app calling & error handling](https://cyclopts.readthedocs.io/en/stable/app_calling.html)) so `main(argv)` captures `CycloptsError`, `MdrefitError`, and `KeyboardInterrupt` uniformly and returns an `int` (`ExitCode`) for `[project.scripts] mdrefit = "mdrefit.cli:main"`.
- **Global options & context isolation:** Bind `--workspace`, `--error-format`, and `--color` on `@app.meta.default` using Cyclopts v5's hierarchical `parse_mode="fallthrough"` (see [meta apps](https://cyclopts.readthedocs.io/en/stable/meta_app.html) and [parse mode](https://cyclopts.readthedocs.io/en/stable/parse_mode.html)). Store the resolved frozen `CliContext` (streams, formatting options, workspace root, injectable backend/workspace factories) in a `ContextVar` rather than mutable module globals.
- **Imports, command groups & validators:** Use `__lazy_modules__ = [...]` in `cli/commands.py` and `cli/context.py` for heavy dependencies (`rich`, `pydantic`, `mdrefit.operations`, `mdrefit.query`), keeping `mdrefit.mcp` deferred inside the `mcp` command. Organize subcommands under Cyclopts [`Group`](https://cyclopts.readthedocs.io/en/stable/groups.html) panels (`Inspect`, `Edit`, `Transactions`, `Server`) with mutually exclusive selector checks via [group validators](https://cyclopts.readthedocs.io/en/stable/group_validators.html).
- **Shared validation & error mapping:** Reuse [`operations.py`](../src/mdrefit/operations.py)'s [discriminated Pydantic union](https://docs.pydantic.dev/latest/concepts/unions/) (`CliEditOperation`) and `prepare_operation()` instead of duplicating schema validation. Share error JSON serialization with `mcp.py`'s `format_mcp_error` and keep `ExitCode.from_error(error: MdrefitError) -> ExitCode` in the adapter helper.
- **Rendering pipeline (canonical Windows-safe pipe I/O and color policy):**
  - **Non-TTY pipes:** When stdout is not a TTY and color is disabled (`ndjson`, `json`, `raw`, `patch`, or plain diff text), write raw UTF-8 bytes directly to `sys.stdout.buffer` so Windows pipes never fall back to an ANSI code page. When `--color always` forces ANSI escapes on a non-TTY pipe, render into an in-memory buffer and write UTF-8 bytes to `sys.stdout.buffer` (`-F patch` stays uncolored even under `--color always`).
  - **Color precedence:** `--color always` overrides `NO_COLOR`; `--color auto` disables color on non-TTY or non-empty [`NO_COLOR`](https://no-color.org/); `--color never` always disables color.
  - **Rich theme and syntax:** Route colorized formats through one shared [`rich.theme.Theme`](https://rich.readthedocs.io/en/latest/style.html#themes) and unified [`rich.console.Console`](https://rich.readthedocs.io/en/latest/console.html) factory using [`rich.syntax.Syntax`](https://rich.readthedocs.io/en/latest/syntax.html) with an `ANSISyntaxTheme` derived from `ANSI_LIGHT` (standard terminal ANSI colors 1--6 plus `bold`/`dim`/`italic`, zero `bright_*` slots, zero background padding so output adapts cleanly to dark and light terminal color schemes) and `word_wrap=True`.
  - **Format renderers:** Use `Syntax` with `"diff"` lexer directly on `EditResult.diff` (no string-splitting headers) and `"markdown"` lexer on implicit `-F raw` Markdown slices, [`rich.tree.Tree`](https://rich.readthedocs.io/en/latest/tree.html) for `-F tree`, [`rich.table.Table`](https://rich.readthedocs.io/en/latest/tables.html) for `-F table`, [`rich.highlighter.JSONHighlighter`](https://rich.readthedocs.io/en/latest/highlighting.html) for JSON/NDJSON, and declarative `RegexHighlighter` subclasses for edit summaries and link reports.
  - **Diagnostics and stderr:** Always write diagnostics and warnings (under `-F patch`) to stderr with `markup=False, highlight=False, emoji=False` so Markdown brackets are never interpreted as Rich tags, and keep JSON error payloads uncolored valid JSON.
- **Reference generation:** [`scripts/generate_docs.py`](../scripts/generate_docs.py) imports `mdrefit.cli:app` and calls [`app.generate_docs()`](https://cyclopts.readthedocs.io/en/stable/api.html) (verified on Cyclopts 5.10.0+ to automatically merge `@app.meta.default` global options under `app.name`) alongside the FastMCP tool list to maintain `dev-docs/cli-reference.md` and `docs/src/content/docs/reference/{cli,mcp-tools}.md` (verified by `just docs --check`).
- **Testing seams:** Expose `main(argv: Sequence[str] | None = None) -> int` with injectable workspace/backend factories (`CliDependencies`) so `tests/cli/` exercises parsing, exit codes, pipes, and JSON errors cleanly without spawning subprocesses, alongside real-disk end-to-end workflows in `tests/cli/test_integration_cli.py`.

### MCP implementation notes

- **Server factory & DI:** Expose `create_server(deps: McpDependencies = ...) -> FastMCP` so `tests/mcp/` exercises tool contracts via `Client(mcp)` with real or fake backends without global monkeypatching.
- **Scoped workspace state:** Store `WorkspaceState` inside FastMCP's `lifespan_context`, keyed by `antigravity.google/conversation_id` when present in request `_meta` (falling back to `"default"`). Resolve Codex roots from `x-codex-turn-metadata.workspaces` with `file://` URI decoding.
- **Thread offloading:** Route synchronous `Backend` and `query_vfs` calls through a shared `_run_tool` helper using `anyio.to_thread.run_sync` so the event loop stays responsive and cancellation propagates cleanly.
- **Schema configuration:** Keep `dereference_schemas=False` (modern `$defs`/`$ref`) so the 5-operation discriminated union (`McpEditOperation`) stays compact across supported MCP clients.

## Library and standard references

- **Cyclopts (CLI framework):**
  - [Documentation home](https://cyclopts.readthedocs.io/en/stable/)
  - [API reference (`App`, `Parameter`, `generate_docs`)](https://cyclopts.readthedocs.io/en/stable/api.html)
  - [Meta apps (`app.meta`)](https://cyclopts.readthedocs.io/en/stable/meta_app.html)
  - [Parse modes (`fallthrough` vs `strict`)](https://cyclopts.readthedocs.io/en/stable/parse_mode.html)
  - [Lazy loading (`module:attr` commands)](https://cyclopts.readthedocs.io/en/stable/lazy_loading.html)
  - [Parameter and command groups](https://cyclopts.readthedocs.io/en/stable/groups.html)
  - [Group validators](https://cyclopts.readthedocs.io/en/stable/group_validators.html)
  - [App calling & error handling (`exit_on_error`, `print_error`)](https://cyclopts.readthedocs.io/en/stable/app_calling.html)
- **Rich (terminal rendering):**
  - [Documentation home](https://rich.readthedocs.io/en/latest/)
  - [Console API](https://rich.readthedocs.io/en/latest/console.html)
  - [Syntax highlighting](https://rich.readthedocs.io/en/latest/syntax.html)
  - [Tables](https://rich.readthedocs.io/en/latest/tables.html)
  - [Tree views](https://rich.readthedocs.io/en/latest/tree.html)
- **Query, validation, and MCP:**
  - [`purejq` repository](https://github.com/adam2go/purejq)
  - [`jq` manual](https://jqlang.org/manual/)
  - [Pydantic discriminated unions](https://docs.pydantic.dev/latest/concepts/unions/)
  - [FastMCP documentation](https://gofastmcp.com/)
- **Language & terminal standards:**
  - [PEP 810 -- Explicit Lazy Imports](https://peps.python.org/pep-0810/)
  - [`NO_COLOR` specification](https://no-color.org/)
