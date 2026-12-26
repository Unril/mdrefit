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
> `mdrefit` is currently in pre-release testing ahead of `0.1.0` on PyPI. Install directly from Git with `uv` (which manages Python `3.15+` automatically) or run from a local checkout -- see [Getting Started](/mdrefit/guides/getting-started/).

## Why mdrefit

- **Preview-first refactoring with automatic link repair:** Every mutating command previews changes without touching disk and returns an 8-character hex `edit_id` (for example, `2e50d8e9`). Moving folders, renaming files, reordering sections, and renaming headings repair inbound and outbound local links by default.
- **Formatting-safe surgical edits:** Only the touched spans change. Untouched prose, fenced code blocks, indentation, list style, BOM, and `CRLF`/`LF` line endings stay byte-for-byte intact -- no whole-file reformatting.
- **Structure-aware queries with built-in `jq` filtering:** Query directories, files, CommonMark headings, frontmatter, links, and backlinks using built-in templates (`broken-links`, `links`, `backlinks`, `frontmatter`) and embedded `jq` filters without installing `jq`.
- **Independent undo with zero workspace clutter:** Transaction state lives in `~/.mdrefit/state.db` (overridable via `MDREFIT_STATE_DIR`) and OS locks live under `~/.mdrefit/locks/`. Undo edits out of order or discard pending previews without leaving hidden folders in your repository.
- **Lean MCP server plus composable CLI:** Works with any standard stdio MCP client (tested with Claude, Codex, Grok, Pi, and Antigravity) across 5 compact tools, alongside a scriptable CLI with shell pipelines, contextual edits, section-anchored patches (`@@ ## Heading`, V4A format), and CI link audits.

## Quick example

Move a folder and preview all relocated files plus automatic inbound and outbound link updates before touching disk:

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
Edit ID: 2e50d8e9
```

Inspect recent edits with `mdrefit status`, then apply and undo using the CLI shorthand `-1` (or the explicit 8-hex `edit_id` `2e50d8e9`):

```sh
$ mdrefit status
ref  edit_id   status   updated_at            changes
-1   2e50d8e9  pending  2026-12-25 21:43:44Z  +16 -16

$ mdrefit apply -1
Applied: 7 modified, 3 moved
Edit ID: 2e50d8e9

$ mdrefit undo -1
Undone: 7 modified, 3 moved
Edit ID: 2e50d8e9
```

Query structure and resolved links across nested directories using built-in `jq` filtering (ignoring code blocks and `.gitignore`d files, and pinning each match to its virtual path `file.md/# Heading` and line number):

```sh
$ mdrefit query docs --arg t notes/decisions.md -F table \
  -s 'select(.level == 2 and .links[]?.resolved == $t) | {section: .path, line}'
section                                                       line
docs/archive/old-guide.md/# Old guide/## Historical approach  5
docs/concepts/index.md/# Concepts/## Example questions        32
docs/concepts/notes.md/# Notes/## Ownership                   33
docs/index.md/# Index/## Other material                       13
```

## What mdrefit supports (and leaves alone)

| Area | Behavior |
| - | - |
| Markdown & frontmatter | CommonMark/GFM headings (H1--H6), YAML (`---`) and TOML (`+++`) frontmatter, inline links, images (`![alt](path)`), and reference link definitions. |
| Formatting fidelity | Preserves untouched bytes, fenced code blocks, indentation, BOM, and `CRLF`/`LF` line endings verbatim. |
| Link checking & repair | Validates and repairs local workspace file links and `#fragment` anchors. External `http(s)://` URLs are marked `"external"` (never fetched); `[[wikilinks]]` and root-relative site URLs (`/docs/...`) are left untouched. |
| Safety limits | Honors `.gitignore` by default, refuses symlinks on edits, and caps editable/removable files at `5 MiB` (`20 MiB` undo data per transaction). |

## Explore the documentation

- [Getting Started](/mdrefit/guides/getting-started/) -- install `mdrefit`, learn virtual path (`VfsPath`) addressing, and run a complete query, preview, apply, and undo cycle.
- [Querying with jq](/mdrefit/guides/querying-with-jq/) -- filter Markdown headings, frontmatter, links, and backlinks with built-in `jq` expressions, templates, and `--slurp` aggregations.
- [CLI Workflows](/mdrefit/guides/cli-workflows/) -- recipes for file/folder moves, section extraction, merges, frontmatter edits, patches, shell pipelines, and GitHub Actions link audits.
- [MCP Server Setup](/mdrefit/guides/mcp-setup/) -- configure the 5-tool stdio MCP server for Claude, Codex, Grok, Pi, Antigravity, or any stdio MCP client.
- [Safety, Transactions, and Recovery](/mdrefit/concepts/safety-and-transactions/) -- understand the preview-first lifecycle, formatting guarantees, conflict refusal, link repair rules, and `MANUAL_RECOVERY`.
- [CLI Reference](/mdrefit/reference/cli/) -- auto-generated command, flag, and exit-code reference.
- [MCP Tool Reference](/mdrefit/reference/mcp-tools/) -- auto-generated input schemas and return shapes for all 5 MCP tools.
