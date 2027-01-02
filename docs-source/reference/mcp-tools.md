---
title: MCP Tool Reference
description: Inputs, results and errors for mdrefit MCP tools.
---

Start the stdio server with `mdrefit mcp`. [Connect your client](/mdrefit/guides/mcp-setup/), [walk through an edit](/mdrefit/guides/mcp-setup/#typical-agent-workflow) or look up [results and errors](#results-and-errors).

These four tools are available by default. Each accepts an optional [workspace override](/mdrefit/guides/mcp-setup/#workspace-resolution-order) for that call. Starting the server with `mdrefit mcp --workspace-tool` registers an optional fifth `workspace` tool to inspect, override or reset the session root.

## `query`

<!-- {mcp.query} -->

A bare ID such as `2e50d8e9` previews apply for a pending or undone edit (`preview`) and undo for a committed edit (`undo_preview`). Use `2e50d8e9/.` for the workspace or `2e50d8e9/docs/install.md` for a file. These paths read the proposed or already applied result (`preview`).

Use `skip` and `limit` to [page through results](/mdrefit/guides/querying-with-jq/#query-from-mcp).

## `prepare_edit`

<!-- {mcp.prepare_edit} -->

Use [edit fields](/mdrefit/reference/query-fields/#edit-fields) in `select` to choose which parts of the preview to return. This example previews a rename and returns file counts. The destination must be vacant.

```json
{ "operations": [{ "op": "move", "paths": ["docs/setup.md"], "destination": "docs/install.md" }], "select": ".stats" }
```

If the preview returns an `edit_id`, inspect the diff with `query` before applying. Replace `2e50d8e9` with that ID.

```json
{ "root": "2e50d8e9", "select": ".changes[].diff" }
```

## `apply_edit`

<!-- {mcp.apply_edit} -->

## `undo_edit`

<!-- {mcp.undo_edit} -->

## Schema definitions

mdrefit processes each `paths` array in order on the same draft.

### `ContentQuery`

<!-- {mcp.ContentQuery} -->

### `CopyOp`

[CLI example for `prepare copy`](/mdrefit/guides/cli-workflows/#copy-content)

<!-- {mcp.CopyOp} -->

### `InsertOp`

[CLI example for `prepare insert`](/mdrefit/guides/cli-workflows/#insert-sections-and-manage-frontmatter)

<!-- {mcp.InsertOp} -->

### `McpEditOperation`

<!-- {mcp.McpEditOperation} -->

### `MoveOp`

[Move a folder with MCP](/mdrefit/guides/mcp-setup/#typical-agent-workflow)

<!-- {mcp.MoveOp} -->

### `PatchOp`

[Patch a section with MCP](/mdrefit/guides/mcp-setup/#patch-a-section)

Start a hunk with `@@` or `@@ anchor text`. The first hunk may omit the header. Prefix context lines with a space, removals with `-` and additions with `+`. Only the last hunk may end with `*** End of File`.

<!-- {mcp.PatchOp} -->

### `RemoveOp`

[CLI example for `prepare remove`](/mdrefit/guides/cli-workflows/#remove-content)

<!-- {mcp.RemoveOp} -->

### `UpdateOp`

[CLI example for `prepare update`](/mdrefit/guides/cli-workflows/#scoped-updates-and-contextual-edits)

For `"heading"`, omitting `repair_links` enables link repair. Set it to `false` to opt out. For other scopes, omit it. Setting `scope` to `"all"` on a section requires `old`.

<!-- {mcp.UpdateOp} -->

### `UpdateScope`

See [scoped updates](/mdrefit/guides/cli-workflows/#scoped-updates-and-contextual-edits) for what each scope matches.

<!-- {mcp.UpdateScope} -->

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
