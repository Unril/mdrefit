# Query data and preview output

This reference describes the target interface. For the running program, see [CLI help](./cli-reference.md) and the [MCP tools](../docs/src/content/docs/reference/mcp-tools.md). Examples use a copy of the [sample workspace](../tests/fixtures/workspace/) unless noted. Output omits colors and padding.

Start with [views and scope](#views-and-scope). For jq, look up [node fields](#node-fields), [link fields](#link-fields) or [file changes](#file-change-fields). Compare [CLI and MCP results](#from-a-query-to-a-result), [build an edit from a query](#using-query-results) or inspect a [preview and patch](#preview-and-diff-formats).

## Views and scope

```sh
mdrefit query docs/setup.md
mdrefit prepare move docs/setup.md --to docs/install.md --view files
mdrefit query -1/docs/install.md --view raw
mdrefit query -1 --view broken-links
```

`query` defaults to `outline`. Preparation defaults to `files`. Choose the same `view` on a new edit and its first query to get the same data. The [root](./cli-mcp-design.md#read-and-inspection) is a live path, an edit reference or an edit reference followed by a path. `./abc` always means a live path. Use the full returned ID for reliable retries.

| View | Live path | Bare edit ID or preparation |
| - | - | - |
| `outline` | Files, headings and frontmatter nodes | Surviving affected files, including automatic repairs, with their structure |
| `raw` | Literal content of the selected text | Content of those surviving files |
| `frontmatter` | Parsed mappings in scope | Mappings in surviving affected documents |
| `links` | Outgoing links in scope | Outgoing links in surviving affected documents |
| `backlinks` | References to the named target from anywhere in the workspace | References to surviving affected files from anywhere in the result |
| `broken_links` | Broken links in scope, plus scan metadata | Audit the entire resulting workspace, including untouched pages |
| `stats` | File inventory | Counts for the change |
| `files` | Matching files marked `noop` | One summary per changed file |
| `ops` | Same files, with empty operation lists | Same changes with their operation details |
| `trimmed` | No changes | Diff excerpts with explicit omissions |
| `diff` | No changes | Complete diffs |

**Content views** (the first six rows) always describe the result of applying the edit (`mode="preview"`). For a pending or undone edit, read the staged result over the current workspace. For a committed edit, verify the applied effects and read the current files. A suffix such as `-1/README.md` can reach unchanged content. A deleted file has no resulting content. A bare ID with only deletions yields an empty outline.

**Change views** (the last five rows) show the next action. Pending and undone edits show the forward change (`preview`). A committed edit shows the verified reversal (`undo_preview`). Match either endpoint of a move, including a removed path. A path filter never narrows apply or undo. To see the text removed from a file, select `.before` in a forward `files` query.

**Backlinks before publication.** In a separate workspace, `guide.md` has a `## Setup` heading. `readme.md` links to `guide.md#setup`. An untouched `future.md` already links to `docs/guide.md#setup`. The `docs` directory is empty. Moving the guide repairs the first link and makes the second valid without changing `future.md`.

```sh
mdrefit prepare move guide.md --to docs/guide.md
mdrefit query -1/docs/guide.md --view backlinks --slurp -s 'map(.document) | unique | .[]' -F plain
mdrefit query -1/future.md --view links -s '{target, status}' -F ndjson
```

The two queries print the following values to stdout.

```text
future.md
readme.md
{"target":"docs/guide.md#setup","status":"ok"}
```

## Query return formats and examples

`view` chooses the data passed to `select`. A jq expression filters or projects those records. CLI `--slurp` feeds the entire input array to the expression. Apply `limit` and MCP `skip` to the emitted values, then format the result. Folder traversal (`max_depth`) and heading ancestry (`heading_depth`) are independent.

| View | Data available to jq and in structured output |
| - | - |
| `outline` | [Node fields](#node-fields). The default output is a summary. |
| `links`, `backlinks`, `broken_links` | One [link record](#link-fields) per occurrence. |
| `frontmatter` | `{path, frontmatter}` for each document with a parsed mapping. |
| `raw` | `{path, content}` once per text file or selected fragment. Plain output writes just the content. |
| `stats` | One record for the scope. A live inventory gives `{files}` with the file count. An edit gives `{modified, added, deleted, moved}`. The page's `stats` always covers the whole edit. |
| `files`, `ops` | [File change fields](#file-change-fields). `ops` includes the operation list by default. |
| `trimmed`, `diff` | File summary and excerpt (`.trimmed`) or complete patch text (`.diff`). Select `.diff` for the full text of a change, even when reviewing excerpts. |

### Node fields

With `outline` and no selection you get a summary. Directories return `path` and `kind`. Files and unopened documents add `size`. Open documents, sections and frontmatter add `line` and `end_line` instead.

The table lists the 22 fields available across node kinds. Use `.` to return [the complete record](#reading-a-section-record) or name the fields you need. With `--arg field content`, `.[$field]` returns the same value as `.content`. Missing keys evaluate to `null` in `jq`.

| Field | Type | Meaning and availability |
| - | - | - |
| `path` | string | Workspace-relative address with escaping already applied. The workspace root is `""`. You can query it, but cannot move, copy or remove it. |
| `kind` | string | `directory`, `document`, `file` (non-Markdown), `section` or `frontmatter`. |
| `name` | string | Last address component, including heading markers for sections. Empty at the workspace root. |
| `parent` | string | Actual parent address, even for a subtree query. Absent at the workspace root. |
| `fs_depth` | integer | Filesystem steps from the query root. Virtual children inherit their document's depth. |
| `heading_depth` | integer | Virtual steps from the document or selected virtual root. Top-level headings and frontmatter are one step below a document. |
| `stem` | string | File or document name without its last extension. |
| `suffix` | string | File or document extension, including the dot when present. |
| `size` | integer | File or document size in bytes in the selected workspace. |
| `document` | string | Owning Markdown file for a document, section or frontmatter block. |
| `title` | string | Section heading text without the heading markers. |
| `level` | integer | Section heading level, 1–6. An H3 directly under an H1 has level 3 but heading depth 2 from the document. |
| `slug` | string | Section anchor without `#`. Duplicate anchors gain suffixes such as `-1`. |
| `occurrence` | integer | One-based position among siblings with the same title and level. Omitted for a unique heading. |
| `line`, `end_line` | integers | First and last document lines of the node, including descendants. |
| `body_start`, `body_end` | integers | First and last lines of direct text. Absent for an empty body. All line spans are one-based and inclusive. |
| `frontmatter` | object | Parsed YAML or TOML mapping on the document or frontmatter node, when available. |
| `content` | string | Whole document, section including heading and descendants, or frontmatter interior. |
| `body` | string | Document preamble, direct section text before child headings, or frontmatter interior. |
| `links` | array | [Resolved links](#link-fields) in a document or section subtree. Excludes frontmatter. |

### Link fields

`mdrefit query docs/setup.md --view links -F ndjson` emits one object per link. Here is the single result, expanded for readability.

```json
{
  "source": "docs/setup.md",
  "document": "docs/setup.md",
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
| `source`, `document` | Node whose links were requested and the file containing it. These differ for a section. |
| `target`, `resolved` | Written destination and resolved workspace path. `resolved` is `null` for `external` and `broken_file`. A `broken_fragment` keeps the file path. |
| `fragment` | Anchor without `#`, or `null` when absent. |
| `kind` | `link`, `image` or `definition`. |
| `status` | `ok`, `broken_file`, `broken_fragment`, `external` or `skipped`. A skipped target could not be checked. |
| `line` | One-based line in the original document. |

An ordinary query fails if it cannot read required content. A broken-link audit continues and reports skipped paths. For example, `mdrefit query docs/setup.md --view broken-links` finds no broken links and prints the following scan report to stderr.

```text
meta: scanned=1 excluded=0 skipped=0 total=0
```

MCP returns `items`, `truncated`, `next_skip` and `meta`. When more results exist, repeat the query with `skip=next_skip`. Otherwise `next_skip` is `null`. The `broken_links` view enables `meta` automatically. Other MCP queries return `meta: null`.

| Metadata field | Value |
| - | - |
| `scanned` | Number of Markdown documents scanned. |
| `excluded` | Array of paths omitted by ignore rules or exclusions. |
| `skipped` | Array of paths with reasons, such as a file too large to read. |
| `total` | Number of output values before pagination, after aggregation if used. |

For example, MCP `query(root="docs/setup.md", view="broken_links")` reports a completed scan with no broken links.

```json
{
  "items": [],
  "truncated": false,
  "next_skip": null,
  "meta": { "scanned": 1, "excluded": [], "skipped": [], "total": 0 }
}
```

An empty result can also mean some files went unchecked. See [an audit with skipped paths](./architecture-scenarios.md#comparing-query-results).

### From a query to a result

For ordinary outline queries the CLI defaults to [a tree](#reading-a-section-record) on a terminal and NDJSON on a pipe. Use `-C 1` to include the first nonblank line under each heading, even through a pipe. See [format defaults and restrictions](./cli-mcp-design.md#query-output-formats).

With [the sample workspace](../tests/fixtures/workspace/) as the root, these MCP `query` arguments select second-level headings and return just their addresses and starting lines.

```json
{
  "root": "docs/setup.md",
  "select": "select(.kind == \"section\" and .level == 2) | {path, line}",
  "limit": 1
}
```

```json
{
  "items": [{ "path": "docs/setup.md/# Setup/## Requirements", "line": 5 }],
  "truncated": true,
  "next_skip": 1,
  "meta": null
}
```

Use `skip=1` to continue. The equivalent CLI query without the page limit emits both matches as newline-delimited JSON.

```sh
mdrefit query docs/setup.md -s 'select(.kind == "section" and .level == 2) | {path, line}' -F ndjson
```

```text
{"path": "docs/setup.md/# Setup/## Requirements", "line": 5}
{"path": "docs/setup.md/# Setup/## Install", "line": 28}
```

The same live selection in `json` produces a single array. In `table` the keys become column headings. An edit-root JSON query also carries [review metadata](#structured-preview).

```sh
mdrefit query docs/setup.md -s 'select(.level == 2) | {path, line}' -F json
```

```text
[{"path": "docs/setup.md/# Setup/## Requirements", "line": 5}, {"path": "docs/setup.md/# Setup/## Install", "line": 28}]
```

```sh
mdrefit query docs/setup.md -s 'select(.level == 2) | {path, line}' -F table
```

```text
path                                   line
docs/setup.md/# Setup/## Requirements  5
docs/setup.md/# Setup/## Install       28
```

To count the H2 headings, run `mdrefit query docs/setup.md --slurp -s 'map(select(.level == 2) | .path) | length' -F json`. It prints `[2]` because the filter emits one number and JSON output wraps all values in an array.

### Reading a section record

Run `mdrefit query docs/setup.md -F tree` in [the sample workspace](../tests/fixtures/workspace/). The parent spans lines 1–34, but its own body ends before Requirements.

```text
docs/setup.md (34 lines)
└── 1:# Setup  L1-34 (body 2-4)
    ├── 5:## Requirements  L5-27
    └── 28:## Install  L28-34
```

Select the Install section to see its complete record, including text and links.

```sh
mdrefit query docs/setup.md -s 'select(.slug == "install")' -F ndjson
```

The single result is expanded here for readability.

````json
{
  "path": "docs/setup.md/# Setup/## Install",
  "kind": "section",
  "name": "## Install",
  "parent": "docs/setup.md/# Setup",
  "fs_depth": 0,
  "heading_depth": 2,
  "slug": "install",
  "title": "Install",
  "document": "docs/setup.md",
  "level": 2,
  "line": 28,
  "end_line": 34,
  "body_start": 29,
  "body_end": 34,
  "content": "## Install\n\nRun the installation command from the repository root.\n\n```sh\nuv sync\n```\n",
  "body": "\nRun the installation command from the repository root.\n\n```sh\nuv sync\n```\n",
  "links": []
}
````

For the Markdown alone, `mdrefit query "docs/setup.md/# Setup/## Install" --view raw` prints the complete section without JSON quoting. Child sections, if any, appear only once.

````text
## Install

Run the installation command from the repository root.

```sh
uv sync
```
````

### Link and metadata views

Use `view="links"` with `select=".target"` to return the original link destinations. Omit `--heading-depth` for all four views below. For `backlinks`, supply a target or edit ID and omit `--max-depth` because the search covers the workspace. These jq expressions illustrate the [selection rules](./architecture-contracts.md#query-views-and-scan-metadata).

```jq
# links
.links[]

# broken_links
.links[] | select(.status == "broken_file" or .status == "broken_fragment")

# frontmatter
select(.frontmatter != null) | {path, frontmatter}

# backlinks to a file
.links[] | select(.resolved == $path)

# backlinks to a directory or its descendants
.links[] | select(.resolved != null and
  (.resolved == $path or (.resolved | startswith($path + "/"))))

# backlinks to a section, including any duplicate-heading suffix in the slug
.links[] | select(.resolved == $document and .fragment == $slug)
```

Backlinks include self-links. Use `select(.document != .resolved)` to exclude them for a document. `frontmatter` returns one mapping per matching document. For example, `mdrefit query docs --view frontmatter -F ndjson --limit 1` prints the following record.

```text
{"path": "docs/operations.md", "frontmatter": {"status": "reviewed", "owners": ["documentation", "operations"]}}
```

See the [query contract](./architecture-contracts.md#read-only-vfs-query-layer), [adapter formats](./cli-mcp-design.md#read-and-inspection) and [worked queries](./architecture-scenarios.md#s20-query-workspace-structure-aggregate-read-slices-and-check-links).

### Using query results

The CLI accepts [an array of operations or a list of paths](./cli-mcp-design.md#composable-json-pipelines-and-cli-workflows). Stop if the query or preparation fails. Review the preview and warnings before deciding whether to apply the returned ID.

Project just the fields the edit needs. For a workspace-wide query, `select(.path != "")` excludes the root. Check the order. Moving a directory first can invalidate later paths to its children.

#### Copy examples into a parallel directory

Collect every section titled Example at any level. Keep the source directory in each destination so equal filenames in different folders stay distinct.

```sh
ops=$(mdrefit query docs -F json -e -s '
  select(.kind == "section" and .title == "Example")
  | {op: "copy", paths: [.path], destination: ("examples/" + .document)}') &&
  printf '%s\n' "$ops" | mdrefit prepare --from-json - --view ops
```

Each match produces one copy operation because the destinations differ. `-F json` collects the operations into one array. Run just the query to inspect it. Both copies share one preview. The ID varies by run.

```text
examples/docs/concepts/projects.md (+13 -0, new)
  - insert: examples/docs/concepts/projects.md/## Example
examples/docs/reference/configuration.md (+9 -0, new)
  - insert: examples/docs/reference/configuration.md/## Example
Stats: +22 -0 lines
Apply preview · Edit ID: 76c5f9f3
```

For a shared destination, emit only the path strings and pass them to `mdrefit prepare copy --from-json - --to examples.md`. Each copy sees the previous result.

#### Use backlinks to select pages for an update

Find each page that links to the environment sample. Several links from one document should select it only once.

```sh
pages=$(mdrefit query notes/environment.txt --view backlinks --slurp \
  -s 'map(.document) | unique | .[]' -F ndjson -e) &&
  printf '%s\n' "$pages"
```

```text
"docs/reference/index.md"
"docs/setup.md"
```

If these are the intended pages, pass those exact paths to one prose update. The preview reports three replacements across the two files. The query selects documents, so matching prose anywhere in those pages is in scope.

```sh
printf '%s\n' "$pages" | mdrefit prepare update --from-json - \
  --scope prose --old workspace --new 'working directory' --view files
```

#### Compare repeated headings

Group by title to find sections worth comparing. Equal titles alone do not imply duplicate content.

```sh
mdrefit query docs --slurp -F ndjson -s '
  map(select(.kind == "section") | {title, path}) | group_by(.title) | .[]
  | select(length > 1) | {title: .[0].title, paths: map(.path)}'
```

The query finds five repeated titles. Here is one result.

```json
{
  "title": "Before",
  "paths": [
    "docs/operations.md/# Operations/## Move a guide/### Before",
    "docs/operations.md/# Operations/## Split a checklist/### Before"
  ]
}
```

For a selection you can pass directly to an edit, emit one `{path, line, end_line}` record per match. The line numbers help you inspect the result. The edit uses only `path`.

#### Generate a contents list

Use the parsed slug of each H2 to write links for the same document. `-F plain` prints selected strings without JSON quotes.

```sh
mdrefit query docs/setup.md -F plain \
  -s 'select(.kind == "section" and .level == 2) | "- [" + .title + "](#" + .slug + ")"'
```

```text
- [Requirements](#requirements)
- [Install](#install)
```

Check link labels for Markdown punctuation before pasting. The list is a snapshot of the current headings.

## Preview and diff formats

Rename Install in the sample workspace. The default `files` preview shows one replacement and two automatic link repairs. No workspace files change. Use the ID from your run in subsequent queries.

```sh
mdrefit prepare update "docs/setup.md/# Setup/## Install" --scope heading --old Install --new Installation
```

```text
docs/guide.md (+1 -1, derived)
docs/setup.md (+1 -1)
README.md (+1 -1, derived)
replacements: 1
Stats: +3 -3 lines
Apply preview · Edit ID: d0bc463f
```

After apply, the same `files` query labels the reversal `Undo preview · Edit ID: d0bc463f`. For transfers, show how the destination resolved. These are separate examples, each with a different starting workspace.

| Request | What to show in the review |
| - | - |
| `move a.md --to b.md`, vacant `b.md` | Rename `a.md` to `b.md`. |
| `move a.md --to docs`, existing directory | Move `a.md` into `docs/a.md`. |
| `move a.md --to b.md`, existing page | Append `a.md` to `b.md`, merge frontmatter and remove `a.md`. List any overwritten keys. |
| `copy a.md --to b.md`, existing page | Append and merge as above. Keep `a.md`. |
| Extract an H2 followed by an H3 into a new `faq.md` | Show both levels unchanged. Use `--view outline` to see the H3 under the H2. |

See [transfer rules](./architecture-contracts.md#move-endpoints) for explicit placement. The [S03 merge](./architecture-scenarios.md#s03-merge-sections-with-duplicate-titles) includes these warnings alongside the file counts.

```text
Append a.md to b.md and remove a.md on apply.
Frontmatter in b.md will be overwritten for status, tags and build.
```

### Skipped steps

Suppose `a.md` is absent and `b.md` exists. Run `mdrefit prepare remove a.md b.md`. The CLI writes `a.md (noop)` to stderr and shows only the removal of `b.md` in the preview. MCP and CLI JSON include `"warnings": ["a.md (noop)"]` alongside the usual preview fields.

Report skipped paths in request order during preparation only. They add no change records, counts or patch hunks. Later queries show the saved edit. If `a.md` appears before apply, it survives. A live query's `action="noop"` describes an existing file and is independent of these warnings.

If both files are absent, MCP and CLI JSON return this entire result for any valid view.

```json
{ "status": "noop", "warnings": ["a.md (noop)", "b.md (noop)"] }
```

The CLI exits successfully. Outside JSON, it sends the warnings to stderr and leaves stdout empty, including for patch and raw output. No review was created. Only proceed to apply when preparation returned an `edit_id`.

### File change fields

Query `files` to filter by change, even after a deletion. `ops` adds the operation list to the default summary. For example, `mdrefit query d0bc463f --view files -s 'select(.derived) | .path' -F plain` prints `docs/guide.md` and `README.md` on separate lines.

An empty directory can be the entire change. Show `backup/ (new dir)` for creation or restoration and `old/empty/ -> new/empty/ (moved)` for a moved empty directory. Omit parents implied by their children. Count visible directory entries in filter warnings. Keep `stats` limited to files.

| Field | Type and meaning |
| - | - |
| `path` | Workspace-relative result path, or the original path for a deletion. |
| `old_path` | Original address of a moved file. Omitted otherwise. |
| `action` | `add`, `modify`, `delete`, `move` or `noop`. A move with repairs counts once as a move. |
| `derived` | Boolean. True when all changes to this file are automatic. |
| `added`, `removed` | Line counts before any clipping. |
| `operations` | Ordered descriptions of changes to this file, including placement shifts, merged keys and link repairs. |
| `trimmed` | String. Compute the [bounded excerpt](#trimmed-and-full-diffs) only for the `trimmed` view or an explicit field request. |
| `before`, `after` | Text on either side of the change in the selected direction. A missing side is `null`. |
| `diff` | Complete textual diff in that direction. |

The default `files` summary ends at the line counts. Request expensive text fields explicitly or use `-s '.'` to expand the record. A live file has `action="noop"`, `operations=[]`, equal text on both sides, zero changed lines and an empty diff. Its `ops` view lists it once. Live `diff` and `trimmed` views emit no change records.

### Stats and operations

`mdrefit query d0bc463f --view stats` prints the totals and ID.

```text
Stats: +3 -3 lines
Apply preview · Edit ID: d0bc463f
```

`mdrefit query d0bc463f --view ops` explains why the files changed.

```text
docs/guide.md (+1 -1, derived)
  - repair links (1)
docs/setup.md (+1 -1)
  - rename heading: docs/setup.md/# Setup/## Install -> docs/setup.md/# Setup/## Installation
README.md (+1 -1, derived)
  - repair links (1)
replacements: 1
Stats: +3 -3 lines
Apply preview · Edit ID: d0bc463f
```

### Trimmed and full diffs

Focus on the repaired link in `docs/guide.md`. Both commands show one file. Each sends this warning to stderr, or includes it in `warnings` for a structured edit page.

```text
Showing 1 of 3 files. Applying this edit changes all 3.
```

Count distinct matching files before paging. Filtering by either endpoint of a move must show the same rename and any changes inside that file. Refer to undo for a reversal. If a jq projection discards file identity, show only the known whole-edit count. Never infer a file count from the number of emitted values.

```sh
mdrefit query d0bc463f/docs/guide.md --view trimmed
```

```diff
docs/guide.md (+1 -1, derived)
replacements: 1

--- docs/guide.md
+++ docs/guide.md
@@ -6,3 +6,3 @@

-Complete [Setup](setup.md#install).
+Complete [Setup](setup.md#installation).

Stats: +3 -3 lines
Apply preview · Edit ID: d0bc463f
```

`trimmed` uses one context line. For a run of eight or more changed lines, keep three at each edge and label the omitted count. Limit the excerpt to 40 lines by default (`--max-lines 1` through `500`) and 40,000 characters, including headers and separators. Mark any further omissions and point to `--view diff`.

```sh
mdrefit query d0bc463f/docs/guide.md --view diff
```

```diff
docs/guide.md (+1 -1, derived)
replacements: 1

diff --git a/docs/guide.md b/docs/guide.md
--- a/docs/guide.md
+++ b/docs/guide.md
@@ -4,7 +4,7 @@

 ## First steps

-Complete [Setup](setup.md#install).
+Complete [Setup](setup.md#installation).

 ## Next steps

Stats: +3 -3 lines
Apply preview · Edit ID: d0bc463f
```

`diff` keeps all changes and three context lines. For a move, include `rename from` and `rename to` plus any repair hunks. To save only the patch and compare the resulting file, run these **before applying**.

```sh
mdrefit query d0bc463f --view diff -F patch > edit.patch
mdrefit query d0bc463f/docs/guide.md --view raw > expected.md
```

- **Patch.** `-F patch` implies `diff`. Applying the patch to an identical base must reproduce the result byte for byte, including names, BOM, CRLF and missing final newlines. After commit, the patch describes undo. Before writing any bytes, reject partial selection, paging, clipping, unsupported binary additions and changes to empty leaf directories, even when moving a tree that also contains files. Show those directories in the preview and use the saved ID to publish the complete edit. MCP accepts [V4A hunks](./architecture-scenarios.md#s12-apply-a-two-hunk-v4a-patch) as input. CLI patch export uses unified diff.
- **Raw.** Print one text file or section exactly once without decoration or an added newline. Preserve the file's BOM and line endings for a whole-file export, including staged content. Use JSON for multiple results so file boundaries remain visible. Opaque bytes need a byte-preserving transfer.
- **Streams.** Keep warnings and the resolved ID on stderr for plain and patch output. Disable color, wrapping and summaries on stdout. Arbitrary jq strings use `-F plain`, which adds a line ending per value.

### Structured preview

`mdrefit query d0bc463f --view files -F json` returns the same fields as the original `prepare_edit` response. The file summaries are data that either client can render or filter.

```json
{
  "edit_id": "d0bc463f",
  "mode": "preview",
  "items": [
    { "path": "docs/guide.md", "action": "modify", "derived": true, "added": 1, "removed": 1 },
    { "path": "docs/setup.md", "action": "modify", "derived": false, "added": 1, "removed": 1 },
    { "path": "README.md", "action": "modify", "derived": true, "added": 1, "removed": 1 }
  ],
  "truncated": false,
  "next_skip": null,
  "meta": null,
  "stats": { "modified": 3, "added": 0, "deleted": 0, "moved": 0 },
  "replacements": 1,
  "diff_stats": "+3 -3 lines",
  "warnings": []
}
```

`truncated` means there are more **records**. Continue with `query` using the full ID, the same view and `skip=next_skip`. Omission markers inside `trimmed` describe shortened text.

Each MCP item must fit intact within `MAX_FILE_BYTES` (5 MiB), measured as compact UTF-8 JSON before transport. This limit applies independently of excerpt clipping. For an oversized item, raise `InputError(INVALID_QUERY)`, report the limit and suggest a narrower selection or the CLI.

On every page, `stats` counts each file once, `diff_stats` gives the line delta before clipping and `replacements` counts substitutions, or is `null` for operations without substitutions. These totals and warnings cover the entire edit, including files hidden by a filter. For committed edits, content views report actual forward totals from publication. Change views report the verified inverse totals.

### MCP request and response for a move

This example uses [S01's workspace](./architecture-scenarios.md#s01-move-one-section-to-another-document). The CLI accepts the `operations` array through `prepare --from-json`. MCP `prepare_edit` takes the whole request.

```json
{
  "operations": [
    {
      "op": "move",
      "paths": ["guide.md/# Guide/## Installation"],
      "destination": "tutorials/setup.md"
    }
  ],
  "view": "files"
}
```

The section becomes a new file and a README link follows it. The ID is illustrative.

```json
{
  "edit_id": "abc12345",
  "mode": "preview",
  "items": [
    { "path": "guide.md", "action": "modify", "derived": false, "added": 0, "removed": 18 },
    { "path": "README.md", "action": "modify", "derived": true, "added": 1, "removed": 1 },
    { "path": "tutorials/setup.md", "action": "add", "derived": false, "added": 18, "removed": 0 }
  ],
  "truncated": false,
  "next_skip": null,
  "meta": null,
  "stats": { "modified": 2, "added": 1, "deleted": 0, "moved": 0 },
  "diff_stats": "+19 -19 lines",
  "replacements": null,
  "warnings": []
}
```

Send `{"root":"abc12345","view":"trimmed"}` to `query` for a shorter diff or `{"root":"abc12345/tutorials/setup.md","view":"outline"}` to check the resulting headings.

**Successful apply.** After review, send `{"edit_id":"abc12345"}` to `apply_edit`. The result counts the files written. Use the same ID with `undo_edit` to reverse the move.

```json
{
  "edit_id": "abc12345",
  "status": "applied",
  "stats": { "modified": 2, "added": 1, "deleted": 0, "moved": 0 },
  "replacements": null,
  "warnings": []
}
```

**Conflict before apply.** In a separate run, suppose someone changes the Installation section after review. Re-previewing `abc12345` can return this [tool error](./cli-mcp-design.md#error-formatting-and-exit-codes). The CLI sends the same payload to stderr with `--error-format json` and exits with code `3`.

```json
{
  "error": "TransactionError",
  "message": "FILE_CHANGED: Reviewed structural effect changed",
  "code": "FILE_CHANGED",
  "reason": "modified"
}
```

No files changed during the failed preview. Inspect `guide.md/# Guide/## Installation` again. If the revised content should move, prepare the operation again and review its new ID.

See [preview rendering rules](./architecture-contracts.md#preview-rendering-rules) for limits and [S01](./architecture-scenarios.md#reviewing-the-move-before-publication) for the same change at different levels of detail.
