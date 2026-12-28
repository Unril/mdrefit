---
title: Query Fields
description: Look up jq fields for documents, sections, frontmatter, links and file changes in the CLI and MCP.
---

Use `-s` in the CLI or `select` in MCP to choose which fields to return. For examples of filtering and sorting, see [Querying with jq](/mdrefit/guides/querying-with-jq/).

## Node fields

Every node has a `.kind`. Omitted fields evaluate to `null` in `jq`. The workspace root has an empty `path` and no `parent`. Use `.children` for immediate descendants and `walk_nodes` to visit the node and its whole subtree.

On a document, `-s '.content | type'` and `--arg field content -s '.[$field] | type'` both return `"string"`. Both load the requested field. For a path list, select `.path` directly.

| Entry `kind` | Available fields |
| - | - |
| All entries | `path`, `kind`, `name`, `parent`, `fs_depth`, `heading_depth`, `children`, `backlinks`, `audit` |
| `file` and `document` | `stem`, `suffix`, `size` (bytes; non-Markdown `file` entries are never opened and omit Markdown fields) |
| `document`, `section`, `frontmatter` and `references` | `document` (owning file), `line`, `end_line`, `body_start`, `body_end`, `content` and `body`. Line ranges are one-based and inclusive. An empty body has no body range. |
| `document`, `section` and `references` | `links` for written destinations and `resolved_links` for checked targets. A document's `body` is its preamble before the first heading. |
| `document` and `frontmatter` | `frontmatter` (parsed YAML or TOML mapping when available). On the metadata node, `content` and `body` both contain the raw interior. |
| `section` | `title`, `slug`, `level` (1-6) and `occurrence` (only for repeated siblings of the same level and title) |

## Example section

Read direct text with `mdrefit query 'docs/setup.md/# Setup/## Install' -s '{title, level, body}'`. Select `.content` to include the heading and any subsections, or `.raw` for the original source.

## File change fields

A bare ID summarizes affected paths. Select `.edit_id`, `.status`, `.mode`, `.warnings`, `.operations`, `.stats`, `.diff`, `.trimmed` or `.changes`. For a committed edit the changes describe **undo**.

`.operations` always lists the original effective steps. A copy shows both paths, as in `copy: guide.md -> manual.md`. Generated copies and inserts share the label `generate: docs -> index.md`. Generated updates name the target and source, as in `update: index.md/# Guides (from docs)`.

Each member of `.changes` has the following fields.

| Field | Meaning |
| - | - |
| `path`, `old_path` | Result path, or original path for a deletion. A move also includes its previous path in `old_path`. |
| `action` | `add`, `modify`, `delete`, `move` |
| `derived` | True when every change to this file is automatic, such as a link repair |
| `added`, `removed` | Line counts before any clipping |
| `operations` | Ordered descriptions of changes to this file |
| `before`, `after` | Text on either side of the change. A missing side is `null`. |
| `trimmed`, `diff` | An excerpt with omissions marked, or the complete textual diff |

The default summary ends at the line counts. An explicit selection can request additional fields. Replace `EDIT_ID` with a [saved review](/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches). These queries list automatic changes and show the text that would be deleted.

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

Use `.links[]` to inspect written destinations without reading target files. Use `.resolved_links[]`, `.audit.broken[]` or `.backlinks[]` when you need resolution and status. Backlinks target the exact node. For links to any descendant as well, use `walk_nodes | .backlinks[]?`. The following table describes resolved records. Written records omit `resolved` and `status`.

| Field | Type | Description |
| - | - | - |
| `source` | `string` | Owning section or document `VfsPath` |
| `document` | `string` | Containing document `VfsPath` |
| `label` | `string` | Link text or reference label |
| `target` | `string` | Raw destination string as written in Markdown |
| `resolved` | `string` or `null` | Workspace path. Missing files and external URLs give `null`. A broken fragment keeps the file path. |
| `fragment` | `string` or `null` | Anchor slug without `#`, or `null` when absent |
| `kind` | `string` | `"link"`, `"image"`, or `"definition"` |
| `status` | `string` | `"ok"`, `"broken_file"`, `"broken_fragment"`, `"external"`, or `"skipped"` |
| `line` | `int` | 1-based source line number |

### Read closing reference definitions

Use `mdrefit query docs/operations.md/@references` to read the final block of link definitions. Editing the last section leaves that block intact. If you remove a chapter and expose earlier definitions at the end, they become part of this block. Inserting definitions skips equivalent labels and rejects conflicting targets.
