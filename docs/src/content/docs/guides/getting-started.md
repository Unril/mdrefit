---
title: Getting Started
description: Install mdrefit and run your first Markdown query, preview, apply, and undo workflow.
---

Use `mdrefit query` to inspect Markdown files, headings and links. Preview edits before writing changes. The examples below use Project Atlas.

## Install mdrefit

Install [`uv`](https://docs.astral.sh/uv/). It can download Python 3.15 for you. Until the first PyPI release, install or run directly from Git, or use the root of a local checkout. The Git commands require Git on your `PATH` and access to the repository.

> [!WARNING]
> **Upgrading?** Opening an older, incompatible history database clears saved edits and undo data across all workspaces. Your Markdown files stay in place. [Finish any edits you need to apply or undo](/mdrefit/concepts/safety-and-transactions/#upgrading-to-retained-history) with the previous version first.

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

## Inspect a workspace

Run the examples from `atlas-demo`. If you installed `mdrefit`, use the commands as shown.

- **Run once.** In the [Run once command](#install-mdrefit), keep everything through the final `mdrefit`. Replace `--version` with the arguments from each example, starting with `query docs/setup.md -s tree`.
- **Local checkout.** Replace the leading `mdrefit` with `uv run --locked --project "/absolute/path/to/mdrefit" mdrefit`. Use the absolute path to your checkout.

mdrefit includes jq, a language for selecting and transforming data. The `-s` option tells mdrefit what to return. For example, `-s tree` shows the heading outline.

**See how the headings in `docs/setup.md` fit together.**

```sh
mdrefit query docs/setup.md -s tree
```

```text title="stdout"
setup.md
└── # Setup
    ├── ## Requirements
    └── ## Install
```

**List pages linking to `Install` in filename order.**

```sh
mdrefit query 'docs/setup.md/# Setup/## Install' -s '[.backlinks[].document] | sort[]'
```

```text title="stdout"
README.md
docs/guide.md
```

The brackets collect the filenames into a list. `sort[]` sorts it and emits one filename at a time. For source lines, use `-s '.backlinks[] | {document, line}' -F table`.

`.backlinks[]` finds links to the exact heading or file you name. To include links to headings anywhere in a file, query the file with `-s 'traverse | .backlinks[]'`. [Compare both queries](/mdrefit/guides/querying-with-jq/#find-incoming-links).

## Preview, apply, and undo an edit

`mdrefit prepare` saves a preview outside your workspace. It returns an eight-character edit ID. Your files stay unchanged until you apply the edit.

> [!WARNING]
> **Choose an unused filename for a rename.** If the destination is an existing Markdown document, applying the move [merges the documents](/mdrefit/guides/cli-workflows/#rename-a-file-or-directory) and removes the source file.

**Check incoming link repairs for a file rename.**

```sh
mdrefit prepare move docs/setup.md docs/install.md
```

```text title="stdout"
docs/guide.md (+1 -1, derived)
README.md (+1 -1, derived)
docs/setup.md -> docs/install.md (+0 -0, moved)
Prepared a1b2c3d4 · 3 files · +2 -2
```

The example ID `a1b2c3d4` is illustrative. Use your returned ID in place of `EDIT_ID`. Run `mdrefit query EDIT_ID -s '.diff' -F raw` to check the changes to incoming links. To write the changes, run `mdrefit apply EDIT_ID`. To reverse them, run `mdrefit undo EDIT_ID`.

See the [full rename and undo example](/mdrefit/guides/advanced-workflows/#rename-a-file-and-heading) or [find a saved edit](/mdrefit/concepts/safety-and-transactions/#choose-the-right-edit).

## Next steps

- [Move a folder and rename a heading in one edit](/mdrefit/guides/cli-workflows/#combine-operations-in-one-edit).
- [Find headings, metadata and links with jq](/mdrefit/guides/querying-with-jq/).
- Connect an AI coding client in [MCP Server Setup](/mdrefit/guides/mcp-setup/).
- Read how formatting fidelity, conflict checks, link repair, and recovery work in [Safety, Transactions, and Recovery](/mdrefit/concepts/safety-and-transactions/).
