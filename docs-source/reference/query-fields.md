---
title: Query Fields and Helpers
description: Look up every mdrefit field and jq helper, with examples for documents, sections, code blocks, links and saved edits.
tableOfContents:
  maxHeadingLevel: 3
---

mdrefit sees Markdown as a tree. A directory contains files, a document contains headings, and a heading can contain other headings. Each item in the tree is a **node**. A query starts at one item, called the **root**. A jq expression (the **selector**) tells mdrefit what to return.

Start with the [sample document](#sample-document) or jump to [common queries](#common-queries), [node fields](#node-fields), [helpers](#built-in-jq-helpers), [code blocks](#code-block-fields), [links](#link-fields), [audits](#audit-fields) or [edits](#edit-fields).

## Reading the examples

For offline lookup, run `mdrefit help jq`. List `fields`, `functions` or `examples`, or look up a name with `mdrefit help jq .title` or `mdrefit help jq traverse`.

Run commands in the directory containing your Markdown files. mdrefit includes jq. For example, `mdrefit query guide.md -s '.name'` starts at the file `guide.md` and prints its name.

| Selector | What it returns |
| - | - |
| `.` | The current item, shown as a summary for a node |
| `.name` | One field of that item |
| `.children[]` | Each direct child as a separate result |
| `{name, path}` | One object containing two fields |
| `[EXPR]` | One array containing all results of the expression |
| `select(.level == 2)` | The current item if its heading level is 2, otherwise no result |

In `traverse | sections | .title`, each pipe passes results to the next filter. `traverse` visits the root and its descendants, `sections` keeps headings, and `.title` reads each heading's text. Quote the whole selector so the shell leaves the pipes alone.

### Choose the root

<!-- {jq.roots} -->

<!-- {jq.projection} -->

<!-- {jq.summaries} -->

Quote paths containing spaces or `#`. For example, `mdrefit query 'guide.md/# FAQ[1]' -s '.title'` reads the first FAQ heading.

Examples show standard output in a wide terminal with color disabled (`--color never`). For short examples, `→` introduces the result. On the sample document, `traverse | sections | .title` prints three titles on separate lines. Wrapping the selector in brackets gives `[traverse | sections | .title]` → `["FAQ", "Tips", "FAQ"]` (one array).

Use `-F ndjson` for one JSON value per line or `-F text` for readable outlines and Markdown. See [how to read a query](/mdrefit/guides/querying-with-jq/#how-to-read-a-query) and [output formats](/mdrefit/reference/output-formats/).

## Sample document

<!-- {jq.sample} -->

The two FAQ headings have distinct addresses. Tips belongs to the first FAQ. Help points to a missing file. The final definition, `[home]`, points back to the file itself.

Run `mdrefit query . -s tree` to see the outline. Here `.` is the workspace directory.

<!-- {jq.outline} -->

### Sample edit

<!-- {jq.prepare} -->

Run `mdrefit query EDIT_ID -s '{status, warnings, diff}'` to review the move and its link repair.

## Common queries

<!-- {jq.streams} -->

<!-- {jq.arrays} -->

<!-- {jq.queries} -->

## Node fields

Use a [virtual path](/mdrefit/concepts/virtual-paths/) to choose a node. Read a field by name or through a variable. For example, `-s '.content'` and `--arg field content -s '.[$field]'` read the same text. The two examples on `code.md` use the [separate code sample](#code-block-fields).

### Node kinds

Use [`.kind`](#kind) to tell which fields a node supports.

#### Kind: directory

A folder such as `docs` or the workspace root (`.`). Its [children](#children) are files and directories.

#### Kind: file

A non-Markdown file such as `notes.txt` or `logo.png`. Read its [size](#n_bytes) without decoding the contents.

#### Kind: document

A Markdown file such as `guide.md`. Its children can include frontmatter, top-level sections and closing reference definitions.

#### Kind: section

A heading and the text and subsections beneath it. For example, `guide.md/# FAQ[1]` includes Tips. Select [`.body`](#body) for just the direct text.

#### Kind: frontmatter

The metadata block at the start of a document, such as `guide.md/@frontmatter.yaml`. Select [`.frontmatter`](#frontmatter) on the document for its parsed values.

#### Kind: references

The [closing link definitions](#closing-reference-definitions) at the end of a document, addressed as `guide.md/@references`.

### Field index

<!-- {jq.node} -->

### Depth and heading level

To display steps from the selected node, capture its depth before traversal. For example, `mdrefit query 'guide.md/# FAQ[1]' -s '.depth as $start | traverse | {title, steps: (.depth - $start)}'` gives `FAQ` at 0 and `Tips` at 1.

### File size and format

Use `.n_bytes` to filter by size before opening files. The sample has one more byte than character because `é` takes two bytes in UTF-8. Character and line counts decode text without parsing Markdown.

Inspect `.bom`, `.newline` and `.final_newline` directly from bytes. For mixed line endings, `.raw` keeps the original breaks and normalized text uses LF. A rewrite warns before converting the file to LF. Uniform bare CR still prevents normalized reads and text rewrites.

### Choosing text

Before replacing a section, [compare its body and content](/mdrefit/reference/query-fields/#how-do-i-distinguish-direct-text-from-the-entire-section). In the first FAQ, `.body` gives you the answer. `.content` also includes the heading and the nested Tips section.

For binary files such as PNG images, select `.path` and `.n_bytes` to avoid reading the contents. Selecting `.raw` or the text counts requires UTF-8 and can cause `DECODE_ERROR`.

## Built-in jq helpers

mdrefit adds these helpers to every `-s` / `select` program. See the [jq manual](https://jqlang.org/manual/) for standard filter syntax and functions such as `select`, `map` and `recurse`. The variable name `__mdrefit` is reserved for the helpers.

<!-- {jq.functions} -->

On a section, `toc` lists its direct subsections flush left and indents their children. On a directory, it lists headings from each document in traversal order with paths relative to that directory.

Both link helpers escape labels, collapse multiline titles and URI-encode path segments. A document or section query links sections with just their fragment; a directory query links files, documents and sections relative to the selected directory. Empty slugs omit the `#`.

Give `md_link_from` a workspace-relative origin such as `"docs/index.md"` or `"docs/"`. Avoid `..` segments, drive paths, URLs and absolute paths other than `"/"`. Relative links cannot cross drives. Site-root links require a target inside the workspace.

An absolute input inside the workspace sees the same staged content and backlinks as the relative path. The node keeps the supplied address in `.path` and `.document`.

## Other records

<!-- {jq.code_block} -->

<!-- {jq.link} -->

### Closing reference definitions

Use `mdrefit query guide.md/@references -F raw` to read the final block of link definitions in the sample document. Without a selector, this path returns the block as a single string. Editing the last section leaves that block intact. If you remove a chapter and expose earlier definitions at the end, they become part of this block. Inserting definitions skips equivalent labels and rejects conflicting targets.

<!-- {jq.audit} -->

Scans respect `.gitignore` and `--exclude`. MCP returns `meta` across all evaluated scopes and counts each occurrence once if scopes overlap. Check `skipped` even when `total` is zero.

<!-- {jq.edit} -->

The same limits apply to the whole edit and to individual `.changes[]` entries. mdrefit counts changed lines before clipping.

| Per file | `.trimmed` | `.diff` |
| - | - | - |
| Context lines | 1 | 3 |
| Line limit | 40 by default. Set `--max-lines` from 1 to 500. | No clipping |
| Character limit | 40,000 including headers and separators | No clipping |
| Long body lines | Show up to 200 characters around the change and mark omissions. | Complete lines |
| Runs of additions or deletions | For 8 or more consecutive additions or deletions, keep the first and last 3 lines and show the omitted count. | Complete runs |
| `diff --git` header | Omitted | Included |

A pure rename shows only `rename from` and `rename to` in `.trimmed`. Use `.diff` to review text changes. It can omit changes such as removing an empty directory. To [export a patch](/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches), use `-F patch` without a selector or limit. It rejects edits it cannot represent in full.

When preparation creates an edit, CLI JSON and MCP envelopes include `diff_stats` (such as `"+16 -16"`) and `replacements`. See [output formats](/mdrefit/reference/output-formats/). Apply and undo include `replacements` but omit `diff_stats`. Neither field is part of the jq edit record.

In `.operations`, a copy shows both paths, as in `copy: docs/guide.md -> docs/manual.md`. Generated copies and inserts share the label `generate: docs -> docs/index.md`. Generated updates name the target and source, as in `update: docs/index.md/# Index/## Paths through the collection (from docs)`.

<!-- {jq.stats} -->

<!-- {jq.change} -->

Select `derived`, `added` and `removed` explicitly when you need more than the [change summary](#reading-the-examples). See [Filter a multi-file edit](/mdrefit/guides/cli-workflows/#filter-a-multi-file-edit) to find automatic repairs, inspect deleted files or rank changes by line count. The single-file rename above has no separate repairs or deletions.
