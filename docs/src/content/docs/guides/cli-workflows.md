---
title: CLI Workflows
description: Recipes for querying Markdown with built-in jq filters, renaming files and folders, merging documents, patching sections, composing shell pipelines, and checking links in CI.
sidebar:
  order: 3
---

This page collects everyday `mdrefit` CLI recipes. All examples invoke `mdrefit` directly; from a local checkout, prefix commands with `uv run --locked`.

## Query with built-in templates and `jq`

`mdrefit query` includes a built-in `jq` engine (no external `jq` install needed) for inspecting files, headings, frontmatter, links, and backlinks. See [Querying with jq](/mdrefit/guides/querying-with-jq/) for the full node schema, templates, `--slurp` aggregations, and recipes.

Quick reminders before running edits:

```sh
# Print exact virtual paths (VfsPath) in a document
mdrefit query docs/guide.md -s '.path'

# Audit broken links, images, backlinks, or frontmatter with built-in templates
mdrefit query docs --template broken-links
mdrefit query "docs/guide.md/# Guide/## Setup" --template backlinks
mdrefit query docs --template frontmatter --arg status draft -s 'select(.frontmatter.status == $status) | .path'

# Extract one section's raw Markdown
mdrefit query "docs/guide.md/# Guide/## API" -F raw | bat -l md
```

## Move, rename, extract, merge, copy, and remove

Link repair runs automatically on moves, copies, inserts, and heading renames. Pass `--no-repair-links` when you explicitly want to skip link rewriting.

Rename a single file or move an entire folder with automatic inbound backlink updates and outbound relative-link rebasing:

```sh
mdrefit prepare move docs/old-guide.md docs/new-guide.md
mdrefit prepare move docs/tutorials docs/guides
```

Extract a section into a new file (passing an existing directory derives `<slug>.md` automatically, such as `docs/guides/setup.md`):

```sh
mdrefit prepare move "docs/guide.md/# Guide/## Setup" docs/guides
```

Reorder a section before a sibling heading inside the same or another document:

```sh
mdrefit prepare move "docs/guide.md/# Guide/## FAQ" "docs/guide.md/# Guide" --before "## Troubleshooting"
```

Merge all direct Markdown files from a folder into one document, dropping frontmatter from the merged-in files:

```sh
mdrefit prepare move docs/notes handbook.md --drop-donor-frontmatter
```

Copy a section, document, file, directory, or frontmatter node into another location (creating vacant destinations and rebasing relative outbound links automatically):

```sh
mdrefit prepare copy "docs/guide.md/# Guide/## Setup" docs/tutorials/setup.md
mdrefit prepare copy docs/guide.md guides/guide-copy.md
```

Remove a single section, file, directory, or frontmatter block:

```sh
mdrefit prepare remove "docs/guide.md/# Guide/## Deprecated"
```

## Insert sections and manage frontmatter

Insert Markdown before a sibling anchor using stdin:

```sh
printf '### Tips\n\nUse uv.\n' | mdrefit prepare insert "guide.md/# Guide/## Setup" --before "### Steps"
```

Create, update, and remove YAML frontmatter via the `@frontmatter.yaml` virtual node (use `@frontmatter.toml` for TOML frontmatter):

```sh
printf 'title: Guide\nstatus: draft\n' | mdrefit prepare insert guide.md/@frontmatter.yaml
mdrefit prepare update guide.md/@frontmatter.yaml --scope all --old "status: draft" --new "status: published"
mdrefit prepare remove guide.md/@frontmatter.yaml
```

## Scoped updates, contextual edits, and section patches

Choose `--scope` on `mdrefit prepare update` to control where literal replacements match:

| `--scope` | Matches |
| - | - |
| `all` | Whole target text (headings, prose, code, and links; required for frontmatter) |
| `prose` | Prose text excluding code spans, fenced blocks, and link destinations |
| `body` | Section body excluding the heading line itself |
| `heading` | Heading text and/or H1--H6 level (repairs `#fragment` links by default) |
| `file_link` | Explicit local link destinations targeting workspace files |

Omit `--old` to replace an entire section body, or use contextual flags to disambiguate short replacements inside prose or a section body:

```sh
printf 'Run `uv sync` to install dependencies.\n' | mdrefit prepare update "guide.md/# Guide/## Setup" --scope body --new-file -
mdrefit prepare update "guide.md/# Guide/## Setup" --scope body --old foo --new bar --after-context " bar" --unique
```

Apply an atomic section-anchored patch (`@@ <heading>` hunk headers with `-`/`+` line changes, V4A format) to a document or section body:

```sh
# [!callout /@@ ## Installation/] Each hunk anchors inside that heading; `-` removes a line and `+` inserts its replacement.
printf '@@ ## Installation\n-pip\n+uv\n' | mdrefit prepare patch guide.md
```

## Compose shell pipelines

Pipe `mdrefit query` directly into `prepare` subcommands with `--from-json -`, or pipe file lists from `rg`/`fd` with `--from-lines -`.

Move draft documents to `archive/` using frontmatter metadata:

```sh
mdrefit query docs --template frontmatter \
  -s 'select(.frontmatter.status == "draft") | {source: .path, destination: ("archive/" + (.path | split("/") | last))}' \
  | mdrefit prepare move --from-json -
```

Gather every `FAQ` section across a folder into one document:

```sh
mdrefit query docs -s 'select(.kind == "section" and .title == "FAQ")' \
  | mdrefit prepare move --from-json - --to docs/faq.md
```

Replace a term across every file reported by `rg`:

```sh
rg -l 'OldTool' docs \
  | mdrefit prepare update --from-lines - --scope prose --old OldTool --new mdrefit
```

> [!TIP]
> On Windows, pass `--path-separator /` to `rg` or `fd` when piping paths into `mdrefit`, because `VfsPath` uses forward slashes.

Remove files under `docs/assets` while excluding files above the `5 MiB` (`5242880`-byte) undo cap:

```sh
mdrefit query docs/assets --heading-depth 0 -s 'select(.kind == "file" and .size <= 5242880)' \
  | mdrefit prepare remove --from-json -
```

## Inspect previews, recent edits, and export patches

Tune preview detail with `--diff stats|files|ops|trimmed|full` (default `files`), filter entries with repeatable `--file`, override the default 40-line cap with `--max-lines`, or export an uncolored unified diff suitable for `git apply`:

```sh
mdrefit status
mdrefit status -n 0
mdrefit prepare -1 --diff full --file docs/guide.md --max-lines 80
mdrefit prepare -1 -F patch > edit.patch
mdrefit apply -1
mdrefit undo -1
```

`mdrefit status` shows live and unfinished `MANUAL_RECOVERY` (`busy`) transactions ordered newest first (`-n 5` by default in table mode; all rows by default in `-F json`; `-n 0` shows all). Unfinished recovery rows stay visible even beyond `-n`. Stack indices (`-1`, `-2`, ...) and unique 3--7 lowercase hex prefixes (for example `2e5` or `2e50`) are CLI-only interactive shorthand; use explicit 8-hex `edit_id`s in scripts, concurrent MCP sessions, and MCP tool calls (`apply -N` updates `updated_at`, promoting that row to `-1`).

## Audit links in CI

Run `check-links` against your docs tree (excluding generated or fixture paths with repeatable `-E` globs) and optionally format stderr errors as JSON with `--error-format json`:

```sh
mdrefit --error-format json check-links docs -E 'tests/fixtures/**'
```

In `-F json` mode, stdout is a plain JSON array of broken link objects and scan metadata goes to stderr.

Drop-in GitHub Actions workflow for checking local links on pull requests and pushes:

```yaml title=".github/workflows/links.yml"
name: Check Markdown links

on:
  pull_request:
  push:
    branches: [main]

permissions:
  contents: read

jobs:
  links:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v5
        with:
          python-version: "3.15"
      - name: Check local Markdown links
        run: uvx --from git+https://github.com/Unril/mdrefit mdrefit check-links docs -E 'tests/fixtures/**'
```

`check-links` exits `0` when all local links are valid, `4` when broken links are found, and `5` when files were skipped with zero broken links. See the full auto-generated [CLI Reference](/mdrefit/reference/cli/) (including the complete [exit-code table](/mdrefit/reference/cli/#exit-codes)) for every command, flag, and default.
