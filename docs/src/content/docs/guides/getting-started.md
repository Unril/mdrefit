---
title: Getting Started
description: Install mdrefit and run your first Markdown query, preview, apply, and undo workflow.
---

mdrefit treats a Markdown file as a tree of sections. You can address a heading inside a file, preview a rename and check the links it repairs before writing either file. This tutorial uses two small files and ends by undoing the edit.

## Install mdrefit

Install [`uv`](https://docs.astral.sh/uv/). It can download Python 3.15 for you. Until the first PyPI release, install or run directly from Git, or use the root of a local checkout. The Git commands require Git on your `PATH` and access to the repository.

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

**After 0.1.0 is published on PyPI**, install with `uv tool install --python 3.15 mdrefit` or try it once with `uvx --python 3.15 mdrefit --version`.

## Create two linked files

Start outside the mdrefit checkout and any ignored folders. Choose your shell below. The commands create `mdrefit-demo`, enter it and write two files. If setup fails, stop and check the directory before continuing.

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

Stay in `mdrefit-demo` for the rest of the tutorial. If you installed mdrefit, run the commands as shown. Otherwise, replace the first `mdrefit` in each command with the prefix for your setup.

- **Local checkout.** `uv run --locked --project "/absolute/path/to/mdrefit" mdrefit`. Use the path to the checkout. [`--project`](https://docs.astral.sh/uv/reference/cli/#uv-run--project) leaves the working directory in `mdrefit-demo`.
- **Run once from Git.** `uvx --python 3.15 --from git+https://github.com/Unril/mdrefit mdrefit`.
- **Run once after the PyPI release.** `uvx --python 3.15 mdrefit`.

`query` lists a directory’s immediate children or reads the text at a file or [section path](/mdrefit/concepts/virtual-paths/). Add `-s` to [query the node with jq](/mdrefit/guides/querying-with-jq/#how-to-read-a-query). These examples show [terminal output](/mdrefit/reference/output-formats/). Results appear under `stdout` and diagnostics under `stderr`.

<!-- examples:inspect -->

List the files in the workspace.

```sh
mdrefit query
```

```text title="stdout"
guide.md
index.md
```

Read the guide exactly as stored.

```sh
mdrefit query guide.md -F raw
```

```text title="stdout"
# Setup

Install `uv` first.
```

Ask jq for two fields of the document node. A live query with `-F json` collects the results in one array. The terminal fits short arrays on one line.

```sh
mdrefit query guide.md -s '{kind, path}' -F json
```

<!-- dprint-ignore -->
```json title="stdout"
[{"kind": "document", "path": "guide.md"}]
```

Find the heading’s virtual path. `traverse` visits the document and its contents. `.path` prints each address.

```sh
mdrefit query guide.md -s 'traverse | .path'
```

```text title="stdout"
guide.md
guide.md/# Setup
```

Copy the section path and quote it so the shell keeps the space and `#`. This section happens to fill the whole file.

```sh
mdrefit query 'guide.md/# Setup'
```

```text title="stdout"
# Setup

Install `uv` first.
```

Find the file that links to Setup. `.backlinks[]` gives you each incoming link and `.document` reads its source filename.

```sh
mdrefit query 'guide.md/# Setup' -s '.backlinks[].document'
```

```text title="stdout"
index.md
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

Run the same diff query after applying. It now previews undo. Look for the original heading and link on the `+` lines.

```sh placeholder="TUTORIAL_ID"
mdrefit query TUTORIAL_ID -s '.diff' -F raw
```

<!-- dprint-ignore -->
```diff title="stdout (selected lines)"
-# Installation
+# Setup
-Start with [Setup](guide.md#installation).
+Start with [Setup](guide.md#setup).
```

```text title="stderr"
warning: Undoing this edit changes 2 files.
Undo preview · Edit ID: TUTORIAL_ID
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

Stay in `atlas-demo`. Run `mdrefit query docs/index.md` using the [same command prefix](#inspect-a-workspace) as in the tutorial. Look for `# Index`.

## Next steps

- [Move a folder and rename a heading in one edit](/mdrefit/guides/cli-workflows/#combine-operations-in-one-edit).
- [Find headings, metadata and links with jq](/mdrefit/guides/querying-with-jq/).
- Connect an AI coding client in [MCP Server Setup](/mdrefit/guides/mcp-setup/).
- Read how formatting fidelity, conflict checks, link repair, and recovery work in [Safety, Transactions, and Recovery](/mdrefit/concepts/safety-and-transactions/).
