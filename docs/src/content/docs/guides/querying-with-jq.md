---
title: Querying with jq
description: Read a section, find incoming links, generate a table of contents and review a saved edit using the built-in jq engine.
---

## Your first query

Start with a [copy of Project Atlas](/mdrefit/guides/getting-started/#example-workspace) or substitute a section from your own file. Find its exact address with `mdrefit query FILE -s 'traverse | sections | .path'`. For a two-file walkthrough, see [Getting Started](/mdrefit/guides/getting-started/#inspect-a-workspace).

Without `-s`, a section query returns its text. Add `-s '.'` for its path and kind, `-s 'keys'` to list available fields or `-s 'describe'` for its summary and field types.

<!-- examples:start -->

Read only the Install section.

```sh
mdrefit query 'docs/setup.md/# Setup/## Install'
```

````text title="stdout"
## Install

Run the installation command from the repository root.

```sh
uv sync
```
````

<!-- /examples -->

## How to read a query

The expression after `-s` starts with one input, the file or section you named. A pipe (`|`) passes each result to the next step. Single quotes keep the shell from treating those pipes as separate commands.

<!-- examples:basics -->

A whole node returns its path and kind. Use `keys` on the same input to see which fields you can request.

```sh
mdrefit query 'docs/setup.md/# Setup/## Install' -s '.' -F ndjson
```

```text title="stdout"
{"path":"docs/setup.md/# Setup/## Install","kind":"section"}
```

Discover a directory’s available fields and declared types alongside its path and kind.

```sh
mdrefit query docs -s 'describe' -F json
```

<!-- dprint-ignore -->
```json title="stdout"
[
  {
    "path": "docs",
    "kind": "directory",
    "fields": {
      "audit": "audit",
      "backlinks": "link[]",
      "children": "node[]",
      "depth": "integer",
      "depth_fs": "integer",
      "depth_h": "integer",
      "kind": "string",
      "name": "string",
      "parent": "string",
      "path": "string"
    }
  }
]
```

Describe a scalar to see its type.

```sh
mdrefit query docs -s '.depth | describe' -F ndjson
```

```text title="stdout"
"integer"
```

Read one section’s heading text with `.title`.

```sh
mdrefit query 'docs/setup.md/# Setup/## Install' -s '.title'
```

```text title="stdout"
Install
```

Start at the file and read each heading’s title.

```sh
mdrefit query docs/setup.md -s 'traverse | sections | .title'
```

```text title="stdout"
Setup
Requirements
Install
```

Keep only level-two headings. `select` passes on each section where the test is true. `==` tests equality.

```sh
mdrefit query docs/setup.md -s 'traverse | sections | select(.level == 2) | .title'
```

```text title="stdout"
Requirements
Install
```

Ask for two fields per section. `{title, path}` creates an object. Use `-F ndjson` to print one JSON value per line.

```sh
mdrefit query docs/setup.md -s 'traverse | sections | select(.level == 2) | {title, path}' -F ndjson
```

```text title="stdout"
{"title":"Requirements","path":"docs/setup.md/# Setup/## Requirements"}
{"title":"Install","path":"docs/setup.md/# Setup/## Install"}
```

Choose `-F json` to collect the three titles in a single array.

```sh
mdrefit query docs/setup.md -s 'traverse | sections | .title' -F json
```

<!-- dprint-ignore -->
```json title="stdout"
["Setup", "Requirements", "Install"]
```

<!-- /examples -->

You can also collect the titles inside jq with `[traverse | sections | .title]`. That produces one array value. Use `-F ndjson` to print it on one line. Adding `[]` after an array, as in `.children[]`, gives you one result per item.

Use the [jq manual](https://jqlang.org/manual/) for the language and [mdrefit’s fields and helpers](/mdrefit/reference/query-fields/) for what you can ask about a file, section or edit.

### Combine an outline with a query

`tree` prints the selected root, directories, files and headings, skipping metadata blocks. With `traverse | tree`, every node starts a new outline, so branches repeat. Use `[tree]` for an array of lines or `[tree] | join("\n")` for one multiline string.

`tree(0)` prints only the root. `tree(1)` adds its children, and `tree(2)` adds its grandchildren. From a directory, the headings of an immediate child document start at depth 2.

- **Choose a branch first.** `traverse | sections | select(.title == "Move a guide") | tree` prints the matching section and its descendants.
- **Search the printed lines.** `tree | select(contains("Install"))` keeps only matching lines, with their original indentation and branch marks.

<!-- examples:tree -->

List the immediate children of `docs` without descending into subdirectories or opening files.

```sh
mdrefit query docs -s 'tree(1)'
```

```text title="stdout"
docs
├── archive
├── concepts
├── guide.md
├── index.md
├── operations.md
├── reference
├── setup.md
└── tutorials
```

Start at one section to see only its heading and descendants.

```sh
mdrefit query 'docs/operations.md/# Operations/## Move a guide' -s tree
```

```text title="stdout"
Move a guide
├── Before
└── After
```

Filter documents before opening them. Collect the lines with `[tree]` to keep each outline with its file path.

```sh
mdrefit query docs -s 'traverse_fs | documents | select(.name == "setup.md") | {path, outline: [tree]}' -F text
```

```text title="stdout"
{
  "path": "docs/setup.md",
  "outline": ["setup.md", "└── Setup", "    ├── Requirements", "    └── Install"]
}
```

<!-- /examples -->

### Check heading style

<!-- examples:style -->

Check the document’s heading style.

```sh
mdrefit query docs/setup.md -s '.heading_style'
```

```text title="stdout"
atx
```

The H1 and H2 headings use `#` markers (`atx`).

<!-- /examples -->

When copying or moving sections into another document, mdrefit matches the destination's H1 and H2 style when it has a clear preference.

### Read just the body or immediate children

<!-- examples:body -->

Read just the direct body. The heading and any child sections are excluded.

```sh
mdrefit query 'docs/setup.md/# Setup/## Install' -s '.body' -F raw
```

<!-- dprint-ignore -->
````text title="stdout"

Run the installation command from the repository root.

```sh
uv sync
```
````

List immediate children and file sizes without opening the documents.

```sh
mdrefit query docs -s '.children[] | {path, kind, n_bytes}' -F ndjson
```

```text title="stdout"
{"path":"docs/archive","kind":"directory","n_bytes":null}
{"path":"docs/concepts","kind":"directory","n_bytes":null}
{"path":"docs/guide.md","kind":"document","n_bytes":1430}
{"path":"docs/index.md","kind":"document","n_bytes":1429}
{"path":"docs/operations.md","kind":"document","n_bytes":3006}
{"path":"docs/reference","kind":"directory","n_bytes":null}
{"path":"docs/setup.md","kind":"document","n_bytes":818}
{"path":"docs/tutorials","kind":"directory","n_bytes":null}
```

<!-- /examples -->

## Choose how far to search

Use `.children[]` for one level. Both `traverse_fs` and `traverse` include the starting node. `traverse_fs` stops at files without reading their contents. `traverse` also visits headings and metadata blocks.

```mermaid
treeView
    accTitle: Where each traversal stops
    accDescr: Both helpers visit docs, its subfolders and their files. Only traverse visits the headings inside setup.md.
    docs/
        setup.md ## traverse_fs stops here
            Setup ## traverse continues
                Requirements
                Install
        tutorials/
            first-note.md
```

Filter the nodes with `files`, `documents` or `sections`. For example, `traverse | sections` on a section emits that section first, while `toc` starts with its children.

Try these expressions with `mdrefit query docs -s 'EXPRESSION'` or pass them as MCP `select` with `root` set to `docs`.

- Files directly in the folder — `.children[] | files | .path`
- Files in the folder and all subfolders — `traverse_fs | files | .path`
- Headings in direct child documents — `.children[] | documents | traverse | sections | .path`
- Headings across the whole tree — `traverse | sections | .path`
- Subfolder names at every depth, excluding the starting folder — `.children[] | traverse_fs | select(.kind == "directory") | .name`

Use `.title` instead of `.path` for just the heading text. To avoid opening every document, filter files before walking their headings.

<!-- examples:small -->

Filter documents by byte size before walking headings. Show the first three titles.

```sh
mdrefit query docs -s 'traverse_fs | documents | select(.n_bytes < 10000) | traverse | sections | .title' --limit 3
```

```text title="stdout"
Old guide
Historical approach
Migration notes
```

<!-- /examples -->

## Find images and incoming links

<!-- examples:images -->

**Before** — Two images live in `assets`. A third image in the Markdown has an external URL.

List image destinations as written in the Markdown without opening the images.

```sh
mdrefit query docs -s 'traverse | .links[]? | select(.kind == "image") | .target'
```

```text title="stdout"
../assets/teal.png
../assets/amber.jpg
https://example.com/example.png
```

`traverse | .links[]?` emits each written link in the subtree. `select(.kind == "image")` keeps only images.

Use `traverse | .resolved_links[]?` to check destination status. External URLs are classified without fetching them.

```sh
mdrefit query docs -s 'traverse | .resolved_links[]? | select(.kind == "image") | {target, status}' -F ndjson
```

```text title="stdout"
{"target":"../assets/teal.png","status":"ok"}
{"target":"../assets/amber.jpg","status":"ok"}
{"target":"https://example.com/example.png","status":"external"}
```

<!-- /examples -->

### Find incoming links

`.backlinks[]` lists incoming links to the exact node. `traverse | .backlinks[]` also includes links to its descendants. Use `.backlinks[].document` for the source filenames or select `.source` and `.line` to locate each occurrence.

<!-- examples:links -->

**Before** — Both `docs/guide.md` and `README.md` link to the Install heading in `docs/setup.md`.

Find incoming links to this exact heading and their source lines.

```sh
mdrefit query 'docs/setup.md/# Setup/## Install' -s '.backlinks | sort_by(.document)[] | {source, line}' -F ndjson
```

```text title="stdout"
{"source":"README.md/# Project Atlas","line":5}
{"source":"docs/guide.md/# Guide/## First steps","line":7}
```

`sort_by(.document)` orders links by source filename. The trailing `[]` gives the next step one link at a time.

Collect links to the document and its headings with `[traverse | .backlinks[]]`, then sort by source filename.

```sh
mdrefit query docs/setup.md -s '[traverse | .backlinks[]] | sort_by(.document)[] | {source, line, target}' -F ndjson
```

```text title="stdout"
{"source":"README.md/# Project Atlas","line":5,"target":"docs/setup.md#install"}
{"source":"docs/guide.md/# Guide/## First steps","line":7,"target":"setup.md#install"}
```

Both targets end in `#install` because no other node in this document has incoming links.

Look for links to the document itself.

```sh
mdrefit query docs/setup.md -s '.backlinks[] | {source, line}' -F ndjson
```

There is no output. Both links target the Install heading, a different node.

<!-- /examples -->

A missing heading has no target to query. Use a [complete audit](/mdrefit/guides/cli-workflows/#audit-links-in-ci) to find broken links and report unreadable files.

### Compare a written link with its destination

<!-- examples:resolved -->

Compare the written target with its resolved workspace path.

```sh
mdrefit query 'docs/setup.md/# Setup/## Requirements' \
  -s '.resolved_links[] | {target, resolved, line, status}' -F json
```

<!-- dprint-ignore -->
```json title="stdout"
[
  {
    "target": "../notes/environment.txt",
    "resolved": "notes/environment.txt",
    "line": 18,
    "status": "ok"
  }
]
```

The link on line 18 of `docs/setup.md` goes up one directory. The target exists.

<!-- /examples -->

See [link fields](/mdrefit/reference/query-fields/#link-fields) for the full record, including the source section and link label.

## Filter and aggregate records

<!-- examples:filter -->

**Before** — Only `docs/operations.md` has `status: reviewed`. There are no drafts.

Read just the `status` field from a document’s frontmatter.

```sh
mdrefit query docs/operations.md -s '.frontmatter.status'
```

```text title="stdout"
reviewed
```

Use `--arg` to bind a string and list matching documents.

```sh
mdrefit query docs --arg status reviewed -s 'traverse_fs | documents | select(.frontmatter.status == $status) | .path'
```

```text title="stdout"
docs/operations.md
```

Add `-e` to detect a selection with no results.

```sh
mdrefit query docs --arg status draft -s 'traverse_fs | documents | select(.frontmatter.status == $status) | .path' -e
```

Expected exit code **3**.

There is no stdout. A script can use exit code 3 to stop before preparing an edit.

Use `--argjson` for a number. Here the filter keeps H2 headings.

```sh
mdrefit query docs/setup.md --argjson level 2 -s 'traverse | sections | select(.level == $level) | .title'
```

```text title="stdout"
Requirements
Install
```

<!-- /examples -->

### Sort a stream

<!-- examples:rank -->

Collect the stream in brackets before sorting. Emit the three largest documents as separate records.

```sh
mdrefit query docs -s '[traverse_fs | documents | {path, n_bytes}] | sort_by(.n_bytes) | reverse | .[:3][]' -F ndjson
```

```text title="stdout"
{"path":"docs/operations.md","n_bytes":3006}
{"path":"docs/guide.md","n_bytes":1430}
{"path":"docs/index.md","n_bytes":1429}
```

<!-- /examples -->

### Limit traversal depth

`traverse`, `traverse_fs`, `tree` and `toc` accept an optional depth limit. The selected root is at depth 0. Each step into a directory, file, heading or block adds one. An H3 directly under an H1 is one step away. Use `.level` to match the number of `#` marks in an ATX heading.

The helpers stop before reading children at the limit. For example, `traverse_fs(1)` visits the starting folder and its immediate entries. Filtering by `.depth` after traversal still visits deeper nodes.

<!-- examples:depth -->

**Before** — `docs/operations.md` contains nested headings, frontmatter and a closing link definition.

Stop after two levels of headings. This omits the nested Before and After sections.

```sh
mdrefit query docs/operations.md -s 'traverse(2) | sections | .title'
```

```text title="stdout"
Operations
Prepare a review
Triage
Review handoff
Routine maintenance
Move a guide
Split a checklist
```

Count steps from the selected directory, including the directory itself at zero.

```sh
mdrefit query docs -s '.depth as $start | traverse_fs | {path, steps: (.depth - $start)}' -F ndjson
```

```text title="stdout (selected lines)"
{"path":"docs","steps":0}
{"path":"docs/tutorials","steps":1}
{"path":"docs/tutorials/index.md","steps":2}
```

<!-- /examples -->

### Check file sizes and line endings

<!-- examples:format -->

**Before** — Atlas Markdown files use LF, end in a newline and have no byte order mark.

Look for documents with Windows line endings.

```sh
mdrefit query docs -s 'traverse_fs | documents | select(.newline == "crlf") | .path' -F json
```

<!-- dprint-ignore -->
```json title="stdout"
[]
```

Look for a UTF-8 byte order mark or a missing final line break.

```sh
mdrefit query docs -s 'traverse_fs | documents | select(.bom or (.final_newline | not)) | {path, bom, final_newline}' -F json
```

<!-- dprint-ignore -->
```json title="stdout"
[]
```

Both empty arrays are expected on Atlas. Add `-e` if an empty selection should fail.

Compare byte, line and character counts in one document.

```sh
mdrefit query docs/setup.md -s '{n_bytes, n_lines, n_chars}' -F json
```

<!-- dprint-ignore -->
```json title="stdout"
[{"n_bytes": 818, "n_lines": 34, "n_chars": 818}]
```

<!-- /examples -->

On a directory, `.` returns the directory’s path and kind. Use `traverse_fs | files` to visit its files. Requesting `.raw` or character counts on a binary file can fail because those fields require UTF-8.

<!-- examples:assets -->

**Before** — Two images live in `assets`. A third image in the Markdown has an external URL.

Select only file metadata to list binary assets without reading their contents.

```sh
mdrefit query assets -s 'traverse_fs | files | {path, n_bytes}' -F ndjson
```

```text title="stdout"
{"path":"assets/amber.jpg","n_bytes":634}
{"path":"assets/teal.png","n_bytes":120}
```

<!-- /examples -->

## Generate a table of contents

Use `-s toc` to list a document's headings as linked Markdown bullets. Like `tree`, `toc` visits descendants itself. On a section, it starts with the section's children. Only headings in the list add indentation, so a jump from H2 to H4 adds one step.

In a query on `docs/setup.md`, `toc` produces local links such as `#install`. In a prepared edit, it builds links relative to the file receiving the contents list.

Keep these previews unapplied. Replace each placeholder ending in `_ID` with the full edit ID from that example’s `prepare` command.

<!-- examples:index -->

**Before** — `docs/setup.md` has three headings. There is no `index.md` at the workspace root.

Skip the document title with `toc(2; 3)`. This lists headings two or three steps below the document. Use `toc(3)` to include the title as well.

```sh
mdrefit query docs/setup.md -s 'toc(2; 3)'
```

```text title="stdout"
- [Requirements](#requirements)
- [Install](#install)
```

Generate a new index up to three steps below the document. Review its proposed content with `--result`.

```sh
mdrefit prepare insert index.md --from docs/setup.md -s 'toc(3)' --result '.changes[].after' -F raw
```

```text title="stdout"
- [Setup](docs/setup.md#setup)
  - [Requirements](docs/setup.md#requirements)
  - [Install](docs/setup.md#install)
```

```text title="stderr"
warning: Applying this edit changes 1 file.
Prepared NEW_CONTENTS_ID · 1 file · +3 -0
```

**After** — Links start at the receiving file, so each target now includes `docs/setup.md`.

<!-- /examples -->

When you [refresh a Contents section in the source document](/mdrefit/guides/advanced-workflows/#create-and-refresh-a-contents-section), use `select` to exclude that heading before formatting links with `md_link`.

One generated string is preserved exactly. Several are joined with LF. If the expression produces no strings, the update fails. Emit `""` to clear the body deliberately.

### Generate content in the CLI or MCP

<!-- examples:introduction -->

**Before** — The `# Index` heading in `docs/index.md` has introductory text followed by `## Paths through the collection`.

Replace the introduction with links to headings in `docs/setup.md`.

```sh
mdrefit prepare update 'docs/index.md/# Index' --scope body --from docs/setup.md \
  -s 'traverse | sections | "- " + md_link'
```

```text title="stdout"
docs/index.md (+3 -3)
Prepared INTRODUCTION_ID · 1 file · +3 -3 · 1 replacement
```

**After** — The update stops before `## Paths through the collection`. All child sections stay intact.

Inspect the generated body. Both documents are inside `docs`.

```sh placeholder="INTRODUCTION_ID"
mdrefit query 'INTRODUCTION_ID/docs/index.md/# Index' -s '.body' -F raw
```

```text title="stdout"
- [Setup](setup.md#setup)
- [Requirements](setup.md#requirements)
- [Install](setup.md#install)
```

```text title="stderr"
Apply preview · Edit ID: INTRODUCTION_ID
```

<!-- /examples -->

<!-- examples:copy-links -->

**Before** — `docs/setup.md` has three headings. There is no `index.md` at the workspace root.

Generate links in a new file at the workspace root using `copy` with a selection.

```sh
mdrefit prepare copy docs/setup.md -s 'traverse | sections | md_link' \
  --to index.md --result '.changes[].after' -F raw
```

```text title="stdout"
[Setup](docs/setup.md#setup)
[Requirements](docs/setup.md#requirements)
[Install](docs/setup.md#install)
```

```text title="stderr"
warning: Applying this edit changes 1 file.
Prepared COPY_LINKS_ID · 1 file · +3 -0
```

**After** — The new file would contain one link per line. Each path includes `docs/` because the receiver is outside that directory.

<!-- /examples -->

To create the same new file through MCP, pass this to `prepare_edit` instead. The inner expression produces text and the outer one selects the review.

```json
{
  "operations": [
    {
      "op": "insert",
      "destination": "index.md",
      "content": { "root": "docs/setup.md", "select": "traverse | sections | md_link" }
    }
  ],
  "select": ".stats"
}
```

### Choose where a link starts

Use `md_link_from` to preview a link from another page or override the origin in a generated edit.

<!-- examples:origins -->

Link to Install from the same document, a sibling document, the workspace root and the site root, in that order.

```sh
mdrefit query 'docs/setup.md/# Setup/## Install' \
  -s 'md_link, md_link_from("docs/index.md"), md_link_from("."), md_link_from("/")'
```

```text title="stdout"
[Install](#install)
[Install](setup.md#install)
[Install](docs/setup.md#install)
[Install](/docs/setup.md#install)
```

<!-- /examples -->

`md_link_from("docs/")` uses the directory as the origin. Use `"/"` when the workspace mirrors your website's root. Link checks and repairs leave these site URLs alone.

## Pipe query results into `prepare`

Use [shell pipelines](/mdrefit/guides/cli-workflows/#compose-shell-pipelines) to generate a list of operations from files already on disk. Use a generated input within the edit to include earlier steps.

## Query from MCP

Send `{"root":"docs","select":"traverse | sections | .path","limit":10}` to `query`. While `truncated` is true, repeat the exact same call with `skip` set to `next_skip`. Pages hold up to 32 KiB of items. A single array counts as one item, so return its members with `.[]` to page through them. Lowering `limit` cannot split an oversized record.

For a link audit, check `meta.skipped`. A nonempty list means the scan was incomplete. MCP shows up to five examples in `meta.skipped` and `meta.excluded` and adds `skipped_count` or `excluded_count` when it shortens a list. Narrow the root or use the CLI for all diagnostics.

For a saved edit use `{"root":"-1","select":".changes[] | {path, trimmed}"}`. Use the full ID from the first response for later calls, including other pages. For example, if it returns `abc12345`, use `abc12345/.` for the projected workspace and `abc12345/docs/setup.md` for the resulting file. Another preparation can change what `-1` means.

## Output formats

A terminal shows `text` by default. Redirect or pipe stdout and each result becomes a JSON line. Choose `-F text` for unquoted titles in a pipe or `-F raw` for one string without an added newline. See [Output formats](/mdrefit/reference/output-formats/) for the full command matrix and JSON result shapes.
