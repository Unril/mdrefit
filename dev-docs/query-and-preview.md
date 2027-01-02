# Queries and edit previews

A query resolves one root, evaluates its selector and renders the resulting stream. **Filtering a review never limits what apply or undo changes.** See [CLI and MCP design](./cli-mcp-design.md) for workspace selection, operations and history.

## Views and scope

Without a selector, return the natural result below. With a selector, pass the root object to purejq.

| Root | Result without a selector | Input to jq |
| - | - | - |
| Omitted, `docs` or another directory | Immediate children | Directory |
| File, section (`docs/setup.md/# Setup/## Install`), `@frontmatter.*` or `@references` | Exact text once | Addressed node |
| Bare edit ID, prefix (`abc`) or position (`-1`) | Change summaries | Edit record |
| `-1/.` or `-1/docs/guide.md/# Guide` | Directory or text in the resulting workspace | Projected node |
| `./abc` | Live path named `abc`, even when a matching ID exists | Live node |

### Resolve the root

- **First component and `./`.** Interpret only the first component as a possible [edit reference](./cli-mcp-design.md#edit-references). A missing or ambiguous reference fails without falling back to a live path. Strip exactly one leading `./` to force live lookup. Bare `./` selects the workspace root, `./cafe/menu.md` reads a live file and `././abc` fails virtual path validation.
- **Heading fragments.** In CLI and MCP, `docs/setup.md#install` addresses the existing Install section. Resolve the literal filename first, then use [Markdown fragment lookup](./architecture-contracts.md#reference-resolution). The returned `.path` includes the parent headings. Resolve projected inputs such as `EDIT_ID/docs/setup.md#install` in the requested view. Generated queries and edit steps use the draft at that step. External reads retain the same path permissions.
- **Edit direction.** Pending and undone IDs preview the forward edit. After application, the edit describes undo and its path suffixes read the verified applied workspace. Unchanged paths remain addressable. For a text file removed by the edit, read `.changes[].before` in the forward preview and `.changes[].after` in the undo preview, where restoring the file is an addition.

### Path spelling and traversal

- **Exact spelling and ignored roots.** Use the exact spelling shown by `query` for every file and directory. A differently capitalized source counts as missing on all platforms. An explicitly named ignored root is eligible for traversal. Deeper ignore rules still apply and `.git/` stays excluded.
- **Separators.** CLI path arguments accept `/` and `\`, including mixed paths like `.\docs\guide.md/# Guide`. Normalize separators before interpreting edit references. Keep `\/`, `\\`, `\[` and `\]` as escapes. Output, JSON inputs, MCP and globs use `/`.
- **Missing headings.** If a heading is missing, query and edit diagnostics suggest up to five full paths by heading title. An exact title can reveal a missing parent. Missing metadata and reference blocks never suggest unrelated headings.
- **External read sources.** Queries, copy sources and generated inputs can read outside the workspace, such as `../shared/guide.md/# Setup`, `/home/me/notes.md` on POSIX and `C:/notes/guide.md` on Windows. Scans follow readable links, even outside the workspace.
- **Absolute paths inside the workspace.** An absolute path and its workspace-relative spelling see the same staged content, link targets and backlinks. The node keeps the supplied address in `.path` and `.document`. Filesystem depth starts at 0 for an absolute root.

## Running queries

Live queries are read-only and create no state files or locks. Saved-edit queries take the workspace lock without changing history or timestamps. See [node construction](../src/mdrefit/jq/nodes.py) for how a query loads individual fields.

### CLI query options

See the [generated query options](../docs/src/content/docs/reference/cli.md#mdrefit-query) for syntax and defaults. Choose at most one of `-e` and `--fail-if-any`. A match with `--fail-if-any` takes precedence over skipped paths, which take precedence over an empty result with `-e`. See [exit codes](../docs/src/content/docs/reference/cli.md#exit-codes).

Patch export requires a bare edit reference or `mdrefit prepare -F patch`, without selection, traversal filters, paging or clipping. For a new edit, `prepare --result EXPR` selects from the saved review. Within a step, `-s` generates input.

### MCP query and pagination

MCP `query(root, select, skip, limit, workspace)` uses the same `root` and `select` expressions and returns a structured `QueryResponse` (see [Query arguments and page](./cli-mcp-design.md#query-arguments-and-page)).

- Keep the same target, `select` and `workspace`. For an edit, replace a prefix or position with the returned full ID and keep any path suffix. Pass `skip=next_skip` until `next_skip` is `null`.
- Each page holds at most **32 KiB** of items (`limit` range `1-1000`, default `100`). Split large arrays with `.[]` or select smaller fields. A single oversized item fails.
- Saved-edit responses also include `edit_id`, `mode` (`"preview"` or `"undo_preview"`) and `warnings`.

### Audit metadata and MCP pagination

Use the [CI audit workflow](../docs/src/content/docs/guides/cli-workflows.md#audit-links-in-ci) for live files. For a projected workspace, use `EDIT_ID/.`. Missing files and fragments have no backlink target. Scan outgoing occurrences to find them. A normal read fails on inaccessible data. Only an audit continues with explicit diagnostics.

MCP returns `meta: null` until an audit runs. The page's `meta` combines the [audit counts and diagnostics](../docs-source/jq/types.yaml) across evaluated scopes, counting each source occurrence once even when scopes overlap. Filtering and paging affect the returned values only.

MCP shows up to five examples in each `meta` diagnostic list. This limit does not trim a selected `.audit` value. If it shortens a list, `excluded_count` or `skipped_count` gives the full count. A nonempty `skipped` list means the scan was incomplete, even with zero results. Narrow the root or use the CLI for all diagnostics.

## Query record reference

[The jq catalogue](../docs-source/jq/) owns the fields, types, summaries, helpers and examples used by the [public reference](../docs/src/content/docs/reference/query-fields.md) and [portable skill](../src/mdrefit/skills/mdrefit/SKILL.md). Offline, use `mdrefit help jq [TOPIC]` with `fields`, `functions`, `examples`, a `.field` or a helper name. Evaluate selectors before rendering. Inside jq, `keys` lists all available keys. Returning whole records, even inside containers, produces the catalogue's stable summaries regardless of which fields the selector loaded.

`describe` adds a `fields` map to the node, edit or change summary. Links, audits and statistics return the map directly. Each map lists only available keys and their declared types. For example, `describe | .fields.frontmatter` on a document returns `"object or null"` even when the file has no frontmatter.

On a jq object you construct, `describe` reports the actual type of each immediate value. On an array, it returns `{type: "array", length}` without inspecting the elements. Scalars return a type name. For example, `.depth | describe` returns `"integer"` and `.depth | type` returns jq's `"number"`.

### Node fields

An untitled heading has no address. Reading its parent still includes the source. The workspace root can be queried but cannot be moved, copied or removed.

Field names and types are available before their values are read. Reading `.end_line` on a document needs its source. For a section, finding the heading has already established the range. A staged edit may need to encode changed text to determine `.n_bytes`. See [field loading](./architecture-contracts.md#query-field-loading) for the read and parsing boundaries.

Preserve ancestry even when selecting a section directly. Workspace depths satisfy `depth = depth_fs + depth_h`. Bare file reads preserve the BOM, line endings and any missing final newline. Invalid UTF-8 fails a text read. Inspect byte metadata such as `.newline` independently of decoding.

### Built-in jq helpers

See the [helper catalogue](../docs-source/jq/functions.yaml) for signatures, descriptions and examples. `traverse_fs` and `traverse` emit the input first; the latter also visits headings and metadata blocks.

`traverse_fs`, `traverse`, `tree` and `toc` accept an optional depth limit. The input starts at zero. Each step into a directory, file, heading or block counts once, even when an H3 sits directly under an H1. Stop before requesting children at the limit. `toc(2; 3)` includes headings at relative depths 2 and 3. Only included heading ancestors contribute indentation.

Only `traverse_fs` confines descent to directories. [Filter files before visiting headings](../docs/src/content/docs/guides/querying-with-jq.md#choose-how-far-to-search) to avoid opening unrelated documents. Filtering after traversal still visits them.

### Code blocks

Select `.code_blocks[]` for fenced and indented code in the direct body of a document or section. Use `.all_code_blocks[]` once per document for source order across headings. Both fields share a lazy index over structural tokens. Unrelated queries skip that index. Block records support selection only. Their `.path` addresses the owner. Select `.code` for the parser's complete code string or `.body` to omit recognized YAML. Decode `.frontmatter` lazily and preserve malformed headers in both strings.

### Reference definitions

`docs/operations.md/@references` addresses the closing top-level definitions. Replacing the final section body leaves this block intact. Its definitions belong to that block. The full document includes the source once.

### Link fields

A preamble link belongs to its document. A heading's direct links belong to that section. An untitled heading and its descendants have no address, so their links belong to the nearest addressable section or the document. Self-links and repeats count individually.

Keep written occurrences in `.links` and their destinations in `.resolved_links`. Match `.backlinks` to the exact target. Traverse to include descendant targets. See [link resolution](../docs/src/content/docs/guides/querying-with-jq.md#compare-a-written-link-with-its-destination) and [incoming links](../docs/src/content/docs/guides/querying-with-jq.md#find-images-and-incoming-links).

### File change fields

Selecting `.changes` builds the entries without rendering every diff. Whole-edit `.diff` and `.trimmed` reuse the corresponding per-entry values.

Derive [operation labels](../docs/src/content/docs/reference/query-fields.md#edit-fields) from the reviewed steps and their [fingerprints](./architecture-contracts.md#preview-rendering-rules). Omit the filter and literal text from the labels.

Match either endpoint of a move with `.path` and `.old_path`. Keep every matching row in review order. Select `{before, after}` for exact text versions. See the [move and link repair example](../docs/src/content/docs/reference/query-fields.md#edit-fields).

## Query output formats

Only stdout determines the default format. Terminals use `text`, pipes and files use `ndjson`. Explicit `-F` overrides both. Color and stdin never select a format.

JSON and unfiltered NDJSON include the review ID and warnings in the result. Selected text and NDJSON, as well as `raw`, `table`, `patch`, and full saved-review `text`, send the edit ID and warnings to stderr. A no-op has no ID. If rendering fails after registration, report the saved ID so the caller can recover.

See the [output reference](../docs/src/content/docs/reference/output-formats.md) for result shapes and the [CLI export tests](../tests/cli/e2e/test_exports.py) for exact bytes and failure behavior.

## Using query results as edit input

Evaluate jq against the current draft at each step. Preserve one string verbatim, join several with LF and reject non-strings or incomplete scans. Generated content needs at least one result across insert, copy and update. An explicit empty string produces empty text. A copy without a selector transfers the source node. See the [edit input tests](../tests/cli/e2e/test_generated_content.py).

### Generate a contents list

Bind link helpers and `toc` to the receiving document in generated edits. Exclude the receiver when generating its own index. Updating a section body requires an existing heading. Insertion under a heading requires one complete subtree. See the [contents workflow](../docs/src/content/docs/guides/advanced-workflows.md#create-and-refresh-a-contents-section).

The link helpers and `toc` share one origin rule:

- Document query: local `#slug` fragments for sections and workspace-relative paths for the document itself.
- Section query: local `#slug` fragments.
- Directory query: paths relative to the selected directory for files, documents and sections, including external and cross-drive directory queries.
- Generated edit: paths relative to the receiving document, with local `#slug` fragments for same-document sections.
- `md_link_from($origin)`: the explicit workspace-relative document, directory ending in `/`, `"."` or `"/"`.

Both link helpers collapse multiline titles, escape labels, unescape VFS path components and URI-encode them. Empty slugs omit the `#`. The [origin examples](../docs/src/content/docs/guides/querying-with-jq.md#choose-where-a-link-starts) show the same target from several locations. An origin need not exist. For example, `md_link_from("guides/index.md")` on the Install section of `docs/setup.md` gives `[Install](../docs/setup.md#install)`.

Choose an `md_link_from` origin inside the workspace. URLs, drive paths, absolute paths other than `"/"` and `..` components fail with `INVALID_QUERY`. Link checks and repairs leave site-root URLs alone.

The target may come from an absolute read. A relative link across drives to a workspace origin (generated edits or `md_link_from`) or a site URL to a file outside the workspace fails with `INVALID_QUERY`. Ordinary reads remain available.

The jq adapter reserves the variable name `__mdrefit` for link paths. It rejects a conflicting user binding before opening the workspace.

## Preview and diff formats

Preparation and bare edit reviews show changed paths, actions, line counts and warnings. CLI text reviews total the displayed files and lines. A truncated query labels those totals as partial. Preparation totals always cover the whole edit. Use `.stats` for all file actions independently of paging. Applying or undoing covers the entire edit.

A rewrite of a mixed-ending file, including a link repair, warns once per affected path before converting to LF. A rewritten copy gets its own warning. Undo removes the copy and keeps LF on surviving files. A new conversion requires a fresh preview.

### Structured preview

MCP preparation adds `stats`, `diff_stats` and `replacements` alongside the selected page. Apply and undo also return `replacements`. After registration, a result evaluation failure returns the saved ID for a narrower query. See [response types](./cli-mcp-design.md#tool-signatures-and-response-types).

A [physical rename](./architecture-contracts.md#move-endpoints) carries independent body edits with the source. If the destination becomes occupied after preparation, forward preview and apply fail with `FILE_CHANGED` and reason `occupied`.

### Skipped steps

Moving or copying an existing file, frontmatter block or reference block onto itself leaves it unchanged. The source must still exist and the placement must be valid.

Preparation warns about skipped paths in request order, appending `(noop)` to each. The CLI lists all paths. MCP shows the first five and adds the total if it omits any. Other warnings remain intact.

Skipped steps contribute no changes, counts or patch hunks. Later reviews omit them. A missing removal target that appears before apply survives.

With no writes left, preparation succeeds with only `status="noop"` and `warnings` in MCP, JSON and unfiltered NDJSON. Other formats and selected NDJSON send warnings to stderr and leave stdout empty. No edit ID is allocated.

A sequence can also return `noop` when valid steps cancel. For example, rename a document to a vacant path and move it back. The two steps ran, so neither generates a skipped-step notice. When no writes remain, preparation keeps notices for genuinely skipped steps and omits warnings about cancelled effects, such as moving an oversized file. Any invalid intermediate step fails the request.

### Trimmed and full diffs

The [edit reference](../docs/src/content/docs/reference/query-fields.md#edit-fields) compares the same change in both formats. Keep clipping limits and examples in [types.yaml](../docs-source/jq/types.yaml) under `types.edit`. `--max-lines` bounds each excerpt. `--limit` controls how many results the query returns. Neither changes the saved edit. A pure rename needs only its two paths in `.trimmed`. Use `.diff` for complete Git-compatible text. If one item is too large for MCP, export the patch from the CLI. Never apply a clipped excerpt.

### Exporting patches and raw content

Export **before applying** for the forward patch. After apply, the patch describes undo. Use fresh output filenames outside the workspace.

- **Patch.** `-F patch` exports a unified diff. On an identical base the patch reproduces names, BOM, CRLF and missing final newlines. `-F patch` applies Git quoting consistently in file and rename headers when a path contains ASCII control characters, spaces (`[\x00-\x20\x7f]`), `"` or `\`. MCP accepts [V4A hunks](./architecture-scenarios.md#s12-apply-a-two-hunk-v4a-patch) as input.
- **Raw.** Bare file and section queries preserve original line endings in live and projected reads. Whole-file reads include any BOM. `-F raw` supports bare live reads without `-s` and serializes a single complete scalar (`str | bool | int | float | None`, using JSON spelling for booleans and finite numbers and zero bytes for `null`) without decoration or an added newline. Use JSON for multiple results and a byte-preserving transfer for opaque files.
- **Streams.** Raw and patch output keep warnings and the resolved ID on stderr. Selected `-F text` appends one LF only when the value lacks a final LF. An empty string gets one LF. Preserve existing line endings, extra newlines and trailing spaces in plain output. Terminal highlighting can expand tabs and normalize line endings or control characters. Use `-F raw` for exact exports.

Patch export fails before emitting any bytes for partial selection, paging, clipping, binary content changes (including additions and deletions) or changes to empty leaf directories, even within a larger tree move. Check the directory entries in the preview and use the saved ID to publish the complete edit.
