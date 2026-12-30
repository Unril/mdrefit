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

<!-- examples:setup -->

:::code-tabs{sync="shell"}

```sh label="POSIX shell or Git Bash"
mkdir mdrefit-demo && cd mdrefit-demo && \
  printf '%s\n' '# Setup' '' 'Install `uv` first.' > guide.md && \
  printf '%s\n' '# Docs' '' 'Start with [Setup](guide.md#setup).' > index.md
```

```powershell label="PowerShell 7+"
New-Item -ItemType Directory -Path mdrefit-demo &&
  Set-Location -LiteralPath mdrefit-demo &&
  Set-Content -LiteralPath 'guide.md' -Encoding utf8NoBOM -NoNewline -Value ('# Setup', '', 'Install `uv` first.', '' -join "`n") &&
  Set-Content -LiteralPath 'index.md' -Encoding utf8NoBOM -NoNewline -Value ('# Docs', '', 'Start with [Setup](guide.md#setup).', '' -join "`n")
```

:::

<!-- /examples -->

## Inspect a workspace

Run the following commands in `mdrefit-demo`. If using a local checkout, run them from the checkout instead and replace `mdrefit` with `uv run --locked mdrefit -W /absolute/path/to/mdrefit-demo`.

Use the heading’s [virtual path](/mdrefit/concepts/virtual-paths/) in the edit below.

<!-- examples:inspect -->

**Before** — `index.md` links to the Setup heading in `guide.md`.

List the files in the workspace.

```sh
mdrefit query -F text
```

```text title="stdout"
guide.md
index.md
```

Read the guide exactly as stored.

```sh
mdrefit query guide.md
```

```text title="stdout"
# Setup

Install `uv` first.
```

Find the heading’s virtual path. The part after `guide.md/` selects the section inside the file.

```sh
mdrefit query guide.md -s 'walk | .path' -F plain
```

```text title="stdout"
guide.md
guide.md/# Setup
```

Check local links and heading anchors. External URLs are never fetched.

```sh
mdrefit query -s '.audit.broken[]' --fail-if-any -F ndjson
```

```text title="stderr"
meta: scanned=2 excluded=0 skipped=0 total=0
```

Broken targets go to stdout and scan counts go to stderr.

<!-- /examples -->

Look for `scanned=2 excluded=0 skipped=0`. If both files were excluded, start again outside the ignored directory. An empty list of broken links alone doesn't tell you whether mdrefit scanned the files.

See [exit codes](/mdrefit/reference/cli/#exit-codes) for broken links (`4`) and incomplete scans with no reported breakage (`5`).

## Preview, apply, and undo an edit

`mdrefit prepare` saves a preview outside your workspace. It returns an eight-character hexadecimal `edit_id`. Your files stay unchanged until you apply the edit.

<!-- examples:edit -->

**Before** — `index.md` links to the Setup heading in `guide.md`.

Preview renaming `# Setup` to `# Installation`.

```sh
mdrefit prepare update "guide.md/# Setup" --scope heading --old Setup --new Installation
```

```text title="stdout"
guide.md (+1 -1)
index.md (+1 -1, derived)
Prepared TUTORIAL_ID · 2 files · +2 -2 · 1 replacement
```

**After** — Check that the preview lists both files. The `derived` change repairs the link in `index.md`.

Enter the full ID from the preview in `TUTORIAL_ID`. Check that the label stays `Setup` and the fragment becomes `#installation`.

```sh placeholder="TUTORIAL_ID"
mdrefit query TUTORIAL_ID -s '.diff' -F raw
```

<!-- dprint-ignore -->
```diff title="stdout"
diff --git a/guide.md b/guide.md
--- a/guide.md
+++ b/guide.md
@@ -1,3 +1,3 @@
-# Setup
+# Installation

 Install `uv` first.
diff --git a/index.md b/index.md
--- a/index.md
+++ b/index.md
@@ -1,3 +1,3 @@
 # Docs

-Start with [Setup](guide.md#setup).
+Start with [Setup](guide.md#installation).
```

```text title="stderr"
warning: Applying this edit changes 2 files.
Apply preview · Edit ID: TUTORIAL_ID
```

If both changes look correct, apply the edit.

```sh placeholder="TUTORIAL_ID"
mdrefit apply TUTORIAL_ID
```

```text title="stdout"
Applied TUTORIAL_ID · 2 files · 1 replacement
```

Reverse both changes with the same ID.

```sh placeholder="TUTORIAL_ID"
mdrefit undo TUTORIAL_ID
```

```text title="stdout"
Undone TUTORIAL_ID · 2 files · 1 replacement
```

Verify the original heading.

```sh
mdrefit query guide.md
```

```text title="stdout"
# Setup

Install `uv` first.
```

Verify the restored link target.

```sh
mdrefit query index.md
```

```text title="stdout"
# Docs

Start with [Setup](guide.md#setup).
```

<!-- /examples -->

Run `mdrefit status -n 0` to list saved edits newest first. See [Choose the right edit](/mdrefit/concepts/safety-and-transactions/#choose-the-right-edit) for prefixes, `-1` positions and retry rules.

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
