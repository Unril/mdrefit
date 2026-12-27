---
title: CLI Workflows
description: Recipes for querying Markdown with built-in jq filters, renaming files and folders, merging documents, patching sections, composing shell pipelines, and checking links in CI.
sidebar:
  order: 3
---

Each `prepare` example is independent. It reads the current workspace and saves a preview. Review the result and [apply its ID](/mdrefit/guides/getting-started/#preview-apply-and-undo-an-edit) before another command can see the change. From a local checkout, prefix commands with `uv run --locked`.

## Query with built-in templates and `jq`

Before moving a section, copy its exact path and check which pages link to it. Substitute a path from the first command in the second.

```sh
mdrefit query docs/guide.md -s '.path' -F raw
mdrefit query "docs/guide.md/# Guide/## Setup" --template backlinks
```

See [Querying with jq](/mdrefit/guides/querying-with-jq/) for all fields, templates and filters.

## Move, rename, extract, merge, copy, and remove

Link repair runs automatically on moves, copies, inserts, and heading renames. Pass `--no-repair-links` when you explicitly want to skip link rewriting.

**Check the destination before a rename.** `mdrefit prepare move a.md --to b.md` and `mdrefit prepare move a.md b.md` are equivalent. For a rename, choose a vacant path. If `b.md` is an existing Markdown document, check the merge warning for the source and destination. A merge can add a heading without mentioning it in the warning. Run `mdrefit prepare EDIT_ID --diff full` with the returned ID and inspect the resulting headings before applying. Applying the move removes `a.md`.

| Destination | What happens |
| - | - |
| Vacant path | Rename the source or create a copy at that path. |
| Existing directory | Place the source under its original name inside the directory. |
| Existing Markdown document | Merge the source document or the folder's eligible direct Markdown files into the receiver. A move removes the merged files. A copy keeps them. |

These renames assume vacant destinations.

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

To merge into an **existing** `handbook.md`, review which direct Markdown files will disappear from `docs/notes` on apply. Assets and subdirectories stay behind. Source frontmatter blocks a document merge unless you allow mdrefit to discard it with `--drop-donor-frontmatter`. This applies to document and folder merges only.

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

Choose the example that matches the current file. Use `@frontmatter.toml` and TOML content for a TOML block.

```sh
# Insert only when guide.md has no frontmatter.
printf 'title: Guide\nstatus: draft\n' | mdrefit prepare insert guide.md/@frontmatter.yaml

# Update an existing YAML block containing "status: draft".
mdrefit prepare update guide.md/@frontmatter.yaml --scope all --old "status: draft" --new "status: published"

# Remove an existing YAML block.
mdrefit prepare remove guide.md/@frontmatter.yaml
```

## Scoped updates, contextual edits, and section patches

Supply `--old` to replace every eligible occurrence. Choose `--scope` to control where mdrefit looks.

| `--scope` | Matches |
| - | - |
| `all` | Document after frontmatter or a section subtree, including code and links. Heading structure must stay intact. |
| `prose` | Prose and visible link labels. Excludes headings, code and link destinations. Requires `--old`. |
| `body` | Document preamble or the section's own text before the first child heading |
| `heading` | Heading text and/or H1–H6 level (repairs `#fragment` links by default) |
| `file_link` | Pass workspace-relative paths for `--old` and `--new`. The existing query string and fragment stay intact. |

For frontmatter, target the metadata node explicitly and use `body` or `all`.

**Omitting `--old` replaces the whole selected fragment.** Use `body` to keep a section's heading and children. Use `heading` for a complete heading. With `all`, omitting `--old` works on a document or metadata node, never a section.

```sh
printf 'Run `uv sync` to install dependencies.\n' | mdrefit prepare update "guide.md/# Guide/## Setup" --scope body --new-file -

# A context flag requires exactly one match.
mdrefit prepare update "guide.md/# Guide/## Setup" --scope body --old foo --new bar --after-context " bar"
```

Preview a V4A patch against a document or section body. All hunks must match before the edit can be applied. In this example, `-pip` matches a line containing only `pip` after `## Installation`. It leaves a line such as `pip install uv` alone.

```sh
# [!callout /@@ ## Installation/] Each hunk anchors inside that heading; `-` removes a line and `+` inserts its replacement.
printf '@@ ## Installation\n-pip\n+uv\n' | mdrefit prepare patch guide.md
```

## Compose shell pipelines

Pipe virtual paths from `query` to `--from-json -` to preserve escaping and whitespace. If the producer fails, stop. A preview based on partial input may omit targets.

Move drafts under `archive/`, preserving the directory structure so files with the same name stay distinct.

```sh
mdrefit query docs --template frontmatter \
  -s 'select(.frontmatter.status == "draft") | {source: .path, destination: ("archive/" + .path)}' \
  | mdrefit prepare move --from-json -
```

To keep the originals, change the last command to `mdrefit prepare copy --from-json -`. Both CLI commands accept one destination per source. MCP `copy` takes one shared destination.

Gather only H2 sections titled `FAQ` into a vacant `docs/faq.md`. One section becomes the H1. Several sections become H2s under a new `# faq` heading. Check their order and any warnings about reference definitions left in the original files.

```sh
mdrefit query docs -F ndjson -s 'select(.level == 2 and .title == "FAQ") | .path' \
  | mdrefit prepare move --from-json - --to docs/faq.md
```

Find Markdown files with `rg` and replace the term in prose. In this multi-document replacement, a file with matches only in code is skipped. With `--unique` or either context flag, every target must have exactly one eligible match or the entire request fails.

```sh
rg -l -g '*.md' 'OldTool' docs \
  | mdrefit prepare update --from-lines - --scope prose --old OldTool --new mdrefit
```

> [!TIP]
> `--from-lines -` removes LF or CRLF and skips empty lines. It preserves surrounding spaces. Trim them in the producer if needed. Use virtual paths such as `docs/\[draft\].md` for a file named `docs/[draft].md`. The JSON route above preserves escaping automatically. On Windows, pass `--path-separator /` to `rg` or `fd`.

Select non-Markdown assets within the 5 MiB file limit. The group must also fit the [20 MiB undo limit](/mdrefit/concepts/safety-and-transactions/#size-limits).

```sh
mdrefit query docs/assets --heading-depth 0 -F ndjson -s 'select(.kind == "file" and .size <= 5242880) | .path' \
  | mdrefit prepare remove --from-json -
```

## Inspect previews, recent edits, and export patches

Run `mdrefit status` to find your full ID and substitute it for `2e50d8e9`. Table output defaults to five entries plus any other flagged edits. JSON defaults to all entries. Use `-n 0` for the full list.

Start with `files` (the default) to see all affected paths, including link repairs. Use `ops` for individual changes or `stats` for totals. Check the label beside the ID. `Apply preview` shows the proposed edit and `Undo preview` shows its reversal. JSON calls these modes `preview` and `undo_preview`.

**Review the whole edit before applying or undoing.** Substitute an affected path for `docs/index.md`. For a move, either path includes the rename and its link changes. If `--file` hides other paths, a warning gives the count shown. The totals and the action still cover the whole edit. Omit `--file` for `stats` or patch export.

```sh
mdrefit prepare 2e50d8e9 --diff files
mdrefit prepare 2e50d8e9 --diff full --file docs/index.md --max-lines 80
mdrefit prepare 2e50d8e9 -F patch > edit.patch
```

`trimmed` and `full` default to 40 diff lines. The last command sends an uncapped unified diff to stdout and the ID, direction and warnings to stderr.

Patch export rejects file filters, line limits, binary content changes and explicit directory entries. Moving a tree that contains even one empty subfolder also fails export before writing any patch, in either direction. A tree fully represented by file renames can still be exported.

Use the saved ID when publishing the exact change matters. The text diff normalizes CRLF and omits the UTF-8 byte order mark.

`prepare patch` accepts [V4A input](#scoped-updates-contextual-edits-and-section-patches) and cannot read the exported unified diff. See [Incomplete edits](/mdrefit/concepts/safety-and-transactions/#incomplete-edits) if publication fails.

## Audit links in CI

Run `check-links` against your docs tree. Each `-E` glob is relative to the workspace root, even when the scan starts at `docs`. Use `docs/tests/fixtures/**` to skip that directory. The shorter `fixtures/**` misses it. Add `--error-format json` for JSON errors on stderr.

```sh
mdrefit --error-format json check-links docs -E 'docs/tests/fixtures/**' -F json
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
        run: uvx --from git+https://github.com/Unril/mdrefit mdrefit check-links docs -E 'docs/tests/fixtures/**'
```

`check-links` exits `0` when all local links are valid, `4` when broken links are found, and `5` when files were skipped with zero broken links. See the full auto-generated [CLI Reference](/mdrefit/reference/cli/) (including the complete [exit-code table](/mdrefit/reference/cli/#exit-codes)) for every command, flag, and default.
