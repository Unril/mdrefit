# CLI and MCP design

Resolve `.` and `./` consistently across operations, including destinations and patch targets. Each endpoint must still have a valid kind. CLI and MCP accept `guide.md#setup-1` for an existing section after checking literal names. Resolve each step against its current draft. Use a full heading path to create a section. `before` accepts a sibling segment such as `## Setup[2]` or a full fragment address that resolves to a sibling. See the [generated CLI reference](../docs/src/content/docs/reference/cli.md) and [MCP reference](../docs/src/content/docs/reference/mcp-tools.md).

**Prepare once, inspect as often as needed.** CLI and MCP share one history per workspace. Keep the full ID for retries. See [query, jq and output formats](./query-and-preview.md), [tool signatures](#tool-signatures-and-response-types) and [exit codes](#error-formatting-and-exit-codes).

## CLI vs. MCP surface overview

| Task | CLI | MCP |
| - | - | - |
| Choose a workspace | `-W PATH` before the command | Per-call `workspace` argument |
| Inspect a path or edit | `query [ROOT] [-s EXPR]` | `query(root, select, skip, limit, workspace)` |
| Plan an edit | `prepare STEP [+ STEP ...] [--result EXPR]` or `prepare --from-json FILE` | `prepare_edit(operations, select, workspace)` |
| Publish or verify | `apply EDIT_ID` | `apply_edit(edit_id, workspace)` |
| Undo | `undo EDIT_ID` | `undo_edit(edit_id, workspace)` |
| Audit links | `query ROOT -s '.audit.broken[]' --fail-if-any` | `query(root=..., select=".audit.broken[]")` |
| Inspect history, collect edits or start the server | `status`, `gc`, `mcp` | CLI only |

Both adapters share the semantics of `move`, `copy`, `insert`, `remove` and `update`. Keep MCP schemas and responses compact to conserve model context. The CLI adds [bulk input](#composable-json-pipelines-and-cli-workflows), ignore overrides, contextual matching and patch export. MCP adds `patch` inside `prepare_edit`.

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
- `--color auto|always|never` controls ANSI styling independently of layout. `auto` disables color on pipes and when [`NO_COLOR`](https://no-color.org/) is nonempty. `always` overrides both checks. `never` disables styling everywhere. Terminal text can highlight Markdown source, selected code and existing tree guides and captions. Keep these previews separate from exact string writes. Raw, patch and JSON errors always stay uncolored.

**CLI output.** All six data commands honor an explicit supported `-F` or `--format`. Default to `text` for terminal stdout and `ndjson` for captured or redirected stdout, regardless of stdin. See the [output reference](../docs/src/content/docs/reference/output-formats.md) for supported combinations and result shapes.

### MCP `workspace` tool and per-call override

Every MCP read and edit tool accepts an optional `workspace: str | None = None` (absolute directory or `~`-expanded). For sessions without an associated workspace, `mdrefit mcp --workspace-tool` adds a fifth tool, `workspace`. It inspects, sets or resets an override in FastMCP's `lifespan_context`. Use `antigravity.google/conversation_id` from request `_meta` as the key when present. Requests without that ID share the `"default"` override in the same server process. On shared servers, pass an explicit workspace on each call.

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
- The [jq catalogue](../docs-source/jq/) defines types, fields, loading rules and functions with examples. The [query guide](./query-and-preview.md#query-record-reference) explains how the records interact.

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

Apply the [CLI separator rules](./query-and-preview.md#views-and-scope) to positional paths, `--from-lines`, `--to`, `--from` and the direct `--old` and `--new` paths for `file_link`. Normalize `--before` backslashes only when the value is not heading-prefixed (such as `## C:\notes.md#tip`) and the normalized result parses as a document fragment anchor; keep sibling names, jq expressions, text and JSON inputs intact.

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
- A directory destination derives `<slug>.md` for an extracted section. A file destination without `--before` preserves levels and gaps for any number of sources, whether the file exists or is new. An appended H3 naturally nests under a preceding H2. Inspect the result with `query EDIT_ID/file.md -s 'traverse | .path'`.
- A heading destination requires a direct child and `--before` requires a sibling of the named section. When needed, shift only the incoming subtree by the smallest uniform amount that satisfies the placement. Reject impossible placement or levels outside H1-H6. Use an explicit heading update to change an existing heading. See [transfer rules](./architecture-contracts.md#move-endpoints).

#### Insertions, generated content, and link repair

- **Insertion.** Supply a section, a complete document at a vacant Markdown path, the raw YAML/TOML frontmatter interior or a closing block of [reference definitions](./query-and-preview.md#reference-definitions). When adding a section and definitions together, insert the section first and the definitions at `@references` in a separate step.
- **Generated content.** For `insert.content` or `update.new`, pass a string or `{"root":"guide.md","select":"toc(3)"}`. For `copy`, provide `select` to generate Markdown from each source in order. Without `select`, copy transfers the original node. The source supplies the query root. The destination supplies the origin for links in [generated lists](./query-and-preview.md#generate-a-contents-list). Generated content needs at least one result. Emit `""` to produce empty text intentionally.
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

For `move`, `copy` and `insert`, `--before` names a sibling by segment or document fragment. See [choosing an operation](#choosing-an-operation) for transfer destinations, donor metadata and link repair.

**Only one input may read stdin across the whole command chain.** An explicit `-` reserves the stream for that argument. For example, `update --from-lines -` needs an explicit replacement from `--new` or a separate file. A later step that tries to read stdin again, even implicitly, fails with `ExitCode.INVALID_INPUT` (`2`) before preparation.

**Review the result.** Use `--result '.trimmed'` for excerpts or `--result '.changes[].path'` for paths. Within a step, `-s` selects generated input. The [format](./query-and-preview.md#query-output-formats) applies to the preparation as a whole. Unfiltered NDJSON includes the full review or no-op object. For selected text and NDJSON, send the ID and warnings to stderr even when the selection is empty. A no-op with a selection has only warnings.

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

In text mode, print one line with the outcome, full ID, affected file count and applicable replacements. Send warnings to stderr. Text shows up to five unresolved references and counts any others. JSON and NDJSON return one result object including all warnings. To see the next change without writing, run `mdrefit query EDIT_ID -s '.diff' -F raw`. For a committed edit the diff shows the reversal, while a path suffix still shows the applied content. See the [lifecycle matrix](./architecture-contracts.md#store-lifecycle-edge-case-matrix) for replay checks and failures.

```sh
mdrefit apply abc12345
mdrefit query abc12345 -s '.diff' -F raw
mdrefit undo abc12345
mdrefit undo abc12345
mdrefit apply abc12345
```

The second undo returns `noop`. The last apply rechecks the original review and reapplies it under the same ID. Undoing a pending edit marks it undone without touching workspace files. Applying an already committed edit verifies the result without rewriting it.

### MCP `apply_edit` and `undo_edit` tools

Call either tool with `edit_id` and an optional workspace. Both accept the same [references](#edit-references) as an edit-root query. Set `idempotent_hint=False` because a new edit or GC can change which edit a short reference selects. Retry with the full ID. See [structured previews](./query-and-preview.md#structured-preview).

## Maintenance and server commands (CLI-only)

`status` and `gc` use the selected workspace unless you pass `--all`. For flags, output and retention, see the [generated CLI reference](../docs/src/content/docs/reference/cli.md#mdrefit-status) and [current cleanup rules](../docs/src/content/docs/concepts/safety-and-transactions.md#manage-saved-edits).

### Status output

`mdrefit status [-n N] [--all] [-F FORMAT]` lists retained edits in creation order, newest first. `Backend.list_records` breaks ties by descending `rowid`. Use `-n 0` for all entries. Negative limits exit with `2`.

| Field | Text or table | NDJSON or JSON |
| - | - | - |
| Default limit | 5 | All |
| Position | `ref` such as `-1`, omitted with `--all` | `ref` such as `"-1"`, `null` with `--all` |
| Identity | `edit_id`, plus `workspace_root` with `--all` | `edit_id` and `workspace_root` |
| State | `status` | `status`, `busy` and `incomplete` |
| Time | `updated_at` in UTC (`YYYY-MM-DD HH:MM:SSZ`) | `created_at` and `updated_at` in ISO 8601 |
| Line totals | `changes` such as `+16 -16` | `diff_stats` such as `"+16 -16"` |
| Diagnostics | `uncertain_paths` if any displayed row has paths | `uncertain_paths` on every row |

Include flagged entries even beyond the limit. Keep their true positions. If the table omits entries, write `Showing X of Y transaction(s). Use -n 0 to show all.` to stderr. NDJSON returns one row per line. JSON returns an array.

JSON always reports the stored lifecycle in `status` (`pending`, `committed` or `undone`). Ordinary rows have both flags false and show the lifecycle in the table. For a flagged row, keep `busy=true` and [probe the lock without waiting](./architecture-contracts.md#sqlite-storage). A held lock gives `incomplete=false` and the table label `busy`. A free lock gives `incomplete=true` and the table label `incomplete`. See [S15](./architecture-scenarios.md#s15-publication-fails-after-a-receiver-write).

### Garbage collection

`mdrefit gc [--all] [--older-than DURATION] [-F FORMAT]` removes eligible history and compacts SQLite via `Backend.sweep_expired(..., compact=True)`. It never changes workspace files.

- Default to one day since the last state change. Accept whole seconds, minutes, hours or days (`30s`, `30m`, `12h`, `1d`). Reject negative durations with `InputError(INVALID_OPERATION)`.
- `--older-than 0s` clears even recent eligible entries, including incomplete diagnostics. Skip flagged records when their workspace lock is held elsewhere.
- Text prints `Removed N transaction(s).` and both JSON formats return `{"removed": N}`.

Registering an edit can trigger [automatic collection](./architecture-contracts.md#history-retention-and-garbage-collection) across workspaces. Both adapters warn if it removes recent edits.

### MCP server

`mdrefit mcp` starts the FastMCP stdio server via `mcp.run(show_banner=False)`. An explicit `-W` sets the [server startup default](#workspace-resolution).

#### Agent skill

Ship one [portable skill](../src/mdrefit/skills/mdrefit/SKILL.md) for CLI and MCP users. By default the server omits the skill provider and resource pointers. `mdrefit mcp --skill` publishes the packaged files as read-only resources independently of `--workspace-tool`. Restart the server to load changes. A client with the Skills extension can discover the skill by name or URI. The host decides whether to activate it. A resource client can read any file directly, including the jq reference without loading the entry first.

| Resource | When to read it |
| - | - |
| `skill://mdrefit/SKILL.md` | Run routine queries, audits and edits with the CLI or MCP tools. |
| `skill://mdrefit/references/mdrefit-jq.md` | Traverse nodes, select fields and inspect edit reviews. |
| `skill://mdrefit/references/frontmatter.md` | Select documents by parsed YAML or TOML metadata. |
| `skill://mdrefit/references/links.md` | Resolve assets, audit links or retarget closing definitions. |
| `skill://mdrefit/references/editing.md` | Choose scopes and destinations, compose steps or recover from conflicts. |
| `skill://mdrefit/references/generation.md` | Generate Markdown, relative links and tables of contents. |
| `skill://mdrefit/references/mdrefit-cli.md` | Resolve CLI input, selection, output and exit status questions. |

Load only the packaged folder with [FastMCP's `Skill.from_package` and `SkillCatalogProvider`](https://gofastmcp.com/docs/servers/skills). Discovery and reads require no workspace or history. Keep short examples and resource pointers in the server instructions. Clients that only expose tools can use the standalone folder.

Keep the [tool schemas](#cli-vs-mcp-surface-overview) independent of the skill. Show how to query frontmatter across a directory and traverse outgoing links from a directory or document. Explain why `broken_fragment` still identifies an existing local target. With `--skill`, point clients directly to the [links reference](../src/mdrefit/skills/mdrefit/references/links.md) for asset selectors.

## Error formatting and exit codes

Query syntax positions refer to the supplied jq expression. File decoding failures identify the file and count byte offsets from the start of the original bytes, including any BOM. Occupied paths identify the blocking entry, including intermediate names needed to reverse a move.

The CLI and MCP share operation validation. An invalid combination of options, such as a heading update on a frontmatter block, raises `INVALID_OPERATION` (CLI exit 2). A valid request that conflicts with the current document or workspace raises `ConflictError` (CLI exit 3).

MCP tool errors and CLI `--error-format json` share the diagnostic fields below. The CLI writes one JSON object to stderr, including when another global option fails to parse. If storage emitted warnings during the failed command, the CLI includes them in an optional `warnings` array of strings. These are separate from a commit error's `cleanup_warnings`. On success, storage warnings remain visible on stderr. Ctrl+C exits with code 130 and prints a text diagnostic even in JSON error mode.

- `error`: `"InputError"`, `"ConflictError"`, `"StorageError"`, `"TransactionError"`, or `"CommitError"`.
- `code`: `InputErrorCode`, `Reason` (`"missing"`, `"ambiguous"`, `"occupied"`, `"modified"`, `"constraint"`), `StorageErrorCode`, or `TransactionCode` (`CommitError` always sets `code` to `TransactionCode.WRITE_FAILED`; `ConflictError` sets both `code` and `reason` to `Reason.value`).
- `message`: human-readable description.
- Optional fields: `reason` (`Reason`, always present on `ConflictError` and optionally on `TransactionError`), `path` and `cleanup_warnings` (on `CommitError`), and `uncertain_paths` (on `EDIT_INCOMPLETE`).

During initial preparation, a logical conflict reports `ConflictError` directly. When checking a saved review, forward preview and apply report `FILE_CHANGED`. Inverse preview and undo report `UNDO_FILE_CHANGED`. See [preview conflict handling](./query-and-preview.md#structured-preview).

See the [CLI exit codes and query precedence](../docs/src/content/docs/reference/cli.md#exit-codes) for shell scripts. [`ExitCode.from_error`](../src/mdrefit/cli/context.py) maps backend errors by code. In particular, `PATH_OUTSIDE_WORKSPACE`, `PATH_RESERVED` and `INVALID_WORKSPACE` count as invalid input. Other storage errors count as failures. [`cmd_query`](../src/mdrefit/cli/commands.py) chooses the status of a completed query after emitting the result page.

## Composable JSON pipelines and CLI workflows

Both input flags accept a filename or `-` for stdin. Choose the form that matches the producer.

| Input | Command | Accepted data |
| - | - | - |
| One complete edit | `mdrefit prepare --from-json -` | One nonempty JSON array of operations, each with `op` and no unknown fields. |
| Targets | `mdrefit prepare <op> --from-json -` | A JSON array of path strings or one JSON string per line (NDJSON). LF and CRLF separate records. Unicode separators inside strings are data. Transfers require `--to`. |
| Plain paths | `mdrefit prepare <op> --from-lines -` | One virtual address per line. Remove only LF or CRLF and skip empty lines. Spaces in names survive. |

Only `move`, `copy`, `update` and `remove` accept target streams. Choose exactly one source of targets per subcommand (positional, JSON or lines). Both an empty stream and a JSON array with no records (`[]`) raise `ConflictError(Reason.MISSING)`.

With `-s 'traverse_fs | files | .path'`, a terminal shows one path per line. A pipe carries JSON strings by default. Use `-F text` with `--from-lines -` for plain paths. For a structured edit page, extract `.items[].path` with jq. See [shell pipelines](../docs/src/content/docs/guides/cli-workflows.md#compose-shell-pipelines) for Windows path separators, escaping and safe handling of producer failures. The following examples assume simple filenames without literal brackets.

```sh
# Inspect the Markdown of one section.
mdrefit query "docs/guide.md/# Guide/## First steps" -F raw | bat -l md

# Use external jq to keep the original directory structure under moved/.
fd -e md . docs \
  | jq -Rn '[inputs | {op: "move", paths: [.], destination: ("moved/" + .)}]' \
  | mdrefit prepare --from-json - --result '.trimmed' -F raw
```

**Check the producer succeeded before applying.** A failed command can leave a partial stream. Each new preparation starts from the live workspace. Earlier steps within the same request are visible. A [literal update](#matching-an-update) requires a match on every path and a move can add repairs outside the selection. Apply rechecks the saved paths and repairs. It cannot rerun an external pipeline. For a query embedded in an operation, it regenerates the text and rejects changes.

Inspect `mdrefit query EDIT_ID` without a path filter. Use `-s '.changes[].operations'` to understand each change. See [preview inspection and patch export](../docs/src/content/docs/guides/cli-workflows.md#inspect-previews-recent-edits-and-export-patches) for a file-by-file review.

See [building operations from queries](./query-and-preview.md#using-query-results-as-edit-input), [moving only H2 FAQ sections](./architecture-scenarios.md#s21-move-queried-sections-into-a-new-file), [editing frontmatter in sequence](./architecture-scenarios.md#s25-create-update-and-remove-yaml-frontmatter) and [multi-path removal](./architecture-scenarios.md#s30-remove-vfs-entries-in-order).

For `EDIT_INCOMPLETE`, follow [Incomplete edits](../docs/src/content/docs/concepts/safety-and-transactions.md#incomplete-edits).

## Tool signatures and response types

The [MCP tool reference](../docs/src/content/docs/reference/mcp-tools.md) lists the inputs and results for the default tools. See [server registration](../src/mdrefit/mcp/server.py) for signatures, [response types](../src/mdrefit/mcp/responses.py) for the wire format and [query examples](./query-and-preview.md) for concrete values.

### Workspace response

The optional [workspace tool](#mcp-workspace-tool-and-per-call-override) reports the active path, its source, override status, scope and any resolution error.

### Query arguments and page

Parse wire strings once into `EditRef` or `QueryRoot`. The [object reference](./query-and-preview.md#views-and-scope) defines the records in `items`. See [pagination](./query-and-preview.md#mcp-query-and-pagination) and [audit metadata](./query-and-preview.md#audit-metadata-and-mcp-pagination) for limits and scan counts.

`QueryResponse` carries the page fields (`items`, `truncated`, `next_skip`, `meta`). For a saved edit it also includes the full `edit_id`, `mode` (`"preview"` or `"undo_preview"`), and applicable `warnings`. Whole-edit summary fields (`stats` and `replacements`, plus `diff_stats` on `PreviewResponse`) appear on `PreviewResponse` / `ApplyResponse` envelopes rather than on `QueryResponse` or the jq edit record (which exposes `.stats` only).

### Operation types

CLI and MCP validate each operation and nested content query into a frozen model. For move, copy, remove and update, the JSON `paths` array becomes a nonempty tuple of strings in Python. Expansion preserves order and duplicates. The CLI can still collect operations in a list before expanding the batch.

Both adapters extend the [shared operations](../src/mdrefit/operations.py). [MCP](../src/mdrefit/mcp/operations.py) adds `patch`. [CLI JSON](../src/mdrefit/cli/operations.py) adds ignore overrides and contextual update options.

### Preview arguments and response

A no-op returns only `status` and `warnings`. A new review has `mode="preview"` and `meta=null` because its selection runs on an edit. MCP returns at most 100 items within the [32 KiB page budget](./query-and-preview.md#mcp-query-and-pagination). Validate the expression before saving. If evaluating the result or formatting the page fails after registration, return the full saved ID so the caller can retry with a narrower selection.

MCP shows up to five examples of repeated no-op notices and reports the full count when shortened. Keep other warnings intact. For broken-link audits, `excluded_count` or `skipped_count` appears only when the corresponding list is shortened to five examples. Narrow the root or run the CLI audit for details. These counts are independent of `next_skip`. Group repeated argument failures by cause and identify affected fields without echoing the submitted payload.

### Apply and undo arguments and response

Both tools return the [execution result](../docs/src/content/docs/reference/mcp-tools.md#results-and-errors) without diffs or file lists. Query the full ID to [review the next transition](../docs/src/content/docs/concepts/safety-and-transactions.md#what-apply-and-undo-do).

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

- Let [Cyclopts](https://cyclopts.readthedocs.io/en/stable/app_calling.html) return command results to the entry point. Handle errors and interrupts once and return the documented exit code.
- Accept [global options](https://cyclopts.readthedocs.io/en/stable/meta_app.html) such as `-W PATH` either before the command or after a subcommand's positional arguments (not between a subcommand and its positional arguments). Isolate streams, formatting, workspace, stdin ownership and dependencies per invocation.
- Follow [Cyclopts command chaining](https://cyclopts.readthedocs.io/en/stable/command_chaining.html) for the delimiter. Collect [subcommand](https://cyclopts.readthedocs.io/en/stable/commands.html) results at the meta-command. Resolve shared options once, check stdin ownership across steps and validate each [discriminated operation](https://docs.pydantic.dev/latest/concepts/unions/). Expand path lists into ordered single-path steps in [operations.py](../src/mdrefit/operations.py) before calling the backend once. Because `+` splits steps before option parsing, pass a literal `+` value via `--content=+`, `--new=+`, `--content-file`, `--new-file`, `--from-json` or MCP.
- Accept positions like `-1` and query roots like `-1/docs` without interpreting them as switches. Unknown options such as `--bogus` still exit with `2`. Group commands under [Inspect, Edit, Transactions and Server](https://cyclopts.readthedocs.io/en/stable/groups.html). Share `MdrefitError.to_json()` and use `ExitCode.from_error` in the CLI.

#### Rendering

| Output | Implementation |
| - | - |
| Pipes | Emit UTF-8 bytes even when color is forced. |
| Patch and raw output | Write UTF-8 bytes without highlighting, wrapping or an added newline. |
| Directory listings and columns | Print paths with a trailing slash for directories. Align columns in [tables](https://rich.readthedocs.io/en/latest/tables.html) for flat records. |
| Structured output | [Highlight](https://rich.readthedocs.io/en/latest/highlighting.html) JSON, NDJSON and edit summaries when color is enabled. |
| Diagnostics | Disable markup, highlighting and emoji on stderr. Keep JSON errors and patch output uncolored. |

Terminal highlighting may normalize tabs, control characters and line endings. Let the highlighter render its preview directly. Preserve bare source exactly in plain output. For selected text append LF only if missing. Preserve pipe, raw and patch contracts.

Style direct `SourceString` table cells by language. Keep ordinary strings literal. Distinguish history statuses, IDs and timestamps and dim tree guides. In every format, `tree` and `tree(n)` use canonical section segments with heading levels, escaped titles and occurrence indexes.

Share a [console](https://rich.readthedocs.io/en/latest/console.html) [theme](https://rich.readthedocs.io/en/latest/style.html#themes). Use standard colors 1-6, bold, dim and italic. Avoid bright slots and background padding.

Use one adaptive formatter for terminal JSON and generic text values. Measure plain strings with `len` against the injected terminal width (fallback 100), accounting for indentation and punctuation. Expand containers that exceed the available space with two-space indentation. Keep long strings intact. Redirected JSON uses one compact document. NDJSON always writes one compact line per value. Preserve dedicated text renderers and existing envelopes.

Raw accepts exactly one complete primitive. Write strings literally, null as zero bytes with success, and booleans and finite numbers as JSON without adding an LF. Reject containers, empty or multiple results and truncated pages before output.

Use original keys as bold table headers with light column separators and a header rule. Use ASCII separators on limited terminals. Omit outer borders and body rules. Right-align a column if it has at least one number and all present non-null values are numbers, excluding booleans. Style numbers, print lowercase booleans and dim explicit nulls. Leave absent cells blank, preserve literal strings and highlight nested inline JSON.

#### Startup and checks

- Defer heavy CLI imports with [lazy loading](https://peps.python.org/pep-0810/). Load MCP only for server work or schema generation. Use a fresh server instance for each, with the same tool registration rules.
- Run `just docs` to refresh references and `just docs --check` to detect drift. [The generator](../scripts/docs/generate.py) uses [Cyclopts help](https://cyclopts.readthedocs.io/en/stable/api.html) for the [CLI reference](../docs/src/content/docs/reference/cli.md). Command summaries supply the index in page order. Each step lists its own flags. Global and preview options stay with their parent. For example, `prepare --from-json` reads operations and `prepare move --from-json` reads paths.
- [MCP reference](../docs/src/content/docs/reference/mcp-tools.md) blocks use typed tools from the default server. Keep tool parameters and shared schema definitions generated. Edit examples, setup advice and result explanations in the source template.
- [Field definitions](../docs-source/jq/types.yaml), [helpers](../docs-source/jq/functions.yaml) and [common queries](../docs-source/jq/queries.yaml) feed the [public reference](../docs/src/content/docs/reference/query-fields.md), offline `mdrefit help jq` and skill. A field without `kinds` applies to its whole record type. Set `root` to override the sample path. The first selector illustrates each field or helper. [CLI tests](../tests/cli/e2e/test_documented_queries.py) compare every selector’s terminal output with color disabled and a width of 10,000 columns, including the queries against the sample document and its prepared move. A query’s `group` starts a section on the site and `reference` selects its skill page.
- Place [workflows](../docs-source/cli-examples.yaml) by ID in [source templates](../docs-source/) using one placeholder per line. Reuse an ID across pages. [Contributor guidance](../CONTRIBUTING.md#checks-before-opening-a-pr) explains how to add examples.
- Edit the [jq](../docs-source/skill/mdrefit-jq.md), [frontmatter](../docs-source/skill/frontmatter.md), [links](../docs-source/skill/links.md) and [generation](../docs-source/skill/generation.md) templates for task-specific guidance. Generated skill pages omit template markers and sample results. Edit the skill entry, CLI and [editing guide](../src/mdrefit/skills/mdrefit/references/editing.md) directly.
- Generation reads reviewed stdout and stderr from YAML. The CLI end-to-end suite runs each workflow on a fresh Project Atlas copy with separate history and terminal color disabled. It checks full streams even for excerpts, along with exit codes, files and edit states. `{edit_id}` represents the exact saved ID. A standalone `␠` in a diff records a one-space context line without leaving trailing whitespace in YAML.
- Keep the entry point testable with controlled dependencies for [integration tests](../tests/cli/integration/). Use [end-to-end workflows](../tests/cli/e2e/test_workflows.py) and [query examples](../tests/cli/e2e/test_query_examples.py) for real workspaces.

### MCP implementation notes

- **Server isolation.** Each server has its own dependencies. [MCP tests](../tests/mcp/) exercise the server through an in-process client with a real or fake backend.
- **Scoped workspace state.** Keep [MCP workspace resolution](#mcp-workspace-tool-and-per-call-override) scoped to the server.
- **Request execution.** Parse the query root and collect request metadata first. Validate the query and compile jq before workspace discovery so invalid filters require no workspace access. Keep blocking validation and synchronous query and backend work off the event loop. Isolate each worker's request context.
- **Schema budget.** Share operation schemas through `$defs` and `$ref`. Keep parameters, union branches and descriptions concise and responses compact by default. [MCP tests](../tests/mcp/) enforce the serialized `tools/list` size limits.
- **Client support.** Target the latest Claude CLI/App, Pi CLI, Codex CLI/App, Grok CLI and Antigravity (AGY) CLI/App. Clients must support these schema references and modern MCP features.

## Library and standard references

The [implementation notes](#cli-implementation-notes) link to the specific parsing, rendering and validation APIs. For broader context, see [Cyclopts](https://cyclopts.readthedocs.io/en/stable/) and its [lazy loading guide](https://cyclopts.readthedocs.io/en/stable/lazy_loading.html), [Rich](https://rich.readthedocs.io/en/latest/) and [FastMCP](https://gofastmcp.com/).
