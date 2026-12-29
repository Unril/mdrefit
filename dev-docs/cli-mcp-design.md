# CLI and MCP design

Resolve `.` and `./` consistently across operations, including destinations and patch targets. Each endpoint must still have a valid kind. `before` accepts a single sibling such as `## Setup[2]`. See the [generated CLI reference](./cli-reference.md) and [MCP reference](../docs/src/content/docs/reference/mcp-tools.md).

**Prepare once, inspect as often as needed.** CLI and MCP share one history per workspace. Keep the full ID for retries. See [query, jq and output formats](./query-and-preview.md), [tool signatures](#tool-signatures-and-response-types) and [exit codes](#error-formatting-and-exit-codes).

## CLI vs. MCP surface overview

| Task | CLI | MCP |
| - | - | - |
| Choose a workspace | `-W PATH` before the command | `workspace` or a per-call override |
| Inspect a path or edit | `query [ROOT] [-s EXPR]` | `query(root, select, skip, limit, workspace)` |
| Plan an edit | `prepare STEP [+ STEP ...] [--result EXPR]` or `prepare --from-json FILE` | `prepare_edit(operations, select, workspace)` |
| Publish or verify | `apply EDIT_ID` | `apply_edit(edit_id, workspace)` |
| Undo | `undo EDIT_ID` | `undo_edit(edit_id, workspace)` |
| Audit links | `query ROOT -s '.audit.broken[]' --fail-if-any` | `query(root=..., select=".audit.broken[]")` |
| Inspect history, collect edits or start the server | `status`, `gc`, `mcp` | CLI only |

Both adapters support `move`, `copy`, `insert`, `remove` and `update`. The CLI adds [bulk input](#composable-json-pipelines-and-cli-workflows), ignore overrides, contextual matching and patch export. MCP adds `patch` inside `prepare_edit`, keeping the tool count at five.

## Design principles

- **Choose targets once.** Pass explicit paths from a query to preparation. Apply rechecks those paths. It never reruns an external search to choose new targets. For [generated content](#insertions-generated-content-and-link-repair), it reruns the embedded expression and checks the resulting text.
- **One review for all changes.** Earlier steps change the private workspace seen by later steps. A failed step leaves no partial edit. An ID always names the same review. To revise one, edit the original command or array and prepare again.
- **One object per address.** Read the [natural result](./query-and-preview.md#views-and-scope) or select from one node or edit with jq. Preparation adds totals. Continue a paged preview with `query` and the saved ID.
- **One publication boundary.** Only apply and undo publish changes. Filtering, paging and formatting cannot change the contents of the saved edit.

A coding agent can work with a virtual path much like a regular file. Read it with `query(root=...)`, then use `update` for a literal edit or `patch` for contextual hunks. CLI users can supply replacement text directly and export a review with `-F patch` without writing V4A. To [split a page](./architecture-scenarios.md#s02-split-mutually-linked-sections), inspect backlinks, pass the section paths to `move` and review the link repairs. The agent can move the original prose without generating it again.

### Inspect and rename a directory

Suppose `docs/guides` is vacant. Inspect the source, preview a rename, audit the resulting workspace and check the complete diff before deciding to apply. Replace the sample ID with the one from your preview.

```sh
mdrefit query docs/tutorials
mdrefit prepare move docs/tutorials docs/guides --result '.trimmed' -F raw
mdrefit query abc12345/. -s '.audit.broken[]' --fail-if-any
mdrefit query abc12345 -s '.diff' -F raw
```

If the diff and audit look right, run `mdrefit apply abc12345`.

This walkthrough renames a directory in place and updates incoming links and outgoing relative links by default. See [Views and scope](./query-and-preview.md#views-and-scope) for path spelling and external read sources, and [Moves, copies, and merges](#moves-copies-and-merges) for existing destinations and case-only renames.

## Transaction persistence

CLI and MCP share history and accept the same [edit references](#edit-references). Run `mdrefit status` in the same workspace to find an edit an agent prepared. Save its full ID for retries. See [what apply and undo do](../docs/src/content/docs/concepts/safety-and-transactions.md#what-apply-and-undo-do) before running a command.

**Before upgrading.** The [schema reset](./architecture-contracts.md#schema-reset) clears pending reviews, undo data and diagnostics across all workspaces. Review [incomplete edits](../docs/src/content/docs/concepts/safety-and-transactions.md#incomplete-edits) first. A failed publication or rollback can leave a guard (`busy=1`) and `uncertain_paths` across restarts. The guard blocks replay until the record is removed.

**State location.** `~/.mdrefit/` holds `state.db` and `locks/<sha256(canonical_workspace)>.lock`. Set `MDREFIT_STATE_DIR` to relocate both. Kernel locks release on process exit. Live queries and link audits create no state files. Inspecting an edit takes its workspace lock but leaves history and timestamps unchanged. See [SQLite storage](./architecture-contracts.md#sqlite-storage) and [retention and lock checks](./architecture-contracts.md#history-retention-and-garbage-collection).

### Edit references

For retries, save the full ID returned by either adapter. A prefix can become ambiguous and a relative position can shift when someone prepares a new edit or GC removes history.

**Resolution.** Both adapters validate syntax before opening a workspace. The backend resolves a short reference once inside the action's workspace lock. A timeout raises `WORKSPACE_BUSY`. Include flagged records in lookup and report `EDIT_INCOMPLETE` for a flagged match. Use the full `EditId` after resolution.

| Reference | Resolution | Failure |
| - | - | - |
| Full ID such as `abc12345` | Eight lowercase hex digits. Bypass `list_records()`. | Wrong workspace gives `EDIT_EXPIRED`. Absent IDs give `EDIT_EXPIRED` except on undo, which returns `noop`. |
| Prefix such as `abc` | Match 3-7 lowercase hex digits against retained IDs in this workspace. | No match gives `EDIT_EXPIRED` even on undo. Multiple matches give `ConflictError(Reason.AMBIGUOUS)` with matching IDs. |
| Position such as `-1` | Count from the newest entry in `status` order (`created_at DESC, rowid DESC`). | Out of range gives `EDIT_EXPIRED`, including an empty workspace. |

Positions use a minus sign followed by a positive decimal integer without leading zeros. Where an edit reference is required, `-0`, `-01`, `-0x1`, `-1.5` and `mov` raise `InputError(INVALID_OPERATION)` (exit `2`). In `query` an ordinary name such as `mov` is a path. For `mdrefit prepare mov` suggest `move`. GC can release a full ID for reuse.

## Workspace resolution

### CLI global options and workspace selection

- `--workspace PATH` / `-W PATH`: Workspace root. Resolution precedence is `--workspace` / `-W` > `MCP_WORKSPACE_ROOT` > `cwd`.
- `--error-format human|json`: Format diagnostics on stderr as human-readable prose (default) or structured JSON matching the shared MCP error schema (see [Error formatting and exit codes](#error-formatting-and-exit-codes)).
- `--color auto|always|never` controls ANSI styling. `auto` disables color on pipes and when [`NO_COLOR`](https://no-color.org/) is nonempty. `always` overrides both checks, while `never` keeps piped JSON safe to parse. Patch output and JSON errors always stay uncolored.

### MCP `workspace` tool and per-call override

Every MCP read and edit tool accepts an optional `workspace: str | None = None` (absolute directory or `~`-expanded). The `workspace` tool inspects, sets or resets an override in FastMCP's `lifespan_context`. Use `antigravity.google/conversation_id` from request `_meta` as the key when present. Requests without that ID share the `"default"` override in the same server process. On shared servers, pass an explicit workspace on each call.

Resolve the first available root in this order.

1. Per-call `workspace` argument (`"argument"`).
2. Active scoped `workspace(path=...)` override (`"override"`).
3. Explicit server startup workspace (`"server"`).
4. `MCP_WORKSPACE_ROOT` environment variable (`"env"`).
5. Codex clients can supply `x-codex-turn-metadata` in request `_meta`. Decode `file://` workspace URIs. A single root selects `"client"`. With multiple roots, select `"client_cwd"` only when the working directory matches one of them. Otherwise report an ambiguous workspace.
6. Server process `cwd` (`"cwd"`).

Calling `workspace()` with no arguments returns `workspace=None, source="unresolved", error=...` rather than raising when resolution fails. Passing both `path` and `reset=True` fails with `InputError(INVALID_OPERATION)`. [S22](./architecture-scenarios.md#s22-retry-undo-and-reapply-after-a-restart) shows how to switch workspaces for one call or until reset (see [workspace response](#workspace-response)).

## Read and inspection

Both CLI `mdrefit query [ROOT]` and MCP `query(...)` expose one read-only surface over the live workspace or a retained edit. Live queries create no state files or locks, and saved-edit queries leave history and timestamps unchanged.

- [Views and scope](./query-and-preview.md#views-and-scope) covers root addressing, `./` disambiguation, exact spelling, ignored roots and external read sources.
- [Running queries](./query-and-preview.md#running-queries) explains CLI flags, MCP paging (`skip`, `next_skip` and the 32 KiB page budget) and `.audit` diagnostics.
- [Query output formats](./query-and-preview.md#query-output-formats) shows `-F`/`--format` modes, TTY and pipe defaults and which stream receives each result.
- The [jq catalogue](./jq.yaml) defines types, fields, loading rules and functions with examples. The [query guide](./query-and-preview.md#query-record-reference) explains how the records interact.

## Preparing and previewing edits

Choose a CLI subcommand or set `op` in each [JSON operation](#operation-types). Both adapters validate paths and reject unknown JSON fields. To edit query results, first collect paths with MCP `query` or [pipe CLI results](#composable-json-pipelines-and-cli-workflows) from `mdrefit query`, `fd` or `rg -l`.

### Choosing an operation

| Operation | Required input | Optional input |
| - | - | - |
| `move`, `copy` | `paths`, `destination` | `before`, `repair_links`, `select` for copy |
| `insert` | `destination`, `content` | `before`, `repair_links` |
| `remove` | `paths` | None |
| `update` | `paths`, `scope`, `new` | `old` for matching, `repair_links` for headings |
| `patch` (MCP only) | `path`, `patch` | None |

Removal always checks for dangling links. A V4A patch targets a document after frontmatter, a direct section body or `@references`. Use `update` for frontmatter.

#### Selecting targets and ordering

For `move`, `copy`, `remove` and `update`, pass paths as CLI arguments or as a JSON `paths` array of strings, even for one path (`["a.md"]`). Both adapters parse the strings into `VfsPath` values. An empty array raises `InputError(INVALID_OPERATION)`. A removal can mix node kinds. See [matching an update](#matching-an-update) for per-path validation. A patch takes one `path` string and keeps all hunks together.

Each path expands in order to a single-path step with the same options. `mdrefit prepare remove a.md b.md` means `mdrefit prepare remove a.md + remove b.md`. Resolve each path against the draft left by the preceding step, including link repairs. A failed step rejects the entire edit.

Use exact spelling for draft paths. Every write, including a move source, must stay inside the workspace. Copies and [generated inputs](./query-and-preview.md#views-and-scope) may read outside it. Operation paths refer to the current draft. They never select a saved edit.

#### No-op skipping

Skip a removal if the target is already absent, a move or copy onto the same file or named block, a section move to its current position or a replacement that leaves the selected text unchanged. Check the source and placement before merging. Missing transfer sources, ambiguous addresses and moves into descendants still fail.

Review the changes that remain. If every step was skipped or their effects cancel, preparation succeeds with [`noop` and no edit ID](./query-and-preview.md#skipped-steps). Stop there. Using `apply -1` could publish an older edit.

#### Moves, copies, and merges

Both spellings below mean the same thing. Run just one.

```sh
mdrefit prepare move a.md --to b.md
mdrefit prepare move a.md b.md
```

| Destination | Result on apply |
| - | - |
| `b.md` is absent | Rename `a.md` to `b.md`. |
| `b.md` is a Markdown document | Keep its body first, append the body of `a.md` before closing definitions and merge their frontmatter into one block. Remove `a.md`. |
| Existing directory | Place the source under its basename inside that directory. |

Use `copy` to keep `a.md`. Both operations merge reference definitions and frontmatter when appending. A directory transferred into an existing Markdown document contributes its eligible direct Markdown files.

**Frontmatter.** Incoming keys replace whole values, including lists and mappings. For example, `{title: Draft, owner: Ada}` from `a.md` and `{title: Guide, published: true}` in `b.md` yield `{title: Draft, published: true, owner: Ada}`. Review lists overwritten keys. The same rule applies to matching frontmatter blocks and folder merges. Adopt a missing block and reject incompatible formats.

The preview warns when move or copy appends to an existing document and says whether the source will remain. Even a case-only rename updates incoming links and rebases outgoing relative links by default. See [case-only renames](./architecture-scenarios.md#s24-fast-metadata-only-rename-and-case-only-file-rename).

Move and copy accept sections, frontmatter, closing reference blocks, documents, opaque files and directories. All paths in one list share a `destination` and an optional `before`. Use separate operations for different destinations or placements.

- Resolve repeated paths again. Moving a page away and then moving its old path fails if that path is now missing.
- A directory destination derives `<slug>.md` for an extracted section. A file destination without `--before` preserves levels and gaps for any number of sources, whether the file exists or is new. An appended H3 naturally nests under a preceding H2. Inspect the result with `query EDIT_ID/file.md -s 'walk_nodes | .path'`.
- A heading destination requires a direct child and `--before` requires a sibling of the named section. When needed, shift only the incoming subtree by the smallest uniform amount that satisfies the placement. Reject impossible placement or levels outside H1-H6. Use an explicit heading update to change an existing heading. See [transfer rules](./architecture-contracts.md#move-endpoints).

#### Insertions, generated content, and link repair

- **Insertion.** Supply a section, a complete document at a vacant Markdown path, the raw YAML/TOML frontmatter interior or a closing block of [reference definitions](./query-and-preview.md#reference-definitions). When adding a section and definitions together, insert the section first and the definitions at `@references` in a separate step.
- **Generated content.** For `insert.content` or `update.new`, pass a string or `{"root":"guide.md","select":"walk_nodes | toc(3)"}`. For `copy`, provide `select` to generate Markdown from each source in order. Without `select`, copy transfers the original node. The source supplies the query root. The destination supplies the origin for links in [generated lists](./query-and-preview.md#generate-a-contents-list). An update needs at least one result. Emit `""` to clear text intentionally.
- **Link repair.** Transfers, insertion and heading updates repair inbound links and rebase relative links by default. Opt out with `repair_links=False` (`--no-repair-links`). On all its operations, the CLI accepts `--include-ignored GLOB` (`include_ignored_glob`) for discovery and backlink scans. When repairing links for an explicitly ignored operand without this option, preview warns that ignored files were skipped.

#### Matching an update

Use `scope="body"` or `"all"` for `@frontmatter.*` and `@references`. A reference block also accepts `file_link` to retarget destinations. Apply the same scope, `old` and `new` to each path in sequence. Each must support that scope. If selections overlap, the later update sees the earlier replacement.

To change the same word in two disjoint sections without touching a third, list both paths in one command. Use separate steps for different scopes or replacements. After a heading change, use the new path in later steps.

```sh
mdrefit prepare update "faq.md/# FAQ/## Install" "faq.md/# FAQ/## Upgrade" \
  --scope prose --old OldTool --new mdrefit
```

Literal replacement changes every eligible match by default. Zero matches on any path fail preparation with `ConflictError(Reason.MISSING)`. Check the reported path and scope. On a document, `body` searches only the preamble before the first heading. Target the section directly or use `prose` to search across sections. Whole-fragment updates replace each selected fragment in order.

With `--unique` or either context flag, **every target must match exactly once**. A missing or ambiguous match in any path rejects the entire request.

| Input | Surface | Rule |
| - | - | - |
| Omitted `old` | Both | Replace a whole `body` or `heading`, or use `all` on a document, frontmatter or reference block. A section subtree requires `old` for `all`. Omit context and uniqueness options. |
| Empty `old` | CLI only | Supply nonempty `before_context` or `after_context`. `unique=True` alone is insufficient. |
| `scope="file_link"` | Both | Require nonempty `old` and reject context and uniqueness options. |
| `--unique`, `--before-context TEXT` or `--after-context TEXT` | CLI only | Either context flag implies `unique=True`. |
| Explicit `repair_links` | Both | Accepted only for `heading`, where the default is true. |

Invalid combinations raise `InputError(INVALID_OPERATION)`. Check scope, matches and uniqueness even when `old == new`. A valid match with identical text or an identical whole-fragment replacement is a no-op.

MCP translates patches with `parse_v4a(VfsPath.parse(path), patch)`. The resulting `Patch` keeps all hunks in order. CLI contextual replacements use `Update.context`. Both adapters submit operations to `Backend.prepare`. Expand and validate the operations before opening history. The CLI suggests canonical commands for common synonyms such as `rename` -> `move`, including within chains.

### CLI `mdrefit prepare`

```text
mdrefit prepare STEP [+ STEP ...] [--result EXPR] [--max-lines N] [-F FORMAT]
mdrefit prepare --from-json FILE|- [--result EXPR] [--max-lines N] [-F FORMAT]
```

A standalone `+` starts the next step. Each step sees the preceding result. To merge only the text of a page, remove its metadata first.

```sh
mdrefit prepare remove a.md/@frontmatter.yaml + move a.md --to b.md --result '.trimmed' -F raw
```

This leaves the destination's metadata alone. Removing the source block before a **copy** would change the original too. To keep the source intact, copy a section when it contains the text you want.

Use a nonempty JSON array for `prepare --from-json`. The equivalent input is also the value of MCP `operations`.

```json
[{ "op": "remove", "paths": ["a.md/@frontmatter.yaml"] }, { "op": "move", "paths": ["a.md"], "destination": "b.md" }]
```

**Which section moves second?** Move `## A` first, then resolve `## B` in the remaining document. Repeating `docs/ops.md/## A` as the second path would fail because the first move removed it. Neither move would be saved.

```json
[{ "op": "move", "paths": ["docs/ops.md/## A", "docs/ops.md/## B"], "destination": "docs/combined.md" }]
```

Reject leading, trailing or consecutive separators. `a+b.md`, `C++` and `and` remain ordinary arguments. The shell strips quotes from `"+"`. For a literal plus, use `--content=+`, `--new=+`, `--content-file`, `--new-file`, `--from-json` or MCP. Top-level JSON and command steps are alternative inputs. Neither accepts a saved edit as a step.

#### CLI inputs by operation

Choose a subcommand after `mdrefit prepare`. For bulk targets, see [JSON and line input](#composable-json-pipelines-and-cli-workflows).

| Subcommand | Targets and values |
| - | - |
| `move`, `copy` | `SOURCE DESTINATION` or `SOURCE... --to DESTINATION`. Use `--to` for several sources or a stream of paths. |
| `insert` | `DESTINATION` with `--content TEXT`, `--content-file PATH` or piped stdin. |
| `remove` | One or more paths, including mixed node kinds. |
| `update` | One or more paths, `--scope` (`prose`, `all`, `heading`, `body` or `file_link`) and `--new TEXT` (including `""`), `--new-file PATH` or piped stdin. |

For generated text use `copy SOURCE --to DEST -s EXPR`, or supply `--from ROOT -s EXPR` instead of literal or file input to `insert` or `update`. The two options belong together for those commands. The query reads the draft at this step. It cannot refer to a saved edit. To refresh a list inside an existing section, [replace the direct body](./query-and-preview.md#generate-a-contents-list).

For `update`, supply `--old TEXT` or `--old-file PATH` for a literal replacement. Omitting both replaces a whole fragment where supported. See [matching an update](#matching-an-update) for scope, context and uniqueness rules.

For `move`, `copy` and `insert`, `--before PART` names a sibling (`VfsPathPart`). See [choosing an operation](#choosing-an-operation) for transfer destinations, donor metadata and link repair.

**Only one input may read stdin across the whole command chain.** An explicit `-` reserves the stream for that argument. For example, `update --from-lines -` needs an explicit replacement from `--new` or a separate file. A later step that tries to read stdin again, even implicitly, fails with `ExitCode.INVALID_INPUT` (`2`) before preparation.

**Review the result.** Use `--result '.trimmed'` for excerpts or `--result '.changes[].path'` for paths. Within a step, `-s` selects generated input. The [format](./query-and-preview.md#query-output-formats) applies to the preparation as a whole.

### MCP `prepare_edit` tool

Pass a nonempty array even for one step. For example, `{"operations":[{"op":"move","paths":["a.md"],"destination":"b.md"}],"select":".stats"}` returns the same selection as `mdrefit prepare move a.md --to b.md --result '.stats'`. Continue with `query` and the full ID.

To copy a guide to two vacant paths, send two steps in one call. The second copy reads the draft left by the first.

```json
{
  "operations": [
    { "op": "copy", "paths": ["guide.md"], "destination": "alpha.md" },
    { "op": "copy", "paths": ["guide.md"], "destination": "beta.md" }
  ]
}
```

To edit the direct body of `## API`, pass a V4A hunk relative to that body. The heading and child sections stay outside the patch.

```json
{ "operations": [{ "op": "patch", "path": "guide.md/## API", "patch": "@@\n-Old text\n+New text\n" }] }
```

## Applying and undoing edits

Both adapters return [file counts and status](#apply-and-undo-arguments-and-response). Review the whole edit before publishing. A path suffix or jq expression changes only what you see.

### CLI `mdrefit apply` and `mdrefit undo`

Use `-F text` (default) or `-F json`. On success, print one line with the outcome, full ID, affected file count and applicable replacements. Send warnings to stderr. Text shows up to five unresolved references and counts any others. Choose JSON before execution for the full list. To see the next change without writing, run `mdrefit query EDIT_ID -s '.diff' -F raw`. For a committed edit the diff shows the reversal, while a path suffix still shows the applied content. See the [lifecycle matrix](./architecture-contracts.md#store-lifecycle-edge-case-matrix) for replay checks and failures.

```sh
mdrefit apply abc12345
mdrefit query abc12345 -s '.diff' -F raw
mdrefit undo abc12345
mdrefit undo abc12345
mdrefit apply abc12345
```

The second undo returns `noop`. The last apply rechecks the original review and reapplies it under the same ID. Undoing a pending edit marks it undone without touching workspace files. Applying an already committed edit verifies the result without rewriting it.

### MCP `apply_edit` and `undo_edit` tools

Call either tool with `edit_id` and an optional workspace. Both accept the same [references](#edit-references) as an edit-root query. Set `idempotent_hint=False` because a new edit or GC can change which edit a short reference selects. Retry with the full ID. See [a successful move and a conflict](./query-and-preview.md#mcp-request-and-response-for-a-move).

## Maintenance and server commands (CLI-only)

`status` and `gc` use the selected workspace unless you pass `--all`. For flags, output and retention, see the [generated CLI reference](./cli-reference.md#mdrefit-status) and [current cleanup rules](../docs/src/content/docs/concepts/safety-and-transactions.md#manage-saved-edits).

### Status output

`mdrefit status [-n N] [--all] [-F FORMAT]` lists retained edits in creation order, newest first. `Backend.list_records` breaks ties by descending `rowid`. Use `-n 0` for all entries. Negative limits exit with `2`.

| Field | Table (terminal default) | JSON (pipe default) |
| - | - | - |
| Default limit | 5 | All |
| Position | `ref` such as `-1`, omitted with `--all` | `ref` such as `"-1"`, `null` with `--all` |
| Identity | `edit_id`, plus `workspace_root` with `--all` | `edit_id` and `workspace_root` |
| State | `status` | `status`, `busy` and `incomplete` |
| Time | `updated_at` in UTC (`YYYY-MM-DD HH:MM:SSZ`) | `created_at` and `updated_at` in ISO 8601 |
| Line totals | `changes` such as `+16 -16` | `diff_stats` such as `"+16 -16"` |
| Diagnostics | `uncertain_paths` if any displayed row has paths | `uncertain_paths` on every row |

Include flagged entries even beyond the limit. Keep their true positions. If the table omits entries, write `Showing X of Y transaction(s). Use -n 0 to show all.` to stderr. JSON returns an array.

JSON always reports the stored lifecycle in `status` (`pending`, `committed` or `undone`). Ordinary rows have both flags false and show the lifecycle in the table. For a flagged row, keep `busy=true` and [probe the lock without waiting](./architecture-contracts.md#sqlite-storage). A held lock gives `incomplete=false` and the table label `busy`. A free lock gives `incomplete=true` and the table label `incomplete`. See [S15](./architecture-scenarios.md#s15-publication-fails-after-a-receiver-write).

### Garbage collection

`mdrefit gc [--all] [--older-than DURATION] [-F FORMAT]` removes eligible history and compacts SQLite via `Backend.sweep_expired(..., compact=True)`. It never changes workspace files.

- Default to one day since the last state change. Accept whole seconds, minutes, hours or days (`30s`, `30m`, `12h`, `1d`). Reject negative durations with `InputError(INVALID_OPERATION)`.
- `--older-than 0s` clears even recent eligible entries, including incomplete diagnostics. Skip flagged records when their workspace lock is held elsewhere.
- Text prints `Removed N transaction(s).` and JSON returns `{"removed": N}`.

Registering an edit can trigger [automatic collection](./architecture-contracts.md#history-retention-and-garbage-collection) across workspaces. Both adapters warn if it removes recent edits.

### MCP server

`mdrefit mcp` starts the FastMCP stdio server via `mcp.run(show_banner=False)`. An explicit `-W` sets the [server startup default](#workspace-resolution).

#### Agent skill

Ship one [portable skill](../src/mdrefit/skills/mdrefit/SKILL.md) for CLI and MCP users. The server exposes the same files as read-only resources. A client with the Skills extension can discover the skill by name. A resource client can read any file directly, including the jq reference without loading the entry first.

| Resource | When to read it |
| - | - |
| `skill://mdrefit/SKILL.md` | Decide when to use mdrefit and which reference to load. |
| `skill://mdrefit/references/workflows.md` | Follow shared workflows through CLI examples. Use the tool schemas for MCP arguments. |
| `skill://mdrefit/references/jq.md` | Look up every mdrefit jq function and field by input type. |
| `skill://mdrefit/references/cli.md` | Choose input forms, shared options and output formats across commands. |

Load only the packaged folder with [FastMCP's `Skill.from_package` and `SkillCatalogProvider`](https://gofastmcp.com/docs/servers/skills). Discovery and reads require no workspace or history. Keep short examples and resource pointers in the server instructions. Clients that only expose tools can use the standalone folder. Keep the [five tool schemas](#cli-vs-mcp-surface-overview) independent of the skill.

## Error formatting and exit codes

MCP tool errors and CLI `--error-format json` use `MdrefitError.to_json()`. The CLI writes the following fields to stderr.

- `error`: `"InputError"`, `"ConflictError"`, `"StorageError"`, `"TransactionError"`, or `"CommitError"`.
- `code`: `InputErrorCode`, `Reason`, `StorageErrorCode`, or `TransactionCode` (`CommitError` always sets `code` to `TransactionCode.WRITE_FAILED`; `ConflictError` sets both `code` and `reason` to `Reason.value`).
- `message`: human-readable description.
- Optional fields: `reason` (`Reason`, always present on `ConflictError` and optionally on `TransactionError`), `path` and `cleanup_warnings` (on `CommitError`), and `uncertain_paths` (on `EDIT_INCOMPLETE`).

During initial preparation, a logical conflict reports `ConflictError` directly. When checking a saved review, forward preview and apply report `FILE_CHANGED`. Inverse preview and undo report `UNDO_FILE_CHANGED`. See [a move that conflicts after review](./query-and-preview.md#mcp-request-and-response-for-a-move) for a JSON example.

The CLI uses these exit codes.

| `ExitCode` | Value | Meaning |
| - | - | - |
| `SUCCESS` | `0` | Command succeeded, including a no-op or a verified retry |
| `FAILURE` | `1` | Unexpected I/O error; `CommitError` (`WRITE_FAILED`); `TransactionCode.EDIT_INCOMPLETE`; runtime `StorageError` (`SYMLINK_UNSUPPORTED`, `DECODE_ERROR`, `IO_ERROR`, `FILE_TOO_LARGE`, `UNSUPPORTED_LINE_ENDINGS`, `STORE_ERROR`) |
| `INVALID_INPUT` | `2` | `CycloptsError`; invalid CLI flag, JSON or output-format combinations; `InputError` (`INVALID_PATH`, `INVALID_GLOB`, `INVALID_QUERY`, `INVALID_OPERATION`, including malformed `edit_id`); root/path `StorageError` (`PATH_OUTSIDE_WORKSPACE`, `PATH_RESERVED`, `INVALID_WORKSPACE` on bad root) |
| `CONFLICT` | `3` | `ConflictError` (including missing explicit `ROOT` on `query` with heading suggestions), `FILE_CHANGED`, `UNDO_FILE_CHANGED`, `EDIT_EXPIRED`, `WORKSPACE_BUSY`, or empty `-e` query match |
| `MATCH_FOUND` | `4` | `--fail-if-any` found one or more values (takes precedence over `INCOMPLETE_SCAN`) |
| `INCOMPLETE_SCAN` | `5` | The audit skipped unreadable, oversized or invalid-UTF-8 files, broken filesystem links or directory cycles |
| `INTERRUPTED` | `130` | `KeyboardInterrupt` / `SIGINT` cancellation (after verified cleanup/compensation) |

For a completed query, check `--fail-if-any` first (exit 4 for any output), then skipped audit paths (exit 5), then `-e` (exit 3 for no output).

## Composable JSON pipelines and CLI workflows

Both input flags accept a filename or `-` for stdin. Choose the form that matches the producer.

| Input | Command | Accepted data |
| - | - | - |
| One complete edit | `mdrefit prepare --from-json -` | One nonempty JSON array of operations, each with `op` and no unknown fields. |
| Targets | `mdrefit prepare <op> --from-json -` | A JSON array of path strings or one JSON string per line (NDJSON). LF and CRLF separate records. Unicode separators inside strings are data. Transfers require `--to`. |
| Plain paths | `mdrefit prepare <op> --from-lines -` | One virtual address per line. Remove only LF or CRLF and skip empty lines. Spaces in names survive. |

Only `move`, `copy`, `update` and `remove` accept target streams. Choose exactly one source of targets per subcommand (positional, JSON or lines). An empty stream raises `ConflictError(Reason.MISSING)`. A JSON array with no records (`[]`) raises `InputError(INVALID_OPERATION)`.

Select `-s 'walk_fs | files | .path'` with `-F ndjson` for JSON file paths or `-F plain` for manual copying. For a structured edit page, extract `.items[].path` with jq. See [shell pipelines](../docs/src/content/docs/guides/cli-workflows.md#compose-shell-pipelines) for Windows path separators, escaping and safe handling of producer failures. The following examples assume simple filenames without literal brackets.

```sh
# Inspect the Markdown of one section.
mdrefit query "docs/guide.md/# Guide/## First steps" | bat -l md

# Use external jq to keep the original directory structure under moved/.
fd -e md . docs \
  | jq -Rn '[inputs | {op: "move", paths: [.], destination: ("moved/" + .)}]' \
  | mdrefit prepare --from-json - --result '.trimmed' -F raw
```

**Check the producer succeeded before applying.** A failed command can leave a partial stream. Each new preparation starts from the live workspace. Earlier steps within the same request are visible. A [literal update](#matching-an-update) requires a match on every path and a move can add repairs outside the selection. Apply rechecks the saved paths and repairs. It cannot rerun an external pipeline. For a query embedded in an operation, it regenerates the text and rejects changes.

Inspect `mdrefit query EDIT_ID` without a path filter. Use `-s '.changes[].operations'` to understand each change. See [preview inspection and patch export](../docs/src/content/docs/guides/cli-workflows.md#inspect-previews-recent-edits-and-export-patches) for a file-by-file review.

For complete examples, see [building operations from queries](./query-and-preview.md#using-query-results), [moving only H2 FAQ sections](./architecture-scenarios.md#s21-move-queried-sections-into-a-new-file), [editing frontmatter in sequence](./architecture-scenarios.md#s25-create-update-and-remove-yaml-frontmatter) and [multi-path removal](./architecture-scenarios.md#s30-remove-vfs-entries-in-order).

For `EDIT_INCOMPLETE`, follow [Incomplete edits](../docs/src/content/docs/concepts/safety-and-transactions.md#incomplete-edits).

## Tool signatures and response types

The [output reference](./query-and-preview.md) shows concrete values.

### Workspace response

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

### Query arguments and page

The wire format uses strings for references and roots. Parse them once into `EditRef` or `QueryRoot`. The [object reference](./query-and-preview.md#views-and-scope) defines the records in `items` and the [metadata table](./query-and-preview.md#audit-metadata-and-mcp-pagination) defines scan counts.

```py
class QueryMetaResult(TypedDict):
    scanned: int
    excluded: list[str]
    skipped: list[str]
    total: int
    excluded_count: NotRequired[int]
    skipped_count: NotRequired[int]


class _QueryPage(TypedDict):
    items: list[object]
    truncated: bool
    next_skip: int | None
    meta: QueryMetaResult | None


class QueryResponse(_QueryPage):
    edit_id: NotRequired[str]
    mode: NotRequired[Literal["preview", "undo_preview"]]
    warnings: NotRequired[list[str]]


def query(
    root: str = "",
    select: str | None = None,
    skip: int = 0,  # >= 0
    limit: int = 100,  # 1 <= limit <= 1000
    workspace: str | None = None,
) -> QueryResponse: ...
```

`QueryResponse` carries the page fields (`items`, `truncated`, `next_skip`, `meta`). For a saved edit it also includes the full `edit_id`, `mode` (`"preview"` or `"undo_preview"`), and applicable `warnings`. Whole-edit summary fields (`stats` and `replacements`, plus `diff_stats` on `PreviewResponse`) appear on `PreviewResponse` / `ApplyResponse` envelopes rather than on `QueryResponse` or the jq edit record (which exposes `.stats` only).

### Operation types

```py
type McpEditOperation = Annotated[
    MoveOp | CopyOp | InsertOp | RemoveOp | UpdateOp | PatchOp,
    Field(discriminator="op"),
]  # MCP omits ignore overrides and contextual UpdateOp options.

# cli/operations.py
type CliEditOperation = Annotated[
    CliMoveOp | CliCopyOp | CliInsertOp | CliRemoveOp | CliUpdateOp,
    Field(discriminator="op"),
]  # CLI JSON accepts five operations.
```

### Preview arguments and response

```py
class FileChangeStatsDict(TypedDict):
    modified: int
    added: int
    deleted: int
    moved: int


class PreviewResponse(TypedDict, total=False):
    status: Literal["noop"]
    warnings: list[str]
    items: list[object]
    truncated: bool
    next_skip: int | None
    meta: QueryMetaResult | None
    edit_id: str
    mode: Literal["preview", "undo_preview"]
    stats: FileChangeStatsDict
    replacements: int | None
    diff_stats: str


def prepare_edit(
    operations: Annotated[list[McpEditOperation], Field(min_length=1)],
    select: str | None = None,
    workspace: str | None = None,
) -> PreviewResponse: ...
```

A no-op returns only `status` and `warnings`. A new review has `mode="preview"` and `meta=null` because its selection runs on an edit. MCP returns at most 100 items within the [32 KiB page budget](./query-and-preview.md#mcp-query-and-pagination). Validate the expression before saving. If evaluating the result or formatting the page fails after registration, return the full saved ID so the caller can retry with a narrower selection.

MCP shows up to five examples of repeated no-op notices and reports the full count when shortened. Keep other warnings intact. For broken-link audits, `excluded_count` or `skipped_count` appears only when the corresponding list is shortened to five examples. Narrow the root or run the CLI audit for details. These counts are independent of `next_skip`. Group repeated argument failures by cause and identify affected fields without echoing the submitted payload.

### Apply and undo arguments and response

```py
class ApplyResponse(TypedDict):
    """Compact execution response for apply_edit and undo_edit (no diffs or file lists)."""

    edit_id: str
    status: Literal["applied", "verified", "undone", "noop"]
    stats: FileChangeStatsDict
    replacements: int | None
    warnings: list[str]


def apply_edit(edit_id: str, workspace: str | None = None) -> ApplyResponse: ...


def undo_edit(edit_id: str, workspace: str | None = None) -> ApplyResponse: ...
```

## Internal adapter architecture

The [adapter layer](./module-layout.md#adapter-layer) supplies the CLI workspace argument or `McpWorkspace` inputs, parses requests and formats public results. Keep persistence, engine and storage behind the backend. A root determines which resources to open.

| Request | Route |
| - | - |
| Live `query` | Open the read-only workspace. Run the query without history or locks. |
| New edit | Validate the request and call `Backend.prepare` once. Return `status="noop"` if no net changes remain. Otherwise render the staged result. |
| Edit-root `query` | `Backend.query` resolves one reference under lock and passes the verified root to the same query engine. |
| Apply, undo, status or GC | Use the backend's [transaction store and lock rules](./architecture-contracts.md#orchestration-stores-and-preview). |

Reuse the [architecture diagram](./architecture.md#layered-architecture) and the [S01 call sequence](./architecture-scenarios.md#s01-move-one-section-to-another-document) for the layer boundaries and order of calls.

### CLI implementation notes

#### Parsing and validation

- [Cyclopts](https://cyclopts.readthedocs.io/en/stable/app_calling.html) returns command results to `main(argv, *, deps=None) -> ExitCode`. Use `result_action="return_value"`, `exit_on_error=False`, `print_error=False` and `suppress_keyboard_interrupt=False` so the entry point handles errors and interrupts once.
- [Global options](https://cyclopts.readthedocs.io/en/stable/meta_app.html) bind on `@app.meta.default`. Keep `-W PATH` valid after subcommands. A per-invocation `CliContext` in a `ContextVar` isolates streams, formatting, workspace, stdin tracking, and factories.
- Follow [Cyclopts command chaining](https://cyclopts.readthedocs.io/en/stable/command_chaining.html) for the delimiter. Collect [subcommand](https://cyclopts.readthedocs.io/en/stable/commands.html) results at the meta-command. Resolve shared options once, check stdin ownership across steps and validate each [discriminated operation](https://docs.pydantic.dev/latest/concepts/unions/). Expand path lists into ordered single-path steps in [operations.py](../src/mdrefit/operations.py) before calling the backend once. Because `+` splits steps before option parsing, pass a literal `+` value via `--content=+`, `--new=+`, `--content-file`, `--new-file`, `--from-json` or MCP.
- Accept positions like `-1` and query roots like `-1/docs` without interpreting them as switches. Unknown options such as `--bogus` still exit with `2`. Group commands under [Inspect, Edit, Transactions and Server](https://cyclopts.readthedocs.io/en/stable/groups.html). Share `MdrefitError.to_json()` and use `ExitCode.from_error` in the CLI.

#### Rendering

| Output | Implementation |
| - | - |
| Pipes | Write UTF-8 bytes to `sys.stdout.buffer`. If color is forced, render to a buffer first. |
| Patch and raw output | Write UTF-8 bytes without highlighting, wrapping or an added newline. |
| Directory listings and columns | Print paths with a trailing slash for directories. Use [Table](https://rich.readthedocs.io/en/latest/tables.html) for flat records. |
| Structured output | Use [JSONHighlighter](https://rich.readthedocs.io/en/latest/highlighting.html) for colored JSON and NDJSON. Use `RegexHighlighter` for edit summaries. |
| Diagnostics | Disable markup, highlighting and emoji on stderr. Keep JSON errors and patch output uncolored. |

Share a [Console](https://rich.readthedocs.io/en/latest/console.html) factory and cached [theme](https://rich.readthedocs.io/en/latest/style.html#themes) (`_cli_theme()`). Use standard colors 1-6, bold, dim and italic. Avoid bright slots and background padding.

#### Startup and checks

- Defer heavy CLI imports with [`__lazy_modules__`](https://peps.python.org/pep-0810/). Import `mdrefit.mcp` lazily inside `_default_serve_mcp` in `cli/context.py`. Use `create_server()` for each server instance, including schema generation. Cache the console theme in `cli/context.py` and the summary highlighter in `cli/rendering.py`.
- Run `just docs` to refresh references and `just docs --check` to detect drift. [The generator](../scripts/generate_docs.py) uses [Cyclopts help](https://cyclopts.readthedocs.io/en/stable/api.html) for both CLI references and the FastMCP tool list for the MCP reference. Shared step options appear once with their applicable operations. For example, `prepare --from-json` reads operations and `prepare move --from-json` reads paths, so the two entries stay separate.
- [jq.yaml](./jq.yaml) defines the lookup data for the [skill reference](../src/mdrefit/skills/mdrefit/references/jq.md) and the marked blocks on the [query fields page](../docs/src/content/docs/reference/query-fields.md). [Catalogue tests](../tests/test_query_catalogue.py) check coverage and evaluate examples against the adapter.
- The generator reads both catalogues with ruamel.yaml. [Workflow tags](./examples.yaml) route compact recipes to the [skill](../src/mdrefit/skills/mdrefit/references/workflows.md) and worked examples to the [README](../README.md), [home page](../docs/src/content/docs/index.md), [CLI workflows](../docs/src/content/docs/guides/cli-workflows.md), [querying with jq](../docs/src/content/docs/guides/querying-with-jq.md) and [advanced workflows](../docs/src/content/docs/guides/advanced-workflows.md). The [marked sections](../CONTRIBUTING.md#checks-before-opening-a-pr) follow catalogue order. CLI tests replay each workflow on a fresh Project Atlas copy.
- Inject `CliDependencies` into `main` for [integration tests](../tests/cli/integration/). Use [end-to-end workflows](../tests/cli/e2e/test_workflows.py) and [query examples](../tests/cli/e2e/test_query_examples.py) for real workspaces.

### MCP implementation notes

- **Server factory.** `create_server(deps: McpDependencies | None = None) -> FastMCP` lets [MCP tests](../tests/mcp/) use `Client(mcp)` with a real or fake backend.
- **Scoped workspace state.** `WorkspaceState` implements [MCP workspace resolution](#mcp-workspace-tool-and-per-call-override).
- **Thread offloading.** Parse the query root and collect request metadata on the event loop. In one worker thread, validate the query and compile jq before resolving the workspace, then run synchronous query or backend calls. Invalid filters fail without workspace discovery.
- **Schema budget.** Keep `dereference_schemas=False` so `McpEditOperation` shares `$defs` and `$ref`. Minimize parameters and union branches, keep docstrings to one or two lines, shorten `Field` descriptions and default to compact responses. Tests under `tests/mcp/` cap serialized `tools/list` size.
- **Client support.** Target the latest Claude CLI/App, Pi CLI, Codex CLI/App, Grok CLI and Antigravity (AGY) CLI/App. Clients must support these schema references and modern MCP features.

## Library and standard references

The [implementation notes](#cli-implementation-notes) link to the specific parsing, rendering and validation APIs. For broader context, see [Cyclopts](https://cyclopts.readthedocs.io/en/stable/) and its [lazy loading guide](https://cyclopts.readthedocs.io/en/stable/lazy_loading.html), [Rich](https://rich.readthedocs.io/en/latest/) and [FastMCP](https://gofastmcp.com/).
