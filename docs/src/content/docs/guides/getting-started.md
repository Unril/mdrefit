---
title: Getting Started
description: Install mdrefit and run your first Markdown query, preview, apply, and undo workflow.
sidebar:
  order: 1
---

This guide installs `mdrefit`, inspects a Markdown workspace, explains virtual path addressing, and walks through a reversible heading rename.

## Prerequisites

- Python `3.15+`
- [`uv`](https://docs.astral.sh/uv/)

## Install mdrefit

> [!NOTE]
> `mdrefit` is in pre-release testing ahead of `0.1.0` on PyPI. Install from Git or run from a local checkout for now. Once `0.1.0` is published, replace the Git URL with `mdrefit` (for example, `uv tool install mdrefit` and `uvx mdrefit --version`).

Install the CLI globally from Git:

```sh
uv tool install git+https://github.com/Unril/mdrefit
mdrefit --version
```

Or run a one-off command without installing globally:

```sh
uvx --from git+https://github.com/Unril/mdrefit mdrefit --version
```

From a local checkout of the repository:

```sh
uv run --locked mdrefit --version
```

## Inspect a workspace

Run `query` from inside your Markdown repository (or pass `-W /path/to/workspace` before the subcommand). On a terminal, `query` renders a Rich tree by default:

```sh
mdrefit query docs -F tree
```

Add `-C 2` to include up to two excerpt lines under each heading:

```sh
mdrefit query docs -F tree -C 2
```

Audit local file links and `#fragment` anchors across a directory, document, or section:

```sh
mdrefit check-links docs
```

`check-links` prints broken targets to stdout and scan metadata (`scanned`, `excluded`, `skipped`, `total`) to stderr. Sample output:

```text
docs/guide.md:3: missing.md (broken_file)
docs/guide.md:3: #nope (broken_fragment in docs/guide.md)
meta: scanned=1 excluded=0 skipped=0 total=2
```

It exits `0` when all scanned links are valid, `4` when broken links are found, and `5` when zero broken links are found but one or more files were skipped (for example, symlinks or files over `5 MiB`).

## Address files, headings, and frontmatter

`mdrefit` addresses directories, files, headings, and frontmatter with a single forward-slash virtual path syntax (`VfsPath`):

| Target | Example `VfsPath` | Notes |
| - | - | - |
| Workspace root | `""` | Empty string selects the whole workspace |
| Directory | `docs/tutorials` | No trailing slash |
| Document or file | `docs/guide.md` | Workspace-relative path |
| Section subtree | `docs/guide.md/# Guide/## Setup` | Full heading path including `#` markers |
| Duplicate sibling heading | `docs/guide.md/# Guide/## Notes[2]` | 1-based occurrence index among identical siblings |
| YAML frontmatter | `docs/guide.md/@frontmatter.yaml` | Virtual node for frontmatter interior |
| TOML frontmatter | `docs/guide.md/@frontmatter.toml` | Virtual node for `+++` TOML frontmatter |

Escape literal `/`, `\`, `[`, and `]` characters inside a heading title with a backslash (`\`).

## Preview, apply, and undo an edit

Every mutating command runs under `mdrefit prepare`, leaving files untouched on disk and returning an 8-character hexadecimal `edit_id` (for example, `2e50d8e9`).

In a scratch directory containing a `guide.md` with a `# Setup` heading:

1. Preview renaming the heading and updating cross-file `#fragment` links:

   ```sh
   mdrefit prepare update "guide.md/# Setup" --scope heading --old Setup --new Installation
   ```

2. Inspect the full unified diff for that pending transaction without creating a new edit (use `-1` for the most recent edit, or pass the explicit 8-hex ID `2e50d8e9`):

   ```sh
   mdrefit status
   mdrefit prepare -1 --diff full
   ```

3. Apply the reviewed edit to disk:

   ```sh
   mdrefit apply -1
   ```

4. Reverse the committed edit (or discard a pending edit that has not been applied yet):

   ```sh
   mdrefit undo -1
   ```

Stack indices (`-1`, `-2`, ...) are CLI-only shorthand matching `mdrefit status` (defaults to 5 rows in a terminal, `-n 0` for all). Full 8-hex `edit_id`s work identically everywhere and remain required in scripts, concurrent MCP sessions, and MCP tool calls.

Transaction state lives under `~/.mdrefit/state.db` (overridable via `MDREFIT_STATE_DIR`) and expires after 1 day by default. Run `mdrefit status` to inspect active records or `mdrefit gc` to sweep expired entries and compact the database.

## Next steps

- Learn recipes for templates, folder moves, merges, patches, and shell pipelines in [CLI Workflows](/mdrefit/guides/cli-workflows/).
- Connect an AI coding client in [MCP Server Setup](/mdrefit/guides/mcp-setup/).
- Read how conflict checks, link repair, and recovery work in [Safety, Transactions, and Recovery](/mdrefit/concepts/safety-and-transactions/).
