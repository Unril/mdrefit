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

Use `mdrefit query ROOT -s 'EXPR'` or MCP `query(root=..., select=...)`. A path selects a node. A bare ID selects a review. `ID/path` reads the draft, `ID/.` its workspace. Use `-1` for the latest edit and `./abc` to force a live path.

Use `keys` for names or `describe` for types. Whole records show only the summary fields below. Select other fields by name, such as `.title`. Missing keys read as `null`.

| Record | Summary fields |
| - | - |
| [node](#node-fields) | [`.path`](#path), [`.kind`](#kind) |
| [code block](#code-block-fields) | [`.all_code_blocks[].path`](#all_code_blockspath), [`.all_code_blocks[].lang`](#all_code_blockslang), [`.all_code_blocks[].line`](#all_code_blocksline), [`.all_code_blocks[].end_line`](#all_code_blocksend_line) |
| [edit](#edit-fields) | [`.edit_id`](#edit_id), [`.status`](#status), [`.mode`](#mode), [`.warnings`](#warnings) |
| [change](#file-change-fields) | [`.changes[].path`](#changespath), [`.changes[].action`](#changesaction), [`.changes[].old_path`](#changesold_path) for moves |

Quote paths containing spaces or `#`. For example, `mdrefit query 'guide.md/# FAQ[1]' -s '.title'` reads the first FAQ heading.

Examples show standard output in a wide terminal with color disabled (`--color never`). For short examples, `→` introduces the result. On the sample document, `traverse | sections | .title` prints three titles on separate lines. Wrapping the selector in brackets gives `[traverse | sections | .title]` → `["FAQ", "Tips", "FAQ"]` (one array).

Use `-F ndjson` for one JSON value per line or `-F text` for readable outlines and Markdown. See [how to read a query](/mdrefit/guides/querying-with-jq/#how-to-read-a-query) and [output formats](/mdrefit/reference/output-formats/).

## Sample document

Start with only this file in the workspace (UTF-8, LF, final newline).

```text title="guide.md"
---
title: Guide
---

[Help](missing.md#faq)

# FAQ

Answer.

## Tips

Try the café.

# FAQ

More.

[first]: #faq
[tips]: #tips
[second]: #faq-1
[home]: guide.md
```

The two FAQ headings have distinct addresses. Tips belongs to the first FAQ. Help points to a missing file. The final definition, `[home]`, points back to the file itself.

Run `mdrefit query . -s tree` to see the outline. Here `.` is the workspace directory.

```text
.
└── guide.md
    ├── # FAQ[1]
    │   └── ## Tips
    └── # FAQ[2]
```

### Sample edit

For edit examples, run `mdrefit prepare move guide.md manual.md`. Replace `EDIT_ID` with the returned ID and leave the move unapplied.

Run `mdrefit query EDIT_ID -s '{status, warnings, diff}'` to review the move and its link repair.

## Common queries

Emit records separately for paging. Use `[EXPR]` to collect a stream into one array result.

Filter with `select(...)` before collecting. `unique` and `group_by(...)` take arrays. Use `[]` to emit individual results again.

### Explore a workspace

#### What is directly under this directory?

```sh
mdrefit query . -s '.children[]'
```

```text title="Result"
{"path": "guide.md", "kind": "document"}
```

`.children[]` emits one summary per immediate child. Use `traverse` for the input and all descendants.

#### Which files are in the subtree?

```sh
mdrefit query . -s 'traverse_fs | files | .path'
```

```text title="Result"
guide.md
```

#### Which documents have frontmatter and what keys do they use?

```sh
mdrefit query . -s 'traverse_fs | documents
| select(.frontmatter != null)
| {path, keys: (.frontmatter | keys)}'
```

```text title="Result"
{"path": "guide.md", "keys": ["title"]}
```

### Find headings and read sections

#### Where are the headings?

```sh
mdrefit query . -s 'traverse | sections | {path, level, slug, line}'
```

```text title="Result"
{"path": "guide.md/# FAQ[1]", "level": 1, "slug": "faq", "line": 7}
{"path": "guide.md/# FAQ[1]/## Tips", "level": 2, "slug": "tips", "line": 11}
{"path": "guide.md/# FAQ[2]", "level": 1, "slug": "faq-1", "line": 15}
```

Project the fields you need to include the line and slug alongside the path.

#### Which sibling headings repeat?

```sh
mdrefit query . -s 'traverse | sections | select(.occurrence != null) | .path'
```

```text title="Result"
guide.md/# FAQ[1]
guide.md/# FAQ[2]
```

#### Which headings are one step from this document?

```sh
mdrefit query guide.md -s 'traverse(1) | sections | .path'
```

```text title="Result"
guide.md/# FAQ[1]
guide.md/# FAQ[2]
```

The document is at relative depth zero. Tips is two steps away.

#### How do I distinguish direct text from the entire section?

```sh
mdrefit query 'guide.md/# FAQ[1]' -s '{body, content}'
```

```text title="Result"
{"body": "\nAnswer.\n\n", "content": "# FAQ\n\nAnswer.\n\n## Tips\n\nTry the café.\n\n"}
```

### Understand result streams

#### How do I return all heading titles in one result?

```sh
mdrefit query . -s '[traverse | sections | .title]'
```

```text title="Result"
["FAQ", "Tips", "FAQ"]
```

#### What does a missing field return?

```sh
mdrefit query 'guide.md/# FAQ[1]/## Tips' -s .occurrence
```

```text title="Result"
null
```

Only repeated sibling headings have an occurrence index.

#### How can I skip nodes without links?

```sh
mdrefit query . -s '.links[]? | .target'
```

No results.

The workspace directory has no links field. The optional iterator emits zero results.

### Inspect links and references

#### Which local targets exist even if a fragment is broken?

```sh
mdrefit query . -s '[traverse | .resolved_links[]?
 | select(.status == "ok" or .status == "broken_fragment")
 | .resolved] | unique[]'
```

```text title="Result"
guide.md
```

Collect the paths before applying `unique[]`. The optional iterator skips nodes without links.

#### Which links are broken?

```sh
mdrefit query . -s '.audit.broken[] | {source, line, target, status}'
```

```text title="Result"
{"source": "guide.md", "line": 5, "target": "missing.md#faq", "status": "broken_file"}
```

#### How do written destinations compare with resolved paths?

```sh
mdrefit query guide.md/@references -s '.resolved_links[] | {target, resolved}'
```

```text title="Result"
{"target": "#faq", "resolved": "guide.md"}
{"target": "#tips", "resolved": "guide.md"}
{"target": "#faq-1", "resolved": "guide.md"}
{"target": "guide.md", "resolved": "guide.md"}
```

### Review prepared edits

#### Which link definitions changed in the preview?

```sh
mdrefit query EDIT_ID -s '.diff | split("\n")[] | select(startswith("+[") or startswith("-["))'
```

```text title="Result"
-[home]: guide.md
+[home]: manual.md
```

A bare ID opens the review. This filter extracts changed link definitions from the full diff.

#### Which files would exist after applying the edit?

```sh
mdrefit query EDIT_ID/. -s 'traverse_fs | files | .path'
```

```text title="Result"
manual.md
```

Append `/.` to the edit ID to read the draft workspace.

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

A path or `ID/path` selects one directory, file, document, section, frontmatter block or closing reference block.

Examples use `guide.md` as `ROOT` unless stated otherwise.

| Group | Fields |
| - | - |
| Identity and location | [`.path`](#path), [`.kind`](#kind), [`.name`](#name), [`.parent`](#parent), [`.document`](#document) |
| Children and depth | [`.depth_fs`](#depth_fs), [`.depth_h`](#depth_h), [`.depth`](#depth), [`.children`](#children) |
| Text and source positions | [`.raw`](#raw), [`.line`](#line), [`.end_line`](#end_line), [`.body_start`](#body_start), [`.body_end`](#body_end), [`.content`](#content), [`.body`](#body) |
| File metadata | [`.stem`](#stem), [`.suffix`](#suffix), [`.n_bytes`](#n_bytes), [`.n_chars`](#n_chars), [`.n_lines`](#n_lines), [`.bom`](#bom), [`.newline`](#newline), [`.final_newline`](#final_newline) |
| Headings | [`.heading_style`](#heading_style), [`.title`](#title), [`.level`](#level), [`.occurrence`](#occurrence), [`.slug`](#slug) |
| Document frontmatter | [`.frontmatter`](#frontmatter) |
| Code blocks | [`.code_blocks`](#code_blocks), [`.all_code_blocks`](#all_code_blocks) |
| Links and audits | [`.links`](#links), [`.resolved_links`](#resolved_links), [`.backlinks`](#backlinks), [`.audit`](#audit) |

### Identity and location

#### `.path`

**Type:** string\
**Available on:** [all nodes](#node-kinds)

Escaped address. The workspace root is `""`. Absolute and external reads retain their supplied prefix.

Example on `guide.md/# FAQ[1]/## Tips`: `.path` → `guide.md/# FAQ[1]/## Tips`

#### `.kind`

**Type:** string\
**Available on:** [all nodes](#node-kinds)

One of `directory`, `document`, `file` (non-Markdown), `section`, `frontmatter` or `references`.

Example on `guide.md/# FAQ[1]/## Tips`: `.kind` → `section`

#### `.name`

**Type:** string\
**Available on:** [all nodes](#node-kinds)

Last path component, including heading markers for a section. Empty at the workspace root.

Example on `guide.md/# FAQ[1]/## Tips`: `.name` → `## Tips`

#### `.parent`

**Type:** string\
**Available on:** [all nodes](#node-kinds)

Actual parent path even for a subtree query. Omitted at the workspace root.

Example on `guide.md/# FAQ[1]/## Tips`: `.parent` → `guide.md/# FAQ[1]`

#### `.document`

**Type:** string\
**Available on:** [document](#kind-document), [section](#kind-section), [frontmatter](#kind-frontmatter), [references](#kind-references)

Path of the owning Markdown file.

Example on `guide.md/# FAQ[1]/## Tips`: `.document` → `guide.md`

### Children and depth

#### `.depth_fs`

**Type:** integer\
**Available on:** [all nodes](#node-kinds)

Filesystem steps from the workspace. An absolute or external root starts at 0. Blocks and headings inherit their file's depth.

Example on `guide.md/# FAQ[1]/## Tips`: `.depth_fs` → `1`

#### `.depth_h`

**Type:** integer\
**Available on:** [all nodes](#node-kinds)

Steps inside a document. Physical nodes have 0, top-level sections and blocks have 1. Each subsection adds 1.

Example on `guide.md/# FAQ[1]/## Tips`: `.depth_h` → `2`

#### `.depth`

**Type:** integer\
**Available on:** [all nodes](#node-kinds)

Total depth, `depth_fs + depth_h`.

Example on `guide.md/# FAQ[1]/## Tips`: `.depth` → `3`

**See also:** [`.depth_fs`](#depth_fs), [`.depth_h`](#depth_h)

#### `.children`

**Type:** [node](#node-fields) array\
**Available on:** [all nodes](#node-kinds)

Direct children in traversal order. Directories list entries. Documents list present frontmatter, top-level sections and closing definitions in source order. Sections list subsections. Leaves return `[]`.

Example: `.children[].kind`

```text title="Result"
frontmatter
section
section
references
```

**See also:** [`traverse`](#traverse), [`traverse_fs`](#traverse_fs), [`tree`](#tree)

### Text and source positions

#### `.raw`

**Type:** string\
**Available on:** [document](#kind-document), [file](#kind-file), [section](#kind-section), [frontmatter](#kind-frontmatter), [references](#kind-references)

Original text and line endings. Whole files retain the BOM. Sections start at the heading. Frontmatter excludes delimiters.

Example: `.raw | startswith("---\n")` → `true`

#### `.line`

**Type:** integer\
**Available on:** [document](#kind-document), [section](#kind-section), [frontmatter](#kind-frontmatter), [references](#kind-references)

First line of the node, starting at 1 for the document.

Example on `guide.md/# FAQ[1]/## Tips`: `.line` → `11`

#### `.end_line`

**Type:** integer\
**Available on:** [section](#kind-section), [frontmatter](#kind-frontmatter), [references](#kind-references), [document](#kind-document)

Last line of the node including descendants, one-based and inclusive.

Example on `guide.md/# FAQ[1]/## Tips`: `.end_line` → `14`

#### `.body_start`

**Type:** integer or null\
**Available on:** [section](#kind-section), [frontmatter](#kind-frontmatter), [references](#kind-references), [document](#kind-document)

First line of direct text. An empty document preamble gives null. Empty sections and blocks omit the field.

Example on `guide.md/# FAQ[1]/## Tips`: `.body_start` → `12`

#### `.body_end`

**Type:** integer or null\
**Available on:** [section](#kind-section), [frontmatter](#kind-frontmatter), [references](#kind-references), [document](#kind-document)

Last line of direct text, inclusive. Same empty-body rules as `body_start`.

Example on `guide.md/# FAQ[1]/## Tips`: `.body_end` → `14`

#### `.content`

**Type:** string\
**Available on:** [document](#kind-document), [section](#kind-section), [frontmatter](#kind-frontmatter), [references](#kind-references)

Whole document, section with heading and descendants, frontmatter interior or closing definitions. LF, no BOM.

Example on `guide.md/# FAQ[1]`: `.content | @json` → `"# FAQ\n\nAnswer.\n\n## Tips\n\nTry the café.\n\n"`

**See also:** [`.body`](#body), [`.raw`](#raw)

#### `.body`

**Type:** string\
**Available on:** [document](#kind-document), [section](#kind-section), [frontmatter](#kind-frontmatter), [references](#kind-references)

Document preamble after frontmatter, direct section text (including code and lists) before child headings, frontmatter interior or closing definitions. LF, no BOM.

Example on `guide.md/# FAQ[1]`: `.body | @json` → `"\nAnswer.\n\n"`

**See also:** [`.content`](#content), [`.raw`](#raw)

### File metadata

#### `.stem`

**Type:** string\
**Available on:** [file](#kind-file), [document](#kind-document)

Filename without its last extension.

Example: `.stem` → `guide`

#### `.suffix`

**Type:** string\
**Available on:** [file](#kind-file), [document](#kind-document)

Last extension, including the dot if present.

Example: `.suffix` → `.md`

#### `.n_bytes`

**Type:** integer\
**Available on:** [file](#kind-file), [document](#kind-document)

File size in bytes including the BOM and original line endings. Uses metadata for live files.

Example: `.n_bytes` → `163`

#### `.n_chars`

**Type:** integer\
**Available on:** [file](#kind-file), [document](#kind-document)

Unicode code points in normalized text. CRLF counts as one character and the BOM counts as zero.

Example: `.n_chars` → `162`

#### `.n_lines`

**Type:** integer\
**Available on:** [file](#kind-file), [document](#kind-document)

Logical lines, including a final unterminated line. A trailing break adds no extra line. Empty text has 0.

Example: `.n_lines` → `22`

#### `.bom`

**Type:** boolean\
**Available on:** [file](#kind-file), [document](#kind-document)

Whether the file starts with a UTF-8 byte order mark.

Example: `.bom` → `false`

#### `.newline`

**Type:** string or null\
**Available on:** [file](#kind-file), [document](#kind-document)

Line endings detected from bytes. Values are `"lf"`, `"crlf"`, `"cr"`, `"mixed"` or `null` for no breaks. Normalized text uses LF for mixed endings.

Example: `.newline` → `lf`

#### `.final_newline`

**Type:** boolean\
**Available on:** [file](#kind-file), [document](#kind-document)

Whether the file ends in a line break. False for an empty file.

Example: `.final_newline` → `true`

### Headings

#### `.heading_style`

**Type:** string or null\
**Available on:** [document](#kind-document), [section](#kind-section)

A section reports its own marker style (`atx` or `setext`). A document reports the style of its H1 and H2 headings, `mixed` if both occur or null if neither level occurs. H3-H6 always use ATX.

Example: `traverse | sections | .heading_style`

```text title="Result"
atx
atx
atx
```

#### `.title`

**Type:** string\
**Available on:** [section](#kind-section)

Heading text without markers.

Example: `traverse | sections | .title`

```text title="Result"
FAQ
Tips
FAQ
```

#### `.level`

**Type:** integer\
**Available on:** [section](#kind-section)

Heading level, 1-6. An H3 directly under an H1 has level 3 and `depth_h` 2.

Example: `traverse | sections | .level`

```text title="Result"
1
2
1
```

#### `.occurrence`

**Type:** integer\
**Available on:** [section](#kind-section)

One-based position among sibling headings with the same title and level. Omitted for a unique heading.

Example: `traverse | sections | .occurrence`

```text title="Result"
1
null
2
```

#### `.slug`

**Type:** string\
**Available on:** [section](#kind-section)

Anchor without `#`. Duplicate anchors gain suffixes such as `-1`. Use `guide.md#faq-1` to address the second FAQ in this sample.

Example: `traverse | sections | .slug`

```text title="Result"
faq
tips
faq-1
```

**See also:** [`.path`](#path), [`.occurrence`](#occurrence)

### Document frontmatter

#### `.frontmatter`

**Type:** object or null\
**Available on:** [document](#kind-document), [frontmatter](#kind-frontmatter)

Parsed YAML or TOML mapping. Null if the block is missing, malformed or contains a non-mapping value. Other node kinds omit this key.

Example: `.frontmatter` → `{"title": "Guide"}`

### Code blocks

#### `.code_blocks`

**Type:** [code block](#code-block-fields) array\
**Available on:** [document](#kind-document), [section](#kind-section)

Fenced and indented code blocks in the document preamble or the section's direct body, in source order. Use `traverse | .code_blocks[]?` to include descendants once. Inline code spans are excluded.

Example on `code.md`: `.code_blocks[].lang` → `python`

#### `.all_code_blocks`

**Type:** [code block](#code-block-fields) array\
**Available on:** [document](#kind-document)

Every code block in the document in source order, including blocks under headings.

Example on `code.md`: `.all_code_blocks[].lang`

```text title="Result"
python
py
```

### Links and audits

#### `.links`

**Type:** [link record](#link-fields) array\
**Available on:** [frontmatter](#kind-frontmatter), [document](#kind-document), [section](#kind-section), [references](#kind-references)

Written links owned directly by this node, including images and reference definitions. No target lookup. Empty on frontmatter.

Example: `.links[].target` → `missing.md#faq`

**See also:** [`.resolved_links`](#resolved_links), [`.backlinks`](#backlinks), [`.audit`](#audit)

#### `.resolved_links`

**Type:** [link record](#link-fields) array\
**Available on:** [frontmatter](#kind-frontmatter), [document](#kind-document), [section](#kind-section), [references](#kind-references)

Direct links with target resolution and status. Classify external URLs without fetching them. Empty on frontmatter.

Example: `.resolved_links[].status` → `broken_file`

**See also:** [`.links`](#links), [`.backlinks`](#backlinks), [`broken`](#broken)

#### `.backlinks`

**Type:** [link record](#link-fields) array\
**Available on:** [all nodes](#node-kinds)

Resolved links from the workspace targeting exactly this node. Use `traverse | .backlinks[]` to include links to descendants. Repeated links count separately.

Example: `.backlinks[].source` → `guide.md/@references`

#### `.audit`

**Type:** [audit](#audit-fields)\
**Available on:** [all nodes](#node-kinds)

Complete outgoing link audit of this node and its subtree, before filtering or paging.

Example: `.audit.total` → `1`

**See also:** [`.audit.broken`](#auditbroken), [`broken`](#broken)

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

### Inspection

#### `describe`

any value → object or string

Nodes, edits and changes return their summary plus `fields`, a map of available names to declared types. Other objects return a type map, arrays return `{type, length}` and scalars return a type name. Links, audits and stats use declared types. A jq object you build uses the actual types of its immediate values. Finite whole numbers report `integer`. Use `keys` for names alone or `type` for jq's native type.

Example on `.`: `{name, depth} | describe` → `{"name": "string", "depth": "integer"}`

### Traversal

#### `traverse_fs`

[node](#node-fields) → [node](#node-fields) stream

Emit the input and descend through directories in child order. Stop at files and documents without reading their contents. With `.` as the root, the workspace directory comes first.

Example on `.`: `traverse_fs | .kind`

```text title="Result"
directory
document
```

**See also:** [`traverse`](#traverse), [`tree`](#tree)

#### `traverse_fs($depth)`

[node](#node-fields) → [node](#node-fields) stream

Limit filesystem traversal to `$depth` steps from the input. Depth zero emits only the input.

Example on `.`: `traverse_fs(1) | .kind`

```text title="Result"
directory
document
```

#### `traverse`

[node](#node-fields) → [node](#node-fields) stream

Emit the input and every descendant in child order, including headings and metadata blocks. Use `traverse_fs` to stop at files.

Example on `guide.md`: `traverse | .kind`

```text title="Result"
document
frontmatter
section
section
section
references
```

**See also:** [`traverse_fs`](#traverse_fs), [`tree`](#tree), [`.children`](#children)

#### `traverse($depth)`

[node](#node-fields) → [node](#node-fields) stream

Start at depth zero and stop after `$depth` parent-child steps. Each directory, document or heading adds one step, even across skipped heading levels.

Example on `guide.md`: `traverse(1) | sections | .slug`

```text title="Result"
faq
faq-1
```

#### `tree`

[directory](#kind-directory), [document](#kind-document) or [section](#kind-section) → string stream

Print the input and its descendants as an outline. Section labels use canonical path segments with heading markers, escapes and occurrence indexes in every format. Skip metadata blocks. Use `-s tree` for a terminal outline, `[tree]` for an array or `[tree] | join("\n")` for a single string.

Example on `.`: `tree`

```text title="Result"
.
└── guide.md
    ├── # FAQ[1]
    │   └── ## Tips
    └── # FAQ[2]
```

**See also:** [`traverse`](#traverse), [`toc`](#toc)

#### `tree($depth)`

[directory](#kind-directory), [document](#kind-document) or [section](#kind-section) → string stream

Limit the outline to `$depth` steps from the selected root. `tree(0)` prints the root alone. `tree(1)` adds its immediate children.

Example on `guide.md`: `tree(1)`

```text title="Result"
guide.md
├── # FAQ[1]
└── # FAQ[2]
```

### Filtering

#### `files`

[node](#node-fields) → [node](#node-fields)

Keep `file` and `document` nodes. Use `traverse_fs | files` to list files without reading their contents.

Example on `.`: `.children[] | files | .name` → `guide.md`

#### `documents`

[node](#node-fields) → [document](#kind-document)

Keep Markdown documents. Only the `.md` extension counts, case-insensitively. Other files have `.kind == "file"`. Use `traverse_fs | documents` to filter documents before reading headings.

Example on `.`: `traverse_fs | documents | .stem` → `guide`

#### `sections`

[node](#node-fields) → [section](#kind-section)

Keep heading sections. `traverse | sections` includes the input if it is a section.

Example on `guide.md`: `traverse | sections | .title`

```text title="Result"
FAQ
Tips
FAQ
```

#### `frontmatter`

[node](#node-fields) → object

Emit the parsed mapping for each document with valid mapping frontmatter. Skip other inputs, including frontmatter block nodes.

Example on `guide.md`: `frontmatter | .title` → `Guide`

#### `broken`

[resolved link](#link-fields) → [resolved link](#link-fields)

Keep links with status `broken_file` or `broken_fragment`.

Example on `guide.md`: `.resolved_links[] | broken | .target` → `missing.md#faq`

### Markdown generation

#### `md_link`

[section](#kind-section), [document](#kind-document) or [file](#kind-file) → string

Link to the input. Document and section queries use local fragments for sections and workspace-relative document paths. Directory queries use paths relative to the selected directory. Generated edits use the receiving document.

Example on `guide.md/# FAQ[1]`: `md_link` → `[FAQ](#faq)`

**See also:** [`md_link_from($origin)`](#md_link_fromorigin), [`toc`](#toc)

#### `md_link_from($origin)`

[section](#kind-section), [document](#kind-document) or [file](#kind-file) → string

Override the origin with a document, a directory ending in `/`, `"."` for workspace-relative paths or `"/"` for site-root paths.

Example on `guide.md/# FAQ[1]`: `md_link_from("docs/index.md")` → `[FAQ](../guide.md#faq)`

#### `toc`

[directory](#kind-directory), [document](#kind-document) or [section](#kind-section) → string stream

List all headings below the input as linked Markdown bullets. On a section, start with its children. On a directory, link relative to the selected directory.

Example on `guide.md`: `toc`

```text title="Result"
- [FAQ](#faq)
  - [Tips](#tips)
- [FAQ](#faq-1)
```

**See also:** [`md_link`](#md_link), [`md_link_from($origin)`](#md_link_fromorigin)

#### `toc($depth)`

[directory](#kind-directory), [document](#kind-document) or [section](#kind-section) → string stream

List headings within `$depth` steps of the input. A document's top headings are one step from the document and two from its directory.

Example on `guide.md`: `toc(1)`

```text title="Result"
- [FAQ](#faq)
- [FAQ](#faq-1)
```

#### `toc($from_depth; $to_depth)`

[directory](#kind-directory), [document](#kind-document) or [section](#kind-section) → string stream

Include headings at relative depths `$from_depth` through `$to_depth`, inclusive. Each listed ancestor adds two spaces of indentation.

Example on `guide.md`: `toc(2; 3)` → `- [Tips](#tips)`

On a section, `toc` lists its direct subsections flush left and indents their children. On a directory, it lists headings from each document in traversal order with paths relative to that directory.

Both link helpers escape labels, collapse multiline titles and URI-encode path segments. A document or section query links sections with just their fragment; a directory query links files, documents and sections relative to the selected directory. Empty slugs omit the `#`.

Give `md_link_from` a workspace-relative origin such as `"docs/index.md"` or `"docs/"`. Avoid `..` segments, drive paths, URLs and absolute paths other than `"/"`. Relative links cannot cross drives. Site-root links require a target inside the workspace.

An absolute input inside the workspace sees the same staged content and backlinks as the relative path. The node keeps the supplied address in `.path` and `.document`.

## Other records

### Code block fields

Each block summarizes its owner, language and inclusive source lines. Select the payload explicitly for scripts.

Create `code.md` in a separate directory. From there, run `mdrefit query code.md -s '.all_code_blocks[].code'`. The first block belongs to the document. The second belongs to the Demo section and starts with YAML. Return to the directory containing `guide.md` for the other examples.

````text title="code.md"
```python
print(0)
```

# Demo

```Py title=demo
---
title: Demo
---
print(1)
```
````

Examples use `code.md` as `ROOT` unless stated otherwise.

[`.all_code_blocks[].path`](#all_code_blockspath), [`.all_code_blocks[].lang`](#all_code_blockslang), [`.all_code_blocks[].line`](#all_code_blocksline), [`.all_code_blocks[].end_line`](#all_code_blocksend_line), [`.all_code_blocks[].info`](#all_code_blocksinfo), [`.all_code_blocks[].code`](#all_code_blockscode), [`.all_code_blocks[].body`](#all_code_blocksbody), [`.all_code_blocks[].frontmatter`](#all_code_blocksfrontmatter)

#### `.all_code_blocks[].path`

**Type:** string

Address of the document or section that directly owns this block.

Example: `.all_code_blocks[].path`

```text title="Result"
code.md
code.md/# Demo
```

#### `.all_code_blocks[].lang`

**Type:** string or null

Lowercase first word of the fence info, or null for unlabeled and indented code. Aliases retain their spelling apart from case.

Example: `.all_code_blocks[].lang`

```text title="Result"
python
py
```

#### `.all_code_blocks[].line`

**Type:** integer

First document line, counting from one and including the opening fence.

Example: `.all_code_blocks[].line`

```text title="Result"
1
7
```

#### `.all_code_blocks[].end_line`

**Type:** integer

Last document line, including the closing fence when present.

Example: `.all_code_blocks[].end_line`

```text title="Result"
3
12
```

#### `.all_code_blocks[].info`

**Type:** string

Fence information with original case and options. Empty for indented code.

Example: `.all_code_blocks[].info`

```text title="Result"
python
Py title=demo
```

#### `.all_code_blocks[].code`

**Type:** string

Parser text with LF endings and any leading YAML, without fence lines or container prefixes.

Example: `.all_code_blocks[].code`

```text title="Result"
print(0)
---
title: Demo
---
print(1)
```

#### `.all_code_blocks[].body`

**Type:** string

Code after removing recognized leading YAML frontmatter. Unrecognized or malformed headers stay in the body.

Example: `.all_code_blocks[].body`

```text title="Result"
print(0)
print(1)
```

#### `.all_code_blocks[].frontmatter`

**Type:** object or null

Decoded YAML mapping from the block itself, or null when absent or malformed.

Example: `.all_code_blocks[].frontmatter`

```text title="Result"
null
{"title": "Demo"}
```

### Link fields

`.source` is the owning node, `.document` its file and `.target` the destination as written. For existing local targets keep `.status` values `ok` and `broken_fragment`. Both retain the workspace path in `.resolved`, without the fragment. `broken_file` and `external` have null paths. `skipped` means unverified and retains `.resolved` when a workspace path was parsed. For workspace files, `.source` and `.document` use workspace-relative paths even for absolute queries.

Use `traverse | .links[]?` for outgoing links in a subtree or `traverse | .resolved_links[]?` to include destination status. Links under an untitled heading belong to the nearest section you can address, or to the document. Use `traverse | .backlinks[]` for incoming links to the subtree. [Compare the two directions on Project Atlas](/mdrefit/guides/querying-with-jq/#find-images-and-incoming-links).

Examples use `guide.md` as `ROOT` unless stated otherwise.

[`.resolved_links[].source`](#resolved_linkssource), [`.resolved_links[].document`](#resolved_linksdocument), [`.resolved_links[].label`](#resolved_linkslabel), [`.resolved_links[].target`](#resolved_linkstarget), [`.resolved_links[].fragment`](#resolved_linksfragment), [`.resolved_links[].kind`](#resolved_linkskind), [`.resolved_links[].line`](#resolved_linksline), [`.resolved_links[].resolved`](#resolved_linksresolved), [`.resolved_links[].status`](#resolved_linksstatus)

#### `.resolved_links[].source`

**Type:** string

Address of the owning document, section or closing `@references` block.

Example on `guide.md/@references`: `.resolved_links[] | select(.label == "tips") | .source` → `guide.md/@references`

#### `.resolved_links[].document`

**Type:** string

Containing Markdown file.

Example on `guide.md/@references`: `.resolved_links[] | select(.label == "tips") | .document` → `guide.md`

#### `.resolved_links[].label`

**Type:** string

Link text or reference label.

Example: `.resolved_links[].label` → `Help`

#### `.resolved_links[].target`

**Type:** string

Destination as written in Markdown.

Example: `.resolved_links[].target` → `missing.md#faq`

#### `.resolved_links[].fragment`

**Type:** string or null

Anchor without `#`, or `null` if absent.

Example: `.resolved_links[].fragment` → `faq`

#### `.resolved_links[].kind`

**Type:** string

One of `link`, `image` or `definition`.

Example: `.resolved_links[].kind` → `link`

#### `.resolved_links[].line`

**Type:** integer

One-based line number in the original document.

Example: `.resolved_links[].line` → `5`

#### `.resolved_links[].resolved`

**Type:** string or null

Workspace path. Null for external URLs and missing files. Skipped targets and missing fragments retain the file path.

Example on `guide.md/@references`: `.resolved_links[] | select(.label == "tips") | .resolved` → `guide.md`

#### `.resolved_links[].status`

**Type:** string

One of `ok`, `broken_file`, `broken_fragment`, `external` or `skipped`. A skipped target could not be checked.

Example: `.resolved_links[].status` → `broken_file`

### Closing reference definitions

Use `mdrefit query guide.md/@references -F raw` to read the final block of link definitions in the sample document. Without a selector, this path returns the block as a single string. Editing the last section leaves that block intact. If you remove a chapter and expose earlier definitions at the end, they become part of this block. Inserting definitions skips equivalent labels and rejects conflicting targets.

### Audit fields

`.audit` checks outgoing links in the entire selected subtree, even if you filter or page the results.

Examples use `guide.md` as `ROOT` unless stated otherwise.

[`.audit.broken`](#auditbroken), [`.audit.scanned`](#auditscanned), [`.audit.excluded`](#auditexcluded), [`.audit.skipped`](#auditskipped), [`.audit.total`](#audittotal)

#### `.audit.broken`

**Type:** [link record](#link-fields) array

Resolved link records with status `broken_file` or `broken_fragment`.

Example: `.audit.broken[] | {line, target}` → `{"line": 5, "target": "missing.md#faq"}`

#### `.audit.scanned`

**Type:** integer

Number of distinct readable Markdown documents scanned.

Example: `.audit.scanned` → `1`

#### `.audit.excluded`

**Type:** string array

Topmost paths omitted by ignore rules or exclusions.

Example: `.audit.excluded` → `[]`

#### `.audit.skipped`

**Type:** string array

Unchecked paths with reasons. A nonempty array means the scan was incomplete even if `total` is zero.

Example: `.audit.skipped` → `[]`

#### `.audit.total`

**Type:** integer

Broken occurrences before filtering or paging. Repeated links count separately.

Example: `.audit.total` → `1`

Scans respect `.gitignore` and `--exclude`. MCP returns `meta` across all evaluated scopes and counts each occurrence once if scopes overlap. Check `skipped` even when `total` is zero.

### Edit fields

A bare edit ID selects one review. Pending and undone edits preview application. Committed edits preview undo.

Examples use `EDIT_ID` as `ROOT` unless stated otherwise.

[`.edit_id`](#edit_id), [`.status`](#status), [`.mode`](#mode), [`.warnings`](#warnings), [`.operations`](#operations), [`.stats`](#stats), [`.changes`](#changes), [`.diff`](#diff), [`.trimmed`](#trimmed)

#### `.edit_id`

**Type:** string

Full eight-character lowercase hex identifier.

Example: `.edit_id | length` → `8`

#### `.status`

**Type:** string

One of `pending`, `committed` or `undone`.

Example: `.status` → `pending`

#### `.mode`

**Type:** string

`preview` for a pending or undone edit, `undo_preview` for a committed edit.

Example: `.mode` → `preview`

#### `.warnings`

**Type:** string array

Problems to review before applying. The move can repair the self-link but the Help target is missing.

Example: `.warnings[]` → `Unresolved reference [Help](missing.md#faq) in manual.md`

#### `.operations`

**Type:** string array

Effective forward steps in order, even during undo. See `.changes[].operations` for effects such as link repairs.

Example: `.operations` → `["move: guide.md -> manual.md"]`

#### `.stats`

**Type:** [stats](#file-counts)

File counts for the whole review. Repairing a link inside the moved file does not count it a second time.

Example: `.stats` → `{"modified": 0, "added": 0, "deleted": 0, "moved": 1}`

#### `.changes`

**Type:** [change](#file-change-fields) array

Affected entries in review order. Filter these to inspect part of an edit. Apply and undo always act on the whole edit.

Example: `.changes[] | {action, path, added, removed}` → `{"action": "move", "path": "manual.md", "added": 1, "removed": 1}`

#### `.diff`

**Type:** string

Complete textual diff in the review direction, including the rename and full changed lines. Use CLI `-F patch` without a selector for patch export.

Example: `.diff`

<!-- dprint-ignore -->
```diff title="Result"
diff --git a/guide.md b/manual.md
rename from guide.md
rename to manual.md
--- a/guide.md
+++ b/manual.md
@@ -19,4 +19,4 @@
 [first]: #faq
 [tips]: #tips
 [second]: #faq-1
-[home]: guide.md
+[home]: manual.md
```

**See also:** [`.trimmed`](#trimmed), [`.changes`](#changes)

#### `.trimmed`

**Type:** string

Excerpts for review. Never apply them as a patch.

Example: `.trimmed`

<!-- dprint-ignore -->
```diff title="Result"
--- guide.md
+++ manual.md
@@ -21,2 +21,2 @@
 [second]: #faq-1
-[home]: guide.md
+[home]: manual.md
```

**See also:** [`.diff`](#diff), [`.changes[].trimmed`](#changestrimmed)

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

### File counts

`.stats` counts files in the review direction. Empty directories do not count.

Examples use `EDIT_ID` as `ROOT` unless stated otherwise.

[`.stats.modified`](#statsmodified), [`.stats.added`](#statsadded), [`.stats.deleted`](#statsdeleted), [`.stats.moved`](#statsmoved)

#### `.stats.modified`

**Type:** integer

Existing files changed in place.

Example: `.stats.modified` → `0`

#### `.stats.added`

**Type:** integer

Files created.

Example: `.stats.added` → `0`

#### `.stats.deleted`

**Type:** integer

Files removed.

Example: `.stats.deleted` → `0`

#### `.stats.moved`

**Type:** integer

Files moved.

Example: `.stats.moved` → `1`

### File change fields

Each `.changes[]` entry describes one affected file or empty directory. A path can appear more than once. Here the move rewrites `[home]: guide.md` to `[home]: manual.md`.

Examples use `EDIT_ID` as `ROOT` unless stated otherwise.

[`.changes[].path`](#changespath), [`.changes[].old_path`](#changesold_path), [`.changes[].action`](#changesaction), [`.changes[].derived`](#changesderived), [`.changes[].added`](#changesadded), [`.changes[].removed`](#changesremoved), [`.changes[].operations`](#changesoperations), [`.changes[].before`](#changesbefore), [`.changes[].after`](#changesafter), [`.changes[].diff`](#changesdiff), [`.changes[].trimmed`](#changestrimmed)

#### `.changes[].path`

**Type:** string

Result path, or original path for a deletion. Empty directory paths end in `/`.

Example: `.changes[].path` → `manual.md`

#### `.changes[].old_path`

**Type:** string

Previous path of a moved entry, with a trailing `/` for an empty directory. Omitted otherwise.

Example: `.changes[] | {old_path, path}` → `{"old_path": "guide.md", "path": "manual.md"}`

#### `.changes[].action`

**Type:** string

One of `add`, `modify`, `delete` or `move`.

Example: `.changes[].action` → `move`

#### `.changes[].derived`

**Type:** boolean

True when every change to this file is automatic, such as a link repair.

Example: `.changes[].derived` → `false`

#### `.changes[].added`

**Type:** integer

Lines added before clipping. Zero for binary files and empty directories.

Example: `.changes[].added` → `1`

#### `.changes[].removed`

**Type:** integer

Lines removed before clipping. Zero for binary files and empty directories.

Example: `.changes[].removed` → `1`

#### `.changes[].operations`

**Type:** string array

Ordered effects on this entry in the review direction, including placement shifts, merged keys and link repairs.

Example: `.changes[].operations[]`

```text title="Result"
move: guide.md -> manual.md
repair links (1)
```

#### `.changes[].before`

**Type:** string or null

Text before the change. Null for an absent side, binary file or empty directory.

Example:

```text
.changes[].before | split("\n")[] | select(startswith("[home]:"))
```

```text title="Result"
[home]: guide.md
```

#### `.changes[].after`

**Type:** string or null

Text after the change. Null for a deletion, binary file or empty directory.

Example:

```text
.changes[].after | split("\n")[] | select(startswith("[home]:"))
```

```text title="Result"
[home]: manual.md
```

#### `.changes[].diff`

**Type:** string

Complete textual diff for this entry.

Example: `.changes[].diff | contains("+[home]: manual.md")` → `true`

#### `.changes[].trimmed`

**Type:** string

Bounded excerpt of this entry's diff.

Example: `.changes[].trimmed | contains("+++ manual.md")` → `true`

Select `derived`, `added` and `removed` explicitly when you need more than the [change summary](#reading-the-examples). See [Filter a multi-file edit](/mdrefit/guides/cli-workflows/#filter-a-multi-file-edit) to find automatic repairs, inspect deleted files or rank changes by line count. The single-file rename above has no separate repairs or deletions.
