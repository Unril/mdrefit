---
title: Query Fields
description: Look up jq fields, built-in helpers, link and file-change records, and output formats in the CLI and MCP.
---

Use `-s` in the CLI or `select` in MCP to choose which fields to return. For examples of filtering and sorting, see [Querying with jq](/mdrefit/guides/querying-with-jq/).

## Node fields

Every node has a `.kind` (`"directory"`, `"file"`, `"document"`, `"section"`, `"frontmatter"`, or `"references"`). Omitted fields evaluate to `null` in `jq`. The workspace root has an empty `path` and no `parent`. Use `.children[]` for immediate children, `walk_fs` for the file tree and `walk_nodes` to include headings and metadata blocks.

Select just the fields you need. `-s '.content'` and `--arg field content -s '.[$field]'` read the same text. For a path list, select `.path` directly. Returning `.` can load an entire subtree.

**Eager** fields are available when mdrefit builds the node. **Lazy** fields are computed on first access and reused for that node. Combine all rows that apply to your node.

| Applies to | Eager fields | Lazy fields |
| - | - | - |
| All nodes | `path`, `kind`, `name`, `parent`, `depth_fs`, `depth_h`, `depth` | `children`, `backlinks`, `audit` |
| All except directories | — | `raw` |
| `file` and `document` | `stem`, `suffix`, `n_bytes` | `n_chars`, `n_lines`, `bom`, `newline`, `final_newline` |
| `document`, `section`, `frontmatter` and `references` | `document`, `line` | `content`, `body` |
| `document`, `section` and `references` | — | `links`, `resolved_links` |
| `frontmatter` | `links`, `resolved_links` | — |
| `document` | — | `end_line`, `body_start`, `body_end` |
| `section`, `frontmatter` and `references` | `end_line`, `body_start`, `body_end` | — |
| `document` and `frontmatter` | — | `frontmatter` |
| `section` | `title`, `level`, `occurrence` | `slug` |

- `document` identifies the owning file. Line ranges are one-based and inclusive. An empty body has no body range.
- `links` lists written destinations. `resolved_links` checks their targets. Both arrays are empty on frontmatter.
- `frontmatter` contains the parsed YAML or TOML mapping when present.
- `occurrence` counts from 1 among sibling sections with the same title and heading level (1–6). Unique headings omit it.

### Depth and heading level

`depth_fs` counts filesystem steps from the workspace root. An absolute path or a path starting with `../` starts at zero on the selected file or directory. `depth_h` is zero on directories and files. Inside a document each child adds one, including frontmatter and closing references. `depth` is their sum.

For example, an H3 directly under an H1 in `docs/setup.md` has `depth_fs` 2, `depth_h` 2, `depth` 4 and `level` 3. Querying the section directly gives the same values.

### File size and format

| Field | What you get | What it reads |
| - | - | - |
| `n_bytes` | Byte count including any UTF-8 byte order mark (BOM) and original line endings | File metadata for live files |
| `bom` | Whether the file starts with a UTF-8 BOM | File bytes |
| `newline` | `"lf"`, `"crlf"`, `"cr"`, `"mixed"` or `null` if there are no line breaks | File bytes |
| `final_newline` | Whether the file ends in a line break | File bytes |
| `n_chars` | Unicode code points including line breaks, with the BOM removed and CRLF counted as one character | Normalized text |
| `n_lines` | Logical lines, including a final line without a line break. Empty text has zero lines | Normalized text |

Use `.newline` to find mixed endings or bare CR before requesting normalized text. Both prevent normalized reads and text rewrites. The format fields and text counts load only when selected. None requires parsing Markdown.

### Choosing text

Use `.raw` to preserve line endings and, for whole files, any UTF-8 BOM. Both `.content` and `.body` use LF and omit the file BOM.

- For a document, `.content` includes the entire document. Its `.body` is the preamble between frontmatter and the first heading.
- For a section, `.content` includes its heading and descendants. Its `.body` includes direct text, lists and code up to the first child heading.
- For frontmatter, all three fields exclude the delimiters. For `@references`, they cover the closing definitions.

For binary files such as PNG images, select `.path` and `.n_bytes` to avoid reading the contents. Selecting `.raw` or the text counts requires UTF-8 and can cause `DECODE_ERROR`, including when you return a whole directory with `.`.

## Built-in jq helpers

mdrefit adds these helpers to every `-s` / `select` program. See the [jq manual](https://jqlang.org/manual/) for standard filter syntax and functions such as `select`, `map` and `recurse`. The variable name `__mdrefit` is reserved for the helpers.

| Helper | Input | Behavior |
| - | - | - |
| `walk_fs` | Any node | Yields the current node, then descends only through directories in `.children[]` order. Files and documents are leaves. |
| `walk_nodes` | Any node | Recursively yields the current node and every descendant in `.children[]` order. |
| `files` | Node | Passes nodes where `.kind` is `"file"` or `"document"`. |
| `documents` | Node | Passes nodes where `.kind` is `"document"`. |
| `sections` | Node | Passes nodes where `.kind` is `"section"`. |
| `frontmatter` | Node | Emits `.frontmatter` for each document with parsed frontmatter. |
| `broken` | Resolved link record | Passes records where `.status` is `"broken_file"` or `"broken_fragment"`. |
| `md_link` | `section`, `document` or `file` | Links to the selected node. In queries, sections use `[Title](#slug)` and files use workspace-relative paths. In generated edits, links are relative to the receiving document. |
| `md_link_from($path)` | `section`, `document` or `file` | Choose the document or directory where the link will appear. Use `/` separators and end a directory with `/`. Use `"."` for workspace-relative paths or `"/"` for absolute site paths. |
| `toc` | `section` | Shorthand for `toc(6)`. |
| `toc($level)` | `section` | Emits one Markdown bullet per section up to the requested heading level. Each nesting step below the first adds two spaces. Uses the same link origin as `md_link`. |

For a section's contents list, use `.children[] | walk_nodes | toc`. Its direct subsections start flush left. Both link helpers escape labels, collapse multiline titles and URI-encode path segments. A same-document section uses just its fragment. Empty slugs omit the `#`.

Give `md_link_from` a workspace-relative origin such as `"docs/index.md"` or `"docs/"`. Avoid `..` segments, drive paths, URLs and absolute paths other than `"/"`. Relative links cannot cross drives. Site-root links require a target inside the workspace.

An absolute input inside the workspace sees the same staged content and backlinks as the relative path. The node keeps its original `.path` and `.document`. Link records use workspace-relative addresses for workspace files.

## Closing reference definitions

Use `mdrefit query docs/operations.md/@references` to read the final block of link definitions. Editing the last section leaves that block intact. If you remove a chapter and expose earlier definitions at the end, they become part of this block. Inserting definitions skips equivalent labels and rejects conflicting targets.

## Audit fields

Reading `.audit` on any node scans links across that node and its subtree (respecting `.gitignore` and `--exclude`) and returns one object.

| Field | Type | Description |
| - | - | - |
| `broken` | `array` | Resolved link records whose `status` is `"broken_file"` or `"broken_fragment"`. |
| `scanned` | `int` | Count of readable Markdown documents scanned. |
| `excluded` | `array` of `string` | Top-most ignored or excluded paths skipped by rules. |
| `skipped` | `array` of `string` | Paths the audit could not check, with reasons such as a read error, size limit or directory cycle. |
| `total` | `int` | Broken link occurrences. Two links to the same missing target count twice. |

Each `.audit` covers the node where you read it. MCP's `meta` combines all evaluated scopes and counts each occurrence once if scopes overlap. Check `skipped` even when `total` is zero.

## File change fields

A bare ID summarizes affected paths. Select `.edit_id`, `.status` (`"pending"`, `"committed"`, or `"undone"`), `.mode` (`"preview"` or `"undo_preview"`), `.warnings`, `.operations`, `.stats` (`{modified, added, deleted, moved}`), `.diff`, `.trimmed` or `.changes`. For a committed edit the changes describe **undo**.

When preparation creates an edit, CLI JSON and MCP envelopes include `diff_stats` (such as `"+16 -16"`) and `replacements`. See [output formats](#output-formats). Apply and undo include `replacements` but omit `diff_stats`. Neither field is part of the jq edit record.

`.operations` always lists the original effective steps. A copy shows both paths, as in `copy: docs/guide.md -> docs/manual.md`. Generated copies and inserts share the label `generate: docs -> docs/index.md`. Generated updates name the target and source, as in `update: docs/index.md/# Index/## Paths through the collection (from docs)`.

Each member of `.changes` has the following fields.

| Field | Meaning |
| - | - |
| `path`, `old_path` | Result path, or original path for a deletion. A move also includes its previous path in `old_path`. Empty directory rows append a trailing `/` and do not count toward file `.stats`. |
| `action` | `add`, `modify`, `delete` or `move`. |
| `derived` | True when every change to this file is automatic, such as a link repair. |
| `added`, `removed` | Line counts before any clipping (`0` for binary files and empty directories). |
| `operations` | Ordered descriptions of changes to this file. |
| `before`, `after` | Text on either side of the change. `null` when absent, binary or an empty directory. |
| `trimmed`, `diff` | An excerpt with omissions marked (defaults to 40 lines per file), or the complete textual diff. |

The default summary includes `path`, `old_path` for moves, `action`, `derived`, `added` and `removed`. Select other fields explicitly. Replace `EDIT_ID` with a [saved review](/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches). These queries list automatic changes and show the text that would be deleted.

```sh
mdrefit query EDIT_ID -s '.changes[] | select(.derived) | .path' -F plain
mdrefit query EDIT_ID -s '.changes[] | select(.action == "delete") | {path, before}' -F json
```

To rank files by changed lines, collect the records before sorting.

```sh
mdrefit query EDIT_ID -s '.changes | sort_by(.added + .removed) | reverse | .[] | {path, added, removed}'
```

Filtering changes only what you see. Apply and undo always act on the whole edit.

## Link fields

Use `.links[]` to inspect written destinations without reading target files. Each occurrence belongs to one node. Links under an untitled heading belong to the nearest section you can address, or to the document. Use `walk_nodes | .links[]?` to include descendants.

Use `.resolved_links[]`, `.audit.broken[]` or `.backlinks[]` when you need resolution and status. Backlinks search the workspace for links to the exact node. For links to any descendant as well, use `walk_nodes | .backlinks[]?`. The following table describes resolved records. Written records omit `resolved` and `status`.

| Field | Type | Description |
| - | - | - |
| `source` | `string` | Address of the owning document, section or closing `@references` block. |
| `document` | `string` | Containing document `VfsPath`. |
| `label` | `string` | Link text or reference label. |
| `target` | `string` | Raw destination string as written in Markdown. |
| `resolved` | `string` or `null` | Workspace path. Missing files and external URLs give `null`. Both `broken_fragment` and `skipped` keep the resolved file path. |
| `fragment` | `string` or `null` | Anchor slug without `#`, or `null` when absent. |
| `kind` | `string` | `"link"`, `"image"`, or `"definition"`. |
| `status` | `string` | `"ok"`, `"broken_file"`, `"broken_fragment"`, `"external"`, or `"skipped"`. |
| `line` | `int` | 1-based source line number. |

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
| `prepare` with every step skipped | `status: "noop"` and `warnings`, without an ID. |

For example, `-s '"abc"' -F raw` writes three bytes. `-F plain` adds LF for four. Use a bare file read or select `.raw` to preserve the original BOM and line endings.

Audit diagnostics go to stderr. JSON reviews include the ID and warnings on stdout. Other formats send warnings to stderr. The ID appears in the text summary for `prepare` and goes to stderr for other non-JSON reviews.
