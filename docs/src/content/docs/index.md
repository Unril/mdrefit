---
title: mdrefit
description: CLI and MCP server for inspecting Markdown, refactoring sections/files/folders, and repairing local links.
template: splash
hero:
  tagline: CLI and MCP server for inspecting Markdown, refactoring sections/files/folders, and repairing local links.
  image:
    file: ../../assets/logo.svg
    alt: mdrefit logo
  actions:
    - text: Get Started
      link: /mdrefit/guides/getting-started/
      icon: right-arrow
    - text: MCP Setup
      link: /mdrefit/guides/mcp-setup/
      variant: secondary
    - text: CLI Reference
      link: /mdrefit/reference/cli/
      variant: minimal
---

> [!NOTE]
> `mdrefit` is currently in pre-release testing ahead of `0.1.0` on PyPI. Install directly from Git with `uv` (which manages Python `3.15+` automatically) or run from a local checkout. See [Getting Started](/mdrefit/guides/getting-started/).

## Why mdrefit

Move a section, rename a heading or reorganize a folder and see which links need to change with it. Review the edit before applying it. While the edit is in your history, you can undo it independently if mdrefit can still identify your changes.

The CLI and MCP server share edit history outside your repository. An agent can prepare a change and you can inspect the same edit in your terminal.

## Quick example

This example assumes an existing `docs/tutorials` folder and a vacant `guides/tutorials` path. For a walkthrough starting with an empty directory, see [Getting Started](/mdrefit/guides/getting-started/#inspect-a-workspace).

```sh
mdrefit prepare move docs/tutorials guides/tutorials
```

Preview output:

```sh frame="none"
# [!callout /derived/] Files updated automatically to repair links for the move.
docs/concepts/index.md (+1 -1, derived)
docs/concepts/notes.md (+1 -1, derived)
docs/index.md (+2 -2, derived)
docs/operations.md (+1 -1, derived)
docs/reference/index.md (+1 -1, derived)
docs/tutorials/first-note.md -> guides/tutorials/first-note.md (+2 -2, moved, derived) # [!annotate] Relocated files also have their outbound relative links rebased.
docs/tutorials/index.md -> guides/tutorials/index.md (+3 -3, moved, derived)
docs/tutorials/organize.md -> guides/tutorials/organize.md (+3 -3, moved, derived)
notes/glossary.md (+1 -1, derived)
README.md (+1 -1, derived)
Stats: +16 -16 lines
Apply preview · Edit ID: 2e50d8e9
```

Find the preview in `mdrefit status`. Substitute your own ID for `2e50d8e9`. Run `mdrefit prepare 2e50d8e9 --diff full` to see the changed lines. [Check for truncation](/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches) before applying. Use the same ID to undo.

```sh
$ mdrefit status
ref  edit_id   status   updated_at            changes
-1   2e50d8e9  pending  2026-12-25 21:43:44Z  +16 -16

$ mdrefit apply 2e50d8e9
Applied: 7 modified, 3 moved
Edit ID: 2e50d8e9

$ mdrefit undo 2e50d8e9
Undone: 7 modified, 3 moved
Edit ID: 2e50d8e9
```

## What mdrefit supports (and leaves alone)

| Area | Behavior |
| - | - |
| Markdown & frontmatter | CommonMark/GFM headings (H1–H6), YAML (`---`) and TOML (`+++`) frontmatter, inline links, images (`![alt](path)`), and reference link definitions. |
| Formatting fidelity | Preserves untouched bytes, fenced code blocks, indentation, BOM, and `CRLF`/`LF` line endings verbatim. |
| Link checking & repair | Validates and repairs local workspace file links and `#fragment` anchors. External `http(s)://` URLs are marked `"external"` (never fetched); `[[wikilinks]]` and root-relative site URLs (`/docs/...`) are left untouched. |
| Safety limits | Honors `.gitignore` by default, refuses symlinks on edits, and caps editable/removable files at `5 MiB` (`20 MiB` undo data per transaction). |

## Explore the documentation

- [Getting Started](/mdrefit/guides/getting-started/). Install `mdrefit`, learn virtual path (`VfsPath`) addressing, and run a complete query, preview, apply, and undo cycle.
- [Querying with jq](/mdrefit/guides/querying-with-jq/). Filter Markdown headings, frontmatter, links, and backlinks with built-in `jq` expressions, templates, and `--slurp` aggregations.
- [CLI Workflows](/mdrefit/guides/cli-workflows/). Recipes for file/folder moves, section extraction, merges, frontmatter edits, patches, shell pipelines, and GitHub Actions link audits.
- [MCP Server Setup](/mdrefit/guides/mcp-setup/). Configure the 5-tool stdio MCP server for Claude, Codex, Grok, Pi, Antigravity, or any stdio MCP client.
- [Safety, Transactions, and Recovery](/mdrefit/concepts/safety-and-transactions/) covers [current behavior](/mdrefit/concepts/safety-and-transactions/#current-behavior), [upgrade precautions](/mdrefit/concepts/safety-and-transactions/#planned-retained-history) and [incomplete edits](/mdrefit/concepts/safety-and-transactions/#incomplete-edits).
- [CLI Reference](/mdrefit/reference/cli/). Auto-generated command, flag, and exit-code reference.
- [MCP Tool Reference](/mdrefit/reference/mcp-tools/). Auto-generated input schemas and return shapes for all 5 MCP tools.
