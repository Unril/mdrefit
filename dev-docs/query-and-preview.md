# Query data and preview output

Use `query` to read the workspace or inspect a saved edit. **Filtering the preview never limits what apply or undo changes.** Review the whole edit before publishing it.

Start with [views and scope](#views-and-scope) or [compare CLI and MCP results](#from-a-query-to-a-result). Look up [record fields](#query-record-reference), [build an edit from a query](#using-query-results), [review a diff](#preview-and-diff-formats) or [read a structured response](#structured-preview).

Run each example from the root of a fresh copy of the [sample workspace](../tests/fixtures/workspace/) unless a separate setup is given. Pipelines use POSIX shell syntax. Output omits colors and padding. Substitute the full ID from your run for illustrative IDs. See [CLI help](./cli-reference.md) and [MCP tools](../docs/src/content/docs/reference/mcp-tools.md) for syntax.

## Views and scope

### Choose a root

Use a workspace path, a parent-relative path such as `../shared/guide.md` or a native absolute path with forward slashes. Query, generated inputs and copy sources can read outside the workspace. A scan follows readable links under their listed names. Exclude folders you do not want included.

Read a live document, prepare a move, then inspect the staged destination and audit the resulting workspace. The move stays pending.

```sh
mdrefit query docs/setup.md
mdrefit prepare move docs/setup.md --to docs/install.md --view files
mdrefit query -1/docs/install.md --view raw
mdrefit query -1 --view broken-links
```

| [Root](./cli-mcp-design.md#read-and-inspection) | Default view | What it selects |
| - | - | - |
| Live path or no argument | `outline` | Current path or workspace root. Prefix a path with `./` to force a live lookup, as in `./abc`. |
| Preparation or bare edit ID | `files` | The whole edit, including deleted paths. |
| `EDIT_ID/PATH` | `outline` | A path within the edit, even an unchanged document. |

`-1` refers to the newest edit. Use the full ID for retries and pagination. With an unchanged workspace, the same view on preparation and the first query returns the same items.

### Choose a view

Use `broken-links` on the CLI and `broken_links` in MCP requests. The table uses MCP names.

| View | Live path | Bare edit ID or preparation |
| - | - | - |
| `outline` | Files, headings and document blocks | Surviving affected files, including automatic repairs, with their structure |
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

### Content and change views

Content views (`outline`, `raw`, `frontmatter`, `links`, `backlinks`, `broken_links`) describe the applied result. Change views (`stats`, `files`, `ops`, `trimmed`, `diff`) describe the next action.

| Edit state | Content views (`preview`) | Change views |
| - | - | - |
| Pending | Staged result over the current workspace | Changes to apply (`preview`) |
| Applied | Current files after verifying the applied effects | Changes to undo (`undo_preview`) |
| Undone | Result of reapplying over the current workspace | Changes to reapply (`preview`) |

### Filtering an edit

For a move, either endpoint selects the change. Only the surviving path has content. A deletion-only edit has an empty outline. To read deleted text, select `.before` in a forward `files` query.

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

A view is a query template. Content templates select workspace records. Change templates select edit records. A jq expression filters or reshapes those records. The CLI format controls how to print the result. For example, `--view diff -F ndjson` emits JSON records containing hunks. `-F patch` writes the complete patch.

### From a query to a result

For ordinary outline queries the CLI defaults to [a tree](#reading-a-section-record) on a terminal and NDJSON on a pipe. Use `-C 1` to include the first nonblank line under each heading, even through a pipe. See [format defaults and restrictions](./cli-mcp-design.md#query-output-formats).

With [the sample workspace](../tests/fixtures/workspace/) as the root, these MCP `query` arguments select second-level headings and return just their addresses and starting lines.

```json
{ "root": "docs/setup.md", "select": "select(.kind == \"section\" and .level == 2) | {path, line}", "limit": 1 }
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

For the same results as a single array, change `-F ndjson` to `-F json`. An edit-root JSON query also carries [review metadata](#structured-preview).

```text
[{"path": "docs/setup.md/# Setup/## Requirements", "line": 5}, {"path": "docs/setup.md/# Setup/## Install", "line": 28}]
```

With `-F table`, the keys become column headings.

```text
path                                   line
docs/setup.md/# Setup/## Requirements  5
docs/setup.md/# Setup/## Install       28
```

### Reading a section record

Run `mdrefit query docs/setup.md -F text` in [the sample workspace](../tests/fixtures/workspace/). The parent spans lines 1-34, but its own body ends before Requirements.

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
  "links": [],
  "resolved_links": []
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

### Selection and aggregation

1. Choose a root and view. `max_depth` limits folder traversal and `heading_depth` limits heading ancestry independently.
2. Select from each record, or use `--slurp` to pass the entire array to jq.
3. Use `skip` in MCP to resume at a page offset. Both adapters apply `limit` to the remaining values.
4. The CLI formats the output. MCP returns a page of items.

To count the H2 headings, run `mdrefit query docs/setup.md --slurp -s 'map(select(.level == 2) | .path) | length' -F json`. It prints `[2]` because the filter emits one number and JSON output wraps all values in an array.

Use `empty` to skip a record. `halt` and `halt_error` stop the query with `INVALID_QUERY`, even for code zero. JSON results must contain only finite numbers. If metadata contains NaN or infinity, use a filter such as `.frontmatter.score | if isnan or isinfinite then null else . end` to choose a replacement.

## Query record reference

The default summary can omit fields available to jq. Select the fields you need. See [lazy field access with purejq](./purejq-lazy-fields.md) for loading rules.

| View | Data available to jq and in structured output |
| - | - |
| `outline` | [Node fields](#node-fields). The default output is a summary. |
| `links`, `backlinks`, `broken_links` | One [link record](#link-fields) per occurrence. |
| `frontmatter` | `{path, frontmatter}` for each document with a parsed mapping. |
| `raw` | `{path, content}` once per text file or selected fragment. Plain output writes just the content. |
| `stats` | One record for the scope. A live inventory gives `{files}` with the file count. An edit gives `{modified, added, deleted, moved}`. The preparation's `stats` always covers the whole edit. |
| `files`, `ops` | [File change fields](#file-change-fields). `ops` includes the operation list by default. |
| `trimmed`, `diff` | File summary and excerpt (`.trimmed`) or complete patch text (`.diff`). Select `.diff` for the full text of a change, even when reviewing excerpts. |

### Node fields

With `outline` and no selection you get a summary. Directories return `path` and `kind`. Files and unopened documents add `size`. Open documents, sections, frontmatter and reference blocks add `line` and `end_line` instead.

An untitled heading has no address. The outline omits its branch, but the document's `content` still includes it. Named siblings keep their usual paths.

The table lists the fields available across node kinds. Use `.` to return [the complete record](#reading-a-section-record) or name the fields you need. With `--arg field content`, `.[$field]` returns the same value as `.content`. Missing keys evaluate to `null` in `jq`.

| Field | Type | Meaning and availability |
| - | - | - |
| `path` | string | Workspace-relative address with escaping already applied. The workspace root is `""`. You can query it, but cannot move, copy or remove it. |
| `kind` | string | `directory`, `document`, `file` (non-Markdown), `section`, `frontmatter` or `references`. |
| `name` | string | Last address component, including heading markers for sections. Empty at the workspace root. |
| `parent` | string | Actual parent address, even for a subtree query. Absent at the workspace root. |
| `fs_depth` | integer | Filesystem steps from the query root. Virtual children inherit their document's depth. |
| `heading_depth` | integer | Virtual steps from the document or selected virtual root. Top-level headings, frontmatter and closing references are one step below a document. |
| `stem` | string | File or document name without its last extension. |
| `suffix` | string | File or document extension, including the dot when present. |
| `size` | integer | File or document size in bytes in the selected workspace. |
| `document` | string | Owning Markdown file for a document, section, frontmatter or references block. |
| `title` | string | Section heading text without the heading markers. |
| `level` | integer | Section heading level, 1-6. An H3 directly under an H1 has level 3 but heading depth 2 from the document. |
| `slug` | string | Section anchor without `#`. Duplicate anchors gain suffixes such as `-1`. |
| `occurrence` | integer | One-based position among siblings with the same title and level. Omitted for a unique heading. |
| `line`, `end_line` | integers | First and last document lines of the node, including descendants. |
| `body_start`, `body_end` | integers | First and last lines of direct text. Absent for an empty body. All line spans are one-based and inclusive. |
| `frontmatter` | object | Parsed YAML or TOML mapping on the document or frontmatter node, when available. |
| `content` | string | Whole document, section including heading and descendants, frontmatter interior or closing definitions. |
| `body` | string | Document preamble, direct section text before child headings, frontmatter interior or closing definitions. |
| `links` | array | Written links in the selected subtree. Read labels, destinations and locations without opening targets. |
| `resolved_links` | array | The same occurrences with workspace resolution and status. |

### Reference definitions

`guide.md/@references` addresses the closing block of top-level reference definitions. Read its exact source with `--view raw`. The outline lists it alongside frontmatter and headings. Replacing the last section's body leaves the block intact. A document's full content includes it once.

In a separate workspace with a closing definition in `guide.md` and an **existing** `manual.md`, run `mdrefit prepare copy guide.md/@references --to manual.md` to share definitions. To remove the original block, use `mdrefit prepare remove guide.md/@references`.

Transfers rebase relative destinations. Inserting or merging definitions skips equivalent labels and rejects conflicting targets. Use `update` to change a definition explicitly. mdrefit warns when a use loses its definition. A definition that becomes the last block after an edit belongs to `@references`.

### Link fields

Select `.links[]` for source syntax (`source`, `document`, `label`, `target`, `fragment`, `kind`, `line`) and `.resolved_links[]` for checked targets. The `links`, `backlinks` and `broken_links` views return resolved occurrences.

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

#### Pagination and scan metadata

An ordinary query fails if it cannot read required content. A UTF-8 decoding error identifies the affected workspace path, even when a link led to it. A broken-link audit continues and reports each skipped path once with its reason. For example, `mdrefit query docs/setup.md --view broken-links` finds no broken links and prints the following scan report to stderr.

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

MCP shows up to five examples in each diagnostic list. If it shortens a list, `excluded_count` or `skipped_count` gives the full count. A nonempty `skipped` list means the scan was incomplete, even with zero results. Narrow the root or use the CLI for all diagnostics.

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

### Link and metadata views

With `--view links`, the input is already a resolved occurrence. Select `.target` directly. With `outline`, the input is a node that can contain many links. The same link can appear in several subtrees.

For example, `mdrefit query docs/setup.md -s '.resolved_links[] | .line'` prints `18` three times, once for the document, Setup and Requirements. Use `mdrefit query docs/setup.md --view links -s .line` to get `18` once.

| View | jq selection | Result |
| - | - | - |
| `outline` | `.links[]` | Written links in the node's subtree |
| `outline` | `.resolved_links[]` | The same links with target status |
| `links` | `.` | One resolved occurrence |
| `broken_links` | `.document` | Source document for each broken file or fragment |
| `backlinks` | `.document` | Source document for each reference to the target |
| `frontmatter` | `.frontmatter` | Parsed mapping |

Omit `--heading-depth` for the four non-outline views above. For `backlinks`, supply a target or edit ID and omit `--max-depth` because the search covers the workspace.

To filter `links` records yourself, bind variables with `--arg` and choose the matching expression.

- **File.** `select(.resolved == $path)`
- **Directory and descendants.** `select(.resolved != null and (.resolved == $path or (.resolved | startswith($path + "/"))))`
- **Section.** `select(.resolved == $document and .fragment == $slug)` including any duplicate-heading suffix.

Backlinks include self-links. Use `select(.document != .resolved)` to exclude them for a document. `frontmatter` returns one mapping per matching document. Starting at `guide.md/@frontmatter.yaml` returns the same mapping under `guide.md`. For example, `mdrefit query docs --view frontmatter -F ndjson --limit 1` prints the following record.

```text
{"path": "docs/operations.md", "frontmatter": {"status": "reviewed", "owners": ["documentation", "operations"]}}
```

See the [query contract](./architecture-contracts.md#read-only-vfs-query-layer), [adapter formats](./cli-mcp-design.md#read-and-inspection) and [worked queries](./architecture-scenarios.md#s20-query-workspace-structure-aggregate-read-slices-and-check-links).

### File change fields

Use `files` to filter changes, including deletions. The default summary ends at the line counts. `ops` adds operations, `trimmed` adds an excerpt and `diff` adds the complete patch.

Empty directories can appear as `backup/ (new dir)` or `old/empty/ -> new/empty/ (moved)`. Parents implied by children are omitted. Filter warnings count visible directory entries, while `stats` counts only files. Directory rows support the same projections as file rows. A directory has no text to diff.

| Field | Type and meaning |
| - | - |
| `path` | Workspace-relative result path, or the original path for a deletion. |
| `old_path` | Original address of a moved file. Omitted otherwise. |
| `action` | `add`, `modify`, `delete`, `move` or `noop`. A move with repairs counts once as a move. |
| `derived` | Boolean. True when all changes to this file are automatic. |
| `added`, `removed` | Line counts before any clipping. |
| `operations` | Ordered descriptions of changes to this file, including placement shifts, merged keys and link repairs. |
| `trimmed` | A [bounded excerpt](#trimmed-and-full-diffs) computed only for the `trimmed` view or an explicit field request. |
| `before`, `after` | Text on either side of the change in the selected direction. A missing side is `null`. |
| `diff` | Complete textual diff in that direction. |

An explicit selection overrides preset fields. Use `-s '.'` for the complete record. Selecting only `.path` with `--view diff` avoids rendering diffs.

A live file has `action="noop"`, `operations=[]`, equal text on both sides, zero changed lines and an empty diff. Its `ops` view lists it once. Live `diff` and `trimmed` emit no records.

## Using query results

The CLI accepts [an array of operations or a list of paths](./cli-mcp-design.md#composable-json-pipelines-and-cli-workflows). Stop if the query or preparation fails. Review the preview and warnings before deciding whether to apply the returned ID.

Project just the fields the edit needs. For a workspace-wide query, `select(.path != "")` excludes the root. Check the order. Moving a directory first can invalidate later paths to its children.

### Copy examples into a parallel directory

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
Prepared 76c5f9f3 · 2 files · +22 -0
```

For a shared destination, emit only the path strings and pass them to `mdrefit prepare copy --from-json - --to examples.md`. Each copy sees the previous result.

### Use backlinks to select pages for an update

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

### Compare repeated headings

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

For inspection, project `{path, line, end_line}` per section. For an edit, emit path strings. For example, `mdrefit query docs -s 'select(.title == "Before") | .path' -F ndjson` selects the two paths above for `prepare <op> --from-json -`.

### Generate a contents list

The following jq functions emit strings. Use `-F plain` for Markdown and `-F json` for an array of the same strings. jq variables keep their ordinary meaning.

| Expression | Result |
| - | - |
| `md_link` | Link to the current node. Sections use their own document's anchor. Files use workspace-relative paths. |
| `md_link("docs/index.md")` | Link relative to the named output document. Use this form when assembling a cross-document index. |
| `toc` | One indented list item per section, using the parsed slug including duplicate suffixes. |
| `toc(3)` | As above through H3. |

In the sample workspace, exclude the contents section and select just the chapters. Keep a dedicated section because refresh replaces its entire direct body.

```sh
chapters='select(.level == 2 and .title != "Contents") | "- " + md_link'
mdrefit query docs/setup.md -s "$chapters" -F plain
mdrefit prepare insert 'docs/setup.md/# Setup' --before '## Requirements' --content '## Contents' + \
  update 'docs/setup.md/# Setup/## Contents' --scope body --from docs/setup.md -s "$chapters" --view diff
```

The query produces these two lines.

```text
- [Requirements](#requirements)
- [Install](#install)
```

After applying the reviewed edit, run just the update to refresh it. The same headings produce a no-op. To use a pipe, send the plain query output to `mdrefit prepare update 'docs/setup.md/# Setup/## Contents' --scope body --new-file -`. The pipe terminates each record with LF. Only the in-edit form sees changes made by earlier steps.

To build a cross-document index instead, generate links relative to the new file.

```sh
mdrefit prepare copy docs --to index.md -s 'select(.level == 1) | md_link("index.md")'
```

For a nested contents list, an MCP update can use `"new": {"root": "docs/setup.md", "select": "select(.title != \"Contents\") | toc"}`.

Each source runs an outline query over the current draft. Every emitted value must be a string. One string passes through unchanged. Multiple strings get one LF between values. Normal Markdown placement rules still apply.

An update that produces no results fails before writing. Emit `""` to clear a body intentionally. A later apply must reproduce the reviewed text.

## Preview and diff formats

### Reading a preview

Rename Install in the sample workspace. The default `files` preview shows one replacement and two automatic link repairs. No workspace files change. Use the ID from your run in subsequent queries. Start with a fresh copy if you applied the contents-list example.

```sh
mdrefit prepare update "docs/setup.md/# Setup/## Install" --scope heading --old Install --new Installation
```

```text
docs/guide.md (+1 -1, derived)
docs/setup.md (+1 -1)
README.md (+1 -1, derived)
Prepared d0bc463f · 3 files · +3 -3 · 1 replacement
```

To list just the repairs, run `mdrefit query d0bc463f --view files -s 'select(.derived) | .path' -F plain`. It prints `docs/guide.md` and `README.md` on separate lines. After apply, the same `files` query describes the reversal. Text queries send the direction and full edit ID to stderr.

For transfers, check where the content will land. Each row assumes a separate starting workspace.

| Request | Expected result |
| - | - |
| `move a.md --to b.md`, vacant `b.md` | Rename `a.md` to `b.md`. |
| `move a.md --to docs`, existing directory | Move `a.md` into `docs/a.md`. |
| `move a.md --to b.md`, existing page | Append `a.md` to `b.md`, merge frontmatter and remove `a.md`. List any overwritten keys. |
| `copy a.md --to b.md`, existing page | Append and merge as above. Keep `a.md`. |
| Undo an archive and replacement at `a.md` | Show deletion of the replacement and the move back to `a.md` separately. Both rows have the same `path`, each with its own operation notes. |
| Extract an H2 followed by an H3 into a new `faq.md` | Show both levels unchanged. Use `--view outline` to see the H3 under the H2. |

See [transfer rules](./architecture-contracts.md#move-endpoints) for explicit placement. The [S03 merge](./architecture-scenarios.md#s03-merge-sections-with-duplicate-titles) includes these warnings alongside the file counts.

```text
Overwrite frontmatter keys in b.md: status, tags, build.
Append a.md to b.md and remove a.md on apply.
```

### Skipped steps

Moving or copying an existing file, frontmatter block or reference block onto itself leaves it unchanged. The source must still exist and the placement must be valid.

Suppose `a.md` is absent and `b.md` exists. Run `mdrefit prepare remove a.md b.md`. The CLI writes `warning: a.md (noop)` to stderr and shows only the removal of `b.md` in the preview. MCP and CLI JSON include `"warnings": ["a.md (noop)"]` alongside the usual preview fields.

Preparation lists skipped paths in request order. The CLI lists them all. MCP shows the first five and adds the total if it omits any. Other warnings remain intact.

Skipped steps add no change records, counts or patch hunks. Later queries show the saved edit without the skipped steps. If `a.md` appears before apply, it survives. A live query's `action="noop"` describes an existing file and is independent of these warnings.

If both files are absent, MCP and CLI JSON return this entire result for any valid view.

```json
{ "status": "noop", "warnings": ["a.md (noop)", "b.md (noop)"] }
```

The CLI exits successfully. Outside JSON, it sends the warnings to stderr and leaves stdout empty, including for patch and raw output. No review was created. Only proceed to apply when preparation returned an `edit_id`.

### Stats and operations

`mdrefit query d0bc463f --view stats` prints scoped totals.

```text
3 files · 3 modified
```

`mdrefit query d0bc463f --view ops` explains why the files changed.

```text
docs/guide.md (+1 -1, derived)
  - repair links (1)
docs/setup.md (+1 -1)
  - rename heading: docs/setup.md/# Setup/## Install -> docs/setup.md/# Setup/## Installation
README.md (+1 -1, derived)
  - repair links (1)
```

### Trimmed and full diffs

Focus on the repaired link in `docs/guide.md`. Both commands show one file. Each sends this warning to stderr. Structured responses include the message without the `warning:` prefix in `warnings`.

```text
warning: Showing 1 of 3 files. Applying this edit changes all 3.
```

The warning compares the number of files on the current page with the total affected by the entire edit. Either endpoint selects the same move, including repairs. After apply, the warning describes undo. For a jq projection, the warning gives only the whole-edit count.

Both text previews start with `docs/guide.md (+1 -1, derived)`. The diff portions follow.

```sh
mdrefit query d0bc463f/docs/guide.md --view trimmed
```

```diff
--- docs/guide.md
+++ docs/guide.md
@@ -6,3 +6,3 @@

-Complete [Setup](setup.md#install).
+Complete [Setup](setup.md#installation).
```

`trimmed` uses one context line. It marks omissions within long lines and shows the changed region of a single-line replacement with nearby context. For a run of eight or more changed lines, it keeps three at each edge and reports how many it omitted. Excerpts default to 40 lines (`--max-lines 1` through `500`) and have a 40,000-character cap including headers and separators. Use `--view diff` for the full change.

```sh
mdrefit query d0bc463f/docs/guide.md --view diff
```

```diff
diff --git a/docs/guide.md b/docs/guide.md
--- a/docs/guide.md
+++ b/docs/guide.md
@@ -4,7 +4,7 @@

 ## First steps

-Complete [Setup](setup.md#install).
+Complete [Setup](setup.md#installation).

 ## Next steps
```

`diff` keeps all changes and three context lines. Moves include `rename from` and `rename to` plus any repair hunks.

### Exporting patches and raw content

Export **before applying** for the forward patch. After apply, the patch describes undo. Use fresh output filenames outside the workspace.

```sh
mdrefit query d0bc463f --view diff -F patch > ../edit.patch
mdrefit query d0bc463f/docs/guide.md --view raw > ../expected.md
```

- **Patch.** `-F patch` implies `diff` and exports a unified diff. On an identical base the patch reproduces names, BOM, CRLF and missing final newlines. Use Git quoting consistently in file and rename headers when a filename contains a tab or quote. MCP accepts [V4A hunks](./architecture-scenarios.md#s12-apply-a-two-hunk-v4a-patch) as input.
- **Raw.** Export one text file or section without decoration or an added newline. A whole-file export preserves BOM and line endings, including staged content. Use JSON for multiple results and a byte-preserving transfer for opaque files.
- **Streams.** Plain and patch output keep warnings and the resolved ID on stderr. Stdout has no color, wrapping or summaries. For arbitrary jq strings, `-F plain` adds a line ending per value.

Patch export fails before emitting any bytes for partial selection, paging, clipping, binary content changes (including additions and deletions) or changes to empty leaf directories, even within a larger tree move. Check the directory entries in the preview and use the saved ID to publish the complete edit.

## Structured preview

### Preparation and query responses

The [heading rename](#reading-a-preview) with `-F json` returns the following preparation result. A subsequent `query` includes the ID, mode, items, paging, metadata and warnings. It omits the preparation fields `stats`, `replacements` and `diff_stats`. Use `--view stats` for scoped counts.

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
  "diff_stats": "+3 -3",
  "warnings": []
}
```

`truncated` means there are more **records**. Continue with `query` using the full ID, the same view and `skip=next_skip`. Omission markers inside `trimmed` describe shortened text.

MCP pages stop at the record limit or 32 KiB of compact UTF-8 JSON for the selected `items` array, whichever comes first. The byte count includes brackets, commas and escapes. Metadata, warnings and transport overhead are separate. Continue with the same selection and `skip=next_skip`. A record never spans pages.

If the first requested record cannot fit, MCP returns `INVALID_QUERY` even with `limit=1`. Read a section, select fewer fields, review `trimmed` or use the CLI for complete output. A failed preparation saves no edit. A successful partial preview retains the whole edit.

On preparation, `stats` counts each file once, `diff_stats` gives the line delta before clipping and `replacements` counts substitutions when applicable. Totals and warnings cover the entire edit. Shortened lists indicate how many entries are hidden. Warnings remain visible even when the affected rows are outside the page.

### MCP request and response for a move

This example uses [S01's workspace](./architecture-scenarios.md#s01-move-one-section-to-another-document). Assume an 18-line Installation subtree under `# Guide`, a README link to `guide.md#linux` and a vacant destination. The CLI accepts the `operations` array through `prepare --from-json`. MCP `prepare_edit` takes the whole request.

```json
{
  "operations": [{ "op": "move", "paths": ["guide.md/# Guide/## Installation"], "destination": "tutorials/setup.md" }],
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
  "diff_stats": "+19 -19",
  "replacements": null,
  "warnings": []
}
```

Send `{"root":"abc12345","view":"trimmed"}` to `query` for a shorter diff or `{"root":"abc12345/tutorials/setup.md","view":"outline"}` to check the resulting headings.

#### Successful apply

After review, send `{"edit_id":"abc12345"}` to `apply_edit`. The result counts the files written. Use the same ID with `undo_edit` to reverse the move.

```json
{
  "edit_id": "abc12345",
  "status": "applied",
  "stats": { "modified": 2, "added": 1, "deleted": 0, "moved": 0 },
  "replacements": null,
  "warnings": []
}
```

#### Conflict before apply

In a separate run, suppose someone changes the Installation section after review. Re-previewing `abc12345` can return this [tool error](./cli-mcp-design.md#error-formatting-and-exit-codes). The CLI sends the same payload to stderr with `--error-format json` and exits with code `3`.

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
