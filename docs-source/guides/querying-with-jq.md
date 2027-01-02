---
title: Querying with jq
description: Read a section, find incoming links, generate a table of contents and review a saved edit using the built-in jq engine.
---

## Your first query

Start with a [copy of Project Atlas](/mdrefit/guides/getting-started/#example-workspace) or substitute a section from your own file. Find its exact address with `mdrefit query FILE -s 'traverse | sections | .path'`.

Without `-s`, a section query returns its text. Add `-s '.'` for its path and kind, `-s 'keys'` to list available fields or `-s 'describe'` for its summary and field types.

<!-- {example.read-section} -->

## How to read a query

The expression after `-s` starts with one input, the file or section you named. A pipe (`|`) passes each result to the next step. Single quotes keep the shell from treating those pipes as separate commands.

<!-- {example.query-basics} -->

<!-- {example.inspect-code} -->

You can also collect the titles inside jq with `[traverse | sections | .title]`. That produces one array value. Use `-F ndjson` to print it on one line. Adding `[]` after an array, as in `.children[]`, gives you one result per item.

Use the [jq manual](https://jqlang.org/manual/) for the language and [mdrefit’s fields and helpers](/mdrefit/reference/query-fields/) for what you can ask about a file, section or edit.

### Combine an outline with a query

`tree` prints the selected root, directories, files and headings, skipping metadata blocks. With `traverse | tree`, every node starts a new outline, so branches repeat. Use `[tree]` for an array of lines or `[tree] | join("\n")` for one multiline string.

`tree(0)` prints only the root. `tree(1)` adds its children, and `tree(2)` adds its grandchildren. From a directory, the headings of an immediate child document start at depth 2.

Read each heading label as one [virtual path segment](/mdrefit/concepts/virtual-paths/). For example, `### Notes[2]` identifies the second matching H3 under that parent. A title like `I/O` appears as `I\/O`. Both `tree` and `tree(n)` keep these labels in pipes and JSON. In a styled terminal, dim guides separate the captions.

- **Choose a branch first.** `traverse | sections | select(.title == "Move a guide") | tree` prints the matching section and its descendants.
- **Search the printed lines.** `tree | select(contains("Install"))` keeps only matching lines, with their original indentation and branch marks.

<!-- {example.subtree} -->

### Check heading style

<!-- {example.heading-style} -->

When copying or moving sections into another document, mdrefit matches the destination's H1 and H2 style when it has a clear preference.

### Read just the body or immediate children

<!-- {example.direct-body} -->

<!-- {example.children} -->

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

<!-- {example.size-filter} -->

## Find images and incoming links

Two images are stored in `assets`. A third uses an external URL.

<!-- {example.images} -->

### Find incoming links

`.backlinks[]` lists incoming links to the exact node. `traverse | .backlinks[]` also includes links to its descendants. Use `.backlinks[].document` for the source filenames or select `.source` and `.line` to locate each occurrence.

<!-- {example.backlinks} -->

<!-- {example.no-backlinks} -->

A missing heading has no target to query. Use a [complete audit](/mdrefit/guides/cli-workflows/#audit-links-in-ci) to find broken links and report unreadable files.

### Compare a written link with its destination

<!-- {example.resolved} -->

See [link fields](/mdrefit/reference/query-fields/#link-fields) for the full record, including the source section and link label.

## Filter and aggregate records

Only `docs/operations.md` has `status: reviewed`. There are no drafts, so you can also check how the CLI signals an empty result.

<!-- {example.frontmatter-field} -->

<!-- {example.status-filter} -->

<!-- {example.numeric-filter} -->

### Sort a stream

<!-- {example.largest} -->

### Limit traversal depth

`traverse`, `traverse_fs`, `tree` and `toc` accept an optional depth limit. The selected root is at depth 0. Each step into a directory, file, heading or block adds one. An H3 directly under an H1 is one step away. Use `.level` to match the number of `#` marks in an ATX heading.

The helpers stop before reading children at the limit. For example, `traverse_fs(1)` visits the starting folder and its immediate entries. Filtering by `.depth` after traversal still visits deeper nodes.

<!-- {example.limit-depth} -->

<!-- {example.relative-depth} -->

### Check file sizes and line endings

Project Atlas uses LF throughout its Markdown files. Each ends with a newline and has no byte order mark.

<!-- {example.file-format} -->

On a directory, `.` returns the directory’s path and kind. Use `traverse_fs | files` to visit its files. Requesting `.raw` or character counts on a binary file can fail because those fields require UTF-8.

<!-- {example.assets} -->

## Generate a table of contents

Use `-s toc` to list a document's headings as linked Markdown bullets. Like `tree`, `toc` visits descendants itself. On a section, it starts with the section's children. Only headings in the list add indentation, so a jump from H2 to H4 adds one step.

In a query on `docs/setup.md`, `toc` produces local links such as `#install`. In a query on a directory such as `docs`, `toc` and `md_link` build links relative to that directory (such as `setup.md#install`). In a prepared edit, they build links relative to the file receiving the contents list.

Keep these previews unapplied. Atlas has an index in `docs` and no `index.md` at the workspace root. After each successful `prepare`, use `-1` to query that preview before preparing another. Stop on `noop` or an error. The sample ID `a1b2c3d4` stands for the ID you receive.

<!-- {example.new-contents} -->

When you [refresh a Contents section in the source document](/mdrefit/guides/advanced-workflows/#create-and-refresh-a-contents-section), use `select` to exclude that heading before formatting links with `md_link`.

One generated string is preserved exactly. Several are joined with LF. If the expression produces no strings, the update fails. Emit `""` to clear the body deliberately.

### Generate content in the CLI or MCP

<!-- {example.introduction} -->

<!-- {example.copy-links} -->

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

<!-- {example.origins} -->

`md_link_from("docs/")` uses the directory as the origin. Use `"/"` when the workspace mirrors your website's root. Link checks and repairs leave these site URLs alone.

## Pipe query results into `prepare`

Use [shell pipelines](/mdrefit/guides/cli-workflows/#compose-shell-pipelines) to generate a list of operations from files already on disk. Use a generated input within the edit to include earlier steps.

## Query from MCP

Send `{"root":"docs","select":"traverse | sections | .path","limit":10}` to `query`. While `truncated` is true, repeat the exact same call with `skip` set to `next_skip`. Pages hold up to 32 KiB of items. A single array counts as one item, so return its members with `.[]` to page through them. Lowering `limit` cannot split an oversized record.

For a link audit, check `meta.skipped`. A nonempty list means the scan was incomplete. MCP shows up to five examples in `meta.skipped` and `meta.excluded` and adds `skipped_count` or `excluded_count` when it shortens a list. Narrow the root or use the CLI for all diagnostics.

For a saved edit use `{"root":"-1","select":".changes[] | {path, trimmed}"}`. Use the full ID from the first response for later calls, including other pages. For example, if it returns `abc12345`, use `abc12345/.` for the projected workspace and `abc12345/docs/setup.md` for the resulting file. Another preparation can change what `-1` means.

## Output formats

A terminal shows `text` by default. Redirect or pipe stdout and each result becomes a JSON line. Choose `-F text` for unquoted titles in a pipe or `-F raw` for one string without an added newline. See [Output formats](/mdrefit/reference/output-formats/) for the full command matrix and JSON result shapes.
