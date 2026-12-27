---
title: Getting Started
description: Install mdrefit and run your first Markdown query, preview, apply, and undo workflow.
sidebar:
  order: 1
---

Rename a heading in a scratch project, check that mdrefit repairs a link in another file, then undo the change.

## Prerequisites

- [`uv`](https://docs.astral.sh/uv/) can download and manage Python `3.15+` for `mdrefit`.
- For the Git commands below, install Git on your `PATH` and make sure you can access the repository.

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

The examples use the installed `mdrefit` command. For a one-off run, replace `mdrefit` with `uvx --python 3.15 --from git+https://github.com/Unril/mdrefit mdrefit`.

Use a POSIX shell such as Git Bash on Windows. Create a fresh directory outside any ignored folders. If any step fails, stop and check the directory before continuing.

```sh
mkdir mdrefit-demo && cd mdrefit-demo && \
  printf '# Setup\n\nInstall `uv` first.\n' > guide.md && \
  printf '# Docs\n\nStart with [Setup](guide.md#setup).\n' > index.md
```

Run the following commands in `mdrefit-demo`. If using a local checkout, run them from the checkout instead and replace `mdrefit` with `uv run --locked mdrefit -W /absolute/path/to/mdrefit-demo`.

The first query shows the workspace tree and the first line of text below each heading. `-C 1` skips leading blank lines and keeps the tree format on a pipe. The second query prints paths you can pass to `prepare`.

```sh
mdrefit query -C 1
mdrefit query guide.md -s '.path' -F raw
```

Check local links and `#fragment` anchors. The two example files should pass. Broken targets go to stdout and scan metadata goes to stderr. External URLs are never fetched.

```sh
mdrefit check-links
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

Escape literal `/`, `\`, `[` and `]` inside a heading title with a backslash (`\`), or copy the path from the query above.

## Preview, apply, and undo an edit

`mdrefit prepare` saves a preview outside your workspace. It returns an eight-character hexadecimal `edit_id`. Your files stay unchanged until you apply the edit.

1. In the [demo workspace](#inspect-a-workspace), preview renaming `# Setup` to `# Installation`. Check that the preview includes the link in `index.md`. Stop here if preparation fails.

   ```sh
   $ mdrefit prepare update "guide.md/# Setup" --scope heading --old Setup --new Installation
   guide.md (+1 -1)
   # [!callout /derived/] Link repair in `index.md` is planned automatically.
   index.md (+1 -1, derived)
   replacements: 1
   Stats: +2 -2 lines
   Apply preview · Edit ID: 145e5bb8
   ```

2. The default preview lists files. Inspect the changed lines with the command below. Substitute your own ID for `145e5bb8` here and in the remaining commands. The excerpt below shows the two file diffs.

   ```sh
   mdrefit prepare 145e5bb8 --diff full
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

3. If both changes look correct, apply the review.

   ```sh
   $ mdrefit apply 145e5bb8
   Applied: 2 modified
   Replacements: 1
   Edit ID: 145e5bb8
   ```

4. To reverse the example, use the same ID. Check that the heading and link are back to `Setup` and `guide.md#setup`.

   ```sh
   $ mdrefit undo 145e5bb8
   Undone: 2 modified
   Replacements: 1
   Edit ID: 145e5bb8
   ```

`mdrefit status -n 0` lists all available edits. CLI and MCP accept the full ID, a unique 3–7 character lowercase hex prefix or a position. `-1` selects the most recently updated entry. Undo removes the entry, so [retry with the full ID](/mdrefit/concepts/safety-and-transactions/#current-behavior).

## Next steps

- Master built-in `jq` filters, templates, frontmatter queries, and `--slurp` aggregations in [Querying with jq](/mdrefit/guides/querying-with-jq/).
- Learn recipes for moves, merges, patches, shell pipelines, and GitHub Actions CI in [CLI Workflows](/mdrefit/guides/cli-workflows/).
- Connect an AI coding client in [MCP Server Setup](/mdrefit/guides/mcp-setup/).
- Read how formatting fidelity, conflict checks, link repair, and recovery work in [Safety, Transactions, and Recovery](/mdrefit/concepts/safety-and-transactions/).
