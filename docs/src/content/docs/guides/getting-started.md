---
title: Getting Started
description: Install mdrefit and run your first Markdown query, preview, apply, and undo workflow.
---

Rename a heading in a scratch project, check that mdrefit repairs a link in another file, then undo the change.

## Install mdrefit

Install [`uv`](https://docs.astral.sh/uv/) and make sure Git is on your `PATH`. `uv` can download Python `3.15+` for you. The Git commands require access to the repository.

> [!NOTE]
> Ahead of `0.1.0` on PyPI, install from Git or run from the root of a local checkout. After publication you can use `uv tool install mdrefit` or `uvx mdrefit --version`.

If you're upgrading, [finish any edits you need to keep](/mdrefit/concepts/safety-and-transactions/#upgrading-to-retained-history) before opening older history with this version.

:::code-tabs{sync="install"}

```sh label="Install"
uv tool install --python 3.15 git+https://github.com/Unril/mdrefit
mdrefit --version
```

```sh label="Run once"
uvx --python 3.15 --from git+https://github.com/Unril/mdrefit mdrefit --version
```

```sh label="Checkout"
uv run --locked mdrefit --version
```

:::

## Create two linked files

The examples use the installed `mdrefit` command. For a one-off run, replace `mdrefit` with `uvx --python 3.15 --from git+https://github.com/Unril/mdrefit mdrefit`.

Create a fresh directory outside any ignored folders. Choose your shell below. If setup fails, stop and check the directory before continuing.

:::code-tabs{sync="shell"}

```sh label="POSIX shell or Git Bash"
mkdir mdrefit-demo && cd mdrefit-demo && \
  printf '# Setup\n\nInstall `uv` first.\n' > guide.md && \
  printf '# Docs\n\nStart with [Setup](guide.md#setup).\n' > index.md
```

```powershell label="PowerShell 7+"
New-Item -ItemType Directory -Path mdrefit-demo &&
  Set-Location -LiteralPath mdrefit-demo &&
  Set-Content guide.md -Encoding utf8NoBOM -Value '# Setup', '', 'Install `uv` first.' &&
  Set-Content index.md -Encoding utf8NoBOM -Value '# Docs', '', 'Start with [Setup](guide.md#setup).'
```

:::

## Inspect a workspace

Run the following commands in `mdrefit-demo`. If using a local checkout, run them from the checkout instead and replace `mdrefit` with `uv run --locked mdrefit -W /absolute/path/to/mdrefit-demo`.

Show the workspace tree with the first line of text below each heading. `-C 1` skips leading blank lines and keeps the tree format on a pipe.

```sh
$ mdrefit query -C 1
guide.md (3 lines)
└── 1:# Setup  L1-3
    │ Install `uv` first.
index.md (3 lines)
└── 1:# Docs  L1-3
    │ Start with [Setup](guide.md#setup).
```

Get the exact [virtual path](/mdrefit/concepts/virtual-paths/) of the heading for your edit. The part after `guide.md/` selects the section inside that file.

```sh
$ mdrefit query guide.md -s '.path' -F plain
guide.md
guide.md/# Setup
```

Check local links and `#fragment` anchors. Broken targets go to stdout and scan counts go to stderr. External URLs are never fetched.

```sh
mdrefit check-links
```

Look for `scanned=2 excluded=0 skipped=0`. If both files were excluded, start again outside the ignored directory. An empty list of broken links alone doesn't tell you whether mdrefit scanned the files.

See [exit codes](/mdrefit/reference/cli/#exit-codes) for broken links (`4`) and incomplete scans with no reported breakage (`5`).

## Preview, apply, and undo an edit

`mdrefit prepare` saves a preview outside your workspace. It returns an eight-character hexadecimal `edit_id`. Your files stay unchanged until you apply the edit.

1. Preview renaming `# Setup` to `# Installation`. Continue only if the preview lists both `guide.md` and `index.md`. The `derived` change repairs the link in `index.md`.

   ```sh
   $ mdrefit prepare update "guide.md/# Setup" --scope heading --old Setup --new Installation
   guide.md (+1 -1)
   index.md (+1 -1, derived)
   Prepared 145e5bb8 · 2 files · +2 -2 · 1 replacement
   ```

2. Enter the full ID from your preview in `RENAME_ID`. The other commands on this page use the same value. Inspect the diff. The link label stays `Setup` and the fragment changes to `#installation`.

   ```sh placeholder="RENAME_ID"
   mdrefit query RENAME_ID --view diff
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

3. If both changes look correct, apply the edit.

   ```sh placeholder="RENAME_ID"
   $ mdrefit apply RENAME_ID
   Applied RENAME_ID · 2 files · 1 replacement
   ```

4. To reverse the example, use the same ID. Check that the heading and link are back to `Setup` and `guide.md#setup`.

   ```sh placeholder="RENAME_ID"
   $ mdrefit undo RENAME_ID
   Undone RENAME_ID · 2 files · 1 replacement
   ```

   Run `mdrefit query -C 1` again and compare it with the original tree.

`mdrefit status -n 0` lists saved edits, newest first. CLI and MCP accept the full ID, a unique 3-7 character lowercase hex prefix or a position. `-1` selects the newest edit even after undo. [Use the full ID for retries and reapplication](/mdrefit/concepts/safety-and-transactions/#what-apply-and-undo-do).

## Example workspace

The folder moves and query examples use [Project Atlas](https://github.com/Unril/mdrefit/tree/main/tests/fixtures/workspace), a collection of linked guides, notes, images and metadata. Start in a separate directory. If you already have a checkout, start at its root and skip cloning.

```sh
git clone https://github.com/Unril/mdrefit && cd mdrefit
```

Inspect the sample from the checkout root without editing it.

```sh
uv run --locked mdrefit -W tests/fixtures/workspace query docs
```

For edits, **work in a disposable copy**. From the checkout root, choose a fresh destination outside the checkout. Stop if the copy fails.

:::code-tabs{sync="shell"}

```sh label="POSIX shell or Git Bash"
mkdir ../atlas-demo && cp -R tests/fixtures/workspace/. ../atlas-demo/ && cd ../atlas-demo
```

```powershell label="PowerShell 7+"
New-Item -ItemType Directory -Path ../atlas-demo &&
  Copy-Item -Path tests/fixtures/workspace/* -Destination ../atlas-demo -Recurse -Force &&
  Set-Location -LiteralPath ../atlas-demo
```

:::

Run the installed `mdrefit` from `atlas-demo`. Alternatively, stay in the checkout and use `uv run --locked mdrefit -W ../atlas-demo` in place of `mdrefit`. A query for `docs/index.md` should show `# Index`.

## Next steps

- [Move a folder and rename a heading in one edit](/mdrefit/guides/cli-workflows/#combine-operations-in-one-edit).
- [Find headings, metadata and links with jq](/mdrefit/guides/querying-with-jq/).
- Connect an AI coding client in [MCP Server Setup](/mdrefit/guides/mcp-setup/).
- Read how formatting fidelity, conflict checks, link repair, and recovery work in [Safety, Transactions, and Recovery](/mdrefit/concepts/safety-and-transactions/).
