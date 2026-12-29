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

Live queries are read-only and create no state files or locks. Saved-edit queries take the workspace lock without changing history or timestamps.

### CLI query options

Run `mdrefit query [ROOT]` with the options below. Choose at most one of `-e` and `--fail-if-any`. Patch export requires a bare edit reference without selection, traversal filters, paging or clipping.

| Flag | Purpose |
| - | - |
| `-s EXPR`, `--select EXPR` | Project values from the root object with jq (replaces the natural default). |
| `--arg NAME TEXT` | Repeatable string variable bound as `$NAME` in jq. |
| `--argjson NAME JSON` | Repeatable JSON variable bound as `$NAME` in jq. |
| `-I`, `--no-ignore` | Include `.gitignore`d entries before following links. |
| `-E GLOB`, `--exclude GLOB` | Repeatable glob exclusion applied before following links. |
| `--limit N` | Cap the number of emitted values. |
| `-e`, `--exit-status` | Exit `3` when the query emits zero values unless the audit was incomplete (exit `5`). |
| `--fail-if-any` | Exit `4` when the query emits one or more values (takes precedence over incomplete scan exit `5`). |
| `--max-lines N` | Bound `.trimmed` excerpts for a bare edit reference (`1-500`, default `40`). Leaves `.diff` intact. |
| `-F FORMAT`, `--format FORMAT` | Choose serialization (see [output formats](#query-output-formats)). |

`mdrefit prepare` also accepts `--result EXPR`, `--max-lines N` and `-F FORMAT` to project and format the newly registered edit.

### MCP query and pagination

MCP `query(root, select, skip, limit, workspace)` uses the same `root` and `select` expressions and returns a structured `QueryResponse` (see [Query arguments and page](./cli-mcp-design.md#query-arguments-and-page)).

- Keep the same target, `select` and `workspace`. For an edit, replace a prefix or position with the returned full ID and keep any path suffix. Pass `skip=next_skip` until `next_skip` is `null`.
- Each page holds at most **32 KiB** of items (`limit` range `1-1000`, default `100`). Split large arrays with `.[]` or select smaller fields. A single oversized item fails.
- Saved-edit responses also include `edit_id`, `mode` (`"preview"` or `"undo_preview"`) and `warnings`.

Request:

```json
{ "root": "docs/setup.md", "select": "walk_nodes | sections | {title, level, slug}" }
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

Use `mdrefit query docs -s '.audit.broken[]' --fail-if-any` in CI. For a projected workspace, use `EDIT_ID/.`. Missing files and fragments have no backlink target. Scan outgoing occurrences to find them. A normal read fails on inaccessible data. Only an audit continues with explicit diagnostics.

Each `.audit` scans the full subtree of its input node before the result is filtered or paged. If a walk stops early, nodes whose `.audit` was never accessed add no coverage. MCP returns `meta: null` until an audit runs. The page's `meta` combines all evaluated scopes and counts a source occurrence only once when scopes overlap.

| Metadata field | Value |
| - | - |
| `scanned` | Number of distinct readable Markdown documents scanned. |
| `excluded` | Array of paths omitted by ignore rules or exclusions. |
| `skipped` | Array of paths with reasons, such as a file too large to read. |
| `total` | Number of broken occurrences found before filtering or paging. Repeated links count separately, even on one line. |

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

Compare the formats on `docs/setup.md`:

```sh
mdrefit query docs/setup.md -s 'walk_nodes | sections | {title, level, slug}' -F table
# title         level  slug
# Setup         1      setup
# Requirements  2      requirements
# Install       2      install

mdrefit query docs/setup.md -s 'walk_nodes | sections | .path' -F plain
# docs/setup.md/# Setup
# docs/setup.md/# Setup/## Requirements
# docs/setup.md/# Setup/## Install

mdrefit query docs/setup.md -s 'walk_nodes | sections | {title, level, slug}' -F ndjson
# {"title": "Setup", "level": 1, "slug": "setup"}
# {"title": "Requirements", "level": 2, "slug": "requirements"}
# {"title": "Install", "level": 2, "slug": "install"}

mdrefit query docs/setup.md -s 'walk_nodes | sections | {title, level, slug}' -F json
# [{"title": "Setup", "level": 1, "slug": "setup"}, {"title": "Requirements", "level": 2, "slug": "requirements"}, {"title": "Install", "level": 2, "slug": "install"}]

mdrefit query 'docs/setup.md/# Setup/## Install' --arg field title -s '.[$field]' -F raw
# Install
```

## Query record reference

### Node fields

`.children` contains immediate children in traversal order. Directory entries lead to files and folders. A document has heading and block children. Sections contain their direct subsections. Leaves have an empty array. An untitled heading has no address. Reading its parent still includes the source.

Use `.children[]` for one level. Filtering by depth after a walk still visits deeper nodes. With `--arg field content`, `.[$field]` returns the same value as `.content`. Missing keys evaluate to `null` in jq.

The **Applies to** column shows when each [node field](../src/mdrefit/jq/nodes.py) becomes available.

- **E** (eager) means the value is available when the node is built. Live file sizes come from filesystem metadata. A staged edit may need to encode changed text to determine its size. Building a section already requires finding its heading and line range.
- **L** (lazy) means the value is computed on first access and cached on that node. Returning `.` can load every field, including descendants and backlinks.

| Field | Type | Applies to | Meaning |
| - | - | - | - |
| `path` | string | **E** · All nodes | Escaped address, relative to the workspace for internal nodes. External reads retain the external address. The workspace root is `""`. You can query it, but cannot move, copy or remove it. |
| `kind` | string | **E** · All nodes | `directory`, `document`, `file` (non-Markdown), `section`, `frontmatter` or `references`. |
| `name` | string | **E** · All nodes | Last address component, including heading markers for sections. Empty at the workspace root. |
| `parent` | string | **E** · All nodes except the workspace root | Actual parent address, even for a subtree query. |
| `depth_fs` | integer | **E** · All nodes | Filesystem steps from the workspace root. Sections and blocks inherit their document's depth. An explicit external read starts at 0 on the selected file or directory. |
| `depth_h` | integer | **E** · All nodes | Steps within the document. Directories, files and documents have depth 0. Top-level sections, frontmatter and closing references have depth 1. Each subsection adds 1. |
| `depth` | integer | **E** · All nodes | Total steps from the root, equal to `depth_fs + depth_h`. |
| `children` | array | **L** · All nodes | Direct child nodes. |
| `backlinks` | array | **L** · All nodes | Resolved links targeting exactly this node. |
| `audit` | object | **L** · All nodes | Complete outgoing link scan for this scope, returning `broken`, `scanned`, `excluded`, `skipped` and `total`. |
| `raw` | string | **L** · Non-directory nodes | Original line endings and spelling. A whole file retains its BOM. A section starts at its heading. Frontmatter returns the interior without delimiters. |
| `stem` | string | **E** · `file`, `document` | File or document name without its last extension. |
| `suffix` | string | **E** · `file`, `document` | File or document extension, including the dot when present. |
| `n_bytes` | integer | **E** · `file`, `document` | Byte count in the selected workspace, including any BOM and original line endings. Also included in directory listings. |
| `n_chars` | integer | **L** · `file`, `document` | Unicode code points in normalized UTF-8 text, including line breaks. A BOM contributes 0 and CRLF contributes 1. |
| `n_lines` | integer | **L** · `file`, `document` | Logical lines, including a final unterminated line. Empty text has 0 lines. A trailing line break adds no extra blank line. |
| `bom` | boolean | **L** · `file`, `document` | The file starts with a UTF-8 byte order mark. |
| `newline` | string or null | **L** · `file`, `document` | Observed line endings, one of `"lf"`, `"crlf"`, `"cr"` or `"mixed"`. Null when there are no line breaks. |
| `final_newline` | boolean | **L** · `file`, `document` | The last bytes form a line break. False for an empty file. |
| `document` | string | **E** · `document`, `section`, `frontmatter`, `references` | Owning Markdown file. |
| `line` | integer | **E** · `document`, `section`, `frontmatter`, `references` | First line of the node, starting at 1 for the document. |
| `end_line` | integer | **L** · `document` / **E** · `section`, `frontmatter`, `references` | Last line of the node, including descendants. One-based and inclusive. |
| `body_start`, `body_end` | integers or null | **L** · `document` / **E** · `section`, `frontmatter`, `references` | First and last lines of direct text, one-based and inclusive. An empty document preamble gives null bounds. Empty block and section bodies omit them. |
| `content` | string | **L** · `document`, `section`, `frontmatter`, `references` | Whole document, section including heading and descendants, frontmatter interior or closing definitions. |
| `body` | string | **L** · `document`, `section`, `frontmatter`, `references` | Document preamble, direct section text before child headings, frontmatter interior or closing definitions. |
| `links` | array | **L** · `document`, `section`, `references` / **E** · `frontmatter` | Written links owned directly by this node. Frontmatter has none. Read labels, destinations and locations without opening targets. |
| `resolved_links` | array | **L** · `document`, `section`, `references` / **E** · `frontmatter` | The same occurrences with workspace resolution and status. |
| `frontmatter` | object or null | **L** · `document`, `frontmatter` | Parsed YAML or TOML mapping, or null on a document without frontmatter. |
| `title` | string | **E** · `section` | Section heading text without the heading markers. |
| `level` | integer | **E** · `section` | Section heading level, 1-6. An H3 directly under an H1 has level 3 but heading depth 2 from the document. |
| `slug` | string | **L** · `section` | Section anchor without `#`. Duplicate anchors gain suffixes such as `-1`. |
| `occurrence` | integer | **E** · `section` | One-based position among siblings with the same title and level. Omitted for a unique heading. |

Use `.content` and `.body` for Markdown text normalized to LF without a file BOM. Direct body text includes code and lists. Use `.raw` when preserving the original spelling and line endings matters.

The three format fields inspect bytes without decoding text. You can find mixed line endings and bare CR even though normalized text reads and rewrites reject them. Counts of characters and lines use decoded text without parsing Markdown.

Depth stays the same when you query a workspace node directly. For `docs/setup.md/# Setup/### Install`, the depths are 2 filesystem steps and 2 heading steps, for a total of 4. The heading level is 3. To count steps from the selected node, use `.depth as $start | walk_nodes | {path, steps: (.depth - $start)}`.

### Built-in jq helpers

Query and generated content share these helpers. Use `walk_fs` to list paths and sizes without opening documents. To inspect headings only in selected documents, filter first, then use `walk_nodes`.

```sh
mdrefit query docs -s 'walk_fs | documents | select(.n_bytes < 10000) | walk_nodes | sections | .title'
mdrefit query docs -s 'walk_fs | documents | select(.newline == "mixed" or .bom) | .path'
mdrefit query docs -s 'recurse(if .depth_h < 2 then .children[] else empty end) | sections | .title'
```

| Helper | Input | Behavior |
| - | - | - |
| `walk_fs` | Any node | Yields the current node, then descends only through directories in `.children[]` order. Files and documents are leaves. |
| `walk_nodes` | Any node | Recursively yields the current node and every descendant in `.children[]` order. |
| `files` | Node | Passes nodes where `.kind` is `"file"` or `"document"`. |
| `documents` | Node | Passes nodes where `.kind` is `"document"`. |
| `sections` | Node | Passes nodes where `.kind` is `"section"`. |
| `frontmatter` | Node | Emits `.frontmatter` for each document with parsed frontmatter. |
| `broken` | Resolved link record | Passes records where `.status` is `"broken_file"` or `"broken_fragment"`. |
| `md_link` | `section`, `document` or `file` | Links to the input node. In a query, sections use `[Title](#slug)` and files use `[name](path)` from the workspace root. In generated content the link is relative to the receiving document. |
| `md_link_from($path)` | `section`, `document` or `file` | Overrides the origin. Pass the receiving document, a directory ending in `/`, `"."` for workspace-relative links or `"/"` for absolute site paths. Use `/` separators. Leading `./` is optional. |
| `toc` | `section` | Shorthand for `toc(6)`. |
| `toc($level)` | `section` | Emits a bullet with `md_link` for each section up to the requested heading level. Direct children of the starting document or section are flush left. Each further step adds two spaces. |

```sh
mdrefit query docs/guide.md -s 'walk_nodes | toc(3)' -F plain
mdrefit query 'docs/setup.md/# Setup' -s '.children[] | walk_nodes | toc' -F plain
mdrefit query docs -s 'walk_fs | documents | md_link_from("docs/index.md")' -F plain
```

Both link helpers collapse multiline titles, escape labels, unescape VFS path components and URI-encode them. A same-document section uses only its fragment. Empty slugs omit the `#`. The origin controls how to reach the selected target. It need not exist.

| Origin for the Install section of `docs/setup.md` | Markdown |
| - | - |
| `md_link_from("docs/setup.md")` | `[Install](#install)` |
| `md_link_from("docs/index.md")` or `md_link_from("docs/")` | `[Install](setup.md#install)` |
| `md_link_from("guides/index.md")` | `[Install](../docs/setup.md#install)` |
| `md_link_from(".")` or `md_link_from("index.md")` | `[Install](docs/setup.md#install)` |
| `md_link_from("/")` | `[Install](/docs/setup.md#install)` |

Use the last form when the workspace mirrors a site's URL tree. Link checks and repairs leave site-root URLs alone. Choose an origin inside the workspace. URLs, drive paths, absolute paths other than `"/"` and `..` components fail with `INVALID_QUERY`.

The target may come from an absolute read. A relative link across drives or a site URL to a file outside the workspace fails with `INVALID_QUERY`. Ordinary reads remain available.

The jq adapter reserves the variable name `__mdrefit` for the link origin and TOC context. It rejects a conflicting user binding before opening the workspace.

### Reference definitions

`docs/operations.md/@references` addresses the closing top-level definitions. Replacing the final section body leaves this block intact. Its definitions belong to that block. The full document includes the source once.

### Link fields

- **Direct ownership.** A preamble link belongs to its document. A heading's direct links belong to that section. An untitled heading and its descendants have no address, so their links belong to the nearest addressable section or the document. Use `walk_nodes | .links[]?` for every occurrence in a subtree.
- **Written vs resolved.** Written links expose `source`, `document`, `label`, `target`, `fragment`, `kind` and `line`. Resolved links and backlinks add `resolved` and `status`. Self-links and repeats count individually.
- **Exact backlinks.** A link to `docs/setup.md#install` appears only in the target section's backlinks. Use `walk_nodes | .backlinks[]?` to include descendants.

`mdrefit query docs/setup.md -s 'walk_nodes | .resolved_links[]?' -F ndjson` emits one object per link. Here is the single result, expanded for readability.

```json
{
  "source": "docs/setup.md/# Setup/## Requirements",
  "document": "docs/setup.md",
  "label": "environment sample",
  "target": "../notes/environment.txt",
  "resolved": "notes/environment.txt",
  "fragment": null,
  "kind": "link",
  "status": "ok",
  "line": 18
}
```

| Field | Meaning |
| - | - |
| `source`, `document` | Node that owns the link and the file containing it. Link records use workspace-relative addresses for workspace files, even when the query root is absolute. The owner can be a section or `@references`. |
| `label` | Original link label. |
| `target`, `resolved` | Written destination and resolved workspace path. `resolved` is `null` for `external` and `broken_file`. Both `broken_fragment` and `skipped` keep the resolved file path. |
| `fragment` | Anchor without `#`, or `null` when absent. |
| `kind` | `link`, `image` or `definition`. |
| `status` | `ok`, `broken_file`, `broken_fragment`, `external` or `skipped`. A skipped target could not be checked. |
| `line` | One-based line in the original document. |

### File change fields

The changes and diff follow the review direction. Filter either endpoint with `.changes[] | select(.path == "b.md" or .old_path == "b.md")`. Repeated paths retain their order.

#### Edit record fields

| Field | Type and meaning |
| - | - |
| `edit_id` | Full eight-character lowercase hex identifier. |
| `status` | `pending`, `committed` or `undone`. |
| `mode` | `preview` (forward) or `undo_preview` (inverse). |
| `warnings` | Array of warning strings for the review. |
| `operations` | Ordered descriptions of effective forward steps, even during undo. |
| `stats` | Whole-edit file action counts (`modified`, `added`, `deleted`, `moved`). |
| `changes` | Array of per-entry change records in the review direction. |
| `diff` | Complete textual diff in the review direction. |
| `trimmed` | [Bounded excerpts](#trimmed-and-full-diffs) for all changes in the review. |

Preparation returns `diff_stats` and `replacements` alongside the page. Apply and undo also return `replacements`. To inspect totals in a jq edit expression, use `.stats`.

A direct copy in `.operations` reads `copy: docs/guide.md -> docs/manual.md`. Both generated copies and generated inserts appear as `generate: docs -> docs/index.md`. A generated update reads `update: docs/index.md/# Index/## Paths through the collection (from docs)`. These descriptions omit the filter and literal text. Use `.changes[].operations` for effects in the direction under review.

#### File change entries (`.changes[]`)

| Field | Type and meaning |
| - | - |
| `path` | Workspace-relative result path, or the original path for a deletion. Empty directory rows append a trailing `/`. |
| `old_path` | Original address of a moved entry (with a trailing `/` for an empty directory). Omitted otherwise. |
| `action` | `add`, `modify`, `delete` or `move`. A move with repairs counts once as a move. |
| `derived` | Boolean. True when all changes to this file are automatic. |
| `added`, `removed` | Line counts before any clipping. Both are `0` for binary files and empty directories. |
| `operations` | Ordered descriptions of changes to this file, including placement shifts, merged keys and link repairs. |
| `trimmed` | A [bounded excerpt](#trimmed-and-full-diffs) computed on access. |
| `before`, `after` | Text on either side of the change in the selected direction. `null` when absent, binary or an empty directory. |
| `diff` | Complete textual diff in that direction. |

Empty directory rows do not count toward file `.stats`. Binary files and empty directories carry `before: null`, `after: null`, `added: 0` and `removed: 0`.

## Using query results

### Read files, sections, and frontmatter

```sh
mdrefit query docs/guide.md
mdrefit query 'docs/guide.md/# Guide' -s '.body'
mdrefit query 'docs/setup.md/# Setup/## Install' -s '{title, level, body}'
mdrefit query docs -s '.children[].path' -F plain
mdrefit query docs -s 'walk_fs | documents | select(.frontmatter.status == "reviewed") | .path' -F plain
```

The first command preserves the BOM, line endings and any missing final newline. Invalid UTF-8 fails the read. The second command selects the introduction under `# Guide`. A section's `.body` ends at its first child heading. Its `.content` includes the heading and all descendants.

### Traverse files, backlinks, and edit changes

```sh
# List candidate files before copying a tree (a copy with -s generates text instead).
mdrefit query docs -s 'walk_fs | files | .path' -F plain
mdrefit prepare copy docs --to backup

# Find distinct documents linking to the glossary (a directory backlink targets only that directory).
mdrefit query notes/glossary.md -s '.backlinks | map(.document) | unique[]' -F plain

# Distinguish equal heading titles by their canonical addresses.
mdrefit query docs -s 'walk_nodes | sections | select(.title == "Before") | {path, slug, body}'

# Inspect automatic link repairs or derived changes in the latest edit.
mdrefit query -1 -s '.changes[] | select(.derived) | {path, trimmed}'
```

### Generate a contents list

Use the [built-in jq helpers](#built-in-jq-helpers) to build tables of contents and relative link lists directly from the current draft.

```sh
mdrefit query docs/guide.md -s 'walk_nodes | toc(3)' -F plain
mdrefit prepare update 'docs/index.md/# Index/## Paths through the collection' --scope body --from docs \
  -s 'walk_fs | documents | select(.path != "docs/index.md") | "- " + md_link'
mdrefit prepare update 'docs/guide.md/# Guide/## Next steps' --scope body --from docs/guide.md \
  -s 'walk_nodes | sections | select(.level == 2 and .title != "Next steps") | "- " + md_link'
```

Both target headings must exist. Use `update --scope body` for plain text in a section. A generated `copy` or `insert` can create a new document, but insertion under an existing heading requires one complete subtree. Generated strings see prior steps. Preserve one verbatim, join several with LF and reject non-strings or an incomplete scan. A replacement needs at least one result. An explicit empty string clears the body.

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

### Trimmed and full diffs

Line counts always precede clipping. Moves include both names.

| Property | `.trimmed` | `.diff` |
| - | - | - |
| Context lines | `1` | `3` |
| Default / max lines per file | `40` (`--max-lines 1-500`) | Unlimited |
| Character cap per file | `40,000` | Unlimited |
| Long-line clipping | `200`-char limit (shows changed region with nearby context) | None |
| Changed-run elision | Runs of `8+` lines keep `3` edge lines at each end | None |
| `diff --git` header | Omitted | Included |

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
