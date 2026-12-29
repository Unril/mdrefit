---
title: mdrefit
head:
  - tag: title
    content: Refactor Markdown with the CLI or MCP | mdrefit
description: Move sections, split Markdown files and repair local links. Preview, apply and undo edits with the CLI or MCP server.
tableOfContents: false
hero:
  tagline: Explore Markdown like a filesystem. Query headings and links with jq, preview changes across files, and apply or undo them from the CLI or MCP.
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
    - text: Explore docs
      link: "#explore-the-documentation"
      icon: open-book
      variant: minimal
---

Before the PyPI release, [install from Git or use a checkout](/mdrefit/guides/getting-started/#install-mdrefit).

## Move a folder and repair its links

In a disposable copy of [Project Atlas](/mdrefit/guides/getting-started/#example-workspace), move `docs/tutorials` to the vacant path `guides/tutorials`. Starting with an empty directory? Try the [two-file tutorial](/mdrefit/guides/getting-started/#create-two-linked-files).

```sh
mdrefit prepare move docs/tutorials guides/tutorials
```

The preview covers ten files. These three lines show a moved file, a page that links to it and the total.

```sh frame="none"
docs/tutorials/index.md -> guides/tutorials/index.md (+3 -3, moved)
README.md (+1 -1, derived)
Prepared 2e50d8e9 · 10 files · +16 -16
```

`moved` marks a relocated file. `derived` marks an automatic link repair. Your files are unchanged so far. Find your pending edit with `mdrefit status`.

```sh
$ mdrefit status
ref  edit_id   status   updated_at            changes
-1   2e50d8e9  pending  2026-12-25 21:43:44Z  +16 -16
```

Enter your full ID in `MOVE_ID` below. It fills in the remaining commands on this page. [Review the entire diff](/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches) before applying.

```sh placeholder="MOVE_ID"
mdrefit query MOVE_ID -s '.diff' -F raw
```

The preview shows how the link in `README.md` would change.

```diff
-| [Tutorials](docs/tutorials/index.md) | Walk through common tasks |
+| [Tutorials](guides/tutorials/index.md) | Walk through common tasks |
```

Links inside the moved files change too. From `guides/tutorials/first-note.md`, the link must go up two directories to reach `docs/guide.md`.

```diff
-1. Read the [guide](../guide.md).
+1. Read the [guide](../../docs/guide.md).
```

If the changes look right, apply the edit.

```sh placeholder="MOVE_ID"
$ mdrefit apply MOVE_ID
Applied MOVE_ID · 10 files
```

After applying, run the diff query again to preview the reversal. To undo the move and its link repairs, use the same ID.

```sh placeholder="MOVE_ID"
$ mdrefit undo MOVE_ID
Undone MOVE_ID · 10 files
```

Undo needs [saved history](/mdrefit/concepts/safety-and-transactions/#manage-saved-edits). An edit becomes eligible for cleanup one day after its last state change. The CLI and MCP server share history outside your repository, so you can [review an agent's edit in your terminal](/mdrefit/guides/mcp-setup/#review-an-agents-edit-in-the-cli) and undo individual edits by ID.

## What mdrefit supports (and leaves alone)

| Area | Behavior |
| - | - |
| Markdown & frontmatter | CommonMark/GFM headings (H1-H6), YAML (`---`) and TOML (`+++`) frontmatter, inline links, images (`![alt](path)`), and reference link definitions. |
| Formatting fidelity | Preserves untouched bytes, fenced code blocks, indentation, BOM, and `CRLF`/`LF` line endings verbatim. |
| Link checking & repair | Validates and repairs local workspace file links and `#fragment` anchors. External `http(s)://` URLs are marked `"external"` (never fetched); `[[wikilinks]]` and root-relative site URLs (`/docs/...`) are left untouched. |
| Safety limits | Honors `.gitignore` by default. Reads can follow links outside the workspace. Writes stay inside it. Budget about `5 MiB` per file and `20 MiB` of undo data per transaction. |

## Explore the documentation

- [Try your first edit](/mdrefit/guides/getting-started/) or [connect an MCP client](/mdrefit/guides/mcp-setup/).
- [Find a virtual path](/mdrefit/concepts/virtual-paths/) or [query headings, metadata and links with jq](/mdrefit/guides/querying-with-jq/).
- [Explore CLI workflows](/mdrefit/guides/cli-workflows/) for moves, merges, patches, shell pipelines and CI.
- [Understand undo](/mdrefit/concepts/safety-and-transactions/#what-apply-and-undo-do), [prepare for an upgrade](/mdrefit/concepts/safety-and-transactions/#upgrading-to-retained-history) or [recover an incomplete edit](/mdrefit/concepts/safety-and-transactions/#incomplete-edits).
- Look up [query fields and output formats](/mdrefit/reference/query-fields/), [CLI flags and exit codes](/mdrefit/reference/cli/) or [MCP tool inputs and results](/mdrefit/reference/mcp-tools/).
