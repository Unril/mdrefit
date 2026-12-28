---
title: Querying with jq
description: Filter Markdown files, headings, frontmatter, links, and backlinks with mdrefit's built-in jq engine, views, slurp aggregations, and pipeline exports.
---

Find the [virtual path](/mdrefit/concepts/virtual-paths/) of a section before you edit it. `mdrefit query` uses a built-in `jq` engine (`purejq`) and leaves files and edit history untouched.

## Your first query

Start in [Project Atlas](/mdrefit/guides/getting-started/#example-workspace). The default view visits the document and its headings. `-s '.path'` selects just the path of each entry. `-F ndjson` prints one JSON value per line.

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

Use `-F plain` for paths you can paste into a shell argument. The multiline examples below use POSIX shell syntax.

## Built-in views

Choose a view to decide what your filter sees. For example, `--view links` lets you select individual images without walking each heading's list of links.

| View | What it emits | How to use it |
| - | - | - |
| `outline` | Files, headings and other entries | Find paths and line numbers. Only this view accepts `--heading-depth`. |
| `raw` | Markdown content | [Read a document or section](#read-raw-markdown) exactly as written. |
| `broken-links` | Broken local files and `#fragment` anchors | Check the automatic scan metadata for skipped files. The CLI also accepts `broken_links`. |
| `links` | One row per link, image or reference definition | Supply a directory, document or section to inspect its outgoing links. |
| `backlinks` | Links to a file, a directory and its contents, or an exact section anchor | Name the target and omit `--max-depth`. The search covers the workspace and includes self-links. |
| `frontmatter` | `path` and the parsed YAML or TOML mapping | Filter documents by metadata without parsing headings. |

For [saved edits](/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches), use `files`, `ops`, `stats`, `trimmed` or `diff` to review changes. See [query fields](/mdrefit/reference/query-fields/) and [output defaults](#output-formats) for details.

### Find images and incoming links

List the images in `docs`.

```sh
mdrefit query docs --view links -s 'select(.kind == "image") | {document, line, target}' -F table
```

Show all links whose status differs from `ok`. This includes external links, which mdrefit never fetches.

```sh
mdrefit query docs --view links -s 'select(.status != "ok") | {document, line, target, status}' -F table
```

Find links to `notes/decisions.md` from other documents. Comparing the source document with the resolved target excludes self-links.

```sh
$ mdrefit query notes/decisions.md --view backlinks \
  -s 'select(.document != .resolved) | {document, line, target}' -F table
document                   line  target
docs/archive/old-guide.md  9     ../../notes/decisions.md
docs/concepts/index.md     38    ../../notes/decisions.md
docs/concepts/notes.md     37    ../../notes/decisions.md
docs/index.md              15    ../notes/decisions.md
README.md                  46    notes/decisions.md
releases/v1.md             18    ../notes/decisions.md
```

## Filter and aggregate records

By default, `-s` (`--select`) runs once per record. To compare several records, use `--slurp` to pass the whole selection to the filter as one array. `-F` controls how the results print.

```mermaid
flowchart TD
    accTitle: Choosing the input to a jq filter
    accDescr: The root and view select records. The filter receives each record separately unless slurp collects them in one array. Formatting happens last.
    view["Records from root and view"] --> slurp{"--slurp?"}
    slurp -->|No, one record at a time| filter["jq filter"]
    slurp -->|Yes, one array| filter
    filter --> format["Output format"]
```

### Discover exact virtual paths before editing

To distinguish similar headings, include line ranges. Here `--limit 1` returns the first matching H2. This example returns an object for inspection. To [pipe paths into an edit](#pipe-query-results-into-prepare), replace `{path, line, end_line}` with `.path`.

```sh
mdrefit query docs/index.md -F ndjson --limit 1 \
  -s 'select(.level == 2) | {path, line, end_line}'
```

```json
{ "path": "docs/index.md/# Index/## Paths through the collection", "line": 5, "end_line": 12 }
```

### Filter sections by level, title, or length

Filter by title and heading level. Atlas has no `FAQ` headings, so this query returns no rows. Try `"Install"` instead to find a match.

```sh
mdrefit query docs -F table \
  -s 'select(.level == 2 and .title == "FAQ") | {path, line, end_line}'
```

Find sections at least 40 lines long, counting the heading and its entire subtree.

```sh
mdrefit query docs -F table \
  -s 'select(.kind == "section" and (.end_line - .line + 1) >= 40) | {path, lines: (.end_line - .line + 1)}'
```

### Filter YAML and TOML frontmatter

Use `--arg NAME VALUE` to bind a string without interpolating it into the expression. Try `reviewed` to find `docs/operations.md` or `draft` to check for drafts.

```sh
mdrefit query docs --view frontmatter --arg status reviewed \
  -s 'select(.frontmatter.status == $status) | .path'
```

Use `// []` for optional lists. Here, missing owners count as an empty list.

```sh
$ mdrefit query docs --view frontmatter --arg o operations -F ndjson \
  -s 'select((.frontmatter.owners // []) | index($o)) | .path'
"docs/operations.md"
```

### Pass a numeric limit

`--argjson NAME JSON` binds a typed value. This query looks for non-Markdown files larger than 1 MiB. None of the sample files exceed the limit.

```sh
mdrefit query docs --heading-depth 0 --argjson max 1048576 \
  -s 'select(.kind == "file" and .size > $max) | {path, size}' -F table
```

### Find sections linking to a specific file or heading

Use `.resolved_links[]?` to skip entries without a list of resolved links. This finds H2 sections that link to the decisions page. To target a particular heading, also check `.fragment` on the same link.

```sh
$ mdrefit query docs --arg t notes/decisions.md -F table \
  -s 'select(.level == 2 and .resolved_links[]?.resolved == $t) | {section: .path, line}'
section                                                       line
docs/archive/old-guide.md/# Old guide/## Historical approach  5
docs/concepts/index.md/# Concepts/## Example questions        32
docs/concepts/notes.md/# Notes/## Ownership                   33
docs/index.md/# Index/## Other material                       13
```

### Aggregate, group, and sort across files (`--slurp`)

Use `--slurp` with `map`, `group_by`, `sort_by`, `length` or `unique` to work across the selection. End with `[]` on the resulting array to emit individual rows for `-F table`.

List the three largest documents by size in bytes. Sizes can vary with checkout line endings.

```sh
$ mdrefit query docs --heading-depth 0 --slurp -F table \
  -s 'map(select(.kind == "document") | {path, size}) | sort_by(-.size) | .[0:3][]'
path                size
docs/operations.md  3006
docs/guide.md       1430
docs/index.md       1429
```

Count sections in each document and show the four highest counts.

```sh
$ mdrefit query docs --slurp -F table \
  -s 'map(select(.kind == "section") | .document) | group_by(.) | map({doc: .[0], sections: length}) | sort_by(-.sections) | .[0:4][]'
doc                        sections
docs/operations.md         11
docs/guide.md              7
docs/archive/old-guide.md  6
docs/concepts/notes.md     6
```

### Read raw Markdown

Use `--view raw` to print the section's `.content`. This example pipes the Markdown into `bat` for highlighting. Omit the pipe if you don't have `bat` installed.

```sh
mdrefit query "docs/concepts/notes.md/# Notes/## Relationships" --view raw | bat -l md
```

## Generate a table of contents

Use `toc(3)` to print Markdown links through level three or `toc` for all levels.

```sh
$ mdrefit query docs/setup.md -s 'toc(3)' -F plain
- [Setup](#setup)
  - [Requirements](#requirements)
  - [Install](#install)
```

To choose the headings yourself, filter them and use `md_link` for each. In Atlas, insert `## Contents` before `## Requirements`, then fill it with links to the other second-level headings. The second step sees the first step's draft.

```sh
mdrefit prepare insert 'docs/setup.md/# Setup' --before '## Requirements' --content '## Contents' + \
  update 'docs/setup.md/# Setup/## Contents' --scope body --from docs/setup.md \
  -s 'select(.level == 2 and .title != "Contents") | "- " + md_link' --view diff
```

Review the diff before applying. To refresh existing contents, run just the `update` step with `mdrefit prepare`. It replaces the direct body, so keep handwritten notes elsewhere. With unchanged headings, refreshing the generated body produces a no-op.

mdrefit uses a single string verbatim and joins multiple strings with a line break. If the filter returns nothing, the update stops. Emit `""` to clear the body. For links across documents, pass the output path to `md_link("docs/index.md")`.

### Generate content in the CLI or MCP

Use `copy -s` to generate text from the source instead of copying the original node. For `insert` and `update`, supply `--from` and `-s` together. These independent examples each create a new page of links to Setup. Try one in a fresh Atlas copy.

```sh
mdrefit prepare copy docs/setup.md --to contents.md -s 'select(.level == 2) | "- " + md_link("contents.md")'
```

```sh
mdrefit prepare insert contents.md --from docs/setup.md -s 'select(.level == 2) | "- " + md_link("contents.md")'
```

In MCP, pass a query object as `insert.content` or `update.new`. For `copy`, supply `select` directly and each source path becomes the query root. This `prepare_edit` request builds the same inline contents list as the [two-step CLI example](#generate-a-table-of-contents).

```json
{
  "operations": [
    { "op": "insert", "destination": "docs/setup.md/# Setup", "before": "## Requirements", "content": "## Contents" },
    {
      "op": "update",
      "paths": ["docs/setup.md/# Setup/## Contents"],
      "scope": "body",
      "new": { "root": "docs/setup.md", "select": "select(.level == 2 and .title != \"Contents\") | \"- \" + md_link" }
    }
  ],
  "view": "diff"
}
```

## Pipe query results into `prepare`

With `--from-json -`, `prepare move`, `copy`, `remove` and `update` accept an array of path strings or one JSON path string per line. Use `-s 'select(.level == 2) | .path'` in the [H2 example](#discover-exact-virtual-paths-before-editing) and pass the JSON directly to preserve escaped backslashes. The path identifies the whole section. Line numbers do not restrict the edit. See [shell pipelines](/mdrefit/guides/cli-workflows/#compose-shell-pipelines) for complete examples.

## Query from MCP

The MCP `query` tool uses the same filters and views. It returns up to 100 results per page by default. This request selects the first 50 draft paths.

```json
{
  "tool": "query",
  "arguments": {
    "root": "docs",
    "view": "frontmatter",
    "select": "select(.frontmatter.status == \"draft\") | .path",
    "limit": 50
  }
}
```

For a complete selection, keep the same workspace and filter. While `truncated` is true, pass `next_skip` as `skip` on the next call. Collect all pages before preparing the edit. If the matching files or headings change between calls, start over. Each call uses an offset into the current results, so an earlier insertion or deletion can repeat or skip a match. See the [MCP tool reference](/mdrefit/reference/mcp-tools/#query).

## Output formats

Without a view or filter you get a summary with `path` and `kind`, plus `size` or a line range where available. Use `-s '.'` for all applicable fields, including Markdown and links. These defaults apply when you omit `-F`.

| Query | Terminal | Pipe or redirected output |
| - | - | - |
| Plain outline | `text` (tree) | `ndjson` |
| Selection, links or frontmatter | `json` | `ndjson` |
| Change views without a selection | `text` | `text` |
| `raw` without a selection | Literal text for one result, JSON for several | Same as terminal |
| Any query with `--slurp` | `json` | `json` |

Use `mdrefit query -C 1` to see the first nonblank line under each heading. Positive context selects tree output even on a pipe. It works on an ordinary outline. Omit `-C` when selecting fields, using a different view or choosing a different format. Longer excerpts retain indentation and interior blank lines.

Add `-e` to exit `3` when the filter emits no results. An ordinary query fails if it cannot read required content. The `broken-links` view scans the full selection and reports counts and skipped paths on stderr. Check `skipped` before treating an empty result as a clean audit.

## Speed up large scans

- Use `--heading-depth 0 -s '{path, kind, size}'` on a directory to list paths and sizes without opening Markdown files. A section root, line ranges or full records can still require a read.
- Pass `--max-depth N` (`-d N`) to bound directory recursion. At `-d 0` a document root can still include its headings. Use `--heading-depth 0` to omit them.
- Pass `-I` / `--no-ignore` to include `.gitignore`d paths (`.git/` is still excluded), or repeatable `-E` / `--exclude GLOB` to skip fixtures or generated folders.

## Common pitfalls and tips

- **Quote expressions in single quotes (`'...'`):** Both POSIX shells and PowerShell leave `$var` untouched inside single quotes, preventing your shell from expanding `$status` or `$t` before `mdrefit` sees it.
- **Check what you count.** A link in a child section also appears in each ancestor's `links`. Use `--view links` on a directory to count document links once.
