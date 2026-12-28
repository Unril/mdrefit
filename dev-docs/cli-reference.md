<!-- Generated from src/mdrefit/cli/commands.py by just docs. -->

# mdrefit

```console
mdrefit COMMAND [OPTIONS]
```

Inspect and refactor Markdown documents.

Global options apply to every command. See the [CLI and MCP design](./cli-mcp-design.md) for ordered steps, views and edit history.

## Table of Contents

- [`prepare`](#mdrefit-prepare)
  - [`move`](#mdrefit-prepare-move)
  - [`copy`](#mdrefit-prepare-copy)
  - [`insert`](#mdrefit-prepare-insert)
  - [`remove`](#mdrefit-prepare-remove)
  - [`update`](#mdrefit-prepare-update)
- [`query`](#mdrefit-query)
- [`check-links`](#mdrefit-check-links)
- [`apply`](#mdrefit-apply)
- [`undo`](#mdrefit-undo)
- [`status`](#mdrefit-status)
- [`gc`](#mdrefit-gc)
- [`mcp`](#mdrefit-mcp)

**Parameters**:

- `--workspace, -W STR`: Workspace root directory (overrides `MCP_WORKSPACE_ROOT` and cwd).
- `--error-format CHOICE`: Stderr diagnostic format (human or json). _[choices: human, json]_ _[default: human]_
- `--color CHOICE`: ANSI color policy (auto, always, or never). _[choices: auto, always, never]_ _[default: auto]_

**Inspect**:

- [`check-links`](#mdrefit-check-links): Audit Markdown files for broken local links and heading fragments.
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

- `--from-json STR`: Read a nonempty JSON array of operations from file or '-'.
- `--view VIEW`: Review template (default files; patch implies diff). _[choices: outline, links, backlinks, broken-links, frontmatter, raw, stats, files, ops, diff, trimmed]_
- `--max-lines INT`: Limit trimmed diffs to 1-500 lines (default 40).
- `--format, -F CHOICE`: Export the whole edit with patch. _[choices: ndjson, json, table, plain, text, patch]_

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

**Parameters**:

- `--to STR`: Destination virtual path.
- `--before STR`: Sibling heading segment to insert before (e.g. '## Setup').
- `--no-repair-links`: Opt out of automatic inbound and rebased link repair. _[default: False]_
- `--include-ignored STR`: Glob bypassing .gitignore for discovery and backlink scans.
- `--from-json STR`: Read a JSON array or NDJSON stream of path strings from file or '-'.
- `--from-lines STR`: Read one virtual path per line from a file or '-'. Preserve spaces and skip empty lines.
- `--view VIEW`: Review template (default files; patch implies diff). _[choices: outline, links, backlinks, broken-links, frontmatter, raw, stats, files, ops, diff, trimmed]_
- `--max-lines INT`: Limit trimmed diffs to 1-500 lines (default 40).
- `--format, -F CHOICE`: Export the whole edit with patch. _[choices: ndjson, json, table, plain, text, patch]_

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

**Parameters**:

- `--select, -s STR`: Generate text from jq string results in the current draft.
- `--to STR`: Destination virtual path.
- `--before STR`: Sibling heading segment to insert before (e.g. '## Setup').
- `--no-repair-links`: Opt out of automatic inbound and rebased link repair. _[default: False]_
- `--include-ignored STR`: Glob bypassing .gitignore for discovery and backlink scans.
- `--from-json STR`: Read a JSON array or NDJSON stream of path strings from file or '-'.
- `--from-lines STR`: Read one virtual path per line from a file or '-'. Preserve spaces and skip empty lines.
- `--view VIEW`: Review template (default files; patch implies diff). _[choices: outline, links, backlinks, broken-links, frontmatter, raw, stats, files, ops, diff, trimmed]_
- `--max-lines INT`: Limit trimmed diffs to 1-500 lines (default 40).
- `--format, -F CHOICE`: Export the whole edit with patch. _[choices: ndjson, json, table, plain, text, patch]_

### mdrefit prepare insert

```console
mdrefit prepare insert [OPTIONS] DESTINATION
```

Insert a section, new file, frontmatter or reference definitions.

**Parameters**:

- `DESTINATION, --destination`: Target section, new file, frontmatter or @references path. **[required]**
- `--from STR`: Draft path to query with --select.
- `--select, -s STR`: Generate text from jq string results in the current draft.
- `--before STR`: Sibling heading segment to insert before (e.g. '## Setup').
- `--content STR`: Markdown or frontmatter text.
- `--content-file STR`: Read content from file or '-'.
- `--no-repair-links`: Opt out of automatic inbound and rebased link repair. _[default: False]_
- `--include-ignored STR`: Glob bypassing .gitignore for discovery and backlink scans.
- `--view VIEW`: Review template (default files; patch implies diff). _[choices: outline, links, backlinks, broken-links, frontmatter, raw, stats, files, ops, diff, trimmed]_
- `--max-lines INT`: Limit trimmed diffs to 1-500 lines (default 40).
- `--format, -F CHOICE`: Export the whole edit with patch. _[choices: ndjson, json, table, plain, text, patch]_

### mdrefit prepare remove

```console
mdrefit prepare remove [OPTIONS] [ARGS...]
```

Remove directories, files, sections, frontmatter or reference definitions.

**Arguments**:

- `TARGETS`: Target directories, files, sections, frontmatter or @references.

**Parameters**:

- `--include-ignored STR`: Glob bypassing .gitignore for discovery and backlink scans.
- `--from-json STR`: Read a JSON array or NDJSON stream of path strings from file or '-'.
- `--from-lines STR`: Read one virtual path per line from a file or '-'. Preserve spaces and skip empty lines.
- `--view VIEW`: Review template (default files; patch implies diff). _[choices: outline, links, backlinks, broken-links, frontmatter, raw, stats, files, ops, diff, trimmed]_
- `--max-lines INT`: Limit trimmed diffs to 1-500 lines (default 40).
- `--format, -F CHOICE`: Export the whole edit with patch. _[choices: ndjson, json, table, plain, text, patch]_

### mdrefit prepare update

```console
mdrefit prepare update --scope CHOICE [OPTIONS] [ARGS...]
```

Prepare scoped, contextual, or whole-fragment text replacements.

**Arguments**:

- `TARGETS`: Target Markdown documents, sections, frontmatter or @references.

**Parameters**:

- `--from STR`: Draft path to query with --select.
- `--select, -s STR`: Generate text from jq string results in the current draft.
- `--scope CHOICE`: Replacement content scope. **[required]** _[choices: all, prose, body, heading, file_link]_
- `--old STR`: Text to replace.
- `--old-file STR`: Read search text from file or '-'.
- `--new STR`: Replacement text.
- `--new-file STR`: Read replacement text from file or '-'.
- `--before-context STR`: Required preceding context.
- `--after-context STR`: Required following context.
- `--unique`: Require exactly one match. _[default: False]_
- `--no-repair-links`: Opt out of automatic inbound and rebased link repair. _[default: False]_
- `--include-ignored STR`: Glob bypassing .gitignore for discovery and backlink scans.
- `--from-json STR`: Read a JSON array or NDJSON stream of path strings from file or '-'.
- `--from-lines STR`: Read one virtual path per line from a file or '-'. Preserve spaces and skip empty lines.
- `--view VIEW`: Review template (default files; patch implies diff). _[choices: outline, links, backlinks, broken-links, frontmatter, raw, stats, files, ops, diff, trimmed]_
- `--max-lines INT`: Limit trimmed diffs to 1-500 lines (default 40).
- `--format, -F CHOICE`: Export the whole edit with patch. _[choices: ndjson, json, table, plain, text, patch]_

## mdrefit query

```console
mdrefit query [OPTIONS] [ARGS]
```

Inspect a live path, saved edit or path within it (e.g. -1/docs).

**Parameters**:

- `ROOT, --root`: Live path, ID[/path] or -1[/path]. Prefix ./ to force a live path. _[default: ""]_
- `--max-depth, -d INT`: Limit filesystem traversal (0 stays at the root). Heading depth is separate.
- `--heading-depth INT`: Limit heading traversal (0 omits child headings). Selected fields can still require parsing.
- `--no-ignore, -I`: Disable .gitignore rules (.git/ is still excluded). _[default: False]_
- `--exclude, -E STR...`: Workspace-relative exclusion glob (repeatable). _[default: ()]_
- `--view VIEW`: Bare edit IDs default to files. Live and projected paths default to outline. _[choices: outline, links, backlinks, broken-links, frontmatter, raw, stats, files, ops, diff, trimmed]_
- `--max-lines INT`: Excerpt size for trimmed only (default 40).
- `--select, -s STR`: jq filter. Use `md_link` for Markdown links or toc for a contents list.
- `--slurp`: Collect flat records into one JSON array. _[default: False]_
- `--arg STR STR...`: String jq var (NAME VALUE). _[default: ()]_
- `--argjson STR STR...`: JSON jq var (NAME JSON). _[default: ()]_
- `--format, -F CHOICE`: Use text for outlines, plain for strings and patch for a complete edit. _[choices: ndjson, json, table, plain, text, patch]_
- `--context, -C CHOICE`: Show 0-3 lines per heading in tree output. Requires outline without --select or --slurp. _[choices: 0, 1, 2, 3]_ _[default: 0]_
- `--limit INT`: Max records returned.
- `--exit-status, -e`: Exit 3 when zero records match. _[default: False]_

## mdrefit check-links

```console
mdrefit check-links [OPTIONS] [ARGS]
```

Audit Markdown files for broken local links and heading fragments.

**Parameters**:

- `ROOT, --root`: Live path to audit. _[default: ""]_
- `--no-ignore, -I`: Disable .gitignore rules (.git/ is still excluded). _[default: False]_
- `--exclude, -E STR...`: Workspace-relative exclusion glob (repeatable). _[default: ()]_
- `--format, -F CHOICE`: Format: text or json. _[choices: text, json]_

## mdrefit apply

```console
mdrefit apply [OPTIONS] EDIT-ID
```

Apply a pending or undone edit, or verify a committed one. Retry by full ID.

**Parameters**:

- `EDIT-ID, --edit-id`: Full ID (8 lowercase hex digits), unique 3-7 hex prefix or position (-1 is newest by creation time). **[required]**
- `--format, -F CHOICE`: Output format (text or json). _[choices: text, json]_ _[default: text]_

## mdrefit undo

```console
mdrefit undo [OPTIONS] EDIT-ID
```

Reverse a committed edit or mark a pending edit undone. Keep the ID for retries and reapplication.

**Parameters**:

- `EDIT-ID, --edit-id`: Full ID (8 lowercase hex digits), unique 3-7 hex prefix or position (-1 is newest by creation time). **[required]**
- `--format, -F CHOICE`: Output format (text or json). _[choices: text, json]_ _[default: text]_

## mdrefit status

```console
mdrefit status [OPTIONS]
```

List retained edits by creation time, newest first. Busy means a held lock, incomplete means an interrupted write.

**Parameters**:

- `--limit, -n INT`: Show the newest N edits plus all busy and incomplete edits. Use 0 for all. Defaults: 5 for tables, 0 for JSON.
- `--all`: List records across all workspaces. _[default: False]_
- `--format, -F CHOICE`: Output format (table or json). _[choices: table, json]_

## mdrefit gc

```console
mdrefit gc [OPTIONS]
```

Remove old history and compact the database. Skip busy edits and leave workspace files intact.

**Parameters**:

- `--all`: Sweep records across all workspaces. _[default: False]_
- `--older-than STR`: Time since last state change (default 1d). Use 0s to clear all eligible history, including incomplete diagnostics.
- `--format, -F CHOICE`: Output format (text or json). _[choices: text, json]_ _[default: text]_

## mdrefit mcp

```console
mdrefit mcp
```

Start the FastMCP stdio server.

See [CLI results](../README.md#cli-results) for output streams and exit codes.
