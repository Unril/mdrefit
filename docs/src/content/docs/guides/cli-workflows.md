---
title: CLI Workflows
description: Recipes for querying Markdown with purejq, moving folders, merging documents, patching sections, composing shell pipelines, and checking links in CI.
sidebar:
  order: 2
---

This page collects everyday `mdrefit` CLI recipes. All examples use `mdrefit` directly; from a local checkout, prefix commands with `uv run --locked`.

## Query with built-in templates and purejq

`mdrefit query` embeds `purejq`, so you can filter and reshape Markdown records without installing `jq`. Output defaults to `tree` on a TTY (when `--template`, `--select`, and `--slurp` are omitted), `json` on a TTY for template/filter/slurp queries, and `ndjson` when piped (except `--slurp`, which defaults to `json`).

Run built-in templates for common inspections (the CLI accepts both `broken-links` as shown in `--help` and `broken_links` matching the MCP schema):

```sh
mdrefit query docs --template broken-links
mdrefit query docs --template links --select 'select(.kind == "image") | {source, target}'
mdrefit query "docs/guide.md/# Guide/## Setup" --template backlinks
mdrefit query docs --template frontmatter
```

Common query fields vary by entry `kind`:

| Entry kind | Fields |
| - | - |
| All entries | `path`, `kind`, `name`, `parent`, `fs_depth`, `heading_depth` |
| Files and documents | `stem`, `suffix`, `size` (non-Markdown files omit text/heading fields) |
| Documents | `frontmatter` (parsed YAML 1.2/TOML mapping or `null`), `content`, `body` (preamble), `links` |
| Sections | `document`, `title`, `slug`, `level`, `occurrence`, `line`, `end_line` (1-based inclusive), `body_start`, `body_end`, `content`, `body`, `links` |

Each item in `.links[]` (and rows emitted by `--template links` / `--template broken-links`) exposes:

| Field | Description |
| - | - |
| `source`, `document` | Owning section or document `VfsPath` and containing document path |
| `target`, `fragment` | Raw link destination string and optional `#fragment` slug |
| `resolved` | Resolved workspace `VfsPath`, or `null` for external/malformed targets |
| `kind` | `"link"`, `"image"`, or `"definition"` |
| `status` | `"ok"`, `"broken_file"`, `"broken_fragment"`, `"external"`, or `"skipped"` |
| `line` | 1-based source line number |

Filter nodes, bind variables, aggregate with `--slurp`, or emit metadata to stderr with `--meta`:

```sh
mdrefit query docs --heading-depth 0 --select 'select(.kind == "file" and .size <= 5242880) | {path, size}'
mdrefit query docs --template frontmatter --arg status draft --select 'select(.frontmatter.status == $status) | .path'
mdrefit query docs --heading-depth 0 --slurp --select 'map(select(.kind == "document")) | length'
mdrefit query docs --template links --meta -F table
```

Add `-e` / `--exit-status` to exit `3` when zero records match in scripts.

Extract a single section's raw Markdown (for example, to pipe into `bat` or another formatter):

```sh
mdrefit query "docs/guide.md/# Guide/## API" -F raw | bat -l md
```

## Move folders, merge documents, and copy sections

Link repair runs automatically on moves, copies, inserts, and heading renames. Pass `--no-repair-links` when you explicitly want to skip link rewriting.

Rename or move a folder with inbound backlink updates and outbound relative-link rebasing:

```sh
mdrefit prepare move docs/tutorials docs/guides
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

Move a section before a sibling heading inside the same or another document:

```sh
mdrefit prepare move "docs/guide.md/# Guide/## FAQ" "docs/guide.md/# Guide" --before "## Troubleshooting"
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

## Scoped updates, contextual edits, and V4A patches

Choose `--scope` on `mdrefit prepare update` to control where literal replacements match:

| `--scope` | Matches |
| - | - |
| `all` | Whole target text (headings, prose, code, and links; required for frontmatter) |
| `prose` | Prose text excluding code spans, fenced blocks, and link destinations |
| `body` | Section body excluding the heading line itself |
| `heading` | Heading text and/or H1--H6 level (repairs `#fragment` links by default) |
| `file_link` | Explicit local link destinations targeting workspace files |

Use contextual flags to disambiguate short replacements inside prose or a section body:

```sh
mdrefit prepare update "guide.md/# Guide/## Setup" --scope body --old foo --new bar --after-context " bar" --unique
```

Apply an atomic V4A-format patch (`@@ <heading>` hunk headers with `-`/`+` line changes) to a document or section body:

```sh
printf '@@ ## Installation\n-pip\n+uv\n' | mdrefit prepare patch guide.md # [!annotate] Each `@@ <heading>` hunk anchors inside that section; `-` removes a line and `+` inserts its replacement.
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

`mdrefit status` shows live and `busy=1` transactions ordered newest first (`-n 5` by default in table mode; all rows by default in `-F json`; `-n 0` shows all). Any `busy=1` (`MANUAL_RECOVERY`) row stays visible even beyond `-n`. Stack indices (`-1`, `-2`, ...) and unique 3--7 lowercase hex prefixes (for example `2e5` or `2e50`) are CLI-only interactive shorthand; use explicit 8-hex `edit_id`s in scripts, concurrent MCP sessions, and MCP tool calls (`apply -N` updates `updated_at`, promoting that row to `-1`).

## Audit links in CI

Run `check-links` against your docs tree (excluding generated or fixture paths with repeatable `-E` globs) and optionally format stderr errors as JSON with `--error-format json`:

```sh
mdrefit --error-format json check-links docs -E 'tests/fixtures/**'
```

In `-F json` mode, stdout is a plain JSON array of broken link objects and scan metadata goes to stderr.

| Exit | Meaning |
| -: | - |
| `0` | Success (or committed `apply` retry verified) |
| `1` | File, storage, store, symlink, or `MANUAL_RECOVERY` failure |
| `2` | Invalid input, CLI flag, glob, or `VfsPath` |
| `3` | Conflict (`FILE_CHANGED`, `UNDO_FILE_CHANGED`, `EDIT_EXPIRED`, `WORKSPACE_BUSY`), or zero matches with `-e` |
| `4` | Broken local links found (takes precedence over exit `5`) |
| `5` | Incomplete link scan (skipped files), with zero broken links found |
| `130` | Interrupted (`SIGINT`) |

See the full auto-generated [CLI Reference](/mdrefit/reference/cli/) for every command, flag, and default.
