---
title: Querying with jq
description: Filter Markdown files, headings, frontmatter, links, and backlinks with mdrefit's built-in jq engine, templates, slurp aggregations, and pipeline exports.
sidebar:
  order: 2
---

`mdrefit query` models your workspace -- directories, files, Markdown documents, headings, and frontmatter -- as a stream of structured JSON records filtered by a built-in `jq` engine (embedded via `purejq`, with no external `jq` binary required). Queries are strictly read-only and never write state files.

## How `mdrefit query` streams records

Each visited workspace entry is emitted lazily as one JSON object (`VfsNode`) and passed through your `-s` / `--select` filter (or `--template` preset):

```sh
mdrefit query [ROOT] [OPTIONS]
```

- **Default output format:** `tree` on a terminal when `--template`, `--select`, and `--slurp` are omitted; `json` on a terminal when filtering or slurping; `ndjson` when piped (except `--slurp`, which defaults to `json`). Override anytime with `-F tree|table|ndjson|json|raw`.
- **Compact summaries vs full records:** Without `-s` or `--template`, `query` emits compact 2--4 key summaries (`path`, `kind`, plus `size` or `line`/`end_line`). Pass `-s '.'` to inspect full node records.
- **Script exit status:** Add `-e` / `--exit-status` to exit `3` when zero records match.
- **Scan metadata:** Add `--meta` to write scan counts (`scanned`, `excluded`, `skipped`, `total`) to stderr without polluting stdout JSON.

## The node data model

Every record has a `.kind` (`"directory"`, `"document"`, `"section"`, `"frontmatter"`, or `"file"`). Omitted fields evaluate to `null` in `jq`.

| Entry `kind` | Available fields |
| - | - |
| All entries | `path`, `kind`, `name`, `parent`, `fs_depth`, `heading_depth` |
| `file` and `document` | `stem`, `suffix`, `size` (bytes; non-Markdown `file` entries are never opened and omit Markdown fields) |
| `document` | `frontmatter` (parsed YAML 1.2 / TOML mapping or `null`), `content`, `body` (preamble before first heading), `links`, `line`, `end_line` |
| `section` | `document`, `title`, `slug`, `level` (1--6), `occurrence`, `line`, `end_line` (1-based inclusive), `body_start`, `body_end`, `content`, `body`, `links` |
| `frontmatter` | `document`, `frontmatter`, `content`, `line`, `end_line` |

Example `section` record (when `.content`, `.body`, and `.links` are referenced by your query):

```jsonc
{
  "path": "docs/guide.md/# Guide/## Setup",
  "kind": "section",
  "name": "## Setup",
  "parent": "docs/guide.md/# Guide",
  "fs_depth": 1,
  "heading_depth": 2,
  "document": "docs/guide.md",
  "title": "Setup",
  "slug": "setup",
  "level": 2,
  "line": 7,
  "end_line": 12,
  "body_start": 8,
  "body_end": 12,
  "content": "## Setup\n\nSee [Install](./install.md#linux).\n", // [!annotate] Includes the heading line and any child subsections.
  "body": "See [Install](./install.md#linux).\n", // [!annotate] Direct body text owned by this section before any child subsection.
  "links": [
    {
      "source": "docs/guide.md/# Guide/## Setup",
      "document": "docs/guide.md",
      "target": "./install.md#linux",
      "resolved": "docs/install.md",
      "fragment": "linux",
      "kind": "link",
      "status": "ok",
      "line": 9
    }
  ]
}
```

Each entry in `.links[]` (and rows emitted by `--template links`, `--template broken-links`, or `--template backlinks`) has a fixed 8-key shape:

| Field | Type | Description |
| - | - | - |
| `source` | `string` | Owning section or document `VfsPath` |
| `document` | `string` | Containing document `VfsPath` |
| `target` | `string` | Raw destination string as written in Markdown |
| `resolved` | `string` or `null` | Resolved workspace `VfsPath`, or `null` for external/missing/invalid targets |
| `fragment` | `string` or `null` | Anchor slug without `#`, or `null` when absent |
| `kind` | `string` | `"link"`, `"image"`, or `"definition"` |
| `status` | `string` | `"ok"`, `"broken_file"`, `"broken_fragment"`, `"external"`, or `"skipped"` |
| `line` | `int` | 1-based source line number |

### Lazy loading and fast scans

`mdrefit` inspects your `jq` expression before walking files and only loads `.content`, `.body`, `.links`, `.frontmatter`, or heading trees when referenced:

- Pass `--heading-depth 0` when you only need file paths, sizes, or frontmatter (skips heading parsing).
- Pass `--max-depth N` (`-d N`) to bound directory recursion (`-d 0` inspects `ROOT` only).
- Pass `-I` / `--no-ignore` to include `.gitignore`d paths (`.git/` is still excluded), or repeatable `-E` / `--exclude GLOB` to skip fixtures or generated folders.

## Built-in templates

Four templates bundle common traversal defaults and base `jq` filters. You can pipe an extra `-s` filter after any template (`(template) | (select)`). Passing `--heading-depth` alongside a template is rejected.

| Template | What it emits | Equivalent base `jq` | Notes |
| - | - | - | - |
| `broken-links` | Broken local files and `#fragment` anchors | `.links[] \| select(.status == "broken_file" or .status == "broken_fragment")` | Enables `--meta` automatically; CLI accepts `broken-links` or `broken_links` |
| `links` | Every link, image, and reference definition | `.links[]` | Adapts to directory, document, or section `ROOT` |
| `backlinks` | Inbound links pointing to `ROOT` (file, dir, or exact section anchor) | `.links[] \| select(.resolved == ...)` | Requires non-empty `ROOT`; rejects `--max-depth`; includes self-links |
| `frontmatter` | Documents with parsed YAML/TOML frontmatter | `select(.frontmatter != null) \| {path, frontmatter}` | Extracts frontmatter without parsing headings |

Compose `-s` after a template to narrow results:

```sh
# Only image links
mdrefit query docs --template links -s 'select(.kind == "image") | {document, line, target}' -F table

# External or non-ok links
mdrefit query docs --template links -s 'select(.status != "ok") | {document, line, target, status}' -F table

# Backlinks from OTHER documents (excluding self-links)
$ mdrefit query notes/decisions.md --template backlinks \
  -s 'select(.document != .resolved) | {document, line, target}' -F table
document                   line  target
docs/archive/old-guide.md  9     ../../notes/decisions.md
docs/concepts/index.md     38    ../../notes/decisions.md
docs/concepts/notes.md     37    ../../notes/decisions.md
docs/index.md              15    ../notes/decisions.md
README.md                  46    notes/decisions.md
releases/v1.md             18    ../notes/decisions.md
```

## Practical `jq` recipes

### Discover exact virtual paths before editing

Never hand-type deeply nested heading paths -- print them directly from `query`:

```sh
$ mdrefit query docs/index.md -s '.path'
"docs/index.md"
"docs/index.md/# Index"
"docs/index.md/# Index/## Paths through the collection"
"docs/index.md/# Index/## Other material"
"docs/index.md/# Index/## Choosing a starting point"
"docs/index.md/# Index/## Maintaining this index"
```

### Filter sections by level, title, or length

Find H2 headings or long sections (`end_line - line` gives the line span):

```sh
mdrefit query docs -F table \
  -s 'select(.kind == "section" and .level == 2) | {path, line, end_line}'

mdrefit query docs -F table \
  -s 'select(.kind == "section" and (.end_line - .line) >= 40) | {path, lines: (.end_line - .line + 1)}'
```

### Query YAML and TOML frontmatter safely with `--arg` / `--argjson`

Bind shell inputs safely with `--arg NAME VALUE` (string) or `--argjson NAME JSON` (typed JSON) instead of interpolating strings into your `jq` expression. Use `// []` when checking optional list fields:

```sh
# Match a scalar frontmatter field
mdrefit query docs --template frontmatter --arg status draft \
  -s 'select(.frontmatter.status == $status) | .path'

# Match an item inside an optional frontmatter list
$ mdrefit query docs --template frontmatter --arg o operations \
  -s 'select((.frontmatter.owners // []) | index($o)) | .path'
"docs/operations.md"

# Pass structured JSON values with --argjson
mdrefit query docs --heading-depth 0 --argjson max 1048576 \
  -s 'select(.kind == "file" and .size > $max) | {path, size}' -F table
```

### Find sections linking to a specific file or heading

Use `.links[]?` (optional iterator) when scanning mixed node kinds so directories or opaque files without `.links` do not fail:

```sh
$ mdrefit query docs --arg t notes/decisions.md -F table \
  -s 'select(.level == 2 and .links[]?.resolved == $t) | {section: .path, line}'
section                                                       line
docs/archive/old-guide.md/# Old guide/## Historical approach  5
docs/concepts/index.md/# Concepts/## Example questions        32
docs/concepts/notes.md/# Notes/## Ownership                   33
docs/index.md/# Index/## Other material                       13
```

### Aggregate, group, and sort across files (`--slurp`)

By default, `jq` sees one record at a time. Pass `--slurp` to collect all matched records into one JSON array so `map`, `group_by`, `sort_by`, `length`, and `unique` work across the whole workspace. End with `| .[]` when rendering flat rows with `-F table`:

```sh
# Top 3 largest Markdown documents
$ mdrefit query docs --heading-depth 0 --slurp -F table \
  -s 'map(select(.kind == "document")) | sort_by(-.size) | .[0:3][] | {path, size}'
path                size
docs/operations.md  3006
docs/guide.md       1430
docs/index.md       1429

# Count sections per document, busiest first
$ mdrefit query docs --slurp -F table \
  -s 'map(select(.kind == "section")) | group_by(.document) | map({doc: .[0].document, sections: length}) | sort_by(-.sections) | .[0:4][]'
doc                        sections
docs/operations.md         11
docs/guide.md              7
docs/archive/old-guide.md  6
docs/concepts/notes.md     6
```

### Extract raw Markdown (`-F raw`)

Emit the raw `.content` string of a section or document (ideal for piping into `bat` or another CLI):

```sh
mdrefit query "docs/guide.md/# Guide/## API" -F raw | bat -l md
```

## Pipe query results into `prepare`

Because `mdrefit query` emits `ndjson` automatically when piped, you can feed filtered nodes directly into `prepare move`, `prepare copy`, `prepare remove`, or `prepare update` via `--from-json -`:

```sh
# Move every draft document into archive/ with link repair
mdrefit query docs --template frontmatter \
  -s 'select(.frontmatter.status == "draft") | {source: .path, destination: ("archive/" + (.path | split("/") | last))}' \
  | mdrefit prepare move --from-json -

# Collect every FAQ section into one document
mdrefit query docs -s 'select(.kind == "section" and .title == "FAQ")' \
  | mdrefit prepare move --from-json - --to docs/faq.md
```

See [CLI Workflows](/mdrefit/guides/cli-workflows/#compose-shell-pipelines) for more bulk edit pipelines.

## Using `query` from MCP

The MCP `query` tool runs the exact same `jq` engine and templates with an 8-parameter daily subset (`root`, `max_depth`, `heading_depth`, `template`, `select`, `skip`, `limit`, `workspace`, defaulting to `limit: 100`):

```json
{
  "tool": "query",
  "arguments": {
    "root": "docs",
    "template": "frontmatter",
    "select": "select(.frontmatter.status == \"draft\") | .path",
    "limit": 50
  }
}
```

CLI-only options (`--slurp`, `--arg`, `--argjson`, `-I`/`--no-ignore`, `-E`/`--exclude`, `--meta`, `-F`, `-C`, `-e`) stay on the CLI to keep MCP schemas compact. See [MCP Tool Reference](/mdrefit/reference/mcp-tools/#query).

## Common pitfalls and tips

- **Quote expressions in single quotes (`'...'`):** Both POSIX shells and PowerShell leave `$var` untouched inside single quotes, preventing your shell from expanding `$status` or `$t` before `mdrefit` sees it.
- **Use `.links[]?` on mixed streams:** Directories, frontmatter nodes, and non-Markdown files omit `.links`; the `?` suffix silently skips `null` instead of raising a type error.
- **Guard optional frontmatter arrays with `// []`:** Writing `(.frontmatter.tags // []) | index("api")` avoids errors when a document has frontmatter without a `tags` key.
- **Combine `--heading-depth 0` with frontmatter or file-size scans:** `mdrefit` reads only the leading frontmatter block (or file `stat` size) without parsing Markdown headings, keeping large-repo queries fast.
- **Remember `--slurp` wraps all records in one array:** Without `| .[]` at the end, `--slurp` emits a single JSON array value rather than one record per row.
