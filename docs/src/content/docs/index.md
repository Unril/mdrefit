---
title: mdrefit
head:
  - tag: title
    content: Refactor Markdown with the CLI or MCP | mdrefit
description: Move sections, split Markdown files and repair local links. Preview, apply and undo edits with the CLI or MCP server.
tableOfContents: false
hero:
  tagline: Query Markdown headings and links with jq. Move sections or files, preview link repairs, and apply or undo changes from the CLI or MCP.
  image:
    file: ../../assets/logo.svg
    alt: mdrefit logo
  actions:
    - text: Get started
      link: /mdrefit/guides/getting-started/
      icon: right-arrow
    - text: Set up MCP
      link: /mdrefit/guides/mcp-setup/
      variant: secondary
---

## Common queries

After [installation](/mdrefit/guides/getting-started/#install-mdrefit), run `mdrefit query` in your project to list its top-level entries. Pick a Markdown file and run `mdrefit query FILE -s 'traverse | sections | .path'` to see the address of each heading.

The examples below show [Project Atlas](/mdrefit/guides/getting-started/#example-workspace). Copy the command after `$` and substitute your own paths. `-F text` keeps strings unquoted in a pipe. Learn [how to read a jq query](/mdrefit/guides/querying-with-jq/#how-to-read-a-query) to adapt the filters.

<!-- examples:queries -->

**Print a document’s heading tree.**

```sh
$ mdrefit query docs/setup.md -s tree
setup.md
└── Setup
    ├── Requirements
    └── Install
```

**Use `traverse | sections` to visit each heading and `.path` to read its exact address.**

```sh
$ mdrefit query docs/setup.md -s 'traverse | sections | .path'
docs/setup.md/# Setup
docs/setup.md/# Setup/## Requirements
docs/setup.md/# Setup/## Install
```

**Read only the Install section.**

````sh
$ mdrefit query 'docs/setup.md/# Setup/## Install'
## Install

Run the installation command from the repository root.

```sh
uv sync
```
````

**Find the pages linking to Install with `.backlinks[].document`. This version sorts the filenames.**

```sh
$ mdrefit query 'docs/setup.md/# Setup/## Install' -s '[.backlinks[].document] | sort[]'
README.md
docs/guide.md
```

**Read just the `status` field from a document’s frontmatter.**

```sh
$ mdrefit query docs/operations.md -s '.frontmatter.status'
reviewed
```

**Check local links and heading anchors across the whole workspace.**

```sh
$ mdrefit query -s '.audit.broken[]' --fail-if-any -F ndjson
meta: scanned=20 excluded=0 skipped=0 total=0
```

<!-- /examples -->

The audit scanned all 20 Markdown documents in Atlas and found no broken links (`total=0`). Check [the scan counts](/mdrefit/guides/cli-workflows/#audit-links-in-ci) for skipped or excluded files. The audit never fetches web URLs.

Next, [find documents by frontmatter](/mdrefit/guides/querying-with-jq/#filter-and-aggregate-records) or [generate a table of contents](/mdrefit/guides/querying-with-jq/#generate-a-table-of-contents).

## Move a folder and repair its links

For this edit, switch to a [disposable copy of Project Atlas](/mdrefit/guides/getting-started/#example-workspace).

Use the full ID from the preview for `MOVE_ID`. Run `mdrefit status` to find it again.

<!-- examples:move -->

**Before** — Three files in `docs/tutorials` have links from seven other files. The path `guides/tutorials` is vacant.

Preview moving the tutorials and repairing their links.

```sh
mdrefit prepare move docs/tutorials guides/tutorials
```

```text title="stdout"
docs/concepts/index.md (+1 -1, derived)
docs/concepts/notes.md (+1 -1, derived)
docs/index.md (+2 -2, derived)
docs/operations.md (+1 -1, derived)
docs/reference/index.md (+1 -1, derived)
docs/tutorials/first-note.md -> guides/tutorials/first-note.md (+2 -2, moved)
docs/tutorials/index.md -> guides/tutorials/index.md (+3 -3, moved)
docs/tutorials/organize.md -> guides/tutorials/organize.md (+3 -3, moved)
notes/glossary.md (+1 -1, derived)
README.md (+1 -1, derived)
Prepared MOVE_ID · 10 files · +16 -16
```

**After** — The preview lists three moves and seven automatic link repairs (`derived`). Files stay unchanged until you apply the edit.

Review the full diff for all ten files. Check links inside the moved folder and links from other pages.

```sh placeholder="MOVE_ID"
mdrefit query MOVE_ID -s '.diff' -F raw
```

<!-- dprint-ignore -->
```diff title="stdout (selected lines)"
-1. Read the [guide](../guide.md).
+1. Read the [guide](../../docs/guide.md).
-| [Tutorials](docs/tutorials/index.md) | Walk through common tasks |
+| [Tutorials](guides/tutorials/index.md) | Walk through common tasks |
```

```text title="stderr"
warning: Applying this edit changes 10 files.
Apply preview · Edit ID: MOVE_ID
```

From `guides/tutorials/first-note.md`, the link to `docs/guide.md` now goes up two directories.

If the changes look right, apply the edit.

```sh placeholder="MOVE_ID"
mdrefit apply MOVE_ID
```

```text title="stdout"
Applied MOVE_ID · 10 files
```

**After** — Run the same diff query again to review the reversal.

Undo the move and its link repairs with the same ID.

```sh placeholder="MOVE_ID"
mdrefit undo MOVE_ID
```

```text title="stdout"
Undone MOVE_ID · 10 files
```

<!-- /examples -->

Undo uses [saved history](/mdrefit/concepts/safety-and-transactions/#manage-saved-edits). Edits become eligible for cleanup one day after their last state change. You can also [review an agent's edit in your terminal](/mdrefit/guides/mcp-setup/#review-an-agents-edit-in-the-cli) when the CLI and MCP server share a workspace and state directory.

## What mdrefit supports (and leaves alone)

| Area | Behavior |
| - | - |
| [Markdown paths](/mdrefit/concepts/virtual-paths/) | Address files, headings (H1-H6), YAML or TOML frontmatter and closing reference definitions. |
| [Queries](/mdrefit/guides/querying-with-jq/) | Use jq to filter [fields](/mdrefit/reference/query-fields/) such as heading levels, incoming links and preview diffs. |
| [Formatting](/mdrefit/concepts/safety-and-transactions/#formatting-fidelity-and-link-repair-guarantees) | Preserve untouched text, fenced code, indentation, the UTF-8 BOM and uniform line endings. |
| [Link repair](/mdrefit/guides/cli-workflows/#rename-a-file-or-directory) | Update local links, images and reference definitions, including heading anchors. Leave web URLs, `[[wikilinks]]` and site paths such as `/docs/...` alone. |
| [Safety limits](/mdrefit/concepts/safety-and-transactions/#size-limits) | Respect `.gitignore` during scans. Reads can follow links outside the workspace. Writes stay inside it. Allow about 5 MiB per file and 20 MiB of undo data per edit. |
