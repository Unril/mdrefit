---
title: Querying with jq
description: Read a section, find incoming links, generate a table of contents and review a saved edit using the built-in jq engine.
---

## Your first query

Start in a copy of [Project Atlas](/mdrefit/guides/getting-started/#example-workspace). Read a section by its exact path, including the heading and any subsections.

```sh
mdrefit query 'docs/setup.md/# Setup/## Install'
```

Add `-s` to select from **one object**. The first command below reads the direct body. The second visits every heading in the file. The third lists the directory's immediate children without opening the documents.

```sh
mdrefit query 'docs/setup.md/# Setup/## Install' -s '.body' -F raw
mdrefit query docs/setup.md -s 'walk_nodes | sections | .path' -F plain
mdrefit query docs -s '.children[] | {path, kind, size}' -F table
```

`walk_nodes` visits the starting node and then its descendants. Use `sections`, `files` or `documents` to keep headings, all files or Markdown documents. See the [field reference](/mdrefit/reference/query-fields/) for the full list.

## Find images and incoming links

```sh
mdrefit query docs -s 'walk_nodes | .links[]? | select(.kind == "image") | .target'
mdrefit query docs/setup.md -s '.backlinks[] | {source, line}'
mdrefit query docs/setup.md -s 'walk_nodes | .backlinks[] | {source, line}'
```

Each link belongs to the node where it appears. The second query finds links to the document itself. The third also finds links to its sections. A link to a missing heading has no target to query. Use a [complete audit](/mdrefit/guides/cli-workflows/#audit-links-in-ci) to catch missing targets and report unreadable files.

### Compare a written link with its destination

The Requirements section links to a file one directory above `docs/`. Select `.resolved_links` to see both the spelling in the Markdown and the workspace path it resolves to.

```sh
mdrefit query 'docs/setup.md/# Setup/## Requirements' -s '{kind,path,resolved_links}' -F ndjson
```

The command emits one record, shown here with indentation. The `line` number is relative to the start of the document.

```json
{
  "kind": "section",
  "path": "docs/setup.md/# Setup/## Requirements",
  "resolved_links": [
    {
      "source": "docs/setup.md/# Setup/## Requirements",
      "document": "docs/setup.md",
      "label": "environment sample",
      "target": "../notes/environment.txt",
      "fragment": null,
      "kind": "link",
      "line": 18,
      "resolved": "notes/environment.txt",
      "status": "ok"
    }
  ]
}
```

## Filter and aggregate records

Use `--arg` for text and `--argjson` for a number or other JSON value. Put brackets around a stream to sort or group it as one array.

```sh
mdrefit query docs --arg status reviewed -s 'walk_nodes | documents | select(.frontmatter.status == $status) | .path'
mdrefit query docs --argjson level 2 -s 'walk_nodes | sections | select(.level == $level) | .title'
mdrefit query docs -s '[walk_nodes | documents | {path, size}] | sort_by(.size) | reverse | .[:5][]'
```

To limit directory descent use `--max-depth`. To stop at files without visiting headings or metadata blocks use `--heading-depth 0`. Asking for written `.links` avoids resolving destinations. Ask for `.resolved_links` when you also need target status. Returning a whole object with `.` can read an entire tree.

## Generate a table of contents

```sh
mdrefit query docs/setup.md -s 'walk_nodes | toc(3)' -F plain
```

To maintain a Contents section, insert it once and update its direct body. The second step sees the draft. The filter excludes the new heading from its own list.

```sh
mdrefit prepare insert 'docs/setup.md/# Setup' --before '## Install' --content '## Contents' + \
  update 'docs/setup.md/# Setup/## Contents' --scope body --from docs/setup.md \
  -s 'walk_nodes | sections | select(.level == 2 and .title != "Contents") | "- " + md_link' \
  --result '.trimmed'
```

For a refresh, run only the update step. One generated string is preserved exactly. Several are joined with LF. A replacement that matches nothing fails. Emit `""` to clear the body deliberately. For a link from another file use `md_link("docs/index.md")`.

### Generate content in the CLI or MCP

To refresh an existing Guides section, replace its body. The next heading and its contents stay intact.

```sh
mdrefit prepare update 'index.md/# Guides' --scope body --from docs/setup.md \
  -s 'walk_nodes | sections | md_link("index.md")'
```

For a new file, use a generated copy.

```sh
mdrefit prepare copy docs/setup.md -s 'walk_nodes | sections | md_link("index.md")' --to index.md
```

In MCP pass this to `prepare_edit`. The inner expression produces text and the outer one selects the review.

```json
{
  "operations": [
    {
      "op": "insert",
      "destination": "index.md",
      "content": { "root": "docs/setup.md", "select": "walk_nodes | sections | md_link(\"index.md\")" }
    }
  ],
  "select": ".stats"
}
```

## Pipe query results into `prepare`

Use [shell pipelines](/mdrefit/guides/cli-workflows/#compose-shell-pipelines) to generate a list of operations from files already on disk. Use a generated input within the edit to include earlier steps.

## Query from MCP

Send `{"root":"docs","select":"walk_nodes | sections | .path","limit":10}` to `query`. While `truncated` is true, use `next_skip` as `skip` with the same arguments. Pages contain up to 32 KiB of items. A single array is one item. Return its members with `.[]` to page through them.

For a saved edit use `{"root":"-1","select":".changes[] | {path, trimmed}"}`. Continue with the full ID returned by the first call. Use `-1/.` for the whole projected workspace and `-1/docs/setup.md` for the resulting file.

## Output formats

| Format | When to use it |
| - | - |
| `text` | Read a directory listing or review without a jq selection. Use `table` for selected link records. |
| `plain` | Print one string per result with an added newline, even after the last result. |
| `raw` | Write one string exactly. Zero or multiple results fail. |
| `table` | Compare flat objects in columns. |
| `json` | Collect results in one JSON document. Edit responses include identity and warnings. |
| `ndjson` | Stream one JSON value per line. |
| `patch` | Export a complete [applicable patch](/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches). |

For example, `-s '"abc"' -F raw` writes three bytes. With `-F plain` the added LF makes four. A bare text read preserves the original line endings and any BOM. Selecting a normalized string cannot restore original bytes.
