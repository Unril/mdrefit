# CLI and MCP design

This is the target interface. For commands that run today, use the [generated CLI reference](./cli-reference.md) and [MCP reference](../docs/src/content/docs/reference/mcp-tools.md). The [migration table](#transaction-persistence) identifies the breaking changes.

**Prepare once, inspect as often as needed.** CLI and MCP share one history per workspace. Keep the full ID for retries. See [query fields and example output](./query-and-preview.md), [tool signatures](#tool-signatures-and-response-types) and [exit codes](#error-formatting-and-exit-codes).

## CLI vs. MCP surface overview

| Task | CLI | MCP |
| - | - | - |
| Choose a workspace | `-W PATH` | `workspace` or a per-call override |
| Inspect live content or a saved edit | `query [ROOT]` | `query(root, view, select, max_depth, heading_depth, skip, limit, workspace)` |
| Plan a new edit | `prepare STEP [+ STEP ...]` or `prepare --from-json FILE` | `prepare_edit(operations, view, workspace)` |
| Publish or verify | `apply EDIT_ID` | `apply_edit(edit_id, workspace)` |
| Reverse an edit | `undo EDIT_ID` | `undo_edit(edit_id, workspace)` |
| Audit links | `check-links [ROOT]` for exit codes 4 and 5 | `query(view="broken_links")` |
| Manage history or serve MCP | `status`, `gc`, `mcp` | CLI only |

Both adapters support `move`, `copy`, `insert`, `remove` and `update`. The CLI adds [bulk input](#composable-json-pipelines-and-cli-workflows), ignore overrides, contextual matching and patch export. MCP adds `patch` inside `prepare_edit`, keeping the tool count at five.

## Design principles

- **Choose targets once.** Use `query` to find targets and pass explicit paths to `prepare_edit`. On apply, mdrefit rechecks those paths without rerunning a search that could pick up new files. Defining search options once [keeps MCP schemas small](#mcp-implementation-notes) and leaves more model context for the text being edited.
- **One review for all changes.** Earlier steps change the private workspace seen by later steps. A failed step leaves no partial edit. An ID always names the same review. To revise one, edit the original command or array and prepare again.
- **One set of views.** Preparation defaults to `files` and query to `outline`. Supplying the same [view](./query-and-preview.md#views-and-scope) at preparation and on the new ID gives the same records if the workspace is unchanged. Only query adds path selection, jq and paging controls.
- **One publication boundary.** Only apply and undo publish changes. Filtering, paging and formatting cannot change the contents of the saved edit.

A coding agent can work with a virtual path much like a regular file. Read it with `query(view="raw")`, then use `update` for a literal edit or `patch` for contextual hunks. CLI users can supply replacement text directly and export a review with `-F patch` without writing V4A. To [split a page](./architecture-scenarios.md#s02-split-mutually-linked-sections), inspect backlinks, pass the section paths to `move` and review the link repairs. The agent can move the original prose without generating it again.

### Inspect and rename a directory

Suppose `docs/guides` is vacant. Inspect the source, preview a rename, audit the resulting workspace and check the complete diff before deciding to apply. Replace the sample ID with the one from your preview.

```sh
mdrefit query docs/tutorials
mdrefit prepare move docs/tutorials docs/guides --view trimmed
mdrefit query abc12345 --view broken-links
mdrefit query abc12345 --view diff
mdrefit apply abc12345
```

An existing directory receives `tutorials` under its basename. An existing Markdown document receives the directory's eligible direct Markdown files as a merge. Check the destination and warnings. Even a case-only rename updates incoming links and rebases outgoing relative links by default.

## Transaction persistence

CLI and MCP share history and accept the same [edit references](#edit-references). Run `mdrefit status` in the same workspace to find an edit an agent prepared. Save its full ID for retries. See [current behavior](../docs/src/content/docs/concepts/safety-and-transactions.md#current-behavior) before running a command.

| Question | Today | Target |
| - | - | - |
| How do I prepare edits? | One operation or group. MCP uses `operation`. | Chain steps with `+`. MCP `operations` and CLI `prepare --from-json` take an array. |
| How do I identify operands? | `source`, `target` or transfer pairs, depending on the operation. | Use `paths` even for one move, copy, removal or update. Expand paths in order. Split transfers by destination into ordered steps. |
| What if a replacement misses one path? | A multi-document literal `prose` or `all` update can skip unmatched documents. | A missing match on any path rejects the edit, just like repeating the command with `+`. |
| How do I see skipped reads? | `--meta` can let an ordinary query return partial results. | Ordinary queries fail on required read errors. Broken-link audits always report skipped paths. |
| Where can I supply V4A? | CLI `prepare patch` | MCP `prepare_edit` with `op="patch"` and one `path`. |
| How do I inspect an edit? | `prepare EDIT_ID` or `prepare_edit(edit_id=...)` | `query EDIT_ID` or `query(root=...)`. Use an optional subpath or `select` to narrow the output. |
| How do I filter a preview? | `prepare --file PATH` | Prepare the whole edit, then run `query EDIT_ID/PATH`. |
| How do I read MCP previews? | `PreviewResponse` has `summary` and `diff` strings. | Read the selected view in `items` and follow `next_skip` on the [extended query page](#preview-arguments-and-response). |
| How do I choose output? | `--template` for queries, `--diff` for previews, `-F raw` for strings or content. | `--view` for both. Choose `diff` for a complete diff, `raw` for content or `-F plain` for selected strings. |
| What about donor metadata? | A document merge needs explicit permission to drop it. | Merge by key. To omit it, remove the source block before moving. |
| What happens to headings? | Extraction can promote a heading or add a title. | Appending to a file preserves levels. Use an explicit step for a title or a level change. See [placement](#choosing-an-operation). |
| Which edit is `-1`? | The most recently updated entry. | The most recently created entry. |
| Can I reapply after undo? | No. Undo removes the entry. | Yes, after revalidating the original review. |
| What does undo return for a pending edit? | `DISCARDED` (`"discarded"`). | `"undone"`. |
| How do I identify interrupted writes in status JSON? | `busy` covers active and interrupted writes. | Keep `status` and `busy`. Check [`incomplete`](#planned-status-output) for interrupted writes. |
| How do I collect flagged records? | `gc --include-busy` opts in. | Drop the flag. Normal GC checks the lock before removal. |
| When does history disappear? | Ordinary entries expire after one day by default. | Entries remain visible until collection. Age and the approximate 1 GiB global target determine eligibility. |
| What happens to incomplete edits? | Ordinary cleanup leaves them alone. | Normal collection applies once the workspace lock is free. |

**Before upgrading.** The [schema 9 reset](./architecture-contracts.md#schema-reset) clears pending reviews, undo data and diagnostics across all workspaces. Review [incomplete edits](../docs/src/content/docs/concepts/safety-and-transactions.md#incomplete-edits) first. A failed publication or rollback can leave a guard (`busy=1`) and `uncertain_paths` across restarts. The guard blocks replay until the record is removed.

**State location.** `~/.mdrefit/` holds `state.db` and `locks/<sha256(canonical_workspace)>.lock`. Set `MDREFIT_STATE_DIR` to relocate both. Kernel locks release on process exit. Live queries and `check-links` create no state files. Inspecting an edit takes its workspace lock but leaves history and timestamps unchanged. See [SQLite storage](./architecture-contracts.md#sqlite-storage) and [retention and lock checks](./architecture-contracts.md#history-retention-and-garbage-collection).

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
5. Codex clients can supply `x-codex-turn-metadata` in request `_meta`. Decode `file://` workspace URIs. Use `"client"` for workspace entries and `"client_cwd"` for the fallback working directory.
6. Server process `cwd` (`"cwd"`).

Calling `workspace()` with no arguments returns `workspace=None, source="unresolved", error=...` rather than raising when resolution fails. Passing both `path` and `reset=True` fails with `InputError(INVALID_OPERATION)`. [S22](./architecture-scenarios.md#s22-retry-undo-and-reapply-after-a-restart) shows how to switch workspaces for one call or until reset.

See [workspace response](#workspace-response).

## Read and inspection

Within the selected workspace, `root` chooses a live path or an edit, `view` chooses the [records](./query-and-preview.md#views-and-scope), and `select` filters or reshapes them with [jq](https://jqlang.org/manual/). Output formatting comes last.

| Root | What it reads |
| - | - |
| Omitted, `docs` or `docs/guide.md/# Guide` | The live workspace, directory or section. |
| `abc12345`, `abc` or `-1` | One [retained edit](#edit-references), with scope determined by the view. |
| `-1/docs/guide.md/# Guide` | A path in the resulting workspace. The path can be unchanged. |
| `./abc` | A live path named `abc`, even when a matching ID exists. |

Interpret only the first component as a possible reference. A missing or ambiguous reference fails without falling back to a live path. Strip exactly one leading `./` to force live lookup. Bare `./` selects the workspace root, `./cafe/menu.md` reads a live file and `././abc` fails normal virtual path validation. Operation operands always name virtual paths.

An explicitly named ignored root is eligible for traversal. Deeper ignore rules still apply and `.git/` stays excluded. Missing content raises `ConflictError(Reason.MISSING)` with up to five close heading suggestions where relevant.

### CLI `mdrefit query [ROOT]`

| Option | Effect |
| - | - |
| `--view NAME` | Choose a [view](./query-and-preview.md#views-and-scope). Default `outline`. Use `broken-links` on the CLI and `broken_links` in JSON. |
| `-d N` / `--max-depth N` | Bound filesystem traversal. Zero stays at the root and one includes direct entries. Omit for unlimited recursion. |
| `--heading-depth N` | Bound virtual traversal for `outline` only. Zero stays at the file or selected section. One adds frontmatter and top-level headings, or direct children of the selected section. |
| `-I` / `--no-ignore`, `-E GLOB` / `--exclude GLOB` | Disable ignore rules or exclude workspace-relative matches before symlink probing. Repeat `-E` as needed. [Glob rules](./architecture-contracts.md#virtual-workspace-port-and-draft) apply. |
| `-s EXPR` / `--select EXPR` | Run [purejq](https://github.com/adam2go/purejq) on the view's records. Use `.` for [all applicable fields](./query-and-preview.md#reading-a-section-record). |
| `--arg NAME VALUE` / `--argjson NAME JSON` | Bind a string or JSON variable. Both may repeat. |
| `--slurp` | Collect the input into one array for the expression. See [an ordered copy](./query-and-preview.md#copy-examples-into-a-parallel-directory). |
| `--limit N` | Emit at most N values after selection. Require at least one. Stop reading early when the view permits. |
| `-e` / `--exit-status` | Exit with `3` if the query emits no values. |
| `-F FORMAT` / `--output-format FORMAT` | Choose [serialization](#query-output-formats). |
| `-C N` / `--context N` | Show 0–3 lines per heading in an outline tree. Default 0. |
| `--max-lines N` | Bound a `trimmed` excerpt only. Default 40, range 1–500. |

Heading depth counts ancestry. Filter on `.level == 2` to select H2s even if a document skips levels. A live listing of `path`, `kind` and `size` at heading depth zero opens no Markdown files. A section root, excerpts or line spans can require parsing. See [field loading](./architecture-contracts.md#query-field-loading).

#### Query output formats

- **Outline.** An unprojected terminal outline defaults to `tree`. Positive `-C` selects a tree even through a pipe. Skip leading blank lines in each excerpt and preserve indentation and interior blanks. Reject positive context with `--select`, `--slurp`, another view or an explicit non-tree format.
- **Records.** Use `json` for an array, `ndjson` for one value per line or `table` for flat objects. Default to JSON on a terminal and NDJSON on pipes for ordinary projections, and link views. Aggregation defaults to JSON. Use `-F plain` for selected strings, one per line.
- **Review.** Change views default to `text` for human review. `-F json` on an edit returns the [structured page](./query-and-preview.md#structured-preview), including whole-edit totals. `-F patch` exports a complete edit and implies `--view diff`.
- **Literal content.** `--view raw` emits each file or explicitly selected section once, including its descendants. Omit `--heading-depth`. Default to `plain` for a single text target and JSON for multiple targets. Reject explicit `-F plain` for multiple raw records. See [raw and patch output](./query-and-preview.md#trimmed-and-full-diffs).

Incompatible combinations exit with `2`. Keep warnings and edit identity off data-only stdout. Only `broken_links` reports [scan diagnostics](./query-and-preview.md#link-fields) automatically, including skipped paths. Other views fail on required read errors.

### MCP `query` tool

The [eight arguments](#query-arguments-and-page) cover both live and edit roots, selection and paging. The tool is read-only. Export, aggregation, ignore controls, and variable bindings stay on the CLI.

For bulk edits, collect the full selection before calling `prepare_edit`. While `truncated` is true, use `skip=next_skip` with the same root and selection. Use the full returned ID after resolving a short reference. Each page rechecks the workspace. Restart if the selection changes. Pass the selected paths explicitly. See [the same query in both adapters](./architecture-scenarios.md#comparing-query-results).

### CLI `mdrefit check-links [ROOT]`

This live-path shortcut runs the `broken_links` view over a directory, document or section and gives [audit exit codes](#error-formatting-and-exit-codes). For projected content use `mdrefit query -1 --view broken-links`. Use `query` for filtering, tables, NDJSON or limits.

Use `-I`, `-E GLOB` and `-F text|json`. Terminal text identifies each source, line, destination and failure, for example `docs/faq.md:27: ./guide.md#legacy (broken_fragment in docs/guide.md)`. Pipes default to a JSON array of broken links. Scan metadata goes to stderr. An empty array can still mean an incomplete scan.

## Preparing and previewing edits

### Discriminated edit operation schemas

Choose an operation with `op`. Both adapters validate explicit `VfsPath` values and reject unknown fields (Pydantic v2.14, `extra="forbid"`). To edit query results, first collect paths with MCP `query` or [pipe CLI results](#composable-json-pipelines-and-cli-workflows) from `mdrefit query`, `fd` or `rg -l`.

See [operation types](#operation-types).

#### Choosing an operation

| Operation | Required input | Optional input |
| - | - | - |
| `move`, `copy` | `paths`, `destination` | `before`, `repair_links` |
| `insert` | `destination`, `content` | `before`, `repair_links` |
| `remove` | `paths` | Safety checks always run |
| `update` | `paths`, `scope`, `new` | `old` for matching, `repair_links` for headings |
| `patch` (MCP only) | `path`, `patch` | V4A applies to the direct section body or the document after frontmatter |

**Selecting targets.** Both adapters require `paths: list[VfsPath]` for `move`, `copy`, `remove` and `update`. Serialize even one path as an array of strings, such as `["a.md"]`. An empty array raises `InputError(INVALID_OPERATION)`. A removal can mix node kinds. See [matching an update](#matching-an-update) for per-path validation. A patch takes one `path` string and keeps all hunks together.

Each path expands in order to a single-path step with the same options. `mdrefit prepare remove a.md b.md` means `mdrefit prepare remove a.md + remove b.md`. Resolve each path against the draft left by the preceding step, including link repairs. A failure anywhere rejects the entire request.

**When nothing needs changing.** Skip a removal if the target is already absent, a move or copy onto the same file, a section move to its current position or a replacement that leaves the selected text unchanged. Check the source and placement before merging. Missing transfer sources, ambiguous addresses and moves into descendants still fail.

Review the changes that remain. If every step was skipped, preparation succeeds with [`noop` and no edit ID](./query-and-preview.md#skipped-steps). Stop there. Using `apply -1` could publish an older edit.

**Move one page into another.** Both spellings below mean the same thing. Run just one.

```sh
mdrefit prepare move a.md --to b.md
mdrefit prepare move a.md b.md
```

| Destination | Result on apply |
| - | - |
| `b.md` is absent | Rename `a.md` to `b.md`. |
| `b.md` is a Markdown document | Keep its body first, append the body of `a.md` at the end and merge their frontmatter into one block. Remove `a.md`. |

`copy` keeps `a.md`. In a merge, `{title: Draft, owner: Ada}` from `a.md` and `{title: Guide, published: true}` in `b.md` yield `{title: Draft, published: true, owner: Ada}`. Review lists overwritten keys. Incoming values replace whole values, even lists and mappings. The same rule applies to matching frontmatter blocks and folder merges. Adopt a missing block and reject incompatible formats.

**Other transfers.** Move and copy accept sections, frontmatter, documents, opaque files and directories. All paths in one list share a `destination` and an optional `before`. Use separate operations for different destinations or placements.

- Resolve repeated paths again. Moving a page away and then moving its old path fails if that path is now missing.
- A directory destination derives `<slug>.md` for an extracted section. A file destination without `--before` preserves levels and gaps for any number of sources, whether the file exists or is new. An appended H3 naturally nests under a preceding H2. Inspect the result with `--view outline`.
- A heading destination requires a direct child and `--before` requires a sibling of the named section. When needed, shift only the incoming subtree by the smallest uniform amount that satisfies the placement. Reject impossible placement or levels outside H1–H6. Use an explicit heading update to change an existing heading. See [transfer rules](./architecture-contracts.md#move-endpoints).

**Insertion.** Supply a section, a complete document at a vacant Markdown path or the raw YAML/TOML frontmatter interior.

**Link repair.** Transfers, insertion and heading updates repair inbound links and rebase relative links by default. Opt out with `repair_links=False` (`--no-repair-links`). On all its operations, the CLI accepts `--include-ignored GLOB` (`include_ignored_glob`) for discovery and backlink scans. When repairing links for an explicitly ignored operand without this option, preview warns that ignored files were skipped.

#### Matching an update

Use `scope="body"` or `"all"` for `@frontmatter.*`. Apply the same scope, `old` and `new` to each path in sequence. Each must support that scope. If selections overlap, the later update sees the earlier replacement.

To change the same word in two disjoint sections without touching a third, list both paths in one command. Use separate steps for different scopes or replacements. After a heading change, use the new path in later steps.

```sh
mdrefit prepare update "faq.md/# FAQ/## Install" "faq.md/# FAQ/## Upgrade" \
  --scope prose --old OldTool --new mdrefit
```

Literal replacement changes every eligible match by default. Zero matches on any path, including a `prose` or `all` update, fail preparation with `ConflictError(Reason.MISSING)`. Whole-fragment updates replace each selected fragment in order.

With `--unique` or either context flag, **every target must match exactly once**. A missing or ambiguous match in any path rejects the entire request.

| Input | Rule |
| - | - |
| Omitted `old` | Replace a whole `body` or `heading`, or use `all` on a document or frontmatter node. A section subtree requires `old` for `all`. Omit context and uniqueness options. |
| Empty `old` | Supply nonempty `before_context` or `after_context`. `unique=True` alone is insufficient. |
| `scope="file_link"` | Require nonempty `old` and reject context and uniqueness options. |
| `--unique`, `--before-context TEXT` or `--after-context TEXT` | CLI only. Either context flag implies `unique=True`. |
| Explicit `repair_links` | Accepted only for `heading`, where the default is true. |

Invalid combinations raise `InputError(INVALID_OPERATION)`. Check scope, matches and uniqueness even when `old == new`. A valid match with identical text or an identical whole-fragment replacement is a no-op.

MCP translates patches with `parse_v4a(VfsPath.parse(path), patch)`. Matching and V4A hunks share `Update.context: UpdateContext | None`. Both adapters submit operations to `Backend.prepare`.

### CLI `mdrefit prepare`

```text
mdrefit prepare STEP [+ STEP ...] [--view VIEW] [--max-lines N] [-F FORMAT]
mdrefit prepare --from-json FILE|- [--view VIEW] [--max-lines N] [-F FORMAT]
```

A standalone `+` starts the next step. Each step sees the preceding result. To merge only the text of a page, remove its metadata first.

```sh
mdrefit prepare remove a.md/@frontmatter.yaml + move a.md --to b.md --view trimmed
```

This leaves the destination's metadata alone. Removing the source block before a **copy** would change the original too. To keep the source intact, copy a section when it contains the text you want.

Use a nonempty JSON array for `prepare --from-json`. The equivalent input is also the value of MCP `operations`.

```json
[
  { "op": "remove", "paths": ["a.md/@frontmatter.yaml"] },
  { "op": "move", "paths": ["a.md"], "destination": "b.md" }
]
```

**Which section moves second?** Move `## A` first, then resolve `## B` in the remaining document. Repeating `docs/ops.md/## A` as the second path would fail because the first move removed it. Neither move would be saved.

```json
[
  {
    "op": "move",
    "paths": ["docs/ops.md/## A", "docs/ops.md/## B"],
    "destination": "docs/combined.md"
  }
]
```

Reject leading, trailing or consecutive separators. `a+b.md`, `C++` and `and` remain ordinary arguments. The shell strips quotes from `"+"`. For a literal plus use `--content=+`, `--new=+` or JSON. Top-level JSON and command steps are alternative inputs. Neither accepts a saved edit as a step.

#### Edit references

For retries, save the full ID returned by either adapter. A prefix can become ambiguous and a relative position can shift when someone prepares a new edit or GC removes history.

**Resolution.** Both adapters validate syntax before opening a workspace. The backend resolves a short reference once inside the action's workspace lock. A timeout raises `WORKSPACE_BUSY`. Include flagged records in lookup and report `EDIT_INCOMPLETE` for a flagged match. Use the full `EditId` after resolution. See [current reference support](#transaction-persistence).

| Reference | Resolution | Failure |
| - | - | - |
| Full ID such as `abc12345` | Eight lowercase hex digits. Bypass `list_records()`. | Wrong workspace gives `EDIT_EXPIRED`. Absent IDs give `EDIT_EXPIRED` except on undo, which returns `noop`. |
| Prefix such as `abc` | Match 3–7 lowercase hex digits against retained IDs in this workspace. | No match gives `EDIT_EXPIRED` even on undo. Multiple matches give `ConflictError(Reason.AMBIGUOUS)` with matching IDs. |
| Position such as `-1` | Count from the newest entry in `status` order (`created_at DESC, rowid DESC`). | Out of range gives `EDIT_EXPIRED`, including an empty workspace. |

Positions use a minus sign followed by a positive decimal integer without leading zeros. Where an edit reference is required, `-0`, `-01`, `-0x1`, `-1.5` and `mov` raise `InputError(INVALID_OPERATION)` (exit `2`). In `query` an ordinary name such as `mov` is a path. For `mdrefit prepare mov` suggest `move`. GC can release a full ID for reuse.

#### CLI inputs by operation

Choose a subcommand after `mdrefit prepare`. For bulk targets, see [JSON and line input](#composable-json-pipelines-and-cli-workflows).

| Subcommand | Targets and values |
| - | - |
| `move`, `copy` | `SOURCE DESTINATION` or `SOURCE... --to DESTINATION`. Use `--to` for several sources or a stream of paths. |
| `insert` | `DESTINATION` with `--content TEXT`, `--content-file PATH` or piped stdin. |
| `remove` | One or more paths, including mixed node kinds. |
| `update` | One or more paths, `--scope` (`prose`, `all`, `heading`, `body` or `file_link`) and `--new TEXT` (including `""`), `--new-file PATH` or piped stdin. |

For `update`, supply `--old TEXT` or `--old-file PATH` for a literal replacement. Omitting both replaces a whole fragment where supported. See [matching an update](#matching-an-update) for scope, context and uniqueness rules.

For `move`, `copy` and `insert`, `--before PART` names a sibling (`VfsPathPart`). See [choosing an operation](#choosing-an-operation) for transfer destinations, donor metadata and link repair.

**Only one input may read stdin.** This applies across the CLI. A second explicit `-` or an implicit fallback fails with `ExitCode.INVALID_INPUT` (`2`). For example, `update --from-lines -` needs an explicit replacement from `--new` or a separate file.

**Review the result.** CLI preparation returns all matching records. Choose any [view](./query-and-preview.md#views-and-scope) with `--view`. Use `files` (default) for the affected paths, `trimmed` for a short review or `diff` for the complete changes. Only `trimmed` accepts `--max-lines`. Use the same [output formats](#query-output-formats) as query, including `tree` for outlines, `ndjson` for records and `table` for flat objects. Choose `-F json` for the structured page, `-F patch` for a [lossless export](./query-and-preview.md#trimmed-and-full-diffs) or `-F plain` for a single raw result. There is no `--apply` flag.

### MCP `prepare_edit` tool

Pass `operations` even for a single step. For example, `{"operations":[{"op":"move","paths":["a.md"],"destination":"b.md"}],"view":"trimmed"}` is the same request as `mdrefit prepare move a.md --to b.md --view trimmed`. When the [response](#preview-arguments-and-response) contains an edit ID, use it with `query(root=..., view=..., skip=...)` to continue paging, filter or inspect another view.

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
{ "operations": [{ "op": "patch", "path": "guide.md/## API", "patch": "-Old text\n+New text\n" }] }
```

## Applying and undoing edits

Both adapters return [file counts and status](#apply-and-undo-arguments-and-response). Review the whole edit before publishing. A path suffix or jq expression changes only what you see.

### CLI `mdrefit apply` and `mdrefit undo`

Use `-F text` (default) or `-F json`. To see the next change without writing, run `mdrefit query EDIT_ID --view diff`. For a committed edit the diff shows the reversal, while `--view raw` still shows the applied content. See the [lifecycle matrix](./architecture-contracts.md#store-lifecycle-edge-case-matrix) for replay checks and failures.

```sh
mdrefit apply abc12345
mdrefit query abc12345 --view diff
mdrefit undo abc12345
mdrefit undo abc12345
mdrefit apply abc12345
```

The second undo returns `noop`. The last apply rechecks the original review and reapplies it under the same ID. Undoing a pending edit marks it undone without touching workspace files. Applying an already committed edit verifies the result without rewriting it.

### MCP `apply_edit` and `undo_edit` tools

Call either tool with `edit_id` and an optional workspace. Both accept the same [references](#edit-references) as an edit-root query. Set `idempotent_hint=False` because a new edit or GC can change which edit a short reference selects. Retry with the full ID. See [a successful move and a conflict](./query-and-preview.md#mcp-request-and-response-for-a-move).

## Maintenance and server commands (CLI-only)

`status` and `gc` use the selected workspace unless you pass `--all`. For today's flags, output and retention, see the [generated CLI reference](./cli-reference.md#mdrefit-status) and [current cleanup rules](../docs/src/content/docs/concepts/safety-and-transactions.md#inspect-and-clear-history-today).

### Planned status output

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

### Planned garbage collection

`mdrefit gc [--all] [--older-than DURATION] [-F FORMAT]` removes eligible history and compacts SQLite via `Backend.sweep_expired(..., compact=True)`. It never changes workspace files.

- Default to one day since the last state change. Accept whole seconds, minutes, hours or days (`30s`, `30m`, `12h`, `1d`). Reject negative durations with `InputError(INVALID_OPERATION)`.
- `--older-than 0s` clears even recent eligible entries, including incomplete diagnostics. Skip flagged records when their workspace lock is held elsewhere.
- Text prints `Removed N transaction(s).` and JSON returns `{"removed": N}`.

Registering an edit can trigger [automatic collection](./architecture-contracts.md#history-retention-and-garbage-collection) across workspaces. Both adapters warn if it removes recent edits.

### MCP server

`mdrefit mcp` starts the FastMCP stdio server via `mcp.run(show_banner=False)`. An explicit `-W` sets the [server startup default](#workspace-resolution).

## Error formatting and exit codes

Both MCP tool errors and CLI `--error-format json` (stderr) serialize `MdrefitError` through one shared adapter formatter producing structured JSON:

- `error`: `"InputError"`, `"ConflictError"`, `"StorageError"`, `"TransactionError"`, or `"CommitError"`.
- `code`: `InputErrorCode`, `Reason`, `StorageErrorCode`, or `TransactionCode`.
- `message`: human-readable description.
- Optional fields: `reason` (`Reason`), `path` and `cleanup_warnings` (on `CommitError`), and `uncertain_paths` (on `EDIT_INCOMPLETE`).

During initial preparation, a logical conflict reports `ConflictError` directly. When checking a saved review, forward preview and apply report `FILE_CHANGED`. Inverse preview and undo report `UNDO_FILE_CHANGED`. See [a move that conflicts after review](./query-and-preview.md#mcp-request-and-response-for-a-move) for a JSON example.

The CLI uses these exit codes.

| `ExitCode` | Value | Meaning |
| - | - | - |
| `SUCCESS` | `0` | Command succeeded, including a no-op or a verified retry |
| `FAILURE` | `1` | Unexpected I/O error, `CommitError` (`WRITE_FAILED`), `TransactionCode.EDIT_INCOMPLETE`, or filesystem/store `StorageError` (`SYMLINK_UNSUPPORTED`, `DECODE_ERROR`, `IO_ERROR`, `FILE_TOO_LARGE`, `UNSUPPORTED_LINE_ENDINGS`, `STORE_ERROR`) |
| `INVALID_INPUT` | `2` | `CycloptsError`, invalid CLI flag/JSON/output-format combinations, `InputError` (`INVALID_PATH`, `INVALID_GLOB`, `INVALID_QUERY`, `INVALID_OPERATION`, including malformed `edit_id`), or path/root `StorageError` (`PATH_OUTSIDE_WORKSPACE`, `PATH_RESERVED`, `INVALID_WORKSPACE` on bad root) |
| `CONFLICT` | `3` | `ConflictError` (including missing explicit `ROOT` on `query` with heading suggestions), `FILE_CHANGED`, `UNDO_FILE_CHANGED`, `EDIT_EXPIRED`, `WORKSPACE_BUSY`, or empty `-e` query match |
| `BROKEN_LINKS` | `4` | `check-links` found one or more broken local targets or fragments (takes precedence over `INCOMPLETE_SCAN`) |
| `INCOMPLETE_SCAN` | `5` | `check-links` found zero broken links _and_ skipped oversized (`> 5 MiB`), unreadable, invalid-UTF-8, or symlink files during scanning |
| `INTERRUPTED` | `130` | `KeyboardInterrupt` / `SIGINT` cancellation (after verified cleanup/compensation) |

## Composable JSON pipelines and CLI workflows

Both input flags accept a filename or `-` for stdin. Choose the form that matches the producer.

| Input | Command | Accepted data |
| - | - | - |
| One complete edit | `mdrefit prepare --from-json -` | One nonempty JSON array of operations, each with `op` and no unknown fields. |
| Targets | `mdrefit prepare <op> --from-json -` | A JSON array of path strings or one JSON string per line (NDJSON). Transfers require `--to`. |
| Plain paths | `mdrefit prepare <op> --from-lines -` | One virtual address per line. Remove only LF or CRLF and skip empty lines. Spaces in names survive. |

Only `move`, `copy`, `update` and `remove` accept target streams. Choose exactly one source of targets per subcommand (positional, JSON or lines). An empty stream raises `ConflictError(Reason.MISSING)`. A JSON array with no records (`[]`) raises `InputError(INVALID_OPERATION)`.

Select `-s '.path' -F ndjson` for JSON path strings. For a structured edit page, extract `.items[].path` with jq. For manual copying, print paths with `-s '.path' -F plain` to avoid JSON quotes. With `fd` or `rg -l` on Windows use `--path-separator /` because `\` escapes characters in a [virtual address](./architecture-contracts.md#virtual-addresses-document-model-and-frontmatter). For example, `docs/[draft].md` needs `docs/\[draft\].md` on a line. The following pipelines assume simple filenames without literal brackets.

```sh
# Inspect the Markdown of one section.
mdrefit query "docs/guide.md/# Guide/## API" --view raw | bat -l md

# Supply plain paths for a prose replacement.
rg -l -g '*.md' 'OldTool' docs \
  | mdrefit prepare update --from-lines - --scope prose --old OldTool --new mdrefit

# Use external jq to keep the original directory structure under moved/.
fd -e md . docs \
  | jq -Rn '[inputs | {op: "move", paths: [.], destination: ("moved/" + .)}]' \
  | mdrefit prepare --from-json - --view trimmed
```

**Check the producer succeeded before applying.** A failed command can leave a partial stream. Each new preparation starts from the live workspace. Earlier steps within the same request are visible. A [literal update](#matching-an-update) requires a match on every path and a move can add repairs outside the selection. Apply rechecks the saved operations and repairs without rerunning the query.

Inspect `mdrefit query EDIT_ID --view files` without a path filter. Use `--view ops` to understand each change. Narrow the excerpt or [export the complete patch](./query-and-preview.md#trimmed-and-full-diffs).

```sh
mdrefit query a1b2c3d4/docs/guide.md --view trimmed --max-lines 80
mdrefit query a1b2c3d4 -F patch > edit.patch
```

For complete examples, see [building operations from queries](./query-and-preview.md#using-query-results), [moving only H2 FAQ sections](./architecture-scenarios.md#s21-move-queried-sections-into-a-new-file), [editing frontmatter in sequence](./architecture-scenarios.md#s25-create-update-and-remove-yaml-frontmatter) and [multi-path removal](./architecture-scenarios.md#s30-remove-vfs-entries-in-order).

For `EDIT_INCOMPLETE`, follow [Incomplete edits](../docs/src/content/docs/concepts/safety-and-transactions.md#incomplete-edits).

## Tool signatures and response types

These signatures describe the target adapter boundary. The [output reference](./query-and-preview.md) shows concrete values.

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

The wire format uses strings for references and roots. Parse them once into `EditRef` or `QueryRoot`. The [view reference](./query-and-preview.md#views-and-scope) defines the records in `items` and the [metadata table](./query-and-preview.md#link-fields) defines scan counts.

```py
class QueryMetaResult(TypedDict):
    scanned: int
    excluded: list[str]
    skipped: list[str]
    total: int


class QueryPage(TypedDict):
    items: list[object]
    truncated: bool
    next_skip: int | None
    meta: QueryMetaResult | None


def query(
    root: str = "",
    view: View = View.OUTLINE,
    select: str | None = None,
    max_depth: int | None = None,
    heading_depth: int | None = None,
    skip: int = 0,  # >= 0
    limit: int = 100,  # 1 <= limit <= 1000
    workspace: str | None = None,
) -> QueryPage | PreviewResponse: ...
```

Return `QueryPage` for a live path and its extension `PreviewResponse` for an edit root.

### Operation types

```py
type McpEditOperation = Annotated[
    MoveOp | CopyOp | InsertOp | RemoveOp | UpdateOp | PatchOp,
    Field(discriminator="op"),
]  # MCP omits ignore overrides and contextual UpdateOp options.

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


class PreviewResponse(QueryPage):
    edit_id: EditId
    mode: Literal["preview", "undo_preview"]
    warnings: list[str]
    stats: FileChangeStatsDict
    replacements: int | None
    diff_stats: str


class NoopResponse(TypedDict):
    status: Literal["noop"]
    warnings: list[str]


def prepare_edit(
    operations: Annotated[list[McpEditOperation], Field(min_length=1)],
    view: View = View.FILES,
    workspace: str | None = None,
) -> PreviewResponse | NoopResponse: ...
```

MCP preparation returns the first 100 items at most. Share the [edit response and item size limit](./query-and-preview.md#structured-preview) with `query`. Keep the underlying review intact even when the response shows just one page.

### Apply and undo arguments and response

```py
class ApplyResponse(TypedDict):
    """Compact execution response for apply_edit and undo_edit (no diffs or file lists)."""

    edit_id: EditId
    status: ApplyStatus
    stats: FileChangeStatsDict
    replacements: int | None
    warnings: list[str]


def apply_edit(edit_id: str, workspace: str | None = None) -> ApplyResponse: ...


def undo_edit(edit_id: str, workspace: str | None = None) -> ApplyResponse: ...
```

## Internal adapter architecture

The [adapter layer](./module-layout.md#adapter-layer-operationspy-mcppy-srcmdrefitcli) supplies `WorkspaceRoots`, parses requests and formats public results. Keep persistence, engine and storage behind the backend. A root determines which resources to open.

| Request | Route |
| - | - |
| Live `query` or `check-links` | Open the read-only workspace. Run the query without history or locks. |
| New edit | Validate the request and call `Backend.prepare` once. Return `NoopResponse` if every step was skipped. Otherwise render the staged result. |
| Edit-root `query` | `Backend.query` resolves one reference under lock and passes the verified view to the same query engine. |
| Apply, undo, status or GC | Use the backend's [transaction store and lock rules](./architecture-contracts.md#orchestration-stores-and-preview). |

Reuse the [architecture diagram](./architecture.md#layered-architecture) and the [S01 call sequence](./architecture-scenarios.md#s01-move-one-section-to-another-document) for the layer boundaries and order of calls.

### CLI implementation notes

#### Parsing and validation

- [Cyclopts](https://cyclopts.readthedocs.io/en/stable/app_calling.html) returns command results to `main(argv, *, deps=None) -> ExitCode`. Use `result_action="return_value"`, `exit_on_error=False`, `print_error=False` and `suppress_keyboard_interrupt=False` so the entry point handles errors and interrupts once.
- [Global options](https://cyclopts.readthedocs.io/en/stable/meta_app.html) bind on `@app.meta.default`. Keep `-W PATH` valid after subcommands. A frozen `CliContext` in a `ContextVar` isolates streams, formatting, workspace and factories per invocation.
- Follow [Cyclopts command chaining](https://cyclopts.readthedocs.io/en/stable/command_chaining.html) for the delimiter. Collect [subcommand](https://cyclopts.readthedocs.io/en/stable/commands.html) results at the meta-command. Resolve shared options once, check stdin ownership across steps and validate each [discriminated operation](https://docs.pydantic.dev/latest/concepts/unions/). Expand path lists into ordered single-path steps in [operations.py](../src/mdrefit/operations.py) before calling the backend once.
- Accept positions like `-1` and query roots like `-1/docs` without interpreting them as switches. Unknown options such as `--bogus` still exit with `2`. Group commands under [Inspect, Edit, Transactions and Server](https://cyclopts.readthedocs.io/en/stable/groups.html). Share `format_error_json` and use `ExitCode.from_error` in the CLI.

#### Rendering

| Output | Implementation |
| - | - |
| Pipes | Write UTF-8 bytes to `sys.stdout.buffer`. If color is forced, render to a buffer first. |
| Diff review | Pass the rendered change records to [Rich Syntax](https://rich.readthedocs.io/en/latest/syntax.html) with the `diff` lexer. Bypass highlighting and wrapping entirely for patch and literal output. |
| Outlines and columns | Use [Tree](https://rich.readthedocs.io/en/latest/tree.html) and [Table](https://rich.readthedocs.io/en/latest/tables.html). |
| Structured output | Use [JSONHighlighter](https://rich.readthedocs.io/en/latest/highlighting.html) for colored JSON and NDJSON. Use `RegexHighlighter` for edit summaries and link reports. |
| Diagnostics | Disable markup, highlighting and emoji on stderr. Keep JSON errors and patch output uncolored. |

Share a [Console](https://rich.readthedocs.io/en/latest/console.html) factory and [theme](https://rich.readthedocs.io/en/latest/style.html#themes). Use `ANSI_LIGHT` with standard colors 1–6, bold, dim and italic. Avoid bright slots and background padding. Enable word wrapping for highlighted diffs.

#### Startup and checks

- Defer heavy imports in `cli/commands.py` and `cli/context.py` with [`__lazy_modules__`](https://peps.python.org/pep-0810/). Import `mdrefit.mcp` inside the server command. Cache Rich themes and highlighters.
- [The generator](../scripts/generate_docs.py) combines [Cyclopts help](https://cyclopts.readthedocs.io/en/stable/api.html) with the FastMCP tool list. `just docs` updates the developer CLI reference and both public references. `just docs --check` detects drift.
- Inject `CliDependencies` into `main` to exercise parsing, exits, pipes and JSON errors in [CLI tests](../tests/cli/). Keep real-disk workflows in [the integration suite](../tests/cli/test_integration_cli.py).

### MCP implementation notes

- **Server factory.** `create_server(deps: McpDependencies | None = None) -> FastMCP` lets [MCP tests](../tests/mcp/) use `Client(mcp)` with a real or fake backend.
- **Scoped workspace state.** `WorkspaceState` implements [MCP workspace resolution](#mcp-workspace-tool-and-per-call-override).
- **Thread offloading.** Route synchronous backend and query calls through `_run_tool` using `anyio.to_thread.run_sync` so the event loop stays responsive and cancellation propagates cleanly.
- **Schema budget.** Keep `dereference_schemas=False` so `McpEditOperation` shares `$defs` and `$ref`. Minimize parameters and union branches, keep docstrings to one or two lines, shorten `Field` descriptions and default to compact responses. Tests under `tests/mcp/` cap serialized `tools/list` size.
- **Client support.** Target the latest Claude CLI/App, Pi CLI, Codex CLI/App, Grok CLI and Antigravity (AGY) CLI/App. Clients must support these schema references and modern MCP features.

## Library and standard references

The [implementation notes](#cli-implementation-notes) link to the specific parsing, rendering and validation APIs. For broader context, see [Cyclopts](https://cyclopts.readthedocs.io/en/stable/) and its [lazy loading guide](https://cyclopts.readthedocs.io/en/stable/lazy_loading.html), [Rich](https://rich.readthedocs.io/en/latest/) and [FastMCP](https://gofastmcp.com/).
