---
title: Querying with jq
description: Read a section, find incoming links, generate a table of contents and review a saved edit using the built-in jq engine.
---

## Your first query

Start in a copy of [Project Atlas](/mdrefit/guides/getting-started/#example-workspace). List the sections in `docs/setup.md`, then copy the Install path to read that section, including its heading and any subsections.

```sh examples="list-sections read-section"
mdrefit query docs/setup.md -s 'walk_nodes | sections | .path' -F plain
mdrefit query 'docs/setup.md/# Setup/## Install'
```

The `-s` expression starts with **one object**. Select the direct body of a section or list a directory's immediate children without opening the documents.

```sh
mdrefit query 'docs/setup.md/# Setup/## Install' -s '.body' -F raw
mdrefit query docs -s '.children[] | {path, kind, n_bytes}' -F table
```

For a recursive search, start with `walk_fs` to visit directories and files or `walk_nodes` to include headings and metadata blocks.

To search only small documents, filter files by size before walking their headings.

```sh
mdrefit query docs -s 'walk_fs | documents | select(.n_bytes < 10000) | walk_nodes | sections | .title'
```

New to filters? The [jq manual](https://jqlang.org/manual/) explains pipes, arrays, `select` and variables. mdrefit runs expressions with purejq and adds its own [fields and helpers](/mdrefit/reference/query-fields/), including `walk_fs` and `walk_nodes`.

## Find images and incoming links

Find image destinations written under `docs` without opening the images.

```sh
mdrefit query docs -s 'walk_nodes | .links[]? | select(.kind == "image") | .target'
```

To look in the opposite direction, try `mdrefit query docs/setup.md -s '.backlinks[] | {source, line}'`. It prints nothing in Atlas. Both incoming links point to `#install`. Query that heading directly or visit the whole document and its descendants.

```sh examples="heading-backlinks subtree-backlinks"
mdrefit query 'docs/setup.md/# Setup/## Install' -s '.backlinks[] | {source, line}'
mdrefit query docs/setup.md -s 'walk_nodes | .backlinks[] | {source, line, target}'
```

Both queries find links from `docs/guide.md` and `README.md`. The second also prints each written target.

A missing heading has no target to query. Use a [complete audit](/mdrefit/guides/cli-workflows/#audit-links-in-ci) to find broken links and report unreadable files.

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
mdrefit query docs --arg status reviewed -s 'walk_fs | documents | select(.frontmatter.status == $status) | .path'
mdrefit query docs --argjson level 2 -s 'walk_nodes | sections | select(.level == $level) | .title'
mdrefit query docs -s '[walk_fs | documents | {path, n_bytes}] | sort_by(.n_bytes) | reverse | .[:5][]'
```

Use `.children[] | sections` for direct headings and `.level` to match the number of `#` marks in an ATX heading. To stop at two levels of nesting, test `.depth_h` before descending. Filtering after a walk still visits deeper nodes.

```sh
mdrefit query docs -s 'recurse(if .depth_h < 2 then .children[] else empty end) | sections | .title'
mdrefit query docs -s '.depth as $start | walk_fs | {path, steps: (.depth - $start)}'
```

### Check file sizes and line endings

Find documents with Windows line endings, check for a UTF-8 byte order mark or a missing final line break, and count lines and characters in one guide.

```sh
mdrefit query docs -s 'walk_fs | documents | select(.newline == "crlf") | .path'
mdrefit query docs -s 'walk_fs | documents | select(.bom or (.final_newline | not)) | {path, bom, final_newline}'
mdrefit query docs/setup.md -s '{n_bytes, n_lines, n_chars}'
```

Returning a whole directory with `.` can read the entire tree and try to decode images as UTF-8. To list assets without reading their contents, select only metadata.

```sh
mdrefit query assets -s 'walk_fs | files | {path, n_bytes}'
```

## Generate a table of contents

```sh
mdrefit query docs/setup.md -s 'walk_nodes | toc(3)' -F plain
```

To put that list in a new `index.md`, generate it during preparation. The links now start at the index. The outer `--result` shows the proposed file and an excerpt of its contents.

```sh examples="new-contents"
mdrefit prepare insert index.md --from docs/setup.md -s 'walk_nodes | toc(3)' --result '.changes[] | {path, trimmed}'
```

To maintain a Contents section in the source document instead, insert it once and update its direct body. The second step sees the draft. The filter excludes the new heading from its own list.

```sh
mdrefit prepare insert 'docs/setup.md/# Setup' --before '## Install' --content '## Contents' + \
  update 'docs/setup.md/# Setup/## Contents' --scope body --from docs/setup.md \
  -s 'walk_nodes | sections | select(.level == 2 and .title != "Contents") | "- " + md_link' \
  --result '.trimmed' -F raw
```

Inspect the preview and apply its ID to create the section. To refresh it later, start with `mdrefit prepare update` and reuse the arguments after `update` above. Omit the `insert` step and the `+`.

One generated string is preserved exactly. Several are joined with LF. If the expression produces no strings, the update fails. Emit `""` to clear the body deliberately.

### Generate content in the CLI or MCP

Preview replacing the introduction in `docs/index.md` with links to the headings in `docs/setup.md`. The update stops before `## Paths through the collection`, leaving that section and the rest of the index intact. The receiving file determines the link paths automatically.

```sh
mdrefit prepare update 'docs/index.md/# Index' --scope body --from docs/setup.md \
  -s 'walk_nodes | sections | "- " + md_link'
```

Alternatively, create a new `index.md` at the workspace root. Now the same Install section links to `docs/setup.md#install` instead of `setup.md#install`.

```sh
mdrefit prepare copy docs/setup.md -s 'walk_nodes | sections | md_link' --to index.md
```

To create the same new file through MCP, pass this to `prepare_edit` instead. The inner expression produces text and the outer one selects the review.

```json
{
  "operations": [
    {
      "op": "insert",
      "destination": "index.md",
      "content": { "root": "docs/setup.md", "select": "walk_nodes | sections | md_link" }
    }
  ],
  "select": ".stats"
}
```

### Choose where a link starts

When querying a section, `md_link` gives a local link. Use `md_link_from` to preview a link from another page or override the destination in a generated edit.

```sh
mdrefit query 'docs/setup.md/# Setup/## Install' -F plain \
  -s 'md_link, md_link_from("docs/index.md"), md_link_from("."), md_link_from("/")'
# [Install](#install)
# [Install](setup.md#install)
# [Install](docs/setup.md#install)
# [Install](/docs/setup.md#install)
```

`md_link_from("docs/")` uses the directory as the origin. Use `"/"` when the workspace mirrors your website's root. Link checks and repairs leave these site URLs alone.

## Pipe query results into `prepare`

Use [shell pipelines](/mdrefit/guides/cli-workflows/#compose-shell-pipelines) to generate a list of operations from files already on disk. Use a generated input within the edit to include earlier steps.

## Query from MCP

Send `{"root":"docs","select":"walk_nodes | sections | .path","limit":10}` to `query`. While `truncated` is true, repeat the exact same call with `skip` set to `next_skip`. Pages hold up to 32 KiB of items. A single array counts as one item, so return its members with `.[]` to page through them. Lowering `limit` cannot split an oversized record.

For a link audit, check `meta.skipped`. A nonempty list means the scan was incomplete. MCP shows up to five examples in `meta.skipped` and `meta.excluded` and adds `skipped_count` or `excluded_count` when it shortens a list. Narrow the root or use the CLI for all diagnostics.

For a saved edit use `{"root":"-1","select":".changes[] | {path, trimmed}"}`. Use the full ID from the first response for later calls, including other pages. For example, if it returns `abc12345`, use `abc12345/.` for the projected workspace and `abc12345/docs/setup.md` for the resulting file. Another preparation can change what `-1` means.

## Output formats

See [Output formats](/mdrefit/reference/query-fields/#output-formats) for `-F` choices, TTY/pipe defaults, `-F json` shapes and `raw` vs `plain` byte semantics.
