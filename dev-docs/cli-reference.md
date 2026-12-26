<!-- Generated from src/mdrefit/cli/commands.py by just docs. -->

# mdrefit

```console
mdrefit COMMAND [OPTIONS]
```

Inspect and refactor Markdown documents.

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

- [`prepare`](#mdrefit-prepare): Prepare an edit preview or re-preview an existing edit ID or stack index (e.g. -1).

**Transactions**:

- [`apply`](#mdrefit-apply): Apply a pending edit ID or stack index (e.g. -1), or verify if already committed.
- [`gc`](#mdrefit-gc): Sweep expired transaction records from ~/.mdrefit/state.db (or $MDREFIT_STATE_DIR/state.db) and compact with VACUUM.
- [`status`](#mdrefit-status): List recent live and `MANUAL_RECOVERY` transactions in ~/.mdrefit/state.db (or $MDREFIT_STATE_DIR/state.db).
- [`undo`](#mdrefit-undo): Undo a committed edit ID or stack index (e.g. -1), discard pending, or no-op if absent ID.

**Server**:

- [`mcp`](#mdrefit-mcp): Start the FastMCP stdio server.

## mdrefit prepare

```console
mdrefit prepare COMMAND [OPTIONS] [ARGS]
```

Prepare an edit preview or re-preview an existing edit ID or stack index (e.g. -1).

**Commands**:

- [`copy`](#mdrefit-prepare-copy): Prepare a copy for files, directories, sections, frontmatter, or paired items.
- [`insert`](#mdrefit-prepare-insert): Prepare inserting a section, new file, or frontmatter interior.
- [`move`](#mdrefit-prepare-move): Prepare a move for files, directories, sections, frontmatter, or paired items.
- [`patch`](#mdrefit-prepare-patch): Prepare an atomic V4A patch on a document or section body.
- [`remove`](#mdrefit-prepare-remove): Prepare removing directories, files, frontmatter, or sections.
- [`update`](#mdrefit-prepare-update): Prepare scoped, contextual, or whole-fragment text replacements.

**Parameters**:

- `--workspace, -W STR`: Workspace root directory (overrides `MCP_WORKSPACE_ROOT` and cwd).
- `--error-format CHOICE`: Stderr diagnostic format (human or json). _[choices: human, json]_ _[default: human]_
- `--color CHOICE`: ANSI color policy (auto, always, or never). _[choices: auto, always, never]_ _[default: auto]_
- `EDIT-ID, --edit-id`: Existing 8-hex edit ID (or 3+ hex prefix) or recent stack index (e.g. -1) to re-preview.
- `--from-json STR`: Read one edit operation JSON object from file or '-'.
- `--diff CHOICE`: Preview detail level (default: files; full for -F patch). _[choices: stats, files, ops, trimmed, full]_
- `--file STR...`: Filter preview entries/hunks to path or dir prefix (repeatable). _[default: ()]_
- `--max-lines INT`: Override default 40-line cap in trimmed/full diff modes.
- `--output-format, -F CHOICE`: Output format (text, json, or patch). _[choices: text, json, patch]_ _[default: text]_

### mdrefit prepare move

```console
mdrefit prepare move [OPTIONS] [ARGS...]
```

Prepare a move for files, directories, sections, frontmatter, or paired items.

**Arguments**:

- `SOURCES`: Source virtual path(s); omit --to to pass a single source and destination pair.

**Parameters**:

- `--to STR`: Destination virtual path.
- `--before STR`: Sibling heading segment to insert before (e.g. '## Setup').
- `--drop-donor-frontmatter`: Allow dropping donor frontmatter on merge. _[default: False]_
- `--no-repair-links`: Opt out of automatic inbound and rebased link repair. _[default: False]_
- `--include-ignored STR`: Glob bypassing .gitignore for discovery and backlink scans.
- `--from-json STR`: Read JSON array or NDJSON records from file or '-'.
- `--from-lines STR`: Read one virtual path per non-empty line from file or '-'.
- `--diff CHOICE`: Preview detail level (default: files; full for -F patch). _[choices: stats, files, ops, trimmed, full]_
- `--file STR...`: Filter preview entries/hunks to path or dir prefix (repeatable). _[default: ()]_
- `--max-lines INT`: Override default 40-line cap in trimmed/full diff modes.
- `--output-format, -F CHOICE`: Output format (text, json, or patch). _[choices: text, json, patch]_ _[default: text]_

### mdrefit prepare copy

```console
mdrefit prepare copy [OPTIONS] [ARGS...]
```

Prepare a copy for files, directories, sections, frontmatter, or paired items.

**Arguments**:

- `SOURCES`: Source virtual path(s); omit --to to pass a single source and destination pair.

**Parameters**:

- `--to STR`: Destination virtual path.
- `--before STR`: Sibling heading segment to insert before (e.g. '## Setup').
- `--drop-donor-frontmatter`: Allow dropping donor frontmatter on merge. _[default: False]_
- `--no-repair-links`: Opt out of automatic inbound and rebased link repair. _[default: False]_
- `--include-ignored STR`: Glob bypassing .gitignore for discovery and backlink scans.
- `--from-json STR`: Read JSON array or NDJSON records from file or '-'.
- `--from-lines STR`: Read one virtual path per non-empty line from file or '-'.
- `--diff CHOICE`: Preview detail level (default: files; full for -F patch). _[choices: stats, files, ops, trimmed, full]_
- `--file STR...`: Filter preview entries/hunks to path or dir prefix (repeatable). _[default: ()]_
- `--max-lines INT`: Override default 40-line cap in trimmed/full diff modes.
- `--output-format, -F CHOICE`: Output format (text, json, or patch). _[choices: text, json, patch]_ _[default: text]_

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
- `--file STR...`: Filter preview entries/hunks to path or dir prefix (repeatable). _[default: ()]_
- `--max-lines INT`: Override default 40-line cap in trimmed/full diff modes.
- `--output-format, -F CHOICE`: Output format (text, json, or patch). _[choices: text, json, patch]_ _[default: text]_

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
- `--from-lines STR`: Read one virtual path per non-empty line from file or '-'.
- `--diff CHOICE`: Preview detail level (default: files; full for -F patch). _[choices: stats, files, ops, trimmed, full]_
- `--file STR...`: Filter preview entries/hunks to path or dir prefix (repeatable). _[default: ()]_
- `--max-lines INT`: Override default 40-line cap in trimmed/full diff modes.
- `--output-format, -F CHOICE`: Output format (text, json, or patch). _[choices: text, json, patch]_ _[default: text]_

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
- `--from-lines STR`: Read one virtual path per non-empty line from file or '-'.
- `--diff CHOICE`: Preview detail level (default: files; full for -F patch). _[choices: stats, files, ops, trimmed, full]_
- `--file STR...`: Filter preview entries/hunks to path or dir prefix (repeatable). _[default: ()]_
- `--max-lines INT`: Override default 40-line cap in trimmed/full diff modes.
- `--output-format, -F CHOICE`: Output format (text, json, or patch). _[choices: text, json, patch]_ _[default: text]_

### mdrefit prepare patch

```console
mdrefit prepare patch [OPTIONS] TARGET
```

Prepare an atomic V4A patch on a document or section body.

**Parameters**:

- `TARGET, --target`: Document or section body virtual path to patch. **[required]**
- `--patch STR`: V4A patch text.
- `--patch-file STR`: Read V4A patch from file or '-'.
- `--diff CHOICE`: Preview detail level (default: files; full for -F patch). _[choices: stats, files, ops, trimmed, full]_
- `--file STR...`: Filter preview entries/hunks to path or dir prefix (repeatable). _[default: ()]_
- `--max-lines INT`: Override default 40-line cap in trimmed/full diff modes.
- `--output-format, -F CHOICE`: Output format (text, json, or patch). _[choices: text, json, patch]_ _[default: text]_

## mdrefit query

```console
mdrefit query [OPTIONS] [ARGS]
```

Query VFS entries, frontmatter, links, backlinks, and headings.

Fields depend on entry `kind` (for example, `level`/`slug`/`title` on sections, `frontmatter` on documents, `size` on files): `path`, `kind`, `name`, `parent`, `fs_depth`, `heading_depth`, `stem`, `suffix`, `size`, `document`, `title`, `slug`, `level`, `occurrence`, `line`, `end_line`, `body_start`, `body_end`, `frontmatter`, `content`, `body`, `links`.

**Parameters**:

- `--workspace, -W STR`: Workspace root directory (overrides `MCP_WORKSPACE_ROOT` and cwd).
- `--error-format CHOICE`: Stderr diagnostic format (human or json). _[choices: human, json]_ _[default: human]_
- `--color CHOICE`: ANSI color policy (auto, always, or never). _[choices: auto, always, never]_ _[default: auto]_
- `ROOT, --root`: Workspace-relative path to inspect (default: whole workspace). _[default: ""]_
- `--max-depth, -d INT`: Max filesystem recursion depth (0 for root only).
- `--heading-depth INT`: Max heading depth (0 skips heading parsing).
- `--no-ignore, -I`: Disable .gitignore rules (.git/ is still excluded). _[default: False]_
- `--exclude, -E STR...`: Workspace-relative exclusion glob (repeatable). _[default: ()]_
- `--template CHOICE`: Built-in query preset (accepts broken-links or broken_links). _[choices: broken-links, links, backlinks, frontmatter]_
- `--meta`: Scan fully and write execution metadata to stderr. _[default: False]_
- `--select, -s STR`: jq filter expression.
- `--slurp`: Collect flat records into one JSON array. _[default: False]_
- `--arg STR STR...`: String jq var (NAME VALUE). _[default: ()]_
- `--argjson STR STR...`: JSON jq var (NAME JSON). _[default: ()]_
- `--output-format, -F CHOICE`: Format: tree, ndjson, json, table, or raw (default: tree/json on TTY, ndjson when piped). _[choices: tree, ndjson, json, table, raw]_
- `--context, -C CHOICE`: Excerpt lines per heading in tree mode (0 to 3). _[choices: 0, 1, 2, 3]_ _[default: 0]_
- `--limit INT`: Max records returned.
- `--exit-status, -e`: Exit 3 when zero records match. _[default: False]_

## mdrefit check-links

```console
mdrefit check-links [OPTIONS] [ARGS]
```

Audit Markdown files for broken local links and heading fragments.

**Parameters**:

- `--workspace, -W STR`: Workspace root directory (overrides `MCP_WORKSPACE_ROOT` and cwd).
- `--error-format CHOICE`: Stderr diagnostic format (human or json). _[choices: human, json]_ _[default: human]_
- `--color CHOICE`: ANSI color policy (auto, always, or never). _[choices: auto, always, never]_ _[default: auto]_
- `ROOT, --root`: Workspace-relative path to inspect (default: whole workspace). _[default: ""]_
- `--no-ignore, -I`: Disable .gitignore rules (.git/ is still excluded). _[default: False]_
- `--exclude, -E STR...`: Workspace-relative exclusion glob (repeatable). _[default: ()]_
- `--output-format, -F CHOICE`: Format: text or json. _[choices: text, json]_

## mdrefit apply

```console
mdrefit apply [OPTIONS] EDIT-ID
```

Apply a pending edit ID or stack index (e.g. -1), or verify if already committed.

**Parameters**:

- `--workspace, -W STR`: Workspace root directory (overrides `MCP_WORKSPACE_ROOT` and cwd).
- `--error-format CHOICE`: Stderr diagnostic format (human or json). _[choices: human, json]_ _[default: human]_
- `--color CHOICE`: ANSI color policy (auto, always, or never). _[choices: auto, always, never]_ _[default: auto]_
- `EDIT-ID, --edit-id`: 8-hex edit ID (or 3+ hex prefix) returned by prepare, or recent stack index (e.g. -1). **[required]**
- `--output-format, -F CHOICE`: Output format (text or json). _[choices: text, json]_ _[default: text]_

## mdrefit undo

```console
mdrefit undo [OPTIONS] EDIT-ID
```

Undo a committed edit ID or stack index (e.g. -1), discard pending, or no-op if absent ID.

**Parameters**:

- `--workspace, -W STR`: Workspace root directory (overrides `MCP_WORKSPACE_ROOT` and cwd).
- `--error-format CHOICE`: Stderr diagnostic format (human or json). _[choices: human, json]_ _[default: human]_
- `--color CHOICE`: ANSI color policy (auto, always, or never). _[choices: auto, always, never]_ _[default: auto]_
- `EDIT-ID, --edit-id`: 8-hex edit ID (or 3+ hex prefix) returned by prepare, or recent stack index (e.g. -1). **[required]**
- `--output-format, -F CHOICE`: Output format (text or json). _[choices: text, json]_ _[default: text]_

## mdrefit status

```console
mdrefit status [OPTIONS]
```

List recent live and `MANUAL_RECOVERY` transactions in ~/.mdrefit/state.db (or $MDREFIT_STATE_DIR/state.db).

**Parameters**:

- `--workspace, -W STR`: Workspace root directory (overrides `MCP_WORKSPACE_ROOT` and cwd).
- `--error-format CHOICE`: Stderr diagnostic format (human or json). _[choices: human, json]_ _[default: human]_
- `--color CHOICE`: ANSI color policy (auto, always, or never). _[choices: auto, always, never]_ _[default: auto]_
- `--limit, -n INT`: Maximum entries to show (default: 5 in table, all in JSON; 0 for all).
- `--all`: List records across all workspaces. _[default: False]_
- `--output-format, -F CHOICE`: Output format (table or json). _[choices: table, json]_

## mdrefit gc

```console
mdrefit gc [OPTIONS]
```

Sweep expired transaction records from ~/.mdrefit/state.db (or $MDREFIT_STATE_DIR/state.db) and compact with VACUUM.

**Parameters**:

- `--workspace, -W STR`: Workspace root directory (overrides `MCP_WORKSPACE_ROOT` and cwd).
- `--error-format CHOICE`: Stderr diagnostic format (human or json). _[choices: human, json]_ _[default: human]_
- `--color CHOICE`: ANSI color policy (auto, always, or never). _[choices: auto, always, never]_ _[default: auto]_
- `--all`: Sweep records across all workspaces. _[default: False]_
- `--older-than STR`: Expiration threshold (e.g. 1d, 12h, 30m, 0s).
- `--include-busy`: Also clear busy `MANUAL_RECOVERY` records (single workspace only). _[default: False]_
- `--output-format, -F CHOICE`: Output format (text or json). _[choices: text, json]_ _[default: text]_

## mdrefit mcp

```console
mdrefit mcp
```

Start the FastMCP stdio server.

**Parameters**:

- `--workspace, -W STR`: Workspace root directory (overrides `MCP_WORKSPACE_ROOT` and cwd).
- `--error-format CHOICE`: Stderr diagnostic format (human or json). _[choices: human, json]_ _[default: human]_
- `--color CHOICE`: ANSI color policy (auto, always, or never). _[choices: auto, always, never]_ _[default: auto]_

See [CLI results](../README.md#cli-results) for output streams and exit codes.
