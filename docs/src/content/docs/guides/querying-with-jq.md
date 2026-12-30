---
title: Querying with jq
description: Read a section, find incoming links, generate a table of contents and review a saved edit using the built-in jq engine.
---

## Your first query

Start in a copy of [Project Atlas](/mdrefit/guides/getting-started/#example-workspace). mdrefit includes a jq interpreter, so you can run these examples without installing jq.

In the first command, `docs/setup.md` is the file to read, `-s tree` asks for its heading tree and `-F plain` prints each line without JSON quotes. Try replacing just the filename.

<!-- examples:start -->

**Before** — `docs/setup.md` has a Setup heading with two subsections, Requirements and Install.

Print a document’s heading tree.

```sh
mdrefit query docs/setup.md -s tree -F plain
```

```text title="stdout"
setup.md
└── Setup
    ├── Requirements
    └── Install
```

Read the next query from left to right. `walk` visits the file and its contents, `sections` keeps only headings and `.path` reads each heading’s address.

List the exact path to each heading.

```sh
mdrefit query docs/setup.md -s 'walk | sections | .path' -F plain
```

```text title="stdout"
docs/setup.md/# Setup
docs/setup.md/# Setup/## Requirements
docs/setup.md/# Setup/## Install
```

Copy the filename and all parent headings, including the `#` marks. Quote the full path so the shell treats it as one argument.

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

**Before** — `docs/setup.md` has a Setup heading with two subsections, Requirements and Install.

Start at one section. The dot means the current input. `.title` reads its heading text.

```sh
mdrefit query 'docs/setup.md/# Setup/## Install' -s '.title' -F plain
```

```text title="stdout"
Install
```

Start at the file instead. Visit its nodes, keep sections and read each title.

```sh
mdrefit query docs/setup.md -s 'walk | sections | .title' -F plain
```

```text title="stdout"
Setup
Requirements
Install
```

Keep only level-two headings. `select` passes on each section where the test is true. `==` tests equality.

```sh
mdrefit query docs/setup.md -s 'walk | sections | select(.level == 2) | .title' -F plain
```

```text title="stdout"
Requirements
Install
```

Ask for two fields per section. `{title, path}` creates an object. Use `-F ndjson` to print one JSON value per line.

```sh
mdrefit query docs/setup.md -s 'walk | sections | select(.level == 2) | {title, path}' -F ndjson
```

```text title="stdout"
{"title": "Requirements", "path": "docs/setup.md/# Setup/## Requirements"}
{"title": "Install", "path": "docs/setup.md/# Setup/## Install"}
```

Collect all three titles in one array by wrapping the expression in brackets.

```sh
mdrefit query docs/setup.md -s '[walk | sections | .title]' -F ndjson
```

```text title="stdout"
["Setup", "Requirements", "Install"]
```

<!-- /examples -->

Brackets work in both directions. `[expression]` collects results into an array. Adding `[]` after an array, as in `.children[]`, gives you one result per item.

Use the [jq manual](https://jqlang.org/manual/) for the language and [mdrefit’s fields and helpers](/mdrefit/reference/query-fields/) for what you can ask about a file, section or edit.

### Combine an outline with a query

`tree` emits one line at a time. Use `[tree]` for an array of lines or `[tree] | join("\n")` for one multiline string. For clickable Markdown links, [generate a table of contents](#generate-a-table-of-contents) with `walk | toc`.

- **Choose a branch first.** `walk | sections | select(.title == "Move a guide") | tree` prints the matching section and its children.
- **Search the printed lines.** `tree | select(contains("Install"))` keeps only matching lines, with their original indentation and branch marks.

<!-- examples:tree -->

**Before** — `docs/tutorials` contains three documents. In `docs/operations.md`, the Move a guide section has two child headings.

List a directory tree without opening each document.

```sh
mdrefit query docs/tutorials -s tree -F plain
```

```text title="stdout"
tutorials
├── first-note.md
├── index.md
└── organize.md
```

Start at one section to see only its heading and descendants.

```sh
mdrefit query 'docs/operations.md/# Operations/## Move a guide' -s tree -F plain
```

```text title="stdout"
Move a guide
├── Before
└── After
```

Filter documents before opening them. Collect the lines with `[tree]` to keep each outline with its file path.

```sh
mdrefit query docs -s 'walk_fs | documents | select(.name == "setup.md") | {path, outline: [tree]}' -F ndjson
```

```text title="stdout"
{"path": "docs/setup.md", "outline": ["setup.md", "└── Setup", "    ├── Requirements", "    └── Install"]}
```

<!-- /examples -->

### Check heading style

<!-- examples:style -->

**Before** — `docs/setup.md` has a Setup heading with two subsections, Requirements and Install.

Check the document’s heading style.

```sh
mdrefit query docs/setup.md -s '.heading_style' -F plain
```

```text title="stdout"
atx
```

The H1 and H2 headings use `#` markers (`atx`).

<!-- /examples -->

When copying or moving sections into another document, mdrefit matches the destination's H1 and H2 style when it has a clear preference.

### Read just the body or immediate children

<!-- examples:body -->

**Before** — `docs/setup.md` has a Setup heading with two subsections, Requirements and Install.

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

**Before** — The `docs` directory contains 15 Markdown documents in several subdirectories.

List immediate children and file sizes without opening the documents.

```sh
mdrefit query docs -s '.children[] | {path, kind, n_bytes}' -F ndjson
```

```text title="stdout"
{"path": "docs/archive", "kind": "directory", "n_bytes": null}
{"path": "docs/concepts", "kind": "directory", "n_bytes": null}
{"path": "docs/guide.md", "kind": "document", "n_bytes": 1430}
{"path": "docs/index.md", "kind": "document", "n_bytes": 1429}
{"path": "docs/operations.md", "kind": "document", "n_bytes": 3006}
{"path": "docs/reference", "kind": "directory", "n_bytes": null}
{"path": "docs/setup.md", "kind": "document", "n_bytes": 818}
{"path": "docs/tutorials", "kind": "directory", "n_bytes": null}
```

<!-- /examples -->

## Choose how far to search

Use `.children[]` for one level. Both walks include the starting node. In this part of Atlas, `walk_fs` finds the files in `docs` and its subfolders. Only `walk` continues inside Markdown files.

```mermaid
treeView
    accTitle: Where each walk stops
    accDescr: Both walks visit docs, its subfolders and their files. Only walk visits the headings inside setup.md.
    docs/
        setup.md ## walk_fs stops here
            Setup ## walk continues
                Requirements
                Install
        tutorials/
            first-note.md
```

Try these expressions with `mdrefit query docs -s 'EXPRESSION' -F plain` or pass them as MCP `select` with `root` set to `docs`.

- Files directly in the folder — `.children[] | files | .path`
- Files in the folder and all subfolders — `walk_fs | files | .path`
- Headings in direct child documents — `.children[] | documents | walk | sections | .path`
- Headings across the whole tree — `walk | sections | .path`
- Subfolder names at every depth, excluding the starting folder — `.children[] | walk_fs | select(.kind == "directory") | .name`

Use `.title` instead of `.path` for just the heading text. To avoid opening every document, filter files before walking their headings.

<!-- examples:small -->

**Before** — The `docs` directory contains 15 Markdown documents in several subdirectories.

Filter documents by byte size before walking headings. Show the first three titles.

```sh
mdrefit query docs -s 'walk_fs | documents | select(.n_bytes < 10000) | walk | sections | .title' --limit 3 -F plain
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
mdrefit query docs -s 'walk | .links[]? | select(.kind == "image") | .target' -F plain
```

```text title="stdout"
../assets/teal.png
../assets/amber.jpg
https://example.com/example.png
```

`.links[]` emits each written link. The `?` skips nodes without a link list. `select(.kind == "image")` keeps only images.

Switch to `.resolved_links` to check destinations. Only resolved records have `status`. An external URL is classified without fetching it.

```sh
mdrefit query docs -s 'walk | .resolved_links[]? | select(.kind == "image") | {target, status}' -F ndjson
```

```text title="stdout"
{"target": "../assets/teal.png", "status": "ok"}
{"target": "../assets/amber.jpg", "status": "ok"}
{"target": "https://example.com/example.png", "status": "external"}
```

<!-- /examples -->

### Find incoming links

`.links` looks out from the current section. `.backlinks` looks for links pointing **to that exact section**. Start with `.backlinks[].document` for the source filenames. To see where each link appears, keep the full records until you select the source section and line number.

<!-- examples:links -->

**Before** — Both `docs/guide.md` and `README.md` link to the Install heading in `docs/setup.md`.

Find incoming links to this exact heading and their source lines.

```sh
mdrefit query 'docs/setup.md/# Setup/## Install' -s '.backlinks | sort_by(.document)[] | {source, line}' -F ndjson
```

```text title="stdout"
{"source": "README.md/# Project Atlas", "line": 5}
{"source": "docs/guide.md/# Guide/## First steps", "line": 7}
```

`sort_by(.document)` orders links by source filename. The trailing `[]` gives the next step one link at a time.

Include links to the document and all its descendants.

```sh
mdrefit query docs/setup.md -s 'walk | .backlinks | sort_by(.document)[] | {source, line, target}' -F ndjson
```

```text title="stdout"
{"source": "README.md/# Project Atlas", "line": 5, "target": "docs/setup.md#install"}
{"source": "docs/guide.md/# Guide/## First steps", "line": 7, "target": "setup.md#install"}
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

**Before** — The Requirements section in `docs/setup.md` links to an environment sample one directory above `docs`.

Compare the written target with its resolved workspace path.

```sh
mdrefit query 'docs/setup.md/# Setup/## Requirements' \
  -s '.resolved_links[] | {target, resolved, line, status}' -F json
```

<!-- dprint-ignore -->
```json title="stdout"
[{"target": "../notes/environment.txt", "resolved": "notes/environment.txt", "line": 18, "status": "ok"}]
```

The link on line 18 of `docs/setup.md` goes up one directory. The target exists.

<!-- /examples -->

See [link fields](/mdrefit/reference/query-fields/#link-fields) for the full record, including the source section and link label.

## Filter and aggregate records

<!-- examples:filter -->

**Before** — Only `docs/operations.md` has `status: reviewed`. There are no drafts.

Read just the `status` field from a document’s frontmatter.

```sh
mdrefit query docs/operations.md -s '.frontmatter.status' -F plain
```

```text title="stdout"
reviewed
```

Use `--arg` to bind a string and list matching documents.

```sh
mdrefit query docs --arg status reviewed -s 'walk_fs | documents | select(.frontmatter.status == $status) | .path' -F plain
```

```text title="stdout"
docs/operations.md
```

Add `-e` to detect a selection with no results.

```sh
mdrefit query docs --arg status draft -s 'walk_fs | documents | select(.frontmatter.status == $status) | .path' -F plain -e
```

Expected exit code **3**.

There is no stdout. A script can use exit code 3 to stop before preparing an edit.

**Before** — `docs/setup.md` has a Setup heading with two subsections, Requirements and Install.

Use `--argjson` for a number. Here the filter keeps H2 headings.

```sh
mdrefit query docs/setup.md --argjson level 2 -s 'walk | sections | select(.level == $level) | .title' -F plain
```

```text title="stdout"
Requirements
Install
```

<!-- /examples -->

### Sort a stream

<!-- examples:rank -->

**Before** — The `docs` directory contains 15 Markdown documents in several subdirectories.

Collect the stream in brackets before sorting. Emit the three largest documents as separate records.

```sh
mdrefit query docs -s '[walk_fs | documents | {path, n_bytes}] | sort_by(.n_bytes) | reverse | .[:3][]' -F ndjson
```

```text title="stdout"
{"path": "docs/operations.md", "n_bytes": 3006}
{"path": "docs/guide.md", "n_bytes": 1430}
{"path": "docs/index.md", "n_bytes": 1429}
```

<!-- /examples -->

### Limit traversal depth

Use `.children[] | sections` for direct headings and `.level` to match the number of `#` marks in an ATX heading. To stop at two levels of nesting, test `.depth_h` before descending. Filtering after a walk still visits deeper nodes.

<!-- examples:depth -->

**Before** — `docs/operations.md` contains nested headings, frontmatter and a closing link definition.

Stop after two levels of headings. This omits the nested Before and After sections.

```sh
mdrefit query docs/operations.md -s 'recurse(if .depth_h < 2 then .children[] else empty end) | sections | .title' -F plain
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

**Before** — The `docs` directory contains 15 Markdown documents in several subdirectories.

Count steps from the selected directory, including the directory itself at zero.

```sh
mdrefit query docs -s '.depth as $start | walk_fs | {path, steps: (.depth - $start)}' -F ndjson
```

```text title="stdout (selected lines)"
{"path": "docs", "steps": 0}
{"path": "docs/tutorials", "steps": 1}
{"path": "docs/tutorials/index.md", "steps": 2}
```

<!-- /examples -->

### Check file sizes and line endings

<!-- examples:format -->

**Before** — Atlas Markdown files use LF, end in a newline and have no byte order mark.

Look for documents with Windows line endings.

```sh
mdrefit query docs -s 'walk_fs | documents | select(.newline == "crlf") | .path' -F json
```

<!-- dprint-ignore -->
```json title="stdout"
[]
```

Look for a UTF-8 byte order mark or a missing final line break.

```sh
mdrefit query docs -s 'walk_fs | documents | select(.bom or (.final_newline | not)) | {path, bom, final_newline}' -F json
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

Returning a whole directory with `.` can read the entire tree and try to decode images as UTF-8.

<!-- examples:assets -->

**Before** — Two images live in `assets`. A third image in the Markdown has an external URL.

Select only file metadata to list binary assets without reading their contents.

```sh
mdrefit query assets -s 'walk_fs | files | {path, n_bytes}' -F ndjson
```

```text title="stdout"
{"path": "assets/amber.jpg", "n_bytes": 634}
{"path": "assets/teal.png", "n_bytes": 120}
```

<!-- /examples -->

## Generate a table of contents

In a query on `docs/setup.md`, `toc` produces local links such as `#install`. In a prepared edit, it builds links relative to the file receiving the contents list.

Keep these previews unapplied. Replace each placeholder ending in `_ID` with the full edit ID from that example’s `prepare` command.

<!-- examples:index -->

**Before** — `docs/setup.md` has three headings. There is no `index.md` at the workspace root.

Print a contents list through H3. The number in `toc(3)` sets the deepest heading level to include.

```sh
mdrefit query docs/setup.md -s 'walk | toc(3)' -F plain
```

```text title="stdout"
- [Setup](#setup)
  - [Requirements](#requirements)
  - [Install](#install)
```

Generate a new index through H3. Review its proposed content with `--result`.

```sh
mdrefit prepare insert index.md --from docs/setup.md -s 'walk | toc(3)' --result '.changes[].after' -F raw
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

To keep the list in the source document, [create and refresh a Contents section](/mdrefit/guides/advanced-workflows/#create-and-refresh-a-contents-section).

One generated string is preserved exactly. Several are joined with LF. If the expression produces no strings, the update fails. Emit `""` to clear the body deliberately.

### Generate content in the CLI or MCP

<!-- examples:introduction -->

**Before** — The `# Index` heading in `docs/index.md` has introductory text followed by `## Paths through the collection`.

Replace the introduction with links to headings in `docs/setup.md`.

```sh
mdrefit prepare update 'docs/index.md/# Index' --scope body --from docs/setup.md \
  -s 'walk | sections | "- " + md_link'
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
mdrefit prepare copy docs/setup.md -s 'walk | sections | md_link' \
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
      "content": { "root": "docs/setup.md", "select": "walk | sections | md_link" }
    }
  ],
  "select": ".stats"
}
```

### Choose where a link starts

Use `md_link_from` to preview a link from another page or override the origin in a generated edit.

<!-- examples:origins -->

**Before** — `docs/setup.md` has a Setup heading with two subsections, Requirements and Install.

Link to Install from the same document, a sibling document, the workspace root and the site root, in that order.

```sh
mdrefit query 'docs/setup.md/# Setup/## Install' -F plain \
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

Send `{"root":"docs","select":"walk | sections | .path","limit":10}` to `query`. While `truncated` is true, repeat the exact same call with `skip` set to `next_skip`. Pages hold up to 32 KiB of items. A single array counts as one item, so return its members with `.[]` to page through them. Lowering `limit` cannot split an oversized record.

For a link audit, check `meta.skipped`. A nonempty list means the scan was incomplete. MCP shows up to five examples in `meta.skipped` and `meta.excluded` and adds `skipped_count` or `excluded_count` when it shortens a list. Narrow the root or use the CLI for all diagnostics.

For a saved edit use `{"root":"-1","select":".changes[] | {path, trimmed}"}`. Use the full ID from the first response for later calls, including other pages. For example, if it returns `abc12345`, use `abc12345/.` for the projected workspace and `abc12345/docs/setup.md` for the resulting file. Another preparation can change what `-1` means.

## Output formats

See [Output formats](/mdrefit/reference/query-fields/#output-formats) for `-F` choices, TTY/pipe defaults, `-F json` shapes and `raw` vs `plain` byte semantics.
