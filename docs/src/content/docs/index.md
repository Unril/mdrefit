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

## Move a folder and repair its links

[Install mdrefit from Git](/mdrefit/guides/getting-started/#install-mdrefit) and open a [disposable copy of Project Atlas](/mdrefit/guides/getting-started/#example-workspace). Preview moving the tutorials to `guides/tutorials`, a path that doesn't exist yet.

```sh
mdrefit prepare move docs/tutorials guides/tutorials
```

The preview lists three moved files and seven other files that need link repairs. Here's an excerpt.

```sh frame="none"
docs/tutorials/index.md -> guides/tutorials/index.md (+3 -3, moved)
README.md (+1 -1, derived)
Prepared 2e50d8e9 · 10 files · +16 -16
```

`derived` means mdrefit repaired a link in a file you didn't move. Your files stay unchanged until you apply the edit. If you lose the ID, run `mdrefit status`.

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

Undo uses [saved history](/mdrefit/concepts/safety-and-transactions/#manage-saved-edits). Edits become eligible for cleanup one day after their last state change. You can also [review an agent's edit in your terminal](/mdrefit/guides/mcp-setup/#review-an-agents-edit-in-the-cli) when the CLI and MCP server share a workspace and state directory.

## What mdrefit supports (and leaves alone)

| Area | Behavior |
| - | - |
| [Markdown paths](/mdrefit/concepts/virtual-paths/) | Address files, headings (H1-H6), YAML or TOML frontmatter and closing reference definitions. |
| [Queries](/mdrefit/guides/querying-with-jq/) | Use jq to filter [fields](/mdrefit/reference/query-fields/) such as heading levels, incoming links and preview diffs. |
| [Formatting](/mdrefit/concepts/safety-and-transactions/#formatting-fidelity-and-link-repair-guarantees) | Preserve untouched text, fenced code, indentation, the UTF-8 BOM and line endings. |
| [Link repair](/mdrefit/guides/cli-workflows/#rename-a-file-or-directory) | Update local links, images and reference definitions, including heading anchors. Leave web URLs, `[[wikilinks]]` and site paths such as `/docs/...` alone. |
| [Safety limits](/mdrefit/concepts/safety-and-transactions/#size-limits) | Respect `.gitignore` during scans. Reads can follow links outside the workspace. Writes stay inside it. Allow about 5 MiB per file and 20 MiB of undo data per edit. |
