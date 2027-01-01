---
title: Query Fields
description: Look up jq fields, loading rules, built-in helpers, link and file-change records in the CLI and MCP.
---

Use `-s` in the CLI or `select` in MCP. A [virtual path](/mdrefit/concepts/virtual-paths/) gives you a [node](#node-fields). A bare edit ID gives you an [edit](#edit-fields).

New to jq? Start with [How to read a query](/mdrefit/guides/querying-with-jq/#how-to-read-a-query). For a specific task, jump to [built-in helpers](#built-in-jq-helpers) or [output formats](/mdrefit/reference/output-formats/).

## Common queries

Run `mdrefit query . -s 'EXPR'` from your workspace root. Replace `EXPR` with a filter below. To search just one directory, replace `.` with its path.

<!-- jq:queries -->

Filter the stream with `select(...)` before collecting it. `unique` and `group_by(...)` take arrays. Wrap the stream in `[...]` first, then use `[]` to emit individual results.

- What is directly under this directory? `.children[]`
- Which files are in the subtree? `traverse_fs | files | .path`
- Which documents have frontmatter and what keys do they use? `traverse_fs | documents | select(.frontmatter != null) | {path, keys: (.frontmatter | keys)}`
- Where are the headings? `traverse | sections | {path, level, slug, line}`
- Which sibling headings repeat? `traverse | sections | select(.occurrence != null) | .path`
- Which local targets exist even if a fragment is broken? `[traverse | .resolved_links[]? | select(.status == "ok" or .status == "broken_fragment") | .resolved] | unique[]`
- Which links are broken? `.audit.broken[] | {source, line, target, status}`

<!-- /jq -->

## Reading the examples

<!-- jq:example -->

Use `keys` for field names or `describe` for types. Returning a whole node (`.`, `traverse`, `.children[]`) gives `path` and `kind`. A whole edit gives `edit_id`, `status`, `mode` and `warnings`. A change gives `path`, `action` and, for moves, `old_path`. Project other values explicitly, for example `traverse | sections | {path, title}`. Missing keys read as `null`.

Each example shows one jq result for this input. On other files, `.links[]` can emit many results. Use `[.links[].target]` to collect them in one array. Start with only `guide.md` (UTF-8, LF, final newline) in the workspace.

```text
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

Run `mdrefit query ROOT -s 'EXPR' -F ndjson`. Choose the root separately from the expression.

- For nodes, links and audits, use `guide.md`.
- For helpers, use the path shown with the example. For instance, `mdrefit query . -s 'traverse_fs | files | .name' -F ndjson` starts at the workspace root.
- For edits, file counts and changes, run `mdrefit prepare move guide.md manual.md` and use the returned ID. Leave the move unapplied.

<!-- /jq -->

## Node fields

You can request a field by name or through a variable. For example, `-s '.content'` and `--arg field content -s '.[$field]'` read the same text. Select `.children` for the immediate children or `traverse | .path` for every path in the subtree.

<!-- jq:node -->

A path or `ID/path` selects one directory, file, document, section, frontmatter block or closing reference block.

### `.path`

`string` · all nodes

Escaped address. The workspace root is `""`. Absolute and external reads retain their supplied prefix.

- `.path` → `"guide.md"`

### `.kind`

`string` · all nodes

One of `directory`, `document`, `file` (non-Markdown), `section`, `frontmatter` or `references`.

- `.kind` → `"document"`

### `.name`

`string` · all nodes

Last path component, including heading markers for a section. Empty at the workspace root.

- `.name` → `"guide.md"`

### `.parent`

`string` · all nodes

Actual parent path even for a subtree query. Omitted at the workspace root.

- `.parent` → `""`

### `.depth_fs`

`integer` · all nodes

Filesystem steps from the workspace. An absolute or external root starts at 0. Blocks and headings inherit their file's depth.

- `.depth_fs` → `1`

### `.depth_h`

`integer` · all nodes

Steps inside a document. Physical nodes have 0, top-level sections and blocks have 1. Each subsection adds 1.

- `.depth_h` → `0`
- `[traverse | sections | .depth_h]` → `[1, 2, 1]`

### `.depth`

`integer` · all nodes

Total depth, `depth_fs + depth_h`.

- `.depth` → `1`

### `.children`

`node[]` · all nodes

Direct children in traversal order. Directories list entries. Documents list present frontmatter, top-level sections and closing definitions in source order. Sections list subsections. Leaves return `[]`.

`mdrefit query guide.md -s '[.children[].kind] | join("\n")' -F raw`

```text
frontmatter
section
section
references
```

### `.backlinks`

`link[]` · all nodes

Resolved links from the workspace targeting exactly this node. Use `traverse | .backlinks[]` to include links to descendants. Repeated links count separately.

- `.backlinks[].source` → `"guide.md/@references"`
- `[traverse | .backlinks[] | .target]` → `["guide.md", "#faq", "#tips", "#faq-1"]`

### `.audit`

`audit` · all nodes

Complete outgoing link audit of this node and its subtree, before filtering or paging.

- `.audit.total` → `1`

### `.raw`

`string` · document, file, section, frontmatter, references

Original text and line endings. Whole files retain the BOM. Sections start at the heading. Frontmatter excludes delimiters.

- `.raw | startswith("---\n")` → `true`

### `.stem`

`string` · file, document

Filename without its last extension.

- `.stem` → `"guide"`

### `.suffix`

`string` · file, document

Last extension, including the dot if present.

- `.suffix` → `".md"`

### `.n_bytes`

`integer` · file, document

File size in bytes including the BOM and original line endings. Uses metadata for live files.

- `.n_bytes` → `163`
- `select(.n_bytes < 1000) | .path` → `"guide.md"`

### `.n_chars`

`integer` · file, document

Unicode code points in normalized text. CRLF counts as one character and the BOM counts as zero.

- `.n_chars` → `162`

### `.n_lines`

`integer` · file, document

Logical lines, including a final unterminated line. A trailing break adds no extra line. Empty text has 0.

- `.n_lines` → `22`

### `.bom`

`boolean` · file, document

Whether the file starts with a UTF-8 byte order mark.

- `.bom` → `false`

### `.newline`

`string or null` · file, document

Line endings detected from bytes. Values are `"lf"`, `"crlf"`, `"cr"`, `"mixed"` or `null` for no breaks. Normalized text uses LF for mixed endings.

- `.newline` → `"lf"`
- `.newline == "crlf"` → `false`

### `.final_newline`

`boolean` · file, document

Whether the file ends in a line break. False for an empty file.

- `.final_newline` → `true`

### `.document`

`string` · document, section, frontmatter, references

Path of the owning Markdown file.

- `.document` → `"guide.md"`

### `.line`

`integer` · document, section, frontmatter, references

First line of the node, starting at 1 for the document.

- `.line` → `1`

### `.end_line`

`integer` · section, frontmatter, references, document

Last line of the node including descendants, one-based and inclusive.

- `.end_line` → `22`

### `.body_start`

`integer or null` · section, frontmatter, references, document

First line of direct text. An empty document preamble gives null. Empty sections and blocks omit the field.

- `.body_start` → `4`

### `.body_end`

`integer or null` · section, frontmatter, references, document

Last line of direct text, inclusive. Same empty-body rules as `body_start`.

- `.body_end` → `6`

### `.content`

`string` · document, section, frontmatter, references

Whole document, section with heading and descendants, frontmatter interior or closing definitions. LF, no BOM.

- `.content | contains("# FAQ")` → `true`

### `.body`

`string` · document, section, frontmatter, references

Document preamble after frontmatter, direct section text (including code and lists) before child headings, frontmatter interior or closing definitions. LF, no BOM.

`mdrefit query guide.md -s .body -F raw`

<!-- dprint-ignore -->
```text

[Help](missing.md#faq)

```

### `.links`

`link[]` · frontmatter, document, section, references

Written links owned directly by this node, including images and reference definitions. No target lookup. Empty on frontmatter.

- `.links[].target` → `"missing.md#faq"`
- `[traverse | .links[]? | .target]` → `["missing.md#faq", "#faq", "#tips", "#faq-1", "guide.md"]`

### `.resolved_links`

`link[]` · frontmatter, document, section, references

Direct links with target resolution and status. Classify external URLs without fetching them. Empty on frontmatter.

- `.resolved_links[].status` → `"broken_file"`
- `[traverse | .resolved_links[]? | .status]` → `["broken_file", "ok", "ok", "ok", "ok"]`

### `.frontmatter`

`object or null` · document, frontmatter

Parsed YAML or TOML mapping. Null if the block is missing, malformed or contains a non-mapping value. Other node kinds omit this key.

- `.frontmatter.title` → `"Guide"`
- `.frontmatter` → `{"title": "Guide"}`
- `[traverse | select(has("frontmatter")) | .kind]` → `["document", "frontmatter"]`

### `.heading_style`

`string or null` · document, section

A section reports its own marker style (`atx` or `setext`). A document reports the style of its H1 and H2 headings, `mixed` if both occur or null if neither level occurs. H3-H6 always use ATX.

- `.heading_style` → `"atx"`

`mdrefit query guide.md -s '[traverse | sections | .heading_style] | join("\n")' -F raw`

```text
atx
atx
atx
```

### `.title`

`string` · section

Heading text without markers.

`mdrefit query guide.md -s '[traverse | sections | .title] | join("\n")' -F raw`

```text
FAQ
Tips
FAQ
```

### `.level`

`integer` · section

Heading level, 1-6. An H3 directly under an H1 has level 3 and `depth_h` 2.

- `[traverse | sections | .level]` → `[1, 2, 1]`

### `.occurrence`

`integer` · section

One-based position among sibling headings with the same title and level. Omitted for a unique heading.

- `[traverse | sections | .occurrence]` → `[1, null, 2]`

### `.slug`

`string` · section

Anchor without `#`. Duplicate anchors gain suffixes such as `-1`.

`mdrefit query guide.md -s '[traverse | sections | .slug] | join("\n")' -F raw`

```text
faq
tips
faq-1
```

<!-- /jq -->

### Depth and heading level

To display steps from the selected node, capture its depth before traversal. For example, `mdrefit query 'guide.md/# FAQ[1]' -s '.depth as $start | traverse | {title, steps: (.depth - $start)}'` gives `FAQ` at 0 and `Tips` at 1.

### File size and format

Use `.n_bytes` to filter by size before opening files. The sample has one more byte than character because `é` takes two bytes in UTF-8. Character and line counts decode text without parsing Markdown.

Inspect `.bom`, `.newline` and `.final_newline` directly from bytes. For mixed line endings, `.raw` keeps the original breaks and normalized text uses LF. A rewrite warns before converting the file to LF. Uniform bare CR still prevents normalized reads and text rewrites.

### Choosing text

Before replacing a section, check which text belongs to it. In the sample above, `.body` gives you the first FAQ's answer. Compare it with `.content` to see the heading and the nested Tips section as well.

```sh
mdrefit query 'guide.md/# FAQ[1]' -s '{body, content}'
```

For binary files such as PNG images, select `.path` and `.n_bytes` to avoid reading the contents. Selecting `.raw` or the text counts requires UTF-8 and can cause `DECODE_ERROR`.

## Built-in jq helpers

mdrefit adds these helpers to every `-s` / `select` program. See the [jq manual](https://jqlang.org/manual/) for standard filter syntax and functions such as `select`, `map` and `recurse`. The variable name `__mdrefit` is reserved for the helpers.

<!-- jq:functions -->

### `describe`

(any value → object or string). Nodes, edits and changes return their summary plus `fields`, a map of available names to declared types. Other objects return a type map, arrays return `{type, length}` and scalars return a type name. Links, audits and stats use declared types. A jq object you build uses the actual types of its immediate values. Finite whole numbers report `integer`. Use `keys` for names alone or `type` for jq's native type.

- On `.`, `describe` → `{"path": "", "kind": "directory", "fields": {"audit": "audit", "backlinks": "link[]", "children": "node[]", "depth": "integer", "depth_fs": "integer", "depth_h": "integer", "kind": "string", "name": "string", "path": "string"}}`
- On `.`, `.depth | describe` → `"integer"`
- On `.`, `.children | describe` → `{"type": "array", "length": 1}`
- On `.`, `{name, depth} | describe` → `{"name": "string", "depth": "integer"}`

### `traverse_fs`

(node → nodes). Emit the input and descend through directories in child order. Stop at files and documents without reading their contents. The first line below is blank because the workspace root has an empty path.

`mdrefit query . -s '[traverse_fs | .path] | join("\n")' -F raw`

<!-- dprint-ignore -->
```text

guide.md
```

### `traverse_fs($depth)`

(node → nodes). Limit filesystem traversal to `$depth` steps from the input. Depth zero emits only the input.

- On `.`, `[traverse_fs(1) | .kind]` → `["directory", "document"]`

### `traverse`

(node → nodes). Emit the input and every descendant in child order, including headings and metadata blocks. Use `traverse_fs` to stop at files.

`mdrefit query guide.md -s '[traverse | .kind] | join("\n")' -F raw`

```text
document
frontmatter
section
section
section
references
```

### `traverse($depth)`

(node → nodes). Start at depth zero and stop after `$depth` parent-child steps. Each directory, document or heading adds one step, even across skipped heading levels.

- On `guide.md`, `[traverse(1) | sections | .slug]` → `["faq", "faq-1"]`

### `tree`

(directory, document or section → strings). Print the input and its descendants as an outline, including headings inside documents. Skip metadata blocks. Use `-s tree` for a terminal outline, `[tree]` for an array or `[tree] | join("\n")` for a single string.

`mdrefit query . -s '[tree] | join("\n")' -F raw`

```text
.
└── guide.md
    ├── FAQ
    │   └── Tips
    └── FAQ
```

`mdrefit query . -s 'traverse | sections | select(.slug == "faq") | [tree] | join("\n")' -F raw`

```text
FAQ
└── Tips
```

### `tree($depth)`

(directory, document or section → strings). Limit the outline to `$depth` steps from the selected root. `tree(0)` prints the root alone. `tree(1)` adds its immediate children.

`mdrefit query guide.md -s '[tree(1)] | join("\n")' -F raw`

```text
guide.md
├── FAQ
└── FAQ
```

### `files`

(node → node). Keep `file` and `document` nodes. Use `traverse_fs | files` to list files without reading their contents.

- On `.`, `.children[] | files | .name` → `"guide.md"`
- On `.`, `traverse_fs | files | .path` → `"guide.md"`

### `documents`

(node → document). Keep Markdown documents. Only the `.md` extension counts, case-insensitively. Other files have `.kind == "file"`. Use `traverse_fs | documents` to filter documents before reading headings.

- On `.`, `traverse_fs | documents | .stem` → `"guide"`

### `sections`

(node → section). Keep heading sections. `traverse | sections` includes the input if it is a section.

`mdrefit query guide.md -s '[traverse | sections | .path] | join("\n")' -F raw`

```text
guide.md/# FAQ[1]
guide.md/# FAQ[1]/## Tips
guide.md/# FAQ[2]
```

### `frontmatter`

(node → object). Emit the parsed mapping for each document with valid mapping frontmatter. Skip other inputs, including frontmatter block nodes.

- On `guide.md`, `frontmatter | .title` → `"Guide"`

### `broken`

(resolved link → resolved link). Keep links with status `broken_file` or `broken_fragment`.

- On `guide.md`, `.resolved_links[] | broken | .target` → `"missing.md#faq"`

### `md_link`

(section, document or file → string). Link to the input. Queries use local fragments for sections and workspace-relative file paths. Generated edits use the receiving document as origin.

- On `guide.md/# FAQ[1]`, `md_link` → `"[FAQ](#faq)"`

### `md_link_from($origin)`

(section, document or file → string). Override the origin with a document, a directory ending in `/`, `"."` for workspace-relative paths or `"/"` for site-root paths.

- On `guide.md/# FAQ[1]`, `md_link_from("guide.md")` → `"[FAQ](#faq)"`
- On `guide.md/# FAQ[1]`, `md_link_from("docs/index.md")` → `"[FAQ](../guide.md#faq)"`
- On `guide.md/# FAQ[1]`, `md_link_from("docs/")` → `"[FAQ](../guide.md#faq)"`
- On `guide.md/# FAQ[1]`, `md_link_from(".")` → `"[FAQ](guide.md#faq)"`
- On `guide.md/# FAQ[1]`, `md_link_from("/")` → `"[FAQ](/guide.md#faq)"`

### `toc`

(directory, document or section → strings). List all headings below the input as linked Markdown bullets. On a section, start with its children.

`mdrefit query guide.md -s '[toc] | join("\n")' -F raw`

```text
- [FAQ](#faq)
  - [Tips](#tips)
- [FAQ](#faq-1)
```

### `toc($depth)`

(directory, document or section → strings). List headings within `$depth` steps of the input. A document's top headings are one step from the document and two from its directory.

`mdrefit query guide.md -s '[toc(1)] | join("\n")' -F raw`

```text
- [FAQ](#faq)
- [FAQ](#faq-1)
```

### `toc($from_depth; $to_depth)`

(directory, document or section → strings). Include headings at relative depths `$from_depth` through `$to_depth`, inclusive. Each listed ancestor adds two spaces of indentation.

- On `guide.md`, `[toc(2; 3)] | join("\n")` → `"- [Tips](#tips)"`

<!-- /jq -->

On a section, `toc` lists its direct subsections flush left and indents their children. On a directory, it lists headings from each document in traversal order.

Both link helpers escape labels, collapse multiline titles and URI-encode path segments. A same-document section uses just its fragment. Empty slugs omit the `#`.

Give `md_link_from` a workspace-relative origin such as `"docs/index.md"` or `"docs/"`. Avoid `..` segments, drive paths, URLs and absolute paths other than `"/"`. Relative links cannot cross drives. Site-root links require a target inside the workspace.

An absolute input inside the workspace sees the same staged content and backlinks as the relative path. The node keeps the supplied address in `.path` and `.document`.

## Closing reference definitions

Use `mdrefit query guide.md/@references -F raw` to read the final block of link definitions in the sample document. Editing the last section leaves that block intact. If you remove a chapter and expose earlier definitions at the end, they become part of this block. Inserting definitions skips equivalent labels and rejects conflicting targets.

## Audit fields

<!-- jq:audit -->

`.audit` checks outgoing links in the entire selected subtree, even if you filter or page the results.

### `.audit.broken`

`link[]`

Resolved link records with status `broken_file` or `broken_fragment`.

- `.audit.broken[].line` → `5`
- `.audit.broken[] | {line, target}` → `{"line": 5, "target": "missing.md#faq"}`

### `.audit.scanned`

`integer`

Number of distinct readable Markdown documents scanned.

- `.audit.scanned` → `1`

### `.audit.excluded`

`string[]`

Topmost paths omitted by ignore rules or exclusions.

- `.audit.excluded` → `[]`

### `.audit.skipped`

`string[]`

Unchecked paths with reasons. A nonempty array means the scan was incomplete even if `total` is zero.

- `.audit.skipped` → `[]`

### `.audit.total`

`integer`

Broken occurrences before filtering or paging. Repeated links count separately.

- `.audit.total` → `1`

<!-- /jq -->

Scans respect `.gitignore` and `--exclude`. MCP returns `meta` across all evaluated scopes and counts each occurrence once if scopes overlap. Check `skipped` even when `total` is zero.

## Edit fields

<!-- jq:edit -->

A bare edit ID selects one review. Pending and undone edits preview application. Committed edits preview undo. The examples use the pending move from `guide.md` to `manual.md`.

### `.edit_id`

`string`

Full eight-character lowercase hex identifier.

- `.edit_id | length` → `8`

### `.status`

`string`

One of `pending`, `committed` or `undone`.

- `.status` → `"pending"`

### `.mode`

`string`

`preview` for a pending or undone edit, `undo_preview` for a committed edit.

- `.mode` → `"preview"`

### `.warnings`

`string[]`

Problems to review before applying. The move can repair the self-link but the Help target is missing.

- `.warnings` → `["Unresolved reference [Help](missing.md#faq) in manual.md"]`
- `.warnings | length` → `1`
- `[.warnings[] | select(contains("missing.md"))]` → `["Unresolved reference [Help](missing.md#faq) in manual.md"]`

### `.operations`

`string[]`

Effective forward steps in order, even during undo. See `.changes[].operations` for effects such as link repairs.

- `.operations` → `["move: guide.md -> manual.md"]`
- `.operations | length` → `1`

### `.stats`

`stats`

File counts for the whole review. Repairing a link inside the moved file does not count it a second time.

- `.stats` → `{"modified": 0, "added": 0, "deleted": 0, "moved": 1}`
- `.stats | .added + .modified + .deleted + .moved` → `1`

### `.changes`

`change[]`

Affected entries in review order. Filter these to inspect part of an edit. Apply and undo always act on the whole edit.

- `.changes[].action` → `"move"`
- `.changes[] | {action, path, added, removed}` → `{"action": "move", "path": "manual.md", "added": 1, "removed": 1}`
- `[.changes[] | select(.derived) | .path]` → `[]`

### `.diff`

`string`

Complete textual diff in the review direction, including the rename and full changed lines. Use CLI `-F patch` without a selector for patch export.

`mdrefit query EDIT_ID -s .diff -F raw`

<!-- dprint-ignore -->
```diff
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

- `.diff | contains("rename from guide.md")` → `true`

### `.trimmed`

`string`

Excerpts for review. Never apply them as a patch.

`mdrefit query EDIT_ID -s .trimmed -F raw`

<!-- dprint-ignore -->
```diff
--- guide.md
+++ manual.md
@@ -21,2 +21,2 @@
 [second]: #faq-1
-[home]: guide.md
+[home]: manual.md
```

- `.trimmed | contains("rename from guide.md")` → `false`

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

<!-- /jq -->

When preparation creates an edit, CLI JSON and MCP envelopes include `diff_stats` (such as `"+16 -16"`) and `replacements`. See [output formats](/mdrefit/reference/output-formats/). Apply and undo include `replacements` but omit `diff_stats`. Neither field is part of the jq edit record.

In `.operations`, a copy shows both paths, as in `copy: docs/guide.md -> docs/manual.md`. Generated copies and inserts share the label `generate: docs -> docs/index.md`. Generated updates name the target and source, as in `update: docs/index.md/# Index/## Paths through the collection (from docs)`.

## File counts

<!-- jq:stats -->

`.stats` counts files in the review direction. Empty directories do not count.

### `.stats.modified`

`integer`

Existing files changed in place.

- `.stats.modified` → `0`

### `.stats.added`

`integer`

Files created.

- `.stats.added` → `0`

### `.stats.deleted`

`integer`

Files removed.

- `.stats.deleted` → `0`

### `.stats.moved`

`integer`

Files moved.

- `.stats.moved` → `1`

<!-- /jq -->

## File change fields

<!-- jq:change -->

Each `.changes[]` entry describes one affected file or empty directory. A path can appear more than once. Here the move rewrites `[home]: guide.md` to `[home]: manual.md`.

### `.changes[].path`

`string`

Result path, or original path for a deletion. Empty directory paths end in `/`.

- `.changes[].path` → `"manual.md"`

### `.changes[].old_path`

`string`

Previous path of a moved entry, with a trailing `/` for an empty directory. Omitted otherwise.

- `.changes[].old_path` → `"guide.md"`
- `.changes[] | {old_path, path}` → `{"old_path": "guide.md", "path": "manual.md"}`

### `.changes[].action`

`string`

One of `add`, `modify`, `delete` or `move`.

- `.changes[].action` → `"move"`

### `.changes[].derived`

`boolean`

True when every change to this file is automatic, such as a link repair.

- `.changes[].derived` → `false`

### `.changes[].added`

`integer`

Lines added before clipping. Zero for binary files and empty directories.

- `.changes[].added` → `1`

### `.changes[].removed`

`integer`

Lines removed before clipping. Zero for binary files and empty directories.

- `.changes[].removed` → `1`

### `.changes[].operations`

`string[]`

Ordered effects on this entry in the review direction, including placement shifts, merged keys and link repairs.

`mdrefit query EDIT_ID -s '.changes[].operations | join("\n")' -F raw`

```text
move: guide.md -> manual.md
repair links (1)
```

- `.changes[].operations[] | select(startswith("repair"))` → `"repair links (1)"`

### `.changes[].before`

`string or null`

Text before the change. Null for an absent side, binary file or empty directory.

- `.changes[].before | contains("[home]: guide.md")` → `true`
- `.changes[].before | split("\n")[] | select(startswith("[home]:"))` → `"[home]: guide.md"`

### `.changes[].after`

`string or null`

Text after the change. Null for a deletion, binary file or empty directory.

- `.changes[].after | contains("[home]: guide.md")` → `false`
- `.changes[].after | split("\n")[] | select(startswith("[home]:"))` → `"[home]: manual.md"`

### `.changes[].diff`

`string`

Complete textual diff for this entry.

- `.changes[].diff | contains("+[home]: manual.md")` → `true`

### `.changes[].trimmed`

`string`

Bounded excerpt of this entry's diff.

- `.changes[].trimmed | contains("+++ manual.md")` → `true`

<!-- /jq -->

The default summary includes `path`, `old_path` for moves, `action`, `derived`, `added` and `removed`. See [Filter a multi-file edit](/mdrefit/guides/cli-workflows/#filter-a-multi-file-edit) to find automatic repairs, inspect deleted files or rank changes by line count. The single-file rename above has no separate repairs or deletions.

## Link fields

Use `traverse | .links[]?` for outgoing links in a subtree or `traverse | .resolved_links[]?` to include destination status. Links under an untitled heading belong to the nearest section you can address, or to the document. Use `traverse | .backlinks[]` for incoming links to the subtree. [Compare the two directions on Project Atlas](/mdrefit/guides/querying-with-jq/#find-images-and-incoming-links).

<!-- jq:link -->

`.source` is the owning node, `.document` its file and `.target` the destination as written. For existing local targets keep `.status` values `ok` and `broken_fragment`. Both retain the workspace path in `.resolved`, without the fragment. `broken_file` and `external` have null paths. `skipped` means unverified. For workspace files, `.source` and `.document` use workspace-relative paths even for absolute queries.

### `.resolved_links[].source`

`string`

Address of the owning document, section or closing `@references` block.

- `.resolved_links[].source` → `"guide.md"`

### `.resolved_links[].document`

`string`

Containing Markdown file.

- `.resolved_links[].document` → `"guide.md"`

### `.resolved_links[].label`

`string`

Link text or reference label.

- `.resolved_links[].label` → `"Help"`

### `.resolved_links[].target`

`string`

Destination as written in Markdown.

- `.resolved_links[].target` → `"missing.md#faq"`

### `.resolved_links[].fragment`

`string or null`

Anchor without `#`, or `null` if absent.

- `.resolved_links[].fragment` → `"faq"`

### `.resolved_links[].kind`

`string`

One of `link`, `image` or `definition`.

- `.resolved_links[].kind` → `"link"`

### `.resolved_links[].line`

`integer`

One-based line number in the original document.

- `.resolved_links[].line` → `5`

### `.resolved_links[].resolved`

`string or null`

Workspace path. Null for external URLs and missing files. Skipped targets and missing fragments retain the file path.

- `.resolved_links[].resolved` → `null`

### `.resolved_links[].status`

`string`

One of `ok`, `broken_file`, `broken_fragment`, `external` or `skipped`. A skipped target could not be checked.

- `.resolved_links[].status` → `"broken_file"`
- `.resolved_links[] | select(.status == "broken_file") | .target` → `"missing.md#faq"`

<!-- /jq -->
