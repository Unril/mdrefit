<!-- Generated from src/mdrefit/cli/commands.py by just docs. -->

# mdrefit

```console
mdrefit COMMAND [OPTIONS]
```

Inspect and refactor Markdown documents.

Global options apply to every command. See the [CLI and MCP design](./cli-mcp-design.md) for planned changes to edit history.

## Table of Contents

- [`prepare`](#mdrefit-prepare)
  - [`move`](#mdrefit-prepare-move)
  - [`copy`](#mdrefit-prepare-copy)
  - [`insert`](#mdrefit-prepare-insert)
  - [`remove`](#mdrefit-prepare-remove)
  - [`update`](#mdrefit-prepare-update)
  - [`patch`](#mdrefit-prepare-patch)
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
- [`query`](#mdrefit-query): Query VFS entries, frontmatter, links, backlinks, and headings.

**Edit**:

- [`prepare`](#mdrefit-prepare): Preview a new edit or review an existing one by ID, prefix or position.

**Transactions**:

- [`apply`](#mdrefit-apply): Apply a pending edit or verify a committed one. Retry by full ID.
- [`gc`](#mdrefit-gc): Sweep expired transaction records from ~/.mdrefit/state.db (or $MDREFIT_STATE_DIR/state.db) and compact with VACUUM.
- [`status`](#mdrefit-status): List recent live and `EDIT_INCOMPLETE` transactions in ~/.mdrefit/state.db (or $MDREFIT_STATE_DIR/state.db).
- [`undo`](#mdrefit-undo): Reverse a committed edit or discard a pending preview. Both remove the entry. Retry by full ID.

**Server**:

- [`mcp`](#mdrefit-mcp): Start the FastMCP stdio server.

## mdrefit prepare

```console
mdrefit prepare COMMAND [OPTIONS] [ARGS]
mdrefit prepare EDIT-ID [OPTIONS]
mdrefit prepare --from-json FILE [OPTIONS]
```

Preview a new edit or review an existing one by ID, prefix or position.

**Commands**:

- [`copy`](#mdrefit-prepare-copy): Copy entries. Merging into an existing page keeps the source.
- [`insert`](#mdrefit-prepare-insert): Prepare inserting a section, new file, or frontmatter interior.
- [`move`](#mdrefit-prepare-move): Move or rename entries. Merging into an existing page removes the source on apply.
- [`patch`](#mdrefit-prepare-patch): Apply V4A hunks to a document or section body in one preview. Unified diffs are unsupported as input.
- [`remove`](#mdrefit-prepare-remove): Prepare removing directories, files, frontmatter, or sections.
- [`update`](#mdrefit-prepare-update): Prepare scoped, contextual, or whole-fragment text replacements.

**Parameters**:

- `EDIT-ID, --edit-id`: Full ID (8 lowercase hex digits), unique 3-7 digit prefix or position (-1 is most recently updated).
- `--from-json STR`: Read one edit operation JSON object from file or '-'.
- `--diff CHOICE`: Preview detail level (default: files; full for -F patch). _[choices: stats, files, ops, trimmed, full]_
- `--file STR...`: Show only this file or directory (repeatable). Apply and undo affect the whole edit. _[default: ()]_
- `--max-lines INT`: Limit trimmed or full diffs to 1-500 lines (default 40).
- `--output-format, -F CHOICE`: Use patch for an uncapped unified diff. Omit --file. Binary content and directory entries are unsupported. _[choices: text, json, patch]_ _[default: text]_

### mdrefit prepare move

```console
mdrefit prepare move SOURCE DESTINATION [OPTIONS]
mdrefit prepare move SOURCES... --to DESTINATION [OPTIONS]
mdrefit prepare move --from-json FILE [--to DESTINATION] [OPTIONS]
mdrefit prepare move --from-lines FILE --to DESTINATION [OPTIONS]
```

Move or rename entries. Merging into an existing page removes the source on apply.

**Arguments**:

- `SOURCES`: Pass SOURCE DESTINATION for one pair or use --to for multiple sources.

**Parameters**:

- `--to STR`: Destination virtual path.
- `--before STR`: Sibling heading segment to insert before (e.g. '## Setup').
- `--drop-donor-frontmatter`: Allow dropping donor frontmatter on merge. _[default: False]_
- `--no-repair-links`: Opt out of automatic inbound and rebased link repair. _[default: False]_
- `--include-ignored STR`: Glob bypassing .gitignore for discovery and backlink scans.
- `--from-json STR`: Read JSON array or NDJSON records from file or '-'.
- `--from-lines STR`: Read one virtual path per line from a file or '-'. Preserve spaces and skip empty lines.
- `--diff CHOICE`: Preview detail level (default: files; full for -F patch). _[choices: stats, files, ops, trimmed, full]_
- `--file STR...`: Show only this file or directory (repeatable). Apply and undo affect the whole edit. _[default: ()]_
- `--max-lines INT`: Limit trimmed or full diffs to 1-500 lines (default 40).
- `--output-format, -F CHOICE`: Use patch for an uncapped unified diff. Omit --file. Binary content and directory entries are unsupported. _[choices: text, json, patch]_ _[default: text]_

### mdrefit prepare copy

```console
mdrefit prepare copy SOURCE DESTINATION [OPTIONS]
mdrefit prepare copy SOURCES... --to DESTINATION [OPTIONS]
mdrefit prepare copy --from-json FILE [--to DESTINATION] [OPTIONS]
mdrefit prepare copy --from-lines FILE --to DESTINATION [OPTIONS]
```

Copy entries. Merging into an existing page keeps the source.

**Arguments**:

- `SOURCES`: Pass SOURCE DESTINATION for one pair or use --to for multiple sources.

**Parameters**:

- `--to STR`: Destination virtual path.
- `--before STR`: Sibling heading segment to insert before (e.g. '## Setup').
- `--drop-donor-frontmatter`: Allow dropping donor frontmatter on merge. _[default: False]_
- `--no-repair-links`: Opt out of automatic inbound and rebased link repair. _[default: False]_
- `--include-ignored STR`: Glob bypassing .gitignore for discovery and backlink scans.
- `--from-json STR`: Read JSON array or NDJSON records from file or '-'.
- `--from-lines STR`: Read one virtual path per line from a file or '-'. Preserve spaces and skip empty lines.
- `--diff CHOICE`: Preview detail level (default: files; full for -F patch). _[choices: stats, files, ops, trimmed, full]_
- `--file STR...`: Show only this file or directory (repeatable). Apply and undo affect the whole edit. _[default: ()]_
- `--max-lines INT`: Limit trimmed or full diffs to 1-500 lines (default 40).
- `--output-format, -F CHOICE`: Use patch for an uncapped unified diff. Omit --file. Binary content and directory entries are unsupported. _[choices: text, json, patch]_ _[default: text]_

### mdrefit prepare insert

```console
mdrefit prepare insert [OPTIONS] DESTINATION
```

Prepare inserting a section, new file, or frontmatter interior.

**Parameters**:

- `DESTINATION, --destination`: Target section path, new file path, or frontmatter node. **[required]**
- `--before STR`: Sibling heading segment to insert before (e.g. '## Setup').
- `--content STR`: Markdown or frontmatter text.
- `--content-file STR`: Read content from file or '-'.
- `--no-repair-links`: Opt out of automatic inbound and rebased link repair. _[default: False]_
- `--include-ignored STR`: Glob bypassing .gitignore for discovery and backlink scans.
- `--diff CHOICE`: Preview detail level (default: files; full for -F patch). _[choices: stats, files, ops, trimmed, full]_
- `--file STR...`: Show only this file or directory (repeatable). Apply and undo affect the whole edit. _[default: ()]_
- `--max-lines INT`: Limit trimmed or full diffs to 1-500 lines (default 40).
- `--output-format, -F CHOICE`: Use patch for an uncapped unified diff. Omit --file. Binary content and directory entries are unsupported. _[choices: text, json, patch]_ _[default: text]_

### mdrefit prepare remove

```console
mdrefit prepare remove [OPTIONS] [ARGS...]
```

Prepare removing directories, files, frontmatter, or sections.

**Arguments**:

- `TARGETS`: Directory, file, frontmatter, or section virtual path(s) to target.

**Parameters**:

- `--include-ignored STR`: Glob bypassing .gitignore for discovery and backlink scans.
- `--from-json STR`: Read JSON array or NDJSON records from file or '-'.
- `--from-lines STR`: Read one virtual path per line from a file or '-'. Preserve spaces and skip empty lines.
- `--diff CHOICE`: Preview detail level (default: files; full for -F patch). _[choices: stats, files, ops, trimmed, full]_
- `--file STR...`: Show only this file or directory (repeatable). Apply and undo affect the whole edit. _[default: ()]_
- `--max-lines INT`: Limit trimmed or full diffs to 1-500 lines (default 40).
- `--output-format, -F CHOICE`: Use patch for an uncapped unified diff. Omit --file. Binary content and directory entries are unsupported. _[choices: text, json, patch]_ _[default: text]_

### mdrefit prepare update

```console
mdrefit prepare update --scope CHOICE [OPTIONS] [ARGS...]
```

Prepare scoped, contextual, or whole-fragment text replacements.

**Arguments**:

- `TARGETS`: Directory, file, frontmatter, or section virtual path(s) to target.

**Parameters**:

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
- `--from-json STR`: Read JSON array or NDJSON records from file or '-'.
- `--from-lines STR`: Read one virtual path per line from a file or '-'. Preserve spaces and skip empty lines.
- `--diff CHOICE`: Preview detail level (default: files; full for -F patch). _[choices: stats, files, ops, trimmed, full]_
- `--file STR...`: Show only this file or directory (repeatable). Apply and undo affect the whole edit. _[default: ()]_
- `--max-lines INT`: Limit trimmed or full diffs to 1-500 lines (default 40).
- `--output-format, -F CHOICE`: Use patch for an uncapped unified diff. Omit --file. Binary content and directory entries are unsupported. _[choices: text, json, patch]_ _[default: text]_

### mdrefit prepare patch

```console
mdrefit prepare patch [OPTIONS] TARGET
```

Apply V4A hunks to a document or section body in one preview. Unified diffs are unsupported as input.

**Parameters**:

- `TARGET, --target`: Document or section body virtual path to patch. **[required]**
- `--patch STR`: V4A patch text.
- `--patch-file STR`: Read V4A patch from file or '-'.
- `--diff CHOICE`: Preview detail level (default: files; full for -F patch). _[choices: stats, files, ops, trimmed, full]_
- `--file STR...`: Show only this file or directory (repeatable). Apply and undo affect the whole edit. _[default: ()]_
- `--max-lines INT`: Limit trimmed or full diffs to 1-500 lines (default 40).
- `--output-format, -F CHOICE`: Use patch for an uncapped unified diff. Omit --file. Binary content and directory entries are unsupported. _[choices: text, json, patch]_ _[default: text]_

## mdrefit query

```console
mdrefit query [OPTIONS] [ARGS]
```

Query VFS entries, frontmatter, links, backlinks, and headings.

Fields depend on entry `kind` (for example, `level`/`slug`/`title` on sections, `frontmatter` on documents, `size` on files): `path`, `kind`, `name`, `parent`, `fs_depth`, `heading_depth`, `stem`, `suffix`, `size`, `document`, `title`, `slug`, `level`, `occurrence`, `line`, `end_line`, `body_start`, `body_end`, `frontmatter`, `content`, `body`, `links`.

**Parameters**:

- `ROOT, --root`: Workspace-relative path to inspect (default: whole workspace). _[default: ""]_
- `--max-depth, -d INT`: Limit filesystem traversal (0 stays at the root). Heading depth is separate.
- `--heading-depth INT`: Limit heading traversal (0 omits child headings). Selected fields can still require parsing.
- `--no-ignore, -I`: Disable .gitignore rules (.git/ is still excluded). _[default: False]_
- `--exclude, -E STR...`: Workspace-relative exclusion glob (repeatable). _[default: ()]_
- `--template CHOICE`: Built-in query preset (accepts broken-links or broken_links). _[choices: broken-links, links, backlinks, frontmatter]_
- `--meta`: Scan fully and report counts and skipped paths on stderr. Unreadable documents can be skipped. _[default: False]_
- `--select, -s STR`: jq filter expression.
- `--slurp`: Collect flat records into one JSON array. _[default: False]_
- `--arg STR STR...`: String jq var (NAME VALUE). _[default: ()]_
- `--argjson STR STR...`: JSON jq var (NAME JSON). _[default: ()]_
- `--output-format, -F CHOICE`: Default to tree for terminal outlines, JSON for other terminal queries and --slurp, NDJSON for other pipes. _[choices: tree, ndjson, json, table, raw]_
- `--context, -C CHOICE`: Show 0-3 body lines per heading, skipping leading blanks. Positive values select tree output even on pipes and exclude --select, --slurp and --template. _[choices: 0, 1, 2, 3]_ _[default: 0]_
- `--limit INT`: Max records returned.
- `--exit-status, -e`: Exit 3 when zero records match. _[default: False]_

## mdrefit check-links

```console
mdrefit check-links [OPTIONS] [ARGS]
```

Audit Markdown files for broken local links and heading fragments.

**Parameters**:

- `ROOT, --root`: Workspace-relative path to inspect (default: whole workspace). _[default: ""]_
- `--no-ignore, -I`: Disable .gitignore rules (.git/ is still excluded). _[default: False]_
- `--exclude, -E STR...`: Workspace-relative exclusion glob (repeatable). _[default: ()]_
- `--output-format, -F CHOICE`: Format: text or json. _[choices: text, json]_

## mdrefit apply

```console
mdrefit apply [OPTIONS] EDIT-ID
```

Apply a pending edit or verify a committed one. Retry by full ID.

**Parameters**:

- `EDIT-ID, --edit-id`: Full ID (8 lowercase hex digits), unique 3-7 digit prefix or position (-1 is most recently updated). **[required]**
- `--output-format, -F CHOICE`: Output format (text or json). _[choices: text, json]_ _[default: text]_

## mdrefit undo

```console
mdrefit undo [OPTIONS] EDIT-ID
```

Reverse a committed edit or discard a pending preview. Both remove the entry. Retry by full ID.

**Parameters**:

- `EDIT-ID, --edit-id`: Full ID (8 lowercase hex digits), unique 3-7 digit prefix or position (-1 is most recently updated). **[required]**
- `--output-format, -F CHOICE`: Output format (text or json). _[choices: text, json]_ _[default: text]_

## mdrefit status

```console
mdrefit status [OPTIONS]
```

List recent live and `EDIT_INCOMPLETE` transactions in ~/.mdrefit/state.db (or $MDREFIT_STATE_DIR/state.db).

**Parameters**:

- `--limit, -n INT`: Show the first N entries plus any other busy entries. Use 0 for all. Defaults are 5 for tables and 0 for JSON.
- `--all`: List records across all workspaces. _[default: False]_
- `--output-format, -F CHOICE`: Output format (table or json). _[choices: table, json]_

## mdrefit gc

```console
mdrefit gc [OPTIONS]
```

Sweep expired transaction records from ~/.mdrefit/state.db (or $MDREFIT_STATE_DIR/state.db) and compact with VACUUM.

**Parameters**:

- `--all`: Sweep records across all workspaces. _[default: False]_
- `--older-than STR`: Expiration threshold (e.g. 1d, 12h, 30m, 0s).
- `--include-busy`: Also clear busy records in this workspace. Without --older-than this removes all their diagnostics. _[default: False]_
- `--output-format, -F CHOICE`: Output format (text or json). _[choices: text, json]_ _[default: text]_

## mdrefit mcp

```console
mdrefit mcp
```

Start the FastMCP stdio server.

See [CLI results](../README.md#cli-results) for output streams and exit codes.
