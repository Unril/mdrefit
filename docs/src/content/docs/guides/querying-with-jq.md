---
title: Querying with jq
description: Filter Markdown files, headings, frontmatter, links, and backlinks with mdrefit's built-in jq engine, templates, slurp aggregations, and pipeline exports.
sidebar:
  order: 2
---

Use `mdrefit query` to find the exact path of a document or section before editing. The built-in `jq` engine (`purejq`) needs no separate installation. Queries leave workspace files and edit history untouched.

```sh
mdrefit query docs/index.md -s '.path' -F ndjson
```

```text
"docs/index.md"
"docs/index.md/# Index"
"docs/index.md/# Index/## Paths through the collection"
"docs/index.md/# Index/## Other material"
"docs/index.md/# Index/## Choosing a starting point"
"docs/index.md/# Index/## Maintaining this index"
```

## How `mdrefit query` streams records

By default, `-s` / `--select` sees one record at a time. A [template](#built-in-templates) changes which records reach your filter. Without either option you get a summary with `path` and `kind`, plus `size` or a line range where available. Use `-s '.'` for all applicable fields, including Markdown and links.

| Query | Terminal | Pipe or redirected output |
| - | - | - |
| Plain outline | `tree` | `ndjson` |
| Selection or template | `json` | `ndjson` |
| Any query with `--slurp` | `json` | `json` |

Use `mdrefit query -C 1` to see the first nonblank line under each heading. Positive context selects tree output even on a pipe. It works on an ordinary outline. Omit `-C` when selecting fields, using a template or choosing a different format. Longer excerpts retain indentation and interior blank lines.

Add `-e` to exit `3` when the filter emits no results. With `--meta`, the CLI scans the full selection and writes counts and skipped paths to stderr. Results still go to stdout.

If a document cannot be read, an ordinary query that needs its text fails. With `--meta`, the query can succeed with partial results. Check `skipped` before using the output for a bulk edit. The `broken-links` template enables this behavior automatically.

## The node data model

Every node has a `.kind`. Omitted fields evaluate to `null` in `jq`. The workspace root has an empty `path` and no `parent`. Templates can emit different records.

On a document, `-s '.content | type'` and `--arg field content -s '.[$field] | type'` both return `"string"`. A dynamic lookup can require a full record, including link resolution. For a path list, select `.path` directly.

| Entry `kind` | Available fields |
| - | - |
| All entries | `path`, `kind`, `name`, `parent`, `fs_depth`, `heading_depth` |
| `file` and `document` | `stem`, `suffix`, `size` (bytes; non-Markdown `file` entries are never opened and omit Markdown fields) |
| `document`, `section` and `frontmatter` | `document` (owning file), `line`, `end_line`, `body_start`, `body_end`, `content` and `body`. Line ranges are one-based and inclusive. An empty body has no body range. |
| `document` and `section` | `links` for the subtree. A document's `body` is its preamble before the first heading. |
| `document` and `frontmatter` | `frontmatter` (parsed YAML or TOML mapping when available). On the metadata node, `content` and `body` both contain the raw interior. |
| `section` | `title`, `slug`, `level` (1–6) and `occurrence` (only for repeated siblings of the same level and title) |

This filter asks for a section's Markdown and links alongside its position in the file.

```sh
mdrefit query docs/concepts/notes.md -F ndjson \
  -s 'select(.title == "Relationships")'
```

The result below is expanded for readability.

```jsonc
{
  "path": "docs/concepts/notes.md/# Notes/## Relationships",
  "kind": "section",
  "name": "## Relationships",
  "parent": "docs/concepts/notes.md/# Notes",
  "fs_depth": 0,
  "heading_depth": 2,
  "slug": "relationships",
  "title": "Relationships",
  "document": "docs/concepts/notes.md",
  "level": 2,
  "line": 5,
  "end_line": 8,
  "body_start": 6,
  "body_end": 8,
  "content": "## Relationships\n\nLinks connect notes to [projects](projects.md).\n\n", // [!annotate] Includes the heading line and any child subsections.
  "body": "\nLinks connect notes to [projects](projects.md).\n\n", // [!annotate] Direct body text before the first child heading.
  "links": [
    {
      "source": "docs/concepts/notes.md/# Notes/## Relationships",
      "document": "docs/concepts/notes.md",
      "target": "projects.md",
      "resolved": "docs/concepts/projects.md",
      "fragment": null,
      "kind": "link",
      "status": "ok",
      "line": 7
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
| `resolved` | `string` or `null` | Workspace path. Missing files and external URLs give `null`. A broken fragment keeps the file path. |
| `fragment` | `string` or `null` | Anchor slug without `#`, or `null` when absent |
| `kind` | `string` | `"link"`, `"image"`, or `"definition"` |
| `status` | `string` | `"ok"`, `"broken_file"`, `"broken_fragment"`, `"external"`, or `"skipped"` |
| `line` | `int` | 1-based source line number |

### Lazy loading and fast scans

- Use `--heading-depth 0 -s '{path, kind, size}'` on a directory to list paths and sizes without opening Markdown files. A section root, line ranges or full records can still require a read.
- Pass `--max-depth N` (`-d N`) to bound directory recursion. At `-d 0` a document root can still include its headings. Use `--heading-depth 0` to omit them.
- Pass `-I` / `--no-ignore` to include `.gitignore`d paths (`.git/` is still excluded), or repeatable `-E` / `--exclude GLOB` to skip fixtures or generated folders.

## Built-in templates

Each template chooses its own heading depth. Omit `--heading-depth` with all four, including `frontmatter`.

| Template | What it emits | How to use it |
| - | - | - |
| `broken-links` | Broken local files and `#fragment` anchors | Check the automatic scan metadata for skipped files. The CLI also accepts `broken_links`. |
| `links` | One row per link, image or reference definition | Supply a directory, document or section to inspect its outgoing links. |
| `backlinks` | Links to a file, a directory and its contents, or an exact section anchor | Name the target and omit `--max-depth`. The search covers the workspace and includes self-links. |
| `frontmatter` | `path` and the parsed YAML or TOML mapping | Filter documents by metadata without parsing headings. |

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

For paths you can paste into a shell argument, use `-s '.path' -F raw`. JSON doubles backslashes, so send JSON directly to `--from-json`. To distinguish similar headings, include line ranges in the result.

```sh
mdrefit query docs/index.md -F ndjson --limit 1 \
  -s 'select(.level == 2) | {path, line, end_line}'
```

```json
{ "path": "docs/index.md/# Index/## Paths through the collection", "line": 5, "end_line": 12 }
```

### Filter sections by level, title, or length

Filter by title and heading level, or count every line from the heading through the end of its subtree.

```sh
mdrefit query docs -F table \
  -s 'select(.level == 2 and .title == "FAQ") | {path, line, end_line}'

mdrefit query docs -F table \
  -s 'select(.kind == "section" and (.end_line - .line + 1) >= 40) | {path, lines: (.end_line - .line + 1)}'
```

### Query YAML and TOML frontmatter safely with `--arg` / `--argjson`

Bind shell inputs safely with `--arg NAME VALUE` (string) or `--argjson NAME JSON` (typed JSON) instead of interpolating strings into your `jq` expression. Use `// []` when checking optional list fields:

```sh
# Match a scalar frontmatter field
mdrefit query docs --template frontmatter --arg status draft \
  -s 'select(.frontmatter.status == $status) | .path'

# Match an item inside an optional frontmatter list
$ mdrefit query docs --template frontmatter --arg o operations -F ndjson \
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
  -s 'map(select(.kind == "document") | {path, size}) | sort_by(-.size) | .[0:3][]'
path                size
docs/operations.md  3006
docs/guide.md       1430
docs/index.md       1429

# Count sections per document, busiest first
$ mdrefit query docs --slurp -F table \
  -s 'map(select(.kind == "section") | .document) | group_by(.) | map({doc: .[0], sections: length}) | sort_by(-.sections) | .[0:4][]'
doc                        sections
docs/operations.md         11
docs/guide.md              7
docs/archive/old-guide.md  6
docs/concepts/notes.md     6
```

### Extract raw Markdown (`-F raw`)

Emit the raw `.content` string of a section or document (ideal for piping into `bat` or another CLI):

```sh
mdrefit query "docs/concepts/notes.md/# Notes/## Relationships" -F raw | bat -l md
```

## Pipe query results into `prepare`

With `--from-json -`, `prepare move`, `copy`, `remove` and `update` accept paths or objects containing `path`. The [path and line range example](#discover-exact-virtual-paths-before-editing) selects the whole section. The line numbers help you inspect it and do not limit the edit. See [shell pipelines](/mdrefit/guides/cli-workflows/#compose-shell-pipelines) for complete examples.

## Using `query` from MCP

The MCP `query` tool uses the same filters and templates. It returns up to 100 results per page by default. This request selects the first 50 draft paths.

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

For a complete selection, keep the same workspace and filter. While `truncated` is true, pass `next_skip` as `skip` on the next call. Collect all pages before preparing the edit. If the matching files or headings change between calls, start over. Each call uses an offset into the current results, so an earlier insertion or deletion can repeat or skip a match. See the [MCP tool reference](/mdrefit/reference/mcp-tools/#query).

## Common pitfalls and tips

- **Quote expressions in single quotes (`'...'`):** Both POSIX shells and PowerShell leave `$var` untouched inside single quotes, preventing your shell from expanding `$status` or `$t` before `mdrefit` sees it.
- **Check what you count.** A link in a child section also appears in each ancestor's `links`. Use `--template links` on a directory to count document links once.
