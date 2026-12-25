---
title: mdrefit
description: CLI and MCP server for inspecting Markdown, refactoring sections/files/folders, and repairing local links.
template: splash
hero:
  tagline: CLI and MCP server for inspecting Markdown, refactoring sections/files/folders, and repairing local links.
  actions:
    - text: Get Started
      link: /mdrefit/guides/getting-started/
    - text: MCP Setup
      link: /mdrefit/guides/mcp-setup/
      variant: secondary
    - text: CLI Reference
      link: /mdrefit/reference/cli/
      variant: minimal
---

> [!NOTE]
> `mdrefit` is currently in pre-release testing ahead of `0.1.0` on PyPI. Install directly from Git with `uv` or run from a local checkout -- see [Getting Started](/mdrefit/guides/getting-started/).

## Why mdrefit

- **Structure-aware queries with built-in `jq` filtering:** Traverse directories, files, CommonMark headings, frontmatter, links, and backlinks using built-in templates (`broken_links`, `links`, `backlinks`, `frontmatter`) and embedded `purejq` filters without installing `jq`.
- **Preview-first refactoring with link repair:** Every mutating command previews changes without touching disk and returns an 8-character hexadecimal `edit_id` (for example, `2e50d8e9`). Moving folders, renaming files, reordering sections, and renaming headings repair inbound and outbound local links by default.
- **Independent undo with zero workspace clutter:** Transaction state lives in a single global SQLite store (`~/.mdrefit/state.db`, overridable via `MDREFIT_STATE_DIR`) and OS kernel locks live under `~/.mdrefit/locks/`. Undo edits out of order or discard pending previews without leaving hidden folders in your repository.
- **Lean MCP server plus composable CLI:** Expose a compact 5-tool stdio MCP server for Claude, Codex, Grok, Pi, and Antigravity alongside a scriptable CLI supporting shell pipelines, contextual edits, V4A-format section patches, link audits, and recovery commands.

## Quick example

Find every H2 section under `docs/` that links to `notes/decisions.md` (resolving relative links across nested directories, ignoring code blocks and `.gitignore`d files, and pinning each hit to its CommonMark `VfsPath` and line span -- hard to assemble with `rg` + `jq` alone):

```sh
mdrefit query docs -s 'select(.kind == "section" and .level == 2 and ((.links // []) | any(.resolved == "notes/decisions.md"))) | {section: .path, lines: "\(.line)-\(.end_line)", links: ([.links[] | select(.status == "ok") | .resolved] | unique)}'
```

```json
{"section":"docs/archive/old-guide.md/# Old guide/## Historical approach","lines":"5-10","links":["notes/decisions.md"]}
{"section":"docs/concepts/index.md/# Concepts/## Example questions","lines":"32-38","links":["notes/decisions.md"]}
{"section":"docs/concepts/notes.md/# Notes/## Ownership","lines":"33-37","links":["notes/decisions.md"]}
{"section":"docs/index.md/# Index/## Other material","lines":"13-21","links":["docs/archive/old-guide.md","notes/decisions.md","notes/glossary.md","notes/inventory.txt"]}
```

Now move a folder and preview all relocated files plus automatic inbound link updates before touching disk:

```sh
mdrefit prepare move docs/tutorials guides/tutorials
```

Preview output (using a copy of `tests/fixtures/workspace/`; `derived` marks files updated automatically to repair links for the move):

```text
docs/concepts/index.md (+1 -1, derived)
docs/concepts/notes.md (+1 -1, derived)
docs/index.md (+2 -2, derived)
docs/operations.md (+1 -1, derived)
docs/reference/index.md (+1 -1, derived)
docs/tutorials/first-note.md -> guides/tutorials/first-note.md (+2 -2, moved, derived)
docs/tutorials/index.md -> guides/tutorials/index.md (+3 -3, moved, derived)
docs/tutorials/organize.md -> guides/tutorials/organize.md (+3 -3, moved, derived)
notes/glossary.md (+1 -1, derived)
README.md (+1 -1, derived)
Stats: +16 -16 lines
Edit ID: 2e50d8e9
```

Inspect recent edits with `mdrefit status`, then apply and undo using the CLI shorthand `-1` (or the explicit 8-hex `edit_id` `2e50d8e9`):

```sh
mdrefit status
# ref  edit_id   status   updated_at            changes
# -1   2e50d8e9  pending  2026-12-25 21:43:44Z  +16 -16

mdrefit apply -1
# Applied: 7 modified, 3 moved
# Edit ID: 2e50d8e9

mdrefit undo -1
# Undone: 7 modified, 3 moved
# Edit ID: 2e50d8e9
```

## Explore the documentation

- [Getting Started](/mdrefit/guides/getting-started/) -- install `mdrefit`, learn `VfsPath` addressing, and run your first query, preview, apply, and undo cycle.
- [CLI Workflows](/mdrefit/guides/cli-workflows/) -- recipes for `purejq` queries, folder moves, merges, section copies, frontmatter edits, V4A patches, shell pipelines, and CI link audits.
- [MCP Server Setup](/mdrefit/guides/mcp-setup/) -- configure the 5-tool stdio MCP server for Claude, Codex, Grok, Pi, and Antigravity.
- [Safety, Transactions, and Recovery](/mdrefit/concepts/safety-and-transactions/) -- understand the preview-first lifecycle, global SQLite store, conflict refusal, link repair rules, and recovering from partial writes (`MANUAL_RECOVERY`).
- [CLI Reference](/mdrefit/reference/cli/) -- auto-generated command and flag reference.
- [MCP Tool Reference](/mdrefit/reference/mcp-tools/) -- auto-generated schemas for all 5 MCP tools.
