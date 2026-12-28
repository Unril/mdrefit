# Query data and preview output

Use `query` to read the workspace or inspect a saved edit. **Filtering the preview never limits what apply or undo changes.** Review the whole edit before publishing it.

Start with [views and scope](#views-and-scope) or [compare CLI and MCP results](#from-a-query-to-a-result). Look up [record fields](#query-record-reference), [build an edit from a query](#using-query-results), [review a diff](#preview-and-diff-formats) or [read a structured response](#structured-preview).

Run each example from the root of a fresh copy of the [sample workspace](../tests/fixtures/workspace/) unless a separate setup is given. Pipelines use POSIX shell syntax. Output omits colors and padding. Substitute the full ID from your run for illustrative IDs. See [CLI help](./cli-reference.md) and [MCP tools](../docs/src/content/docs/reference/mcp-tools.md) for syntax.

## Views and scope

The root chooses a single object. Omit the expression for a natural read. Use `-s` (`select` in MCP) for any projection.

| Address | Default | Input to jq |
| - | - | - |
| Directory or omitted root | Immediate children | Directory |
| File, section, frontmatter or closing definitions | Exact text once | Addressed node |
| Edit ID, prefix or position such as `-1` | Change summaries | Edit |
| `-1/.` or `-1/path` | Directory or text in the resulting workspace | Projected node |

Use `./abc` for a live path that looks like an ID. Pending and undone IDs preview the forward edit. After application, the edit describes undo and its paths read the verified applied workspace. An unchanged path remains addressable. Inspect a deleted file through `.changes[].before`.

## Query return formats and examples

### From a query to a result

```sh
mdrefit query guide.md
mdrefit query guide.md -s '.body'
mdrefit query docs -s '.children[].path' -F plain
mdrefit query docs -s 'walk_nodes | documents | select(.frontmatter.status == "draft") | .path'
mdrefit query -1 -s '.changes[] | select(.derived) | {path, trimmed}'
```

The first command preserves BOM, line endings and any missing final newline. Invalid text fails instead of producing a lossy copy. The second selects only the document preamble. See [formats](./cli-mcp-design.md#query-output-formats) for serialization.

### Reading a section record

`mdrefit query 'guide.md/# Install' -s '{title, level, body}'` returns the heading and direct prose in one object. Use `.content` for the whole section. Use `walk_nodes | sections | .title` for the heading and its descendants. `walk_nodes` includes the starting node. `documents`, `files`, `sections` and `broken` filter one input. `files` includes Markdown and ordinary files.

## Query record reference

### Node fields

`.children` contains immediate children in traversal order. Directory entries lead to files and folders. A document has heading and block children. Sections contain their direct subsections. Leaves have an empty array. An untitled heading has no address. Reading its parent still includes the source.

Select the fields you need. Returning `.` can evaluate an entire tree, including expensive relationships. Missing fields read as null. Depth limits bound child traversal, independently of numeric heading level.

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
| `raw` | string | Exact source for a text file or addressed range, including the original line endings. |
| `content` | string | Whole document, section including heading and descendants, frontmatter interior or closing definitions. |
| `body` | string | Document preamble, direct section text before child headings, frontmatter interior or closing definitions. |
| `links` | array | Written links owned directly by this node. Read labels, destinations and locations without opening targets. |
| `resolved_links` | array | The same occurrences with workspace resolution and status. |
| `children` | array | Direct child nodes. |
| `backlinks` | array | Resolved links targeting exactly this node. |
| `audit` | object | Complete outgoing link scan for this scope, including `.broken`. |

### Reference definitions

`guide.md/@references` addresses the closing top-level definitions. Replacing the final section body leaves this block intact. Its definitions belong to that block. The full document includes the source once.

### Link fields

A preamble link belongs to its document. A heading's direct links belong to that section. Use `walk_nodes | .links[]?` for every occurrence in a subtree. Written links expose source, document, label, target, fragment, kind and line. Resolved links and backlinks add resolution and status. Self-links and repeats count individually. A link to `guide.md#install` belongs to the target section's backlinks. It does not also belong to the document or directory. Use `walk_nodes | .backlinks[]?` to include descendants.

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
| `source`, `document` | Node that owns the link and the file containing it. These differ for a section. |
| `label` | Original link label. |
| `target`, `resolved` | Written destination and resolved workspace path. `resolved` is `null` for `external` and `broken_file`. A `broken_fragment` keeps the file path. |
| `fragment` | Anchor without `#`, or `null` when absent. |
| `kind` | `link`, `image` or `definition`. |
| `status` | `ok`, `broken_file`, `broken_fragment`, `external` or `skipped`. A skipped target could not be checked. |
| `line` | One-based line in the original document. |

#### Pagination and scan metadata

Use `mdrefit query docs -s '.audit.broken[]' --fail-if-any` in CI. The audit scans before paging, including when a filter stops early. For a projected workspace use `-1/.`. Missing files and fragments have no backlink target. Scan outgoing occurrences to find them. A normal read fails on inaccessible data. Only an audit continues with explicit diagnostics.

MCP returns `items`, `truncated`, `next_skip` and `meta`. When more results exist, repeat the query with `skip=next_skip`. Otherwise `next_skip` is `null`. Reading `.audit` enables `meta` automatically. Other MCP queries return `meta: null`.

| Metadata field | Value |
| - | - |
| `scanned` | Number of Markdown documents scanned. |
| `excluded` | Array of paths omitted by ignore rules or exclusions. |
| `skipped` | Array of paths with reasons, such as a file too large to read. |
| `total` | Number of broken occurrences found by the complete audit before filtering or paging. |

MCP shows up to five examples in each diagnostic list. If it shortens a list, `excluded_count` or `skipped_count` gives the full count. A nonempty `skipped` list means the scan was incomplete, even with zero results. Narrow the root or use the CLI for all diagnostics.

### File change fields

An edit exposes `edit_id`, `status`, `mode`, `warnings`, `operations`, `stats` (file action counts), `changes`, `diff` and `trimmed`. The changes and diff follow the review direction. Filter either endpoint with `.changes[] | select(.path == "b.md" or .old_path == "b.md")`. Repeated paths retain their order. Empty directory rows have no text and do not count as files.

`.operations` describes effective forward steps in order, even during undo. A direct copy reads `copy: guide.md -> manual.md`. A generated copy and a generated insert retain the same input and appear as `generate: docs -> index.md`. A generated update reads `update: index.md/# Guides (from docs)`. These descriptions omit the filter and literal text. Use `.changes[].operations` for effects in the direction under review.

| Field | Type and meaning |
| - | - |
| `path` | Workspace-relative result path, or the original path for a deletion. |
| `old_path` | Original address of a moved file. Omitted otherwise. |
| `action` | `add`, `modify`, `delete` or `move`. A move with repairs counts once as a move. |
| `derived` | Boolean. True when all changes to this file are automatic. |
| `added`, `removed` | Line counts before any clipping. |
| `operations` | Ordered descriptions of changes to this file, including placement shifts, merged keys and link repairs. |
| `trimmed` | A [bounded excerpt](#trimmed-and-full-diffs) computed on access. |
| `before`, `after` | Text on either side of the change in the selected direction. A missing side is `null`. |
| `diff` | Complete textual diff in that direction. |

## Using query results

### Copy examples into a parallel directory

Use `mdrefit query docs -s 'walk_nodes | files | .path' -F plain` to inspect candidates. Use `mdrefit prepare copy docs --to backup` to copy the tree. A copy with a selector inserts generated text instead.

### Use backlinks to select pages for an update

Use `.backlinks | map(.document) | unique[]` for distinct referring documents. Review the paths before updating them. A directory backlink only targets that directory.

### Compare repeated headings

Use `walk_nodes | sections | select(.title == "Install") | {path, slug, body}` to distinguish equal titles by their canonical addresses.

### Generate a contents list

```sh
mdrefit query guide.md -s 'walk_nodes | toc(3)' -F plain
mdrefit prepare update 'index.md/# Guides' --scope body --from docs \
  -s 'walk_nodes | documents | md_link("index.md")'
mdrefit prepare update 'guide.md/# Guide/## Contents' --scope body --from guide.md \
  -s 'walk_nodes | sections | select(.level == 2 and .title != "Contents") | "- " + md_link'
```

Both target headings must exist. Use `update --scope body` for plain text in a section. A generated `copy` or `insert` can create a new document, but insertion under an existing heading requires one complete subtree. Generated strings see prior steps. Preserve one verbatim, join several with LF and reject non-strings or an incomplete scan. A replacement needs at least one result. An explicit empty string clears the body.

## Preview and diff formats

Preparation and bare edit reviews show changed paths, actions, line counts and warnings. CLI text reviews total the displayed files and lines. A truncated query labels those totals as partial. Preparation totals always cover the whole edit. Use `.stats` for all file actions independently of paging. Applying or undoing covers the entire edit.

### Skipped steps

Moving or copying an existing file, frontmatter block or reference block onto itself leaves it unchanged. The source must still exist and the placement must be valid.

Suppose `a.md` is absent and `b.md` exists. Run `mdrefit prepare remove a.md b.md`. The CLI writes `warning: a.md (noop)` to stderr and shows only the removal of `b.md` in the preview. MCP and CLI JSON include `"warnings": ["a.md (noop)"]` alongside the usual preview fields.

Preparation lists skipped paths in request order. The CLI lists them all. MCP shows the first five and adds the total if it omits any. Other warnings remain intact.

Skipped steps add no change records, counts or patch hunks. Later queries show the saved edit without the skipped steps. If `a.md` appears before apply, it survives.

If both files are absent, MCP and CLI JSON return this entire result.

```json
{ "status": "noop", "warnings": ["a.md (noop)", "b.md (noop)"] }
```

The CLI exits successfully. Outside JSON, it sends the warnings to stderr and leaves stdout empty, including for patch and raw output. No review was created. Only proceed to apply when preparation returned an `edit_id`.

### Trimmed and full diffs

`.trimmed` keeps the edges of changes. It clips long lines and shows the changed portion of a single-line replacement with nearby context. It keeps three lines at either end of runs of eight or more changed lines and marks omissions. Excerpts have one context line, default to 40 lines per file and cap output at 40,000 characters per file. Counts precede clipping. `.diff` keeps every change with three context lines. Moves include both names.

### Exporting patches and raw content

Export **before applying** for the forward patch. After apply, the patch describes undo. Use fresh output filenames outside the workspace.

```sh
mdrefit query d0bc463f -F patch > ../edit.patch
mdrefit query d0bc463f/docs/guide.md > ../expected.md
```

- **Patch.** `-F patch` exports a unified diff. On an identical base the patch reproduces names, BOM, CRLF and missing final newlines. Use Git quoting consistently in file and rename headers when a filename contains a tab or quote. MCP accepts [V4A hunks](./architecture-scenarios.md#s12-apply-a-two-hunk-v4a-patch) as input.
- **Raw.** Export one text file or section without decoration or an added newline. A whole-file export preserves BOM and line endings, including staged content. Use JSON for multiple results and a byte-preserving transfer for opaque files.
- **Streams.** Plain and patch output keep warnings and the resolved ID on stderr. Stdout has no color, wrapping or summaries. For arbitrary jq strings, `-F plain` adds a line ending per value.

Patch export fails before emitting any bytes for partial selection, paging, clipping, binary content changes (including additions and deletions) or changes to empty leaf directories, even within a larger tree move. Check the directory entries in the preview and use the saved ID to publish the complete edit.

## Structured preview

### MCP request and response for a move

```json
{ "operations": [{ "op": "move", "paths": ["guide.md"], "destination": "manual.md" }], "select": ".changes[].path" }
```

Preparation returns the full ID, mode, warnings, selected items, paging and whole-edit totals. To repeat the selection, pass `{"root":"abc12345","select":".changes[].path"}` to `query`. For a single rename with no other changes the items are `["manual.md"]`. For a repaired link another path appears. Use the same ID to read the resulting file or apply the entire edit. If evaluation fails after preparation, use the ID in the error to query a smaller result.
