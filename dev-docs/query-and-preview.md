# Query, jq, and output formats

Use `query` to read the workspace or inspect a saved edit. **Filtering the preview never limits what apply or undo changes.** Review the whole edit before publishing it.

Start with [views and scope](#views-and-scope), [running queries](#running-queries) or [output formats](#query-output-formats). Look up [record fields and jq helpers](#query-record-reference), [practical examples](#using-query-results), [preview and diff formats](#preview-and-diff-formats) or [structured MCP responses](#structured-preview). For commands, edit operations, workspace selection, history and exit codes, see [CLI and MCP design](./cli-mcp-design.md).

Run each example from the root of a fresh copy of the [sample workspace](../tests/fixtures/workspace/) unless a separate setup is given. Pipelines use POSIX shell syntax. Output omits colors and padding. Substitute the full ID from your run for illustrative IDs. See [CLI help](./cli-reference.md) and [MCP tools](../docs/src/content/docs/reference/mcp-tools.md) for syntax.

## Views and scope

Within the selected workspace, `root` chooses a single object and `select` projects it with purejq. See the [jq manual](https://jqlang.org/manual/) for filter syntax and the [built-in helpers](#built-in-jq-helpers) for mdrefit's extensions. Omit the expression for the natural default. Output formatting runs last.

| Root | Default output | Input to jq |
| - | - | - |
| Omitted, `docs` or another directory | Immediate children | Directory |
| File, section (`docs/setup.md/# Setup/## Install`), `@frontmatter.*` or `@references` | Exact text once | Addressed node |
| Bare edit ID, prefix (`abc`) or position (`-1`) | Change summaries | Edit record |
| `-1/.` or `-1/docs/guide.md/# Guide` | Directory or text in the resulting workspace | Projected node |
| `./abc` | Live path named `abc`, even when a matching ID exists | Live node |

- **First component and `./`.** Interpret only the first component as a possible [edit reference](./cli-mcp-design.md#edit-references). A missing or ambiguous reference fails without falling back to a live path. Strip exactly one leading `./` to force live lookup: bare `./` selects the workspace root, `./cafe/menu.md` reads a live file and `././abc` fails virtual path validation.
- **Edit direction.** Pending and undone IDs preview the forward edit. After application, the edit describes undo and its path suffixes read the verified applied workspace. Unchanged paths remain addressable. Inspect a deleted file through `.changes[].before`.
- **Exact spelling and ignored roots.** Use the exact spelling shown by `query` for every file and directory. A differently capitalized source counts as missing on all platforms. An explicitly named ignored root is eligible for traversal; deeper ignore rules still apply and `.git/` stays excluded.
- **Separators and missing headings.** Use `/` between path segments even in PowerShell. If a heading is missing, query and edit diagnostics suggest up to five full paths by heading title. An exact title can reveal a missing parent. Missing metadata and reference blocks never suggest unrelated headings.
- **External read sources.** Queries, copy sources and generated inputs can read outside the workspace, such as `../shared/guide.md/# Setup`, `/home/me/notes.md` on POSIX and `C:/notes/guide.md` on Windows. Scans follow readable links, even outside the workspace.
- **Absolute paths inside the workspace.** An absolute path and its workspace-relative spelling see the same staged content, link targets and backlinks. The node keeps the supplied address in `.path` and `.document`. Filesystem depth starts at 0 for an absolute root.

## Running queries

Live queries are read-only and create no state files or locks. Saved-edit queries take the workspace lock without changing history or timestamps. See [node construction](../src/mdrefit/jq/nodes.py) for how a query loads individual fields.

### CLI query options

Run `mdrefit query [ROOT]` with the options below. Choose at most one of `-e` and `--fail-if-any`. Patch export requires a bare edit reference without selection, traversal filters, paging or clipping.

| Flag | Purpose |
| - | - |
| `-s EXPR`, `--select EXPR` | Project values from the root object with jq (replaces the natural default). |
| `--arg NAME TEXT` | Repeatable string variable bound as `$NAME`. With `--arg field content`, `.[$field]` selects `.content`. |
| `--argjson NAME JSON` | Repeatable JSON variable bound as `$NAME` in jq. |
| `-I`, `--no-ignore` | Include `.gitignore`d entries before following links. |
| `-E GLOB`, `--exclude GLOB` | Repeatable glob exclusion applied before following links. |
| `--limit N` | Return at most N values. Omit the limit to see all results. Only MCP accepts a continuation offset. |
| `-e`, `--exit-status` | Exit `3` when the query emits zero values unless the audit was incomplete (exit `5`). |
| `--fail-if-any` | Exit `4` when the query emits one or more values (takes precedence over incomplete scan exit `5`). |
| `--max-lines N` | Set the per-file [excerpt limit](#trimmed-and-full-diffs) for a bare edit reference. |
| `-F FORMAT`, `--format FORMAT` | Choose serialization (see [output formats](#query-output-formats)). |

`mdrefit prepare` also accepts `--result EXPR`, `--max-lines N` and `-F FORMAT` to project and format the newly registered edit.

### MCP query and pagination

MCP `query(root, select, skip, limit, workspace)` uses the same `root` and `select` expressions and returns a structured `QueryResponse` (see [Query arguments and page](./cli-mcp-design.md#query-arguments-and-page)).

- Keep the same target, `select` and `workspace`. For an edit, replace a prefix or position with the returned full ID and keep any path suffix. Pass `skip=next_skip` until `next_skip` is `null`.
- Each page holds at most **32 KiB** of items (`limit` range `1-1000`, default `100`). Split large arrays with `.[]` or select smaller fields. A single oversized item fails.
- Saved-edit responses also include `edit_id`, `mode` (`"preview"` or `"undo_preview"`) and `warnings`.

Request:

```json
{ "root": "docs/setup.md", "select": "walk | sections | {title, level, slug}" }
```

Response (`QueryResponse`):

```json
{
  "items": [
    { "title": "Setup", "level": 1, "slug": "setup" },
    { "title": "Requirements", "level": 2, "slug": "requirements" },
    { "title": "Install", "level": 2, "slug": "install" }
  ],
  "truncated": false,
  "next_skip": null,
  "meta": null
}
```

### Audit metadata and MCP pagination

Use the [CI audit workflow](../docs/src/content/docs/guides/cli-workflows.md#audit-links-in-ci) for live files. For a projected workspace, use `EDIT_ID/.`. Missing files and fragments have no backlink target. Scan outgoing occurrences to find them. A normal read fails on inaccessible data. Only an audit continues with explicit diagnostics.

MCP returns `meta: null` until an audit runs. The page's `meta` combines the [audit counts and diagnostics](./jq.yaml) across evaluated scopes, counting each source occurrence once even when scopes overlap. Filtering and paging affect the returned values only.

MCP shows up to five examples in each `meta` diagnostic list. This limit does not trim a selected `.audit` value. If it shortens a list, `excluded_count` or `skipped_count` gives the full count. A nonempty `skipped` list means the scan was incomplete, even with zero results. Narrow the root or use the CLI for all diagnostics.

## Query output formats

Choose serialization with `-F` or `--format`.

| `-F` / `--format` | Result |
| - | - |
| `text` | Unselected reads, directory listings (trailing `/` on directories) and human reviews. For a jq selection use `table`, `json`, `ndjson`, `plain` or `raw`. |
| `plain` | Strings only, with LF appended after every value. |
| `raw` | Exactly one string, with no added newline or other transformation. |
| `table` | Flat records formatted in columns. |
| `json` | One JSON document: an array of items for live queries, or the review/no-op envelope object for saved edits and no-ops. |
| `ndjson` | One JSON value per line. |
| `patch` | [Complete validated patch](#exporting-patches-and-raw-content) for an unfiltered edit or preparation. |

When `-F` is omitted, mdrefit picks a default based on the request and whether stdout is a terminal:

| Context | Terminal (TTY) | Pipe / redirected | Notes |
| - | - | - | - |
| Bare file, section, frontmatter or references | `raw` | `raw` | Original line endings and any missing final newline. Whole files retain the BOM. |
| Bare directory | `text` | `ndjson` | Immediate children |
| Bare edit (`query EDIT_ID` or `prepare`) | `text` | `text` | `plain` and `raw` require `-s` / `--result` |
| Explicit selection (`-s` / `--result`) | `json` | `ndjson` | `text` and `patch` require an unfiltered request |

**Streams.** Audit diagnostics go to stderr. For a saved edit or preparation, `-F json` includes the ID and warnings in the result. Other formats send warnings to stderr. A text preparation includes the ID in its stdout summary. Other review labels go to stderr, so a redirected patch or raw value stays clean.

**Color.** `plain`, `raw`, `patch` and JSON errors stay uncolored. See [global options](./cli-mcp-design.md#cli-global-options-and-workspace-selection).

Compare the formats on `docs/setup.md`.

```sh
mdrefit query docs/setup.md -s 'walk | sections | {title, level, slug}' -F table
# title         level  slug
# Setup         1      setup
# Requirements  2      requirements
# Install       2      install

mdrefit query docs/setup.md -s 'walk | sections | .title' -F plain
# Setup
# Requirements
# Install

mdrefit query docs/setup.md -s 'walk | sections | {title, level, slug}' -F ndjson
# {"title": "Setup", "level": 1, "slug": "setup"}
# {"title": "Requirements", "level": 2, "slug": "requirements"}
# {"title": "Install", "level": 2, "slug": "install"}

mdrefit query docs/setup.md -s 'walk | sections | {title, level, slug}' -F json
# [{"title": "Setup", "level": 1, "slug": "setup"}, {"title": "Requirements", "level": 2, "slug": "requirements"}, {"title": "Install", "level": 2, "slug": "install"}]

mdrefit query 'docs/setup.md/# Setup/## Install' --arg field title -s '.[$field]' -F raw
# Install
```

## Query record reference

[`jq.yaml`](./jq.yaml) defines record types, fields, loading rules and helpers. Run `just docs` to update the [public reference](../docs/src/content/docs/reference/query-fields.md) and [portable skill](../src/mdrefit/skills/mdrefit/references/jq.md). [examples.yaml](./examples.yaml) pairs Project Atlas commands with their results and workspace state.

### Node fields

An untitled heading has no address. Reading its parent still includes the source. The workspace root can be queried but cannot be moved, copied or removed.

Selecting `.` can load a whole subtree and its backlinks. The same field can have different costs. Reading `.end_line` on a document needs its source. For a section, finding the heading has already established the range. A staged edit may need to encode changed text to determine `.n_bytes`. See [field loading](./architecture-contracts.md#query-field-loading) for the read and parsing boundaries.

Selecting a section directly preserves its full ancestry. To count steps from the selected node, use `.depth as $start | walk | {path, steps: (.depth - $start)}`.

### Built-in jq helpers

Use `tree` for a readable outline and `walk | sections | .path` for exact addresses. A directory tree uses only file listings. Starting at a document or section follows heading ancestry, even when heading levels skip a number. The CLI and MCP receive the same stream of lines.

Queries and generated content use the same [functions](./jq.yaml). [Filter files before walking headings](../docs/src/content/docs/guides/querying-with-jq.md#choose-how-far-to-search) to avoid opening unrelated documents. A filter after a walk still visits deeper nodes. To prune a subtree, [test depth before recursing](../docs/src/content/docs/guides/querying-with-jq.md#limit-traversal-depth).

The link helpers and `toc` share one origin. They collapse multiline titles, escape labels, unescape VFS path components and URI-encode them. Empty slugs omit the `#`. The [origin examples](../docs/src/content/docs/guides/querying-with-jq.md#choose-where-a-link-starts) show the same target from several locations. An origin need not exist. For example, `md_link_from("guides/index.md")` on the Install section of `docs/setup.md` gives `[Install](../docs/setup.md#install)`.

Choose an origin inside the workspace. URLs, drive paths, absolute paths other than `"/"` and `..` components fail with `INVALID_QUERY`. Link checks and repairs leave site-root URLs alone.

The target may come from an absolute read. A relative link across drives or a site URL to a file outside the workspace fails with `INVALID_QUERY`. Ordinary reads remain available.

The jq adapter reserves the variable name `__mdrefit` for the link origin and TOC context. It rejects a conflicting user binding before opening the workspace.

### Reference definitions

`docs/operations.md/@references` addresses the closing top-level definitions. Replacing the final section body leaves this block intact. Its definitions belong to that block. The full document includes the source once.

### Link fields

A preamble link belongs to its document. A heading's direct links belong to that section. An untitled heading and its descendants have no address, so their links belong to the nearest addressable section or the document. Self-links and repeats count individually.

Use `walk | .links[]?` for every occurrence in a subtree. To inspect the target of each occurrence, run `mdrefit query docs/setup.md -s 'walk | .resolved_links[]?' -F ndjson`. It emits the single link shown inside [the Requirements example](../docs/src/content/docs/guides/querying-with-jq.md#compare-a-written-link-with-its-destination). See `types.link` in [jq.yaml](./jq.yaml) for its fields.

For the other direction, compare [backlinks to one heading and to a whole document](../docs/src/content/docs/guides/querying-with-jq.md#find-images-and-incoming-links).

### File change fields

See `types.edit`, `types.stats` and `types.change` in the [catalogue](./jq.yaml). The [rendered reference](../docs/src/content/docs/reference/query-fields.md#edit-fields) follows one move from the request through the repaired link.

#### Edit record fields

Selecting `.changes` builds the entries without rendering every diff. Whole-edit `.diff` and `.trimmed` reuse the corresponding per-entry values.

Preparation returns `diff_stats` and `replacements` alongside the page. Apply and undo also return `replacements`. To inspect totals in a jq edit expression, use `.stats`.

Derive [operation labels](../docs/src/content/docs/reference/query-fields.md#edit-fields) from the reviewed steps and their [fingerprints](./architecture-contracts.md#preview-rendering-rules). Omit the filter and literal text from the labels.

#### File change entries (`.changes[]`)

To find either endpoint of a move, use `.changes[] | select(.path == "b.md" or .old_path == "b.md")`. Keep every matching row in review order. For an exact comparison of the two text versions, select `{before, after}` instead of [review excerpts](#trimmed-and-full-diffs).

## Using query results

### Read files, sections, and frontmatter

[Your first query](../docs/src/content/docs/guides/querying-with-jq.md#your-first-query) covers exact reads, section bodies and directory listings. [Filtering records](../docs/src/content/docs/guides/querying-with-jq.md#filter-and-aggregate-records) shows how to select documents by frontmatter.

A bare read of `docs/guide.md` preserves the BOM, line endings and any missing final newline. Invalid UTF-8 fails the read. To check for mixed endings without decoding text, use `mdrefit query docs -s 'walk_fs | documents | select(.newline == "mixed" or .bom) | .path'`.

### Traverse files, backlinks, and edit changes

```sh
# List candidate files before copying a tree (a copy with -s generates text instead).
mdrefit query docs -s 'walk_fs | files | .path' -F plain
mdrefit prepare copy docs --to backup

# Find distinct documents linking to the glossary (a directory backlink targets only that directory).
mdrefit query notes/glossary.md -s '.backlinks | map(.document) | unique[]' -F plain

# Distinguish equal heading titles by their canonical addresses.
mdrefit query docs -s 'walk | sections | select(.title == "Before") | {path, slug, body}'

# Inspect automatic link repairs or derived changes in the latest edit.
mdrefit query -1 -s '.changes[] | select(.derived) | {path, trimmed}'
```

### Generate a contents list

The [contents workflow](../docs/src/content/docs/guides/advanced-workflows.md#create-and-refresh-a-contents-section) creates a section and refreshes it. These variants replace existing sections with a directory index or sibling links. Exclude the receiver from its own list.

```sh
mdrefit prepare update 'docs/index.md/# Index/## Paths through the collection' --scope body --from docs \
  -s 'walk_fs | documents | select(.path != "docs/index.md") | "- " + md_link'
mdrefit prepare update 'docs/guide.md/# Guide/## Next steps' --scope body --from docs/guide.md \
  -s 'walk | sections | select(.level == 2 and .title != "Next steps") | "- " + md_link'
```

Both target headings must exist. Insertion under an existing heading requires one complete subtree. A generated input reads the draft at that step. Preserve one string verbatim, join several with LF and reject non-strings or an incomplete scan. A replacement needs at least one result. An explicit empty string clears the body.

## Preview and diff formats

Preparation and bare edit reviews show changed paths, actions, line counts and warnings. CLI text reviews total the displayed files and lines. A truncated query labels those totals as partial. Preparation totals always cover the whole edit. Use `.stats` for all file actions independently of paging. Applying or undoing covers the entire edit.

### Skipped steps

Moving or copying an existing file, frontmatter block or reference block onto itself leaves it unchanged. The source must still exist and the placement must be valid.

Suppose `a.md` is absent and `b.md` exists (hypothetical example). Run `mdrefit prepare remove a.md b.md`. The CLI writes `warning: a.md (noop)` to stderr and shows only the removal of `b.md` in the preview. MCP and CLI JSON include `"warnings": ["a.md (noop)"]` alongside the usual preview fields.

Preparation lists skipped paths in request order. The CLI lists them all. MCP shows the first five and adds the total if it omits any. Other warnings remain intact.

Skipped steps add no change records, counts or patch hunks. Later queries show the saved edit without the skipped steps. If `a.md` appears before apply, it survives.

If both files are absent, MCP and CLI JSON return this entire result.

```json
{ "status": "noop", "warnings": ["a.md (noop)", "b.md (noop)"] }
```

The CLI exits successfully. Outside JSON, it sends the warnings to stderr and leaves stdout empty, including for patch and raw output. No review was created. Only proceed to apply when preparation returned an `edit_id`.

A sequence can also return `noop` when valid steps cancel. For example, rename a document to a vacant path and move it back. The two steps ran, so neither generates a skipped-step notice. When no writes remain, preparation keeps notices for genuinely skipped steps and omits warnings about cancelled effects, such as moving an oversized file. Any invalid intermediate step fails the request.

### Trimmed and full diffs

The [edit reference](../docs/src/content/docs/reference/query-fields.md#edit-fields) compares the same change in both formats. Keep clipping limits and examples in [jq.yaml](./jq.yaml) under `types.edit`. `--max-lines` bounds each excerpt. `--limit` controls how many results the query returns. Neither changes the saved edit. A pure rename needs only its two paths in `.trimmed`. Use `.diff` for complete Git-compatible text. If one item is too large for MCP, export the patch from the CLI. Never apply a clipped excerpt.

### Exporting patches and raw content

Export **before applying** for the forward patch. After apply, the patch describes undo. Use fresh output filenames outside the workspace.

```sh
mdrefit query d0bc463f -F patch > ../edit.patch
mdrefit query d0bc463f/docs/guide.md > ../expected.md
```

- **Patch.** `-F patch` exports a unified diff. On an identical base the patch reproduces names, BOM, CRLF and missing final newlines. `-F patch` applies Git quoting consistently in file and rename headers when a path contains ASCII control characters, spaces (`[\x00-\x20\x7f]`), `"` or `\`. MCP accepts [V4A hunks](./architecture-scenarios.md#s12-apply-a-two-hunk-v4a-patch) as input.
- **Raw.** Bare file and section queries preserve original line endings in live and projected reads. Whole-file reads include any BOM. `-F raw` serializes a single selected string from `-s` without decoration or an added newline. Use JSON for multiple results and a byte-preserving transfer for opaque files.
- **Streams.** Plain and patch output keep warnings and the resolved ID on stderr. Stdout has no color, wrapping or summaries. For arbitrary jq strings, `-F plain` adds a line ending per value.

Patch export fails before emitting any bytes for partial selection, paging, clipping, binary content changes (including additions and deletions) or changes to empty leaf directories, even within a larger tree move. Check the directory entries in the preview and use the saved ID to publish the complete edit.

## Structured preview

### MCP request and response for a move

Rename `docs/setup.md` in Project Atlas. Ask for the changed paths to check which other files need link repairs.

```json
{
  "operations": [{ "op": "move", "paths": ["docs/setup.md"], "destination": "docs/install.md" }],
  "select": ".changes[].path"
}
```

Response (`PreviewResponse`):

```json
{
  "edit_id": "abc12345",
  "mode": "preview",
  "warnings": ["Applying this edit changes 3 files."],
  "items": ["docs/guide.md", "README.md", "docs/install.md"],
  "truncated": false,
  "next_skip": null,
  "meta": null,
  "stats": { "modified": 2, "added": 0, "deleted": 0, "moved": 1 },
  "replacements": null,
  "diff_stats": "+2 -2"
}
```

The rename changes two incoming links, one in `docs/guide.md` and one in `README.md`. Repeat the selection with `{"root":"abc12345","select":".changes[].path"}` or inspect the result at `abc12345/docs/install.md`. Applying the ID publishes all three changes. If result evaluation fails after registration, use the ID in the error to query a smaller result.

A [physical rename](./architecture-contracts.md#move-endpoints) carries independent body edits with the source file. If someone creates `docs/install.md` after preparation, the next forward preview or apply refuses to overwrite it.

```json
{
  "error": "TransactionError",
  "code": "FILE_CHANGED",
  "reason": "occupied",
  "message": "FILE_CHANGED: Destination occupied: docs/install.md"
}
```
