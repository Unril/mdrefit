---
title: Query Fields
description: Look up jq fields for documents, sections, frontmatter, links and file changes in the CLI and MCP.
---

Use `-s` in the CLI or `select` in MCP to choose which fields to return. For examples of filtering and sorting, see [Querying with jq](/mdrefit/guides/querying-with-jq/).

## Outline fields

Every outline node has a `.kind`. Omitted fields evaluate to `null` in `jq`. The workspace root has an empty `path` and no `parent`. Other views emit different records.

On a document, `-s '.content | type'` and `--arg field content -s '.[$field] | type'` both return `"string"`. A dynamic lookup can require a full record, including link resolution. For a path list, select `.path` directly.

| Entry `kind` | Available fields |
| - | - |
| All entries | `path`, `kind`, `name`, `parent`, `fs_depth`, `heading_depth` |
| `file` and `document` | `stem`, `suffix`, `size` (bytes; non-Markdown `file` entries are never opened and omit Markdown fields) |
| `document`, `section`, `frontmatter` and `references` | `document` (owning file), `line`, `end_line`, `body_start`, `body_end`, `content` and `body`. Line ranges are one-based and inclusive. An empty body has no body range. |
| `document`, `section` and `references` | `links` for written destinations and `resolved_links` for checked targets. A document's `body` is its preamble before the first heading. |
| `document` and `frontmatter` | `frontmatter` (parsed YAML or TOML mapping when available). On the metadata node, `content` and `body` both contain the raw interior. |
| `section` | `title`, `slug`, `level` (1-6) and `occurrence` (only for repeated siblings of the same level and title) |

## Example section

In [Project Atlas](/mdrefit/guides/getting-started/#example-workspace), this filter returns a section's Markdown and links alongside its position in the file.

```sh
mdrefit query docs/concepts/notes.md -F ndjson \
  -s 'select(.title == "Relationships")'
```

The result below is expanded for readability. `content` includes the heading and any subsections. `body` contains only the text before the first child heading.

```json
{
  "path": "docs/concepts/notes.md/# Notes/## Relationships",
  "kind": "section",
  "name": "## Relationships",
  "parent": "docs/concepts/notes.md/# Notes",
  "fs_depth": 0,
  "heading_depth": 2,
  "slug": "relationships",
  "title": "Relationships",
  "document": "docs/concepts/notes.md",
  "level": 2,
  "line": 5,
  "end_line": 8,
  "body_start": 6,
  "body_end": 8,
  "content": "## Relationships\n\nLinks connect notes to [projects](projects.md).\n\n",
  "body": "\nLinks connect notes to [projects](projects.md).\n\n",
  "links": [
    {
      "source": "docs/concepts/notes.md/# Notes/## Relationships",
      "document": "docs/concepts/notes.md",
      "label": "projects",
      "target": "projects.md",
      "fragment": null,
      "kind": "link",
      "line": 7
    }
  ],
  "resolved_links": [
    {
      "source": "docs/concepts/notes.md/# Notes/## Relationships",
      "document": "docs/concepts/notes.md",
      "target": "projects.md",
      "resolved": "docs/concepts/projects.md",
      "fragment": null,
      "kind": "link",
      "status": "ok",
      "line": 7
    }
  ]
}
```

## File change fields

Use `files` to review affected paths, `ops` for per-file operations, `trimmed` for excerpts or `diff` for complete textual changes. Use `stats` for aggregate counts instead of individual records. On a committed edit these views describe **undo**, so additions and deletions reverse.

| Field | Meaning |
| - | - |
| `path`, `old_path` | Result path, or original path for a deletion. A move also includes its previous path in `old_path`. |
| `action` | `add`, `modify`, `delete`, `move` or `noop` |
| `derived` | True when every change to this file is automatic, such as a link repair |
| `added`, `removed` | Line counts before any clipping |
| `operations` | Ordered descriptions of changes to this file |
| `before`, `after` | Text on either side of the change. A missing side is `null`. |
| `trimmed`, `diff` | An excerpt with omissions marked, or the complete textual diff |

The default `files` summary ends at the line counts. An explicit selection can request additional fields. Replace `EDIT_ID` with a [saved review](/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches). These queries list automatic changes and show the text that would be deleted.

```sh
mdrefit query EDIT_ID --view files -s 'select(.derived) | .path' -F plain
mdrefit query EDIT_ID --view files -s 'select(.action == "delete") | {path, before}' -F json
```

To rank files by changed lines, collect the records before sorting.

```sh
mdrefit query EDIT_ID --view files --slurp -s 'sort_by(.added + .removed) | reverse | .[] | {path, added, removed}'
```

Filtering changes only what you see. Apply and undo always act on the whole edit.

## Link fields

Use `.links[]` to inspect written destinations without reading target files. Use `.resolved_links[]`, `--view links`, `--view broken-links` or `--view backlinks` when you need resolution and status. The following table describes resolved records. Written records have `label` in place of `resolved` and `status`.

| Field | Type | Description |
| - | - | - |
| `source` | `string` | Owning section or document `VfsPath` |
| `document` | `string` | Containing document `VfsPath` |
| `target` | `string` | Raw destination string as written in Markdown |
| `resolved` | `string` or `null` | Workspace path. Missing files and external URLs give `null`. A broken fragment keeps the file path. |
| `fragment` | `string` or `null` | Anchor slug without `#`, or `null` when absent |
| `kind` | `string` | `"link"`, `"image"`, or `"definition"` |
| `status` | `string` | `"ok"`, `"broken_file"`, `"broken_fragment"`, `"external"`, or `"skipped"` |
| `line` | `int` | 1-based source line number |

### Read closing reference definitions

Use `mdrefit query docs/operations.md/@references --view raw` to read the final block of link definitions. Editing the last section leaves that block intact. If you remove a chapter and expose earlier definitions at the end, they become part of this block. Inserting definitions skips equivalent labels and rejects conflicting targets.
