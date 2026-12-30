---
title: Query Fields
description: Look up jq fields, built-in helpers, link and file-change records, and output formats in the CLI and MCP.
---

Use `-s` in the CLI or `select` in MCP. A [virtual path](/mdrefit/concepts/virtual-paths/) gives you a [node](#node-fields). A bare edit ID gives you an [edit](#edit-fields).

New to jq? Start with [How to read a query](/mdrefit/guides/querying-with-jq/#how-to-read-a-query). For a specific task, jump to [built-in helpers](#built-in-jq-helpers) or [output formats](#output-formats).

<!-- jq:example -->

Fields marked **E** are ready when the record is built. **L** means computed on first access. For example, `.audit` is lazy. Once the audit finishes, its counts are ready.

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
- For helpers, use the path shown with the example. For instance, `mdrefit query . -s 'walk_fs | files | .name' -F ndjson` starts at the workspace root.
- For edits, file counts and changes, run `mdrefit prepare move guide.md manual.md` and use the returned ID. Leave the move unapplied.

<!-- /jq -->

## Node fields

Omitted fields read as `null` in jq. Select only what you need. For example, `-s '.content'` and `--arg field content -s '.[$field]'` read the same text. For a path list, select `.path` directly. Returning `.` can load an entire subtree.

<!-- jq:node -->

A path or `ID/path` selects one directory, file, document, section, frontmatter block or closing reference block.

### `.path`

`string` · E · all nodes

Escaped address. The workspace root is `""`. Absolute and external reads retain their supplied prefix.

- `.path` → `"guide.md"`

### `.kind`

`string` · E · all nodes

One of `directory`, `document`, `file` (non-Markdown), `section`, `frontmatter` or `references`.

- `.kind` → `"document"`

### `.name`

`string` · E · all nodes

Last path component, including heading markers for a section. Empty at the workspace root.

- `.name` → `"guide.md"`

### `.parent`

`string` · E · all nodes

Actual parent path even for a subtree query. Omitted at the workspace root.

- `.parent` → `""`

### `.depth_fs`

`integer` · E · all nodes

Filesystem steps from the workspace. An absolute or external root starts at 0. Blocks and headings inherit their file's depth.

- `.depth_fs` → `1`

### `.depth_h`

`integer` · E · all nodes

Steps inside a document. Physical nodes have 0, top-level sections and blocks have 1. Each subsection adds 1.

- `.depth_h` → `0`
- `[walk | sections | .depth_h]` → `[1, 2, 1]`

### `.depth`

`integer` · E · all nodes

Total depth, `depth_fs + depth_h`.

- `.depth` → `1`

### `.children`

`node[]` · L · all nodes

Direct children in traversal order. Directories list entries. Documents list present frontmatter, top-level sections and closing definitions in source order. Sections list subsections. Leaves return `[]`.

`mdrefit query guide.md -s '[.children[].kind] | join("\n")' -F raw`

```text
frontmatter
section
section
references
```

### `.backlinks`

`link[]` · L · all nodes

Resolved links from the workspace targeting exactly this node. Traverse children to include their incoming links.

- `.backlinks[].source` → `"guide.md/@references"`

### `.audit`

`audit` · L · all nodes

Complete outgoing link audit of this node and its subtree, before filtering or paging.

- `.audit.total` → `1`

### `.raw`

`string` · L · document, file, section, frontmatter, references

Original text and line endings. Whole files retain the BOM. Sections start at the heading. Frontmatter excludes delimiters.

- `.raw | startswith("---\n")` → `true`

### `.stem`

`string` · E · file, document

Filename without its last extension.

- `.stem` → `"guide"`

### `.suffix`

`string` · E · file, document

Last extension, including the dot if present.

- `.suffix` → `".md"`

### `.n_bytes`

`integer` · E · file, document

File size in bytes including the BOM and original line endings. Uses metadata for live files.

- `.n_bytes` → `163`
- `select(.n_bytes < 1000) | .path` → `"guide.md"`

### `.n_chars`

`integer` · L · file, document

Unicode code points in normalized text. CRLF counts as one character and the BOM counts as zero.

- `.n_chars` → `162`

### `.n_lines`

`integer` · L · file, document

Logical lines, including a final unterminated line. A trailing break adds no extra line. Empty text has 0.

- `.n_lines` → `22`

### `.bom`

`boolean` · L · file, document

Whether the file starts with a UTF-8 byte order mark.

- `.bom` → `false`

### `.newline`

`string or null` · L · file, document

Line endings detected from bytes. Values are `"lf"`, `"crlf"`, `"cr"`, `"mixed"` or `null` for no breaks.

- `.newline` → `"lf"`
- `.newline == "crlf"` → `false`

### `.final_newline`

`boolean` · L · file, document

Whether the file ends in a line break. False for an empty file.

- `.final_newline` → `true`

### `.document`

`string` · E · document, section, frontmatter, references

Path of the owning Markdown file.

- `.document` → `"guide.md"`

### `.line`

`integer` · E · document, section, frontmatter, references

First line of the node, starting at 1 for the document.

- `.line` → `1`

### `.end_line`

`integer` · E · section, frontmatter, references / L · document

Last line of the node including descendants, one-based and inclusive.

- `.end_line` → `22`

### `.body_start`

`integer or null` · E · section, frontmatter, references / L · document

First line of direct text. An empty document preamble gives null. Empty sections and blocks omit the field.

- `.body_start` → `4`

### `.body_end`

`integer or null` · E · section, frontmatter, references / L · document

Last line of direct text, inclusive. Same empty-body rules as `body_start`.

- `.body_end` → `6`

### `.content`

`string` · L · document, section, frontmatter, references

Whole document, section with heading and descendants, frontmatter interior or closing definitions. LF, no BOM.

- `.content | contains("# FAQ")` → `true`

### `.body`

`string` · L · document, section, frontmatter, references

Document preamble after frontmatter, direct section text (including code and lists) before child headings, frontmatter interior or closing definitions. LF, no BOM.

`mdrefit query guide.md -s .body -F raw`

<!-- dprint-ignore -->
```text

[Help](missing.md#faq)

```

### `.links`

`link[]` · E · frontmatter / L · document, section, references

Written links owned directly by this node. No target lookup. Empty on frontmatter.

- `.links[].target` → `"missing.md#faq"`

### `.resolved_links`

`link[]` · E · frontmatter / L · document, section, references

Direct links with target resolution and status. Empty on frontmatter.

- `.resolved_links[].status` → `"broken_file"`

### `.frontmatter`

`object or null` · L · document, frontmatter

Parsed YAML or TOML mapping. Null if the block is missing, malformed or contains a non-mapping value. Other node kinds omit this key.

- `.frontmatter.title` → `"Guide"`
- `.frontmatter` → `{"title": "Guide"}`
- `[walk | select(has("frontmatter")) | .kind]` → `["document", "frontmatter"]`

### `.heading_style`

`string or null` · L · document, section

A section reports its own marker style (`atx` or `setext`). A document reports the style of its H1 and H2 headings, `mixed` if both occur or null if neither level occurs. H3-H6 always use ATX.

- `.heading_style` → `"atx"`

`mdrefit query guide.md -s '[walk | sections | .heading_style] | join("\n")' -F raw`

```text
atx
atx
atx
```

### `.title`

`string` · E · section

Heading text without markers.

`mdrefit query guide.md -s '[walk | sections | .title] | join("\n")' -F raw`

```text
FAQ
Tips
FAQ
```

### `.level`

`integer` · E · section

Heading level, 1-6. An H3 directly under an H1 has level 3 and `depth_h` 2.

- `[walk | sections | .level]` → `[1, 2, 1]`

### `.occurrence`

`integer` · E · section

One-based position among sibling headings with the same title and level. Omitted for a unique heading.

- `[walk | sections | .occurrence]` → `[1, null, 2]`

### `.slug`

`string` · L · section

Anchor without `#`. Duplicate anchors gain suffixes such as `-1`.

`mdrefit query guide.md -s '[walk | sections | .slug] | join("\n")' -F raw`

```text
faq
tips
faq-1
```

<!-- /jq -->

### Depth and heading level

To count steps from the selected node, capture its depth before walking. For example, `mdrefit query 'guide.md/# FAQ[1]' -s '.depth as $start | walk | {title, steps: (.depth - $start)}'` gives `FAQ` at 0 and `Tips` at 1.

### File size and format

Use `.n_bytes` to filter by size before opening files. The sample has one more byte than character because `é` takes two bytes in UTF-8. Character and line counts decode text without parsing Markdown.

Inspect `.bom`, `.newline` and `.final_newline` directly from bytes. You can detect mixed line endings and bare CR even though normalized reads and text rewrites reject both.

### Choosing text

Before replacing a section, check which text belongs to it. In the sample above, `.body` gives you the first FAQ's answer. Compare it with `.content` to see the heading and the nested Tips section as well.

```sh
mdrefit query 'guide.md/# FAQ[1]' -s '{body, content}'
```

For binary files such as PNG images, select `.path` and `.n_bytes` to avoid reading the contents. Selecting `.raw` or the text counts requires UTF-8 and can cause `DECODE_ERROR`, including when you return a whole directory with `.`.

## Built-in jq helpers

mdrefit adds these helpers to every `-s` / `select` program. See the [jq manual](https://jqlang.org/manual/) for standard filter syntax and functions such as `select`, `map` and `recurse`. The variable name `__mdrefit` is reserved for the helpers.

<!-- jq:functions -->

### `walk_fs`

(node → nodes). Emit the input and descend through directories in child order. Stop at files and documents. The first line below is blank because the workspace root has an empty path.

`mdrefit query . -s '[walk_fs | .path] | join("\n")' -F raw`

<!-- dprint-ignore -->
```text

guide.md
```

### `walk`

(node → nodes). Emit the input and every descendant in child order, including headings and metadata blocks. Use `walk_fs` to stop at files. With an argument, `walk(f)` is the standard jq transformation.

`mdrefit query guide.md -s '[walk | .kind] | join("\n")' -F raw`

```text
document
frontmatter
section
section
section
references
```

### `tree`

(directory, document or section → strings). Emit one string per line, starting with the root. Directories stop at files. Documents and sections show heading titles on a single line and skip metadata blocks. Select nodes before `tree`. Use `-s tree -F plain` to print the lines directly, `[tree]` for an array or `join` for a single string.

`mdrefit query guide.md -s '[tree] | join("\n")' -F raw`

```text
guide.md
├── FAQ
│   └── Tips
└── FAQ
```

`mdrefit query guide.md -s 'walk | sections | select(.slug == "faq") | [tree] | join("\n")' -F raw`

```text
FAQ
└── Tips
```

### `files`

(node → node). Keep `file` and `document` nodes.

- On `.`, `walk_fs | files | .name` → `"guide.md"`

### `documents`

(node → document). Keep Markdown documents.

- On `.`, `walk_fs | documents | .stem` → `"guide"`

### `sections`

(node → section). Keep heading sections.

`mdrefit query guide.md -s '[walk | sections | .path] | join("\n")' -F raw`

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

(section → string). Format one section as a Markdown bullet. Use `walk` to visit its descendants. Shorthand for `toc(6)`.

`mdrefit query guide.md -s '[walk | toc] | join("\n")' -F raw`

```text
- [FAQ](#faq)
  - [Tips](#tips)
- [FAQ](#faq-1)
```

### `toc($level)`

(section → string). Emit a bullet for the input section if its heading level is at most `$level`. Direct children of the query root start flush left. Each further step adds two spaces.

`mdrefit query guide.md -s '[walk | toc(1)] | join("\n")' -F raw`

```text
- [FAQ](#faq)
- [FAQ](#faq-1)
```

<!-- /jq -->

For a section's contents list, use `.children[] | walk | toc`. Its direct subsections start flush left. Both link helpers escape labels, collapse multiline titles and URI-encode path segments. A same-document section uses just its fragment. Empty slugs omit the `#`.

Give `md_link_from` a workspace-relative origin such as `"docs/index.md"` or `"docs/"`. Avoid `..` segments, drive paths, URLs and absolute paths other than `"/"`. Relative links cannot cross drives. Site-root links require a target inside the workspace.

An absolute input inside the workspace sees the same staged content and backlinks as the relative path. The node keeps the supplied address in `.path` and `.document`.

## Closing reference definitions

Use `mdrefit query guide.md/@references` to read the final block of link definitions in the sample document. Editing the last section leaves that block intact. If you remove a chapter and expose earlier definitions at the end, they become part of this block. Inserting definitions skips equivalent labels and rejects conflicting targets.

## Audit fields

<!-- jq:audit -->

`.audit` checks outgoing links in the entire selected subtree, even if you filter or page the results.

### `.audit.broken`

`link[]` · E

Resolved link records with status `broken_file` or `broken_fragment`.

- `.audit.broken[].line` → `5`
- `.audit.broken[] | {line, target}` → `{"line": 5, "target": "missing.md#faq"}`

### `.audit.scanned`

`integer` · E

Number of distinct readable Markdown documents scanned.

- `.audit.scanned` → `1`

### `.audit.excluded`

`string[]` · E

Topmost paths omitted by ignore rules or exclusions.

- `.audit.excluded` → `[]`

### `.audit.skipped`

`string[]` · E

Unchecked paths with reasons. A nonempty array means the scan was incomplete even if `total` is zero.

- `.audit.skipped` → `[]`

### `.audit.total`

`integer` · E

Broken occurrences before filtering or paging. Repeated links count separately.

- `.audit.total` → `1`

<!-- /jq -->

Scans respect `.gitignore` and `--exclude`. MCP returns `meta` across all evaluated scopes and counts each occurrence once if scopes overlap. Check `skipped` even when `total` is zero.

## Edit fields

<!-- jq:edit -->

A bare edit ID selects one review. Pending and undone edits preview application. Committed edits preview undo. The examples use the pending move from `guide.md` to `manual.md`.

### `.edit_id`

`string` · E

Full eight-character lowercase hex identifier.

- `.edit_id | length` → `8`

### `.status`

`string` · E

One of `pending`, `committed` or `undone`.

- `.status` → `"pending"`

### `.mode`

`string` · E

`preview` for a pending or undone edit, `undo_preview` for a committed edit.

- `.mode` → `"preview"`

### `.warnings`

`string[]` · E

Problems to review before applying. The move can repair the self-link but the Help target is missing.

- `.warnings` → `["Unresolved reference [Help](missing.md#faq) in manual.md"]`
- `.warnings | length` → `1`
- `[.warnings[] | select(contains("missing.md"))]` → `["Unresolved reference [Help](missing.md#faq) in manual.md"]`

### `.operations`

`string[]` · L

Effective forward steps in order, even during undo. See `.changes[].operations` for effects such as link repairs.

- `.operations` → `["move: guide.md -> manual.md"]`
- `.operations | length` → `1`

### `.stats`

`stats` · L

File counts for the whole review. Repairing a link inside the moved file does not count it a second time.

- `.stats` → `{"modified": 0, "added": 0, "deleted": 0, "moved": 1}`
- `.stats | .added + .modified + .deleted + .moved` → `1`

### `.changes`

`change[]` · L

Affected entries in review order. Filter these to inspect part of an edit. Apply and undo always act on the whole edit.

- `.changes[].action` → `"move"`
- `.changes[] | {action, path, added, removed}` → `{"action": "move", "path": "manual.md", "added": 1, "removed": 1}`
- `[.changes[] | select(.derived) | .path]` → `[]`

### `.diff`

`string` · L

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

`string` · L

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

A pure rename shows only `rename from` and `rename to` in `.trimmed`. For a complete text patch use `.diff` or `-F patch`. A response limit can reject an oversized item. It never shortens a patch.

<!-- /jq -->

When preparation creates an edit, CLI JSON and MCP envelopes include `diff_stats` (such as `"+16 -16"`) and `replacements`. See [output formats](#output-formats). Apply and undo include `replacements` but omit `diff_stats`. Neither field is part of the jq edit record.

In `.operations`, a copy shows both paths, as in `copy: docs/guide.md -> docs/manual.md`. Generated copies and inserts share the label `generate: docs -> docs/index.md`. Generated updates name the target and source, as in `update: docs/index.md/# Index/## Paths through the collection (from docs)`.

## File counts

<!-- jq:stats -->

`.stats` counts files in the review direction. Empty directories do not count.

### `.stats.modified`

`integer` · E

Existing files changed in place.

- `.stats.modified` → `0`

### `.stats.added`

`integer` · E

Files created.

- `.stats.added` → `0`

### `.stats.deleted`

`integer` · E

Files removed.

- `.stats.deleted` → `0`

### `.stats.moved`

`integer` · E

Files moved.

- `.stats.moved` → `1`

<!-- /jq -->

## File change fields

<!-- jq:change -->

Each `.changes[]` entry describes one affected file or empty directory. A path can appear more than once. Here the move rewrites `[home]: guide.md` to `[home]: manual.md`.

### `.changes[].path`

`string` · E

Result path, or original path for a deletion. Empty directory paths end in `/`.

- `.changes[].path` → `"manual.md"`

### `.changes[].old_path`

`string` · E

Previous path of a moved entry, with a trailing `/` for an empty directory. Omitted otherwise.

- `.changes[].old_path` → `"guide.md"`
- `.changes[] | {old_path, path}` → `{"old_path": "guide.md", "path": "manual.md"}`

### `.changes[].action`

`string` · E

One of `add`, `modify`, `delete` or `move`.

- `.changes[].action` → `"move"`

### `.changes[].derived`

`boolean` · L

True when every change to this file is automatic, such as a link repair.

- `.changes[].derived` → `false`

### `.changes[].added`

`integer` · L

Lines added before clipping. Zero for binary files and empty directories.

- `.changes[].added` → `1`

### `.changes[].removed`

`integer` · L

Lines removed before clipping. Zero for binary files and empty directories.

- `.changes[].removed` → `1`

### `.changes[].operations`

`string[]` · L

Ordered effects on this entry in the review direction, including placement shifts, merged keys and link repairs.

`mdrefit query EDIT_ID -s '.changes[].operations | join("\n")' -F raw`

```text
move: guide.md -> manual.md
repair links (1)
```

- `.changes[].operations[] | select(startswith("repair"))` → `"repair links (1)"`

### `.changes[].before`

`string or null` · L

Text before the change. Null for an absent side, binary file or empty directory.

- `.changes[].before | contains("[home]: guide.md")` → `true`
- `.changes[].before | split("\n")[] | select(startswith("[home]:"))` → `"[home]: guide.md"`

### `.changes[].after`

`string or null` · L

Text after the change. Null for a deletion, binary file or empty directory.

- `.changes[].after | contains("[home]: guide.md")` → `false`
- `.changes[].after | split("\n")[] | select(startswith("[home]:"))` → `"[home]: manual.md"`

### `.changes[].diff`

`string` · L

Complete textual diff for this entry.

- `.changes[].diff | contains("+[home]: manual.md")` → `true`

### `.changes[].trimmed`

`string` · L

Bounded excerpt of this entry's diff.

- `.changes[].trimmed | contains("+++ manual.md")` → `true`

<!-- /jq -->

The default summary includes `path`, `old_path` for moves, `action`, `derived`, `added` and `removed`. See [Filter a multi-file edit](/mdrefit/guides/cli-workflows/#filter-a-multi-file-edit) to find automatic repairs, inspect deleted files or rank changes by line count. The single-file rename above has no separate repairs or deletions.

## Link fields

Use `walk | .links[]?` to gather outgoing links across a subtree. Links under an untitled heading belong to the nearest section you can address, or to the document. For incoming links across the subtree, use `walk | .backlinks[]?`. [Compare the two directions on Project Atlas](/mdrefit/guides/querying-with-jq/#find-images-and-incoming-links).

<!-- jq:link -->

One occurrence in `.links[]`. Entries in `.resolved_links[]`, `.backlinks[]` and `.audit.broken[]` also include `resolved` and `status`. For workspace files, `source` and `document` use workspace-relative paths even for absolute queries.

### `.resolved_links[].source`

`string` · E

Address of the owning document, section or closing `@references` block.

- `.resolved_links[].source` → `"guide.md"`

### `.resolved_links[].document`

`string` · E

Containing Markdown file.

- `.resolved_links[].document` → `"guide.md"`

### `.resolved_links[].label`

`string` · E

Link text or reference label.

- `.resolved_links[].label` → `"Help"`

### `.resolved_links[].target`

`string` · E

Destination as written in Markdown.

- `.resolved_links[].target` → `"missing.md#faq"`

### `.resolved_links[].fragment`

`string or null` · E

Anchor without `#`, or `null` if absent.

- `.resolved_links[].fragment` → `"faq"`

### `.resolved_links[].kind`

`string` · E

One of `link`, `image` or `definition`.

- `.resolved_links[].kind` → `"link"`

### `.resolved_links[].line`

`integer` · E

One-based line number in the original document.

- `.resolved_links[].line` → `5`

### `.resolved_links[].resolved`

`string or null` · E

Workspace path. Null for external URLs and missing files. Skipped targets and missing fragments retain the file path.

- `.resolved_links[].resolved` → `null`

### `.resolved_links[].status`

`string` · E

One of `ok`, `broken_file`, `broken_fragment`, `external` or `skipped`. A skipped target could not be checked.

- `.resolved_links[].status` → `"broken_file"`
- `.resolved_links[] | select(.status == "broken_file") | .target` → `"missing.md#faq"`

<!-- /jq -->

## Output formats

Choose CLI serialization with `-F` or `--format`.

| Format | Result |
| - | - |
| `text` | Unselected reads, directory listings (trailing `/` on directories) and human reviews. For an explicit selection (`-s` or `--result`), use `table` for flat records or another data format. |
| `plain` | Strings only, with LF appended after every value, including the last. |
| `raw` | Exactly one string, with no added newline or other transformation. Zero or multiple results fail. |
| `table` | Flat selected objects formatted in columns. |
| `json` | One JSON document: an array for live queries, or the review/no-op envelope object for saved edits and no-ops. |
| `ndjson` | Stream one JSON value per line. |
| `patch` | Complete [applicable patch](/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches) for an unfiltered edit or preparation. |

When `-F` is omitted, mdrefit chooses a default based on the request and whether stdout is a terminal.

| Context | Terminal (TTY) | Pipe / redirected |
| - | - | - |
| Bare file, section, frontmatter or references | `raw` | `raw` |
| Bare directory | `text` | `ndjson` |
| Bare edit (`query EDIT_ID` or `prepare`) | `text` | `text` |
| Explicit selection (`-s` / `--result`) | `json` | `ndjson` |

With `-F json`, the stdout shape depends on the command.

| Command | JSON on stdout |
| - | - |
| `query PATH` | Array of records or selected values. |
| `query EDIT_ID` or `query EDIT_ID/PATH` | Object with `edit_id`, `mode`, `items`, `truncated`, `next_skip`, `meta` and `warnings`. |
| `prepare` with changes | Same review fields plus whole-edit `stats`, `diff_stats` and `replacements`. |
| `prepare` with no net changes | `status: "noop"` and `warnings`, without an ID. |

CLI `--limit` caps the number of results. Omit it to get all results. Only MCP accepts `skip=next_skip` to continue a page.

For example, `-s '"abc"' -F raw` writes three bytes. `-F plain` adds LF for four. Use a bare file read or select `.raw` to preserve the original BOM and line endings.

Audit diagnostics go to stderr. JSON reviews include the ID and warnings on stdout. Other formats send warnings to stderr. The ID appears in the text summary for `prepare` and goes to stderr for other non-JSON reviews.
