---
title: MCP Tool Reference
description: Inputs, results and errors for mdrefit MCP tools.
---

Start the stdio server with `mdrefit mcp`. [Connect your client](/mdrefit/guides/mcp-setup/), [walk through an edit](/mdrefit/guides/mcp-setup/#typical-agent-workflow) or look up [results and errors](#results-and-errors).

These four tools are available by default. Each accepts an optional [workspace override](/mdrefit/guides/mcp-setup/#workspace-resolution-order) for that call. Starting the server with `mdrefit mcp --workspace-tool` registers an optional fifth `workspace` tool to inspect, override or reset the session root.

## `query`

Read children, text or reviews. Set root to ID/. for the draft workspace.

Read frontmatter across Markdown files in one query with `traverse_fs | documents | select(.frontmatter != null) | {path, frontmatter}`.

Use `traverse | sections | {path, slug}` for repeated headings. Reuse .path verbatim for edits. .backlinks[] targets one node. `traverse | .backlinks[]` includes descendants. Audit with .audit.broken[] and check meta.skipped.

For links and images under a directory or document, use `traverse | .resolved_links[]?`. A `.status` of `ok` or `broken_fragment` means the local target exists at `.resolved`.

Pages hold up to 32 KiB of records. Continue with `skip=next_skip` and the same selection.

| Parameter | Type | Default | Description |
| - | - | - | - |
| [`root`](/mdrefit/reference/query-fields/#choose-the-root) | `string` | `""` | Path or ID[/path]. ./ forces live. guide.md#setup selects a heading unless a literal file exists. |
| [`select`](/mdrefit/reference/query-fields/) | `string` or `null` | `null` | jq on one node or edit. Use keys for field names or describe for a summary and field types. |
| [`skip`](/mdrefit/guides/querying-with-jq/#query-from-mcp) | `integer` (>= 0) | `0` | |
| [`limit`](/mdrefit/guides/querying-with-jq/#query-from-mcp) | `integer` (1 to 1000) | `100` | |
| [`workspace`](/mdrefit/guides/mcp-setup/#workspace-resolution-order) | `string` or `null` | `null` | Workspace override |

A bare ID such as `2e50d8e9` previews apply for a pending or undone edit (`preview`) and undo for a committed edit (`undo_preview`). Use `2e50d8e9/.` for the workspace or `2e50d8e9/docs/install.md` for a file. These paths read the proposed or already applied result (`preview`).

Use `skip` and `limit` to [page through results](/mdrefit/guides/querying-with-jq/#query-from-mcp).

## `prepare_edit`

Plan ordered operations. Resolve guide.md#setup against each step's draft. Select .changes[].diff for diffs or .changes[].trimmed for excerpts.

| Parameter | Type | Default | Description |
| - | - | - | - |
| `operations` | nonempty array of [`McpEditOperation`](#mcpeditoperation) | **Required** | |
| [`select`](/mdrefit/reference/query-fields/) | `string` or `null` | `null` | jq filter on the edit |
| [`workspace`](/mdrefit/guides/mcp-setup/#workspace-resolution-order) | `string` or `null` | `null` | Workspace override |

Use [edit fields](/mdrefit/reference/query-fields/#edit-fields) in `select` to choose which parts of the preview to return. This example previews a rename and returns file counts. The destination must be vacant.

```json
{ "operations": [{ "op": "move", "paths": ["docs/setup.md"], "destination": "docs/install.md" }], "select": ".stats" }
```

If the preview returns an `edit_id`, inspect the diff with `query` before applying. Replace `2e50d8e9` with that ID.

```json
{ "root": "2e50d8e9", "select": ".changes[].diff" }
```

## `apply_edit`

Apply a pending or undone edit, or verify a committed one. Prefer full IDs for retries.

| Parameter | Type | Default | Description |
| - | - | - | - |
| [`edit_id`](/mdrefit/concepts/safety-and-transactions/#choose-the-right-edit) | `string` | **Required** | 8-hex ID, unique 3-7 hex prefix or position (-1 newest by creation time) |
| [`workspace`](/mdrefit/guides/mcp-setup/#workspace-resolution-order) | `string` or `null` | `null` | Workspace override |

## `undo_edit`

Reverse a committed edit or mark a pending edit undone. Keep the ID for retries and reapplication.

| Parameter | Type | Default | Description |
| - | - | - | - |
| [`edit_id`](/mdrefit/concepts/safety-and-transactions/#choose-the-right-edit) | `string` | **Required** | 8-hex ID, unique 3-7 hex prefix or position (-1 newest by creation time) |
| [`workspace`](/mdrefit/guides/mcp-setup/#workspace-resolution-order) | `string` or `null` | `null` | Workspace override |

## Schema definitions

mdrefit processes each `paths` array in order on the same draft.

### `ContentQuery`

Generate Markdown from string results in the current draft.

| Parameter | Type | Default | Description |
| - | - | - | - |
| [`root`](/mdrefit/reference/query-fields/#choose-the-root) | `string` | **Required** | |
| [`select`](/mdrefit/reference/query-fields/) | nonempty `string` | **Required** | |

### `CopyOp`

[CLI example for `prepare copy`](/mdrefit/guides/cli-workflows/#copy-content)

Read each source independently and insert its content or query results.

| Parameter | Type | Default | Description |
| - | - | - | - |
| [`paths`](/mdrefit/concepts/virtual-paths/) | nonempty array of `string` | **Required** | |
| [`destination`](/mdrefit/concepts/virtual-paths/) | `string` | **Required** | |
| [`before`](/mdrefit/guides/cli-workflows/#reorder-sections) | `string` or `null` | `null` | |
| [`repair_links`](/mdrefit/concepts/safety-and-transactions/#formatting-fidelity-and-link-repair-guarantees) | `boolean` | `true` | |
| `op` | `"copy"` | **Required** | |
| [`select`](/mdrefit/reference/query-fields/) | nonempty `string` or `null` | `null` | Insert jq string results instead of copying the node. |

### `InsertOp`

[CLI example for `prepare insert`](/mdrefit/guides/cli-workflows/#insert-sections-and-manage-frontmatter)

Place literal or generated content at a destination in the draft.

| Parameter | Type | Default | Description |
| - | - | - | - |
| `op` | `"insert"` | **Required** | |
| [`destination`](/mdrefit/concepts/virtual-paths/) | `string` | **Required** | |
| [`before`](/mdrefit/guides/cli-workflows/#reorder-sections) | `string` or `null` | `null` | |
| `content` | `string` or [`ContentQuery`](#contentquery) | **Required** | |
| [`repair_links`](/mdrefit/concepts/safety-and-transactions/#formatting-fidelity-and-link-repair-guarantees) | `boolean` | `true` | |

### `McpEditOperation`

[`MoveOp`](#moveop) or [`CopyOp`](#copyop) or [`InsertOp`](#insertop) or [`RemoveOp`](#removeop) or [`UpdateOp`](#updateop) or [`PatchOp`](#patchop)

### `MoveOp`

[Move a folder with MCP](/mdrefit/guides/mcp-setup/#typical-agent-workflow)

Relocate each writable source in request order.

| Parameter | Type | Default | Description |
| - | - | - | - |
| [`paths`](/mdrefit/concepts/virtual-paths/) | nonempty array of `string` | **Required** | |
| [`destination`](/mdrefit/concepts/virtual-paths/) | `string` | **Required** | |
| [`before`](/mdrefit/guides/cli-workflows/#reorder-sections) | `string` or `null` | `null` | |
| [`repair_links`](/mdrefit/concepts/safety-and-transactions/#formatting-fidelity-and-link-repair-guarantees) | `boolean` | `true` | |
| `op` | `"move"` | **Required** | |

### `PatchOp`

[Patch a section with MCP](/mdrefit/guides/mcp-setup/#patch-a-section)

Start a hunk with `@@` or `@@ anchor text`. The first hunk may omit the header. Prefix context lines with a space, removals with `-` and additions with `+`. Only the last hunk may end with `*** End of File`.

Patch a document after frontmatter, a direct section body or @references.

| Parameter | Type | Default | Description |
| - | - | - | - |
| `op` | `"patch"` | **Required** | |
| [`path`](/mdrefit/concepts/virtual-paths/) | `string` | **Required** | |
| `patch` | `string` | **Required** | |

### `RemoveOp`

[CLI example for `prepare remove`](/mdrefit/guides/cli-workflows/#remove-content)

Remove writable targets in request order.

| Parameter | Type | Default | Description |
| - | - | - | - |
| [`paths`](/mdrefit/concepts/virtual-paths/) | nonempty array of `string` | **Required** | |
| `op` | `"remove"` | **Required** | |

### `UpdateOp`

[CLI example for `prepare update`](/mdrefit/guides/cli-workflows/#scoped-updates-and-contextual-edits)

For `"heading"`, omitting `repair_links` enables link repair. Set it to `false` to opt out. For other scopes, omit it. Setting `scope` to `"all"` on a section requires `old`.

Replace matching text or a complete fragment in the selected scope.

| Parameter | Type | Default | Description |
| - | - | - | - |
| [`paths`](/mdrefit/concepts/virtual-paths/) | nonempty array of `string` | **Required** | |
| `op` | `"update"` | **Required** | |
| `scope` | [`UpdateScope`](#updatescope) | **Required** | |
| `old` | `string` or `null` | `null` | Required for prose and file_link. For file_link use workspace-relative old and new paths. From docs/a.md, pass img/a.png for ../img/a.png. Omit old for a whole fragment. |
| `new` | `string` or [`ContentQuery`](#contentquery) | **Required** | |
| [`repair_links`](/mdrefit/concepts/safety-and-transactions/#formatting-fidelity-and-link-repair-guarantees) | `boolean` or `null` | `null` | Only for heading. Defaults to true. |

### `UpdateScope`

See [scoped updates](/mdrefit/guides/cli-workflows/#scoped-updates-and-contextual-edits) for what each scope matches.

Content domain restricting where an update matches and repairs text.

Values: `"all"`, `"prose"`, `"body"`, `"heading"`, `"file_link"`

## Results and errors

Tools return JSON objects. Invalid input, conflicts and storage failures produce structured errors.

| Tool | Successful result |
| - | - |
| `query` | A page of results. An edit ID, with or without a path suffix, adds `edit_id`, `mode` and `warnings`. |
| `prepare_edit` | A preview page with `edit_id`, `mode: "preview"`, `warnings`, whole-edit `stats`, `diff_stats` and `replacements`. If all steps skip or their effects cancel, only `status: "noop"` and `warnings` are returned. |
| `apply_edit` | `edit_id`, `status` (`"applied"` or `"verified"`), `stats`, `replacements` and `warnings` |
| `undo_edit` | `edit_id`, `status` (`"undone"` or `"noop"`), `stats`, `replacements` and `warnings` |

**Pages.** Read `items` in order. When `truncated` is true, continue with `query` and `skip=next_skip`. Keep the selection and use the full edit ID for a saved edit. On the last page `next_skip` is null.

**Audit coverage.** `meta` is null for preparation and for queries that never read `.audit`. Otherwise it combines the audited scopes into `scanned`, `excluded`, `skipped` and `total`. Lists longer than five examples include a separate `excluded_count` or `skipped_count`. See [query fields](/mdrefit/reference/query-fields/).

**Errors.** Tool failures return a JSON object with `error` (`InputError`, `ConflictError`, `StorageError`, `TransactionError` or `CommitError`), `message` and `code` (`InputErrorCode`, `Reason`, `StorageErrorCode` or `TransactionCode`). Optional fields include `reason` (always present on `ConflictError`, optional on `TransactionError`), `path` and `cleanup_warnings` (on `CommitError`), and `uncertain_paths` (on `EDIT_INCOMPLETE`).
