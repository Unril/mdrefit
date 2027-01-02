---
title: CLI Reference
description: Command syntax, options and exit codes for mdrefit.
---

```console
mdrefit [GLOBAL OPTIONS] COMMAND [OPTIONS]
```

Inspect and refactor Markdown documents.

## Global options and commands

Put global options before the command, as in `mdrefit -W ./project query docs`. See [virtual paths](/mdrefit/concepts/virtual-paths/) for selecting a section and [output formats](/mdrefit/reference/output-formats/) for choosing a format.

| Command | Purpose |
| - | - |
| [`query`](#mdrefit-query) | Inspect a path or review a saved edit. |
| [`help`](#mdrefit-help) | Run `mdrefit help jq` to browse the offline jq reference. |
| [`prepare`](#mdrefit-prepare) | Plan one or more steps and preview the changes. |
| [`apply`](#mdrefit-apply) | Write a prepared edit or verify a previous apply. |
| [`undo`](#mdrefit-undo) | Reverse a committed edit or mark a pending edit undone. |
| [`status`](#mdrefit-status) | List retained edits by creation time, newest first. |
| [`gc`](#mdrefit-gc) | Remove old history and compact the database. |
| [`mcp`](#mdrefit-mcp) | Start the FastMCP stdio server. |

- `--workspace, -W DIR`: Workspace root directory (overrides `MCP_WORKSPACE_ROOT` and cwd).
- `--error-format CHOICE`: Format diagnostics on stderr. _[choices: human, json]_ _[default: human]_
- `--color CHOICE`: Control ANSI colors. _[choices: auto, always, never]_ _[default: auto]_

## mdrefit query

[Examples](/mdrefit/guides/querying-with-jq/#your-first-query)

```console
mdrefit query [ROOT] [OPTIONS]
```

Inspect a path or review a saved edit.

Use a live path, a saved edit or a path within an edit such as `-1/docs`.

Run `mdrefit help jq` for fields, functions and examples.

**Query input**:

- [`ROOT, --root`](/mdrefit/reference/query-fields/#choose-the-root): Live path, `ID[/path]` or `-1[/path]`. Omit for the workspace root. Use `/` or `\` between segments. Prefix with `./` to force a live path. Use `guide.md#setup` for a heading unless that filename exists.
- `--no-ignore, -I`: Disable `.gitignore` rules. Keep excluding `.git/`.
- `--exclude, -E GLOB...`: Workspace-relative exclusion glob (repeatable).

**Selection**:

- [`--select, -s EXPR`](/mdrefit/reference/query-fields/): jq expression over the addressed object. Use `keys` for field names or `describe` for a summary and field types. Use `traverse_fs` for the file tree or `traverse | sections` for headings.
- `--arg NAME VALUE`: Bind a jq variable to a string (repeatable).
- `--argjson NAME JSON`: Bind a jq variable to a parsed JSON value (repeatable).

**Output**:

- [`--max-lines LINES`](/mdrefit/reference/query-fields/#trimmed): Excerpt size for `.trimmed` on edits, 1-500 lines (default 40).
- [`--format, -F FORMAT`](/mdrefit/reference/output-formats/#choose-a-format): Defaults to `text` on a terminal and `ndjson` when redirected. Use `raw` for one complete scalar or `patch` for a complete edit. _[choices: text, ndjson, json, table, patch, raw]_
- [`--limit N`](/mdrefit/reference/output-formats/#limit-reviews-and-history): Return at most N results. Omit to see them all. Only MCP supports paging.

**Exit status**:

- `--exit-status, -e`: Exit 3 when zero records match.
- `--fail-if-any`: Exit 4 on any result (incomplete audits still exit 5 without results).

## mdrefit help

Look up [jq fields and helpers](/mdrefit/reference/query-fields/) offline. Try `mdrefit help jq .backlinks` for a field or `mdrefit help jq toc` for all overloads.

```console
mdrefit help jq [TOPIC]
```

Run `mdrefit help jq` to browse the offline jq reference.

**Arguments**:

- `REFERENCE`: Show the jq overview. **[required]** _[choices: jq]_
- `TOPIC`: Use fields, functions, examples, a field such as .path or a function such as traverse.

## mdrefit prepare

[Examples](/mdrefit/guides/cli-workflows/#combine-operations-in-one-edit) · [MCP `prepare_edit`](/mdrefit/reference/mcp-tools/#prepare_edit)

Choose a step to [move](#mdrefit-prepare-move), [copy](#mdrefit-prepare-copy), [insert](#mdrefit-prepare-insert), [remove](#mdrefit-prepare-remove) or [update](#mdrefit-prepare-update) content.

```console
mdrefit prepare STEP [+ STEP ...] [OPTIONS]
mdrefit prepare --from-json FILE [OPTIONS]
```

Plan one or more steps and preview the changes.

Join steps with a standalone `+` or pass a JSON array with `--from-json`. JSON input accepts the same operations as MCP `prepare_edit` except `patch`. Each operation also accepts `include_ignored_glob`. For `update`, you can also set `before_context`, `after_context` and `unique`.

**Options**:

- [`--from-json FILE`](/mdrefit/guides/cli-workflows/#compose-shell-pipelines): Read a nonempty JSON array of operations from a file or `-` for stdin.

**Preview**:

- [`--result EXPR`](/mdrefit/reference/query-fields/#edit-fields): jq expression over the prepared edit. Use `-s` within a step to generate content.
- [`--max-lines LINES`](/mdrefit/reference/query-fields/#trimmed): Limit trimmed diffs to 1-500 lines (default 40).
- [`--format, -F FORMAT`](/mdrefit/reference/output-formats/#choose-a-format): Defaults to `text` on a terminal and `ndjson` when redirected. Use `patch` without `--result` to export the complete edit. _[choices: text, ndjson, json, table, patch, raw]_

The position of `--from-json` determines the input. `prepare --from-json FILE` reads an array of operations. `prepare move --from-json FILE --to DESTINATION` reads paths for one step.

### mdrefit prepare move

[Examples](/mdrefit/guides/cli-workflows/#rename-a-file-or-directory)

```console
mdrefit prepare move SOURCE DESTINATION [OPTIONS]
mdrefit prepare move SOURCES... --to DESTINATION [OPTIONS]
mdrefit prepare move --from-json FILE --to DESTINATION [OPTIONS]
mdrefit prepare move --from-lines FILE --to DESTINATION [OPTIONS]
```

Move or rename entries.

Merging into an existing page removes the source on apply.

**Arguments**:

- `SOURCES`: Pass `SOURCE DESTINATION` for one pair or use `--to` for multiple sources.

**Options**:

- `--to DESTINATION`: Destination virtual path.
- [`--before SIBLING`](/mdrefit/guides/cli-workflows/#reorder-sections): Insert before a sibling heading such as `## Setup` or `guide.md#setup`.
- `--no-repair-links`: Opt out of automatic inbound and rebased link repair.
- `--include-ignored GLOB`: Glob bypassing `.gitignore` for discovery and backlink scans.
- [`--from-json FILE`](/mdrefit/guides/cli-workflows/#compose-shell-pipelines): Read a JSON array or NDJSON stream of path strings from a file or `-` for stdin.
- `--from-lines FILE`: Read one virtual path per line from a file or `-` for stdin. Preserve spaces and skip empty lines.

### mdrefit prepare copy

[Examples](/mdrefit/guides/cli-workflows/#copy-content)

```console
mdrefit prepare copy SOURCE DESTINATION [OPTIONS]
mdrefit prepare copy SOURCES... --to DESTINATION [OPTIONS]
mdrefit prepare copy --from-json FILE --to DESTINATION [OPTIONS]
mdrefit prepare copy --from-lines FILE --to DESTINATION [OPTIONS]
```

Copy entries.

Merging into an existing page keeps the source.

With `--select`, query each source in order against the current draft and write the resulting strings to the destination.

**Arguments**:

- `SOURCES`: Pass `SOURCE DESTINATION` for one pair or use `--to` for multiple sources.

**Options**:

- [`--select, -s EXPR`](/mdrefit/reference/query-fields/): Generate text from jq string results in the current draft.
- `--to DESTINATION`: Destination virtual path.
- [`--before SIBLING`](/mdrefit/guides/cli-workflows/#reorder-sections): Insert before a sibling heading such as `## Setup` or `guide.md#setup`.
- `--no-repair-links`: Opt out of automatic inbound and rebased link repair.
- `--include-ignored GLOB`: Glob bypassing `.gitignore` for discovery and backlink scans.
- [`--from-json FILE`](/mdrefit/guides/cli-workflows/#compose-shell-pipelines): Read a JSON array or NDJSON stream of path strings from a file or `-` for stdin.
- `--from-lines FILE`: Read one virtual path per line from a file or `-` for stdin. Preserve spaces and skip empty lines.

### mdrefit prepare insert

[Examples](/mdrefit/guides/cli-workflows/#insert-sections-and-manage-frontmatter)

```console
mdrefit prepare insert [OPTIONS] DESTINATION
```

Insert a section, new file, frontmatter or reference definitions.

Use `--from` and `--select` together to generate text instead of passing `--content` or `--content-file`. If no content source is specified, read piped text when stdin is free.

**Parameters**:

- `DESTINATION, --destination`: Target section, new file, frontmatter or `@references` path. **[required]**
- `--from ROOT`: Draft path to query with `--select`.
- [`--select, -s EXPR`](/mdrefit/reference/query-fields/): Generate text from jq string results in the current draft.
- [`--before SIBLING`](/mdrefit/guides/cli-workflows/#reorder-sections): Insert before a sibling heading such as `## Setup` or `guide.md#setup`.
- `--content TEXT`: Markdown or frontmatter text.
- `--content-file FILE`: Read content from a file or `-` for stdin.
- `--no-repair-links`: Opt out of automatic inbound and rebased link repair.
- `--include-ignored GLOB`: Glob bypassing `.gitignore` for discovery and backlink scans.

### mdrefit prepare remove

[Examples](/mdrefit/guides/cli-workflows/#remove-content)

```console
mdrefit prepare remove TARGETS... [OPTIONS]
mdrefit prepare remove --from-json FILE [OPTIONS]
mdrefit prepare remove --from-lines FILE [OPTIONS]
```

Remove directories, files, sections, frontmatter or reference definitions.

**Arguments**:

- `TARGETS`: Target directories, files, sections, frontmatter or `@references`.

**Options**:

- `--include-ignored GLOB`: Glob bypassing `.gitignore` for discovery and backlink scans.
- [`--from-json FILE`](/mdrefit/guides/cli-workflows/#compose-shell-pipelines): Read a JSON array or NDJSON stream of path strings from a file or `-` for stdin.
- `--from-lines FILE`: Read one virtual path per line from a file or `-` for stdin. Preserve spaces and skip empty lines.

### mdrefit prepare update

[Examples](/mdrefit/guides/cli-workflows/#scoped-updates-and-contextual-edits)

```console
mdrefit prepare update TARGETS... --scope SCOPE [OPTIONS]
mdrefit prepare update --from-json FILE --scope SCOPE [OPTIONS]
mdrefit prepare update --from-lines FILE --scope SCOPE [OPTIONS]
```

Replace text within a chosen scope.

Use `--from` and `--select` together to generate a replacement instead of passing `--new` or `--new-file`. If no replacement source is specified, read piped text when stdin is free.

Use `--old` or `--old-file` for a literal match. Omit both to replace the whole fragment with `body` or `heading`, or with `all` on a document, frontmatter or reference block.

Search text is required for `prose`, `file_link` and `all` on a section.

**Targets**:

- `TARGETS`: Target Markdown documents, sections, frontmatter or `@references`.
- `--include-ignored GLOB`: Glob bypassing `.gitignore` for discovery and backlink scans.
- [`--from-json FILE`](/mdrefit/guides/cli-workflows/#compose-shell-pipelines): Read a JSON array or NDJSON stream of path strings from a file or `-` for stdin.
- `--from-lines FILE`: Read one virtual path per line from a file or `-` for stdin. Preserve spaces and skip empty lines.

**Replacement**:

- `--from ROOT`: Draft path to query with `--select`.
- [`--select, -s EXPR`](/mdrefit/reference/query-fields/): Generate text from jq string results in the current draft.
- `--new TEXT`: Replacement text.
- `--new-file FILE`: Read replacement text from a file or `-` for stdin.

**Matching**:

- [`--scope SCOPE`](/mdrefit/guides/cli-workflows/#scoped-updates-and-contextual-edits): For sections, `all` includes descendants and `body` stops at the first child heading. Use `prose` for visible text, `heading` for titles or levels and `file_link` for destination paths. **[required]** _[choices: all, prose, body, heading, file_link]_
- `--old TEXT`: Text to replace.
- `--old-file FILE`: Read search text from a file or `-` for stdin.
- `--before-context TEXT`: Required preceding context.
- `--after-context TEXT`: Required following context.
- `--unique`: Require exactly one match.

**Link repair**:

- `--no-repair-links`: Opt out of automatic link repair (valid only with `--scope heading`).

## mdrefit apply

[Examples](/mdrefit/guides/getting-started/#preview-apply-and-undo-an-edit)

```console
mdrefit apply [OPTIONS] EDIT-ID
```

Write a prepared edit or verify a previous apply.

Prefer the full ID for retries so a newer edit cannot change the target.

**Parameters**:

- [`EDIT-ID, --edit-id`](/mdrefit/concepts/safety-and-transactions/#choose-the-right-edit): Full ID (8 lowercase hex digits), unique 3-7 hex prefix or position (-1 is newest by creation time). **[required]**
- [`--format, -F FORMAT`](/mdrefit/reference/output-formats/#choose-a-format): Defaults to `text` on a terminal and `ndjson` when redirected. _[choices: text, ndjson, json]_

## mdrefit undo

[Examples](/mdrefit/guides/getting-started/#preview-apply-and-undo-an-edit)

```console
mdrefit undo [OPTIONS] EDIT-ID
```

Reverse a committed edit or mark a pending edit undone.

Keep the ID for retries and reapplication.

**Parameters**:

- [`EDIT-ID, --edit-id`](/mdrefit/concepts/safety-and-transactions/#choose-the-right-edit): Full ID (8 lowercase hex digits), unique 3-7 hex prefix or position (-1 is newest by creation time). **[required]**
- [`--format, -F FORMAT`](/mdrefit/reference/output-formats/#choose-a-format): Defaults to `text` on a terminal and `ndjson` when redirected. _[choices: text, ndjson, json]_

## mdrefit status

[Examples](/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches)

```console
mdrefit status [OPTIONS]
```

List retained edits by creation time, newest first.

Busy means a held lock, incomplete means an interrupted write.

**Options**:

- [`--limit, -n N`](/mdrefit/reference/output-formats/#limit-reviews-and-history): Show the newest N edits plus all busy and incomplete edits. Use 0 for all. Defaults: 5 for text and table, 0 for JSON and NDJSON.
- `--all`: List records across all workspaces.
- [`--format, -F FORMAT`](/mdrefit/reference/output-formats/#choose-a-format): Defaults to `text` on a terminal and `ndjson` when redirected. _[choices: text, ndjson, json, table]_

## mdrefit gc

[Examples](/mdrefit/concepts/safety-and-transactions/#manage-saved-edits)

```console
mdrefit gc [OPTIONS]
```

Remove old history and compact the database.

Skip busy edits and leave workspace files intact.

**Options**:

- `--all`: Sweep records across all workspaces.
- `--older-than DURATION`: Time since last state change as Ns, Nm, Nh, or Nd (default 1d). Use 0s to clear all eligible history, including incomplete diagnostics.
- [`--format, -F FORMAT`](/mdrefit/reference/output-formats/#choose-a-format): Defaults to `text` on a terminal and `ndjson` when redirected. _[choices: text, ndjson, json]_

## mdrefit mcp

[Examples](/mdrefit/guides/mcp-setup/)

```console
mdrefit mcp [OPTIONS]
```

Start the FastMCP stdio server.

**Options**:

- `--workspace-tool`: Enable the workspace tool for sessions without an associated workspace.
- `--skill`: Expose the bundled mdrefit skill and its references over MCP.

## Exit codes

| Exit | Meaning |
| -: | - |
| `0` | Success, including a no-op or a verified `apply` retry |
| `1` | File, symlink or storage failure (`STORE_ERROR`, `SYMLINK_UNSUPPORTED`, `DECODE_ERROR`, `IO_ERROR`, `FILE_TOO_LARGE`, `UNSUPPORTED_LINE_ENDINGS`), including `WRITE_FAILED` and `EDIT_INCOMPLETE` |
| `2` | Invalid input, such as a bad flag, JSON value, glob, or `StorageErrorCode` path/workspace error (`PATH_RESERVED`, `PATH_OUTSIDE_WORKSPACE`, `INVALID_WORKSPACE`) |
| `3` | Conflict (`missing`, `ambiguous`, `occupied`, `modified`, `constraint`, including an ambiguous edit ID, `FILE_CHANGED` or `UNDO_FILE_CHANGED`), `EDIT_EXPIRED`, `WORKSPACE_BUSY` or no results with `-e` |
| `4` | `--fail-if-any` found at least one result |
| `5` | The link audit skipped paths |
| `130` | Interrupted by Ctrl+C (`SIGINT`) |

For a completed query, a match with `--fail-if-any` takes precedence over skipped paths. Skipped paths take precedence over an empty result with `-e`.
