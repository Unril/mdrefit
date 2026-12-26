---
title: Getting Started
description: Install mdrefit and run your first Markdown query, preview, apply, and undo workflow.
sidebar:
  order: 1
---

This guide installs `mdrefit`, inspects a Markdown workspace, explains virtual path addressing, and walks through a reversible heading rename with automatic cross-file link repair.

## Prerequisites

- [`uv`](https://docs.astral.sh/uv/) -- automatically downloads and manages Python `3.15+` for `mdrefit`, so you do not need to install Python `3.15` manually.

## Install mdrefit

> [!NOTE]
> `mdrefit` is in pre-release testing ahead of `0.1.0` on PyPI. Install from Git or run from a local checkout for now. Once `0.1.0` is published, replace the Git URL with `mdrefit` (for example, `uv tool install mdrefit` and `uvx mdrefit --version`).

:::code-tabs{sync="install"}

```sh label="Install globally (uv tool)"
uv tool install --python 3.15 git+https://github.com/Unril/mdrefit
mdrefit --version
```

```sh label="Run once (uvx)"
uvx --python 3.15 --from git+https://github.com/Unril/mdrefit mdrefit --version
```

```sh label="Local checkout"
uv run --locked mdrefit --version
```

:::

## Inspect a workspace

Run `query` from inside your Markdown repository (or pass `-W /path/to/workspace` before the subcommand). On a terminal, `query` renders a Rich tree by default:

```sh
mdrefit query docs -F tree
```

Add `-C 2` to include up to two excerpt lines under each heading, or list exact virtual paths (`VfsPath`) you can pass to `prepare`:

```sh
mdrefit query docs -F tree -C 2
mdrefit query docs/guide.md -s '.path'
```

Audit local file links and `#fragment` anchors across a directory, document, or section (`check-links` writes broken targets to stdout and scan metadata to stderr; external `http(s)://` URLs are not fetched):

```sh
$ mdrefit check-links docs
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

Escape literal `/`, `\`, `[`, and `]` characters inside a heading title with a backslash (`\`). You never need to guess a heading path: run `mdrefit query <file> -s '.path'` to print every valid `VfsPath` in that document.

## Preview, apply, and undo an edit

Every mutating command runs under `mdrefit prepare`, leaving files untouched on disk and returning an 8-character hexadecimal `edit_id`.

Create a tiny scratch workspace with a cross-file `#fragment` link to try it out:

```sh
mkdir mdrefit-demo && cd mdrefit-demo
printf '# Setup\n\nInstall `uv` first.\n' > guide.md
printf '# Docs\n\nStart with [Setup](guide.md#setup).\n' > index.md
```

1. Preview renaming `# Setup` to `# Installation` -- `mdrefit` automatically detects and repairs the link in `index.md`:

   ```sh
   $ mdrefit prepare update "guide.md/# Setup" --scope heading --old Setup --new Installation
   guide.md (+1 -1)
   # [!callout /derived/] Link repair in `index.md` is planned automatically.
   index.md (+1 -1, derived)
   replacements: 1
   Stats: +2 -2 lines
   Edit ID: 145e5bb8
   ```

2. Inspect the full unified diff for that pending edit without creating a new transaction (`-1` refers to the most recent edit from `mdrefit status`):

   ```sh
   mdrefit status
   mdrefit prepare -1 --diff full
   ```

   ```diff frame="none"
   --- a/guide.md
   +++ b/guide.md
   @@ -1,3 +1,3 @@
   -# Setup
   +# Installation

    Install `uv` first.

   --- a/index.md
   +++ b/index.md
   @@ -1,3 +1,3 @@
    # Docs

   -Start with [Setup](guide.md#setup).
   +Start with [Setup](guide.md#installation).
   ```

3. Apply the reviewed edit to disk, then reverse it with `undo`:

   ```sh
   $ mdrefit apply -1
   Applied: 2 modified
   Replacements: 1
   Edit ID: 145e5bb8

   $ mdrefit undo -1
   Undone: 2 modified
   Replacements: 1
   Edit ID: 145e5bb8
   ```

Stack indices (`-1`, `-2`, ...) and unique 3--7 hex prefixes are CLI-only interactive shorthand matching `mdrefit status` (defaults to 5 rows on a TTY; `-n 0` for all). Full 8-hex `edit_id`s work identically everywhere and remain required in scripts, concurrent MCP sessions, and MCP tool calls.

Transaction state lives under `~/.mdrefit/state.db` (overridable via `MDREFIT_STATE_DIR`) and expires after 1 day by default. Run `mdrefit status` to inspect active records or `mdrefit gc` to sweep expired entries and compact the database.

## Next steps

- Master built-in `jq` filters, templates, frontmatter queries, and `--slurp` aggregations in [Querying with jq](/mdrefit/guides/querying-with-jq/).
- Learn recipes for moves, merges, patches, shell pipelines, and GitHub Actions CI in [CLI Workflows](/mdrefit/guides/cli-workflows/).
- Connect an AI coding client in [MCP Server Setup](/mdrefit/guides/mcp-setup/).
- Read how formatting fidelity, conflict checks, link repair, and recovery work in [Safety, Transactions, and Recovery](/mdrefit/concepts/safety-and-transactions/).
