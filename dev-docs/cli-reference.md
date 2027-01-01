<!-- Generated from src/mdrefit/cli/commands.py by just docs. -->

# mdrefit

```console
mdrefit [GLOBAL OPTIONS] COMMAND [OPTIONS]
```

Inspect and refactor Markdown documents.

## Global options and commands

Global options apply to every command. See the [CLI and MCP design](./cli-mcp-design.md) for ordered steps, object queries and edit history.

**Parameters**:

- `--workspace, -W STR`: Workspace root directory (overrides `MCP_WORKSPACE_ROOT` and cwd).
- `--error-format CHOICE`: Stderr diagnostic format (human or json). _[choices: human, json]_ _[default: human]_
- `--color CHOICE`: ANSI color policy (auto, always, or never). _[choices: auto, always, never]_ _[default: auto]_

**Inspect**:

- [`query`](#mdrefit-query): Inspect a live path, saved edit or path within it (e.g. -1/docs).

**Edit**:

- [`prepare`](#mdrefit-prepare): Plan ordered steps with + or pass a JSON array with --from-json.

**Transactions**:

- [`apply`](#mdrefit-apply): Apply a pending or undone edit, or verify a committed one. Retry by full ID.
- [`gc`](#mdrefit-gc): Remove old history and compact the database. Skip busy edits and leave workspace files intact.
- [`status`](#mdrefit-status): List retained edits by creation time, newest first. Busy means a held lock, incomplete means an interrupted write.
- [`undo`](#mdrefit-undo): Reverse a committed edit or mark a pending edit undone. Keep the ID for retries and reapplication.

**Server**:

- [`mcp`](#mdrefit-mcp): Start the FastMCP stdio server.

## mdrefit prepare

```console
mdrefit prepare STEP [+ STEP ...] [OPTIONS]
mdrefit prepare --from-json FILE [OPTIONS]
```

Plan ordered steps with + or pass a JSON array with --from-json.

**Commands**:

- [`copy`](#mdrefit-prepare-copy): Copy entries. Merging into an existing page keeps the source.
- [`insert`](#mdrefit-prepare-insert): Insert a section, new file, frontmatter or reference definitions.
- [`move`](#mdrefit-prepare-move): Move or rename entries. Merging into an existing page removes the source on apply.
- [`remove`](#mdrefit-prepare-remove): Remove directories, files, sections, frontmatter or reference definitions.
- [`update`](#mdrefit-prepare-update): Prepare scoped, contextual, or whole-fragment text replacements.

**Parameters**:

- `--from-json STR`: Read a nonempty JSON array of move/copy/insert/remove/update operation objects from file or '-'.
- `--result STR`: jq expression over the prepared edit. Use -s within a step to generate content.
- `--max-lines INT`: Limit trimmed diffs to 1-500 lines (default 40).
- `--format, -F CHOICE`: Defaults to text on a terminal and ndjson when redirected. Use patch without --result to export the complete edit. _[choices: text, ndjson, json, table, patch, raw]_

### Shared step options

The position of `--from-json` determines the input. `prepare --from-json FILE` reads an array of operations. `prepare move --from-json FILE --to DESTINATION` reads paths for one step.

| Option | Applies to | Meaning |
| - | - | - |
| `--to STR` | move, copy | Destination virtual path. |
| `--before STR` | move, copy, insert | Sibling heading segment to insert before (e.g. '## Setup'). |
| `--no-repair-links` | move, copy, insert | Opt out of automatic inbound and rebased link repair. _[default: False]_ |
| `--include-ignored STR` | move, copy, insert, remove, update | Glob bypassing .gitignore for discovery and backlink scans. |
| `--from-json STR` | move, copy, remove, update | Read a JSON array or NDJSON stream of path strings from file or '-'. |
| `--from-lines STR` | move, copy, remove, update | Read one virtual path per line from a file or '-'. Preserve spaces and skip empty lines. |
| `--select, -s STR` | copy, insert, update | Generate text from jq string results in the current draft. |
| `--from STR` | insert, update | Draft path to query with --select. |

### mdrefit prepare move

```console
mdrefit prepare move SOURCE DESTINATION [OPTIONS]
mdrefit prepare move SOURCES... --to DESTINATION [OPTIONS]
mdrefit prepare move --from-json FILE --to DESTINATION [OPTIONS]
mdrefit prepare move --from-lines FILE --to DESTINATION [OPTIONS]
```

Move or rename entries. Merging into an existing page removes the source on apply.

**Arguments**:

- `SOURCES`: Pass SOURCE DESTINATION for one pair or use --to for multiple sources.

### mdrefit prepare copy

```console
mdrefit prepare copy SOURCE DESTINATION [OPTIONS]
mdrefit prepare copy SOURCES... --to DESTINATION [OPTIONS]
mdrefit prepare copy --from-json FILE --to DESTINATION [OPTIONS]
mdrefit prepare copy --from-lines FILE --to DESTINATION [OPTIONS]
```

Copy entries. Merging into an existing page keeps the source.

**Arguments**:

- `SOURCES`: Pass SOURCE DESTINATION for one pair or use --to for multiple sources.

### mdrefit prepare insert

```console
mdrefit prepare insert [OPTIONS] DESTINATION
```

Insert a section, new file, frontmatter or reference definitions.

**Parameters**:

- `DESTINATION, --destination`: Target section, new file, frontmatter or @references path. **[required]**
- `--content STR`: Markdown or frontmatter text.
- `--content-file STR`: Read content from file or '-'.

### mdrefit prepare remove

```console
mdrefit prepare remove TARGETS... [OPTIONS]
mdrefit prepare remove --from-json FILE [OPTIONS]
mdrefit prepare remove --from-lines FILE [OPTIONS]
```

Remove directories, files, sections, frontmatter or reference definitions.

**Arguments**:

- `TARGETS`: Target directories, files, sections, frontmatter or @references.

### mdrefit prepare update

```console
mdrefit prepare update TARGETS... --scope CHOICE [OPTIONS]
mdrefit prepare update --from-json FILE --scope CHOICE [OPTIONS]
mdrefit prepare update --from-lines FILE --scope CHOICE [OPTIONS]
```

Prepare scoped, contextual, or whole-fragment text replacements.

**Arguments**:

- `TARGETS`: Target Markdown documents, sections, frontmatter or @references.

**Parameters**:

- `--scope CHOICE`: Choose what to replace. For sections, all includes descendants and body stops at the first child heading. Use prose for visible text, heading for titles or levels and file_link for destination paths. **[required]** _[choices: all, prose, body, heading, file_link]_
- `--old STR`: Text to replace.
- `--old-file STR`: Read search text from file or '-'.
- `--new STR`: Replacement text.
- `--new-file STR`: Read replacement text from file or '-'.
- `--before-context STR`: Required preceding context.
- `--after-context STR`: Required following context.
- `--unique`: Require exactly one match. _[default: False]_
- `--no-repair-links`: Opt out of automatic link repair (valid only with --scope heading). _[default: False]_

## mdrefit query

```console
mdrefit query [ROOT] [OPTIONS]
```

Inspect a live path, saved edit or path within it (e.g. -1/docs).

**Parameters**:

- `ROOT, --root`: Live path, ID[/path] or -1[/path]. Use / or \ between segments. Prefix ./ to force a live path. _[default: ""]_
- `--no-ignore, -I`: Disable .gitignore rules (.git/ is still excluded). _[default: False]_
- `--exclude, -E STR...`: Workspace-relative exclusion glob (repeatable). _[default: ()]_
- `--max-lines INT`: Excerpt size for .trimmed on edits, 1-500 lines (default 40).
- `--select, -s STR`: jq expression over the addressed object. Use keys for field names or describe for a summary and field types. Use traverse_fs for the file tree or 'traverse | sections' for headings.
- `--arg STR STR...`: String jq var (NAME VALUE). _[default: ()]_
- `--argjson STR STR...`: JSON jq var (NAME JSON). _[default: ()]_
- `--format, -F CHOICE`: Defaults to text on a terminal and ndjson when redirected. Use raw for one complete scalar or patch for a complete edit. _[choices: text, ndjson, json, table, patch, raw]_
- `--limit INT`: Return at most N results. Omit to see them all. Only MCP supports paging.
- `--exit-status, -e`: Exit 3 when zero records match. _[default: False]_
- `--fail-if-any`: Exit 4 on any result (incomplete audits still exit 5 without results). _[default: False]_

## mdrefit apply

```console
mdrefit apply [OPTIONS] EDIT-ID
```

Apply a pending or undone edit, or verify a committed one. Retry by full ID.

**Parameters**:

- `EDIT-ID, --edit-id`: Full ID (8 lowercase hex digits), unique 3-7 hex prefix or position (-1 is newest by creation time). **[required]**
- `--format, -F CHOICE`: Defaults to text on a terminal and ndjson when redirected. _[choices: text, ndjson, json]_

## mdrefit undo

```console
mdrefit undo [OPTIONS] EDIT-ID
```

Reverse a committed edit or mark a pending edit undone. Keep the ID for retries and reapplication.

**Parameters**:

- `EDIT-ID, --edit-id`: Full ID (8 lowercase hex digits), unique 3-7 hex prefix or position (-1 is newest by creation time). **[required]**
- `--format, -F CHOICE`: Defaults to text on a terminal and ndjson when redirected. _[choices: text, ndjson, json]_

## mdrefit status

```console
mdrefit status [OPTIONS]
```

List retained edits by creation time, newest first. Busy means a held lock, incomplete means an interrupted write.

**Parameters**:

- `--limit, -n INT`: Show the newest N edits plus all busy and incomplete edits. Use 0 for all. Defaults: 5 for text and table, 0 for JSON and NDJSON.
- `--all`: List records across all workspaces. _[default: False]_
- `--format, -F CHOICE`: Defaults to text on a terminal and ndjson when redirected. _[choices: text, ndjson, json, table]_

## mdrefit gc

```console
mdrefit gc [OPTIONS]
```

Remove old history and compact the database. Skip busy edits and leave workspace files intact.

**Parameters**:

- `--all`: Sweep records across all workspaces. _[default: False]_
- `--older-than STR`: Time since last state change as Ns, Nm, Nh, or Nd (default 1d). Use 0s to clear all eligible history, including incomplete diagnostics.
- `--format, -F CHOICE`: Defaults to text on a terminal and ndjson when redirected. _[choices: text, ndjson, json]_

## mdrefit mcp

```console
mdrefit mcp [OPTIONS]
```

Start the FastMCP stdio server.

**Parameters**:

- `--workspace-tool`: Enable the workspace tool for sessions without an associated workspace. _[default: False]_
- `--skill`: Expose the bundled mdrefit skill and its references over MCP. _[default: False]_

See [output streams](../README.md#cli-results) and [exit codes](../docs/src/content/docs/reference/cli.md#exit-codes).
