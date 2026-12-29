---
title: Virtual Paths
description: Address a Markdown section, frontmatter or closing reference definitions by path. Disambiguate repeated headings and escape special characters.
sidebar:
  order: 1
---

A virtual path (`VfsPath`) lets you select a section inside a file just as you select a file inside a directory. Use forward slashes on every platform. Start at the workspace root and include each parent heading with its `#` markers.

Match the capitalization of each file and directory exactly, even on a case-insensitive disk. Use a move to change capitalization. A copy needs a separate destination.

- **Reading.** Queries, copies and [generated content](/mdrefit/guides/querying-with-jq/#generate-content-in-the-cli-or-mcp) can read absolute paths and paths starting with `../`. Relative paths start at the workspace root.
- **Writing.** Every write must stay inside the workspace. That includes the source of a move, since the original disappears.
- **Ignored directories.** Naming an ignored directory explicitly as a query root or directory-merge source includes that directory. Nested `.gitignore` rules still apply. See [platform and filesystem notes](/mdrefit/concepts/safety-and-transactions/#platform-and-filesystem-notes) for linked paths and ignored entries.

## Find the path to a section

Imagine `docs/guide.md` contains YAML frontmatter, a guide with two chapters and a final block of link definitions. The metadata and definitions belong to the document. The Requirements section belongs to Installation.

```text
docs/guide.md
├── @frontmatter.yaml
├── # Guide
│   ├── ## Installation
│   │   └── ### Requirements
│   └── ## Configuration
└── @references
```

The path to Requirements is `docs/guide.md/# Guide/## Installation/### Requirements`. A section includes its heading and all its descendants. To replace just the text before its first child, [update the body](/mdrefit/guides/cli-workflows/#scoped-updates-and-contextual-edits).

For your own file, copy an exact path from this query. The same paths work in CLI commands and MCP tool arguments.

```sh
mdrefit query docs/guide.md -s 'walk_nodes | .path' -F plain
```

## Address files, headings, and frontmatter

Use an empty string for the workspace root. Omit the trailing slash for directories and include the extension for files.

| Target | Example `VfsPath` |
| - | - |
| Workspace root | `""` |
| Directory | `docs/tutorials` |
| File | `docs/guide.md` |
| Section and its children | `docs/guide.md/# Guide/## Setup` |
| Second Notes sibling | `docs/guide.md/# Guide/## Notes[2]` |
| YAML frontmatter (`---`) | `docs/guide.md/@frontmatter.yaml` |
| TOML frontmatter (`+++`) | `docs/guide.md/@frontmatter.toml` |
| Final block of top-level link definitions | `docs/guide.md/@references` |

Frontmatter paths select the text between the delimiters. A section edit leaves the closing definitions separate. In [Project Atlas](/mdrefit/guides/getting-started/#example-workspace), inspect the definition used by the operations guide.

```sh
mdrefit query docs/operations.md/@references
```

## Distinguish repeated headings

Two `### Notes` headings under different parents already have distinct paths. If two siblings have the same title **and level**, use `[1]` for the first, `[2]` for the second and so on. Query again after reordering siblings. The numbers describe their current order.

## Escape special characters

Escape a literal `/`, `\`, `[` or `]` within a name with a backslash. For example, `## I/O [draft]` becomes `## I\/O \[draft\]`. Quote the entire path in the shell. JSON strings require a second backslash for each escape. Use [JSON pipelines](/mdrefit/guides/cli-workflows/#compose-shell-pipelines) to pass paths between commands without retyping them.

If a live query path looks like an edit ID or prefix, put `./` before it. For example, `mdrefit query ./abc` selects a live path named `abc`. Without that prefix, `mdrefit query abc` looks up a saved edit.
