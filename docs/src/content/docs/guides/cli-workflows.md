---
title: CLI Workflows
description: Move files, split and merge documents, update frontmatter, export patches and check links in CI.
---

Run these independent recipes in a fresh copy of [Project Atlas](/mdrefit/guides/getting-started/#example-workspace). Multiline commands and pipelines use POSIX shell syntax.

`prepare` saves a preview. It leaves the workspace unchanged until you [review and apply the edit](/mdrefit/guides/getting-started/#preview-apply-and-undo-an-edit). To build on an earlier step without applying it first, [combine the steps](#combine-operations-in-one-edit).

## Find sections and incoming links

Before moving a section, find its [virtual path](/mdrefit/concepts/virtual-paths/).

```sh examples="list-sections"
mdrefit query docs/setup.md -s 'walk_nodes | sections | .path' -F plain
```

```text
docs/setup.md/# Setup
docs/setup.md/# Setup/## Requirements
docs/setup.md/# Setup/## Install
```

Copy a path from the result to check which pages link to that heading.

```sh
$ mdrefit query "docs/setup.md/# Setup/## Install" -s '.backlinks[].document' -F plain
docs/guide.md
README.md
```

See [Querying with jq](/mdrefit/guides/querying-with-jq/) for examples and the [query reference](/mdrefit/reference/query-fields/) for fields and helpers.

## Rename a file or directory

Link repair runs automatically on moves, copies, inserts, and heading renames. Pass `--no-repair-links` when you explicitly want to skip link rewriting.

> [!WARNING]
> **Check the destination before a rename.** If `b.md` already exists as a Markdown document, `mdrefit prepare move a.md b.md` previews a [merge](#merge-documents). Applying it removes `a.md`. Adding `--to` does not change this behavior.

| Destination | What happens |
| - | - |
| Vacant path | Rename the source or create a copy at that path. |
| Existing directory | Keep a file or folder's original name inside the directory. A section gets a filename derived from its heading. |
| Existing Markdown document | Merge the source document or the folder's eligible direct Markdown files into the receiver. A move removes the merged files. A copy keeps them. |

Rename one file to a vacant path. In Atlas, the preview also lists link repairs in `docs/guide.md` and `README.md`.

```sh
mdrefit prepare move docs/setup.md docs/install.md
```

Or rename an entire directory.

```sh
mdrefit prepare move docs/tutorials docs/guides
```

## Extract a section into a new document

Pass an existing directory to derive a filename from the heading. Here `First steps` becomes `docs/tutorials/first-steps.md`. To choose another name, supply the vacant file path instead.

```sh
mdrefit prepare move "docs/guide.md/# Guide/## First steps" docs/tutorials
```

## Reorder sections

Give the destination parent and the name of the sibling that should follow the moved section. This puts `Before sharing` first. The parent can also be in another document.

```sh examples="reorder-section"
mdrefit prepare move 'docs/guide.md/# Guide/## Before sharing' 'docs/guide.md/# Guide' --before '## First steps'
```

## Merge documents

Move a folder into an **existing** Markdown document. mdrefit appends eligible Markdown files directly inside the folder in case-sensitive filename order, before any closing reference definitions. In Atlas, the order is `first-note.md`, `index.md`, then `organize.md`. Applying the move removes those files from `docs/tutorials`. Assets and subdirectories stay behind.

```sh
mdrefit prepare move docs/tutorials docs/guide.md
```

Ignored files stay in place unless they match `--include-ignored`. See [Virtual Paths](/mdrefit/concepts/virtual-paths/) for how naming an ignored folder opts into that directory while nested `.gitignore` rules still apply. Check which files the preview removes before applying.

Frontmatter merges in the same order. For each top-level key, the last file that defines it wins, replacing the entire value. Other destination keys survive. All frontmatter must use the same format. Check the merge warnings and review `mdrefit query EDIT_ID -s '.diff' -F raw` before applying.

To discard source metadata, remove it in the same edit before moving the document.

```sh
mdrefit prepare remove docs/operations.md/@frontmatter.yaml + move docs/operations.md --to docs/guide.md
```

## Copy content

Copy a section into a new file and keep the original. mdrefit adjusts relative links for the new location.

```sh examples="copy-section"
mdrefit prepare copy 'docs/guide.md/# Guide/## First steps' docs/tutorials/first-steps.md
```

Copy also works on documents, other files, directories, frontmatter and closing reference blocks. To copy an entire document, give its path without the headings.

```sh
mdrefit prepare copy docs/guide.md guides/guide-copy.md
```

## Remove content

Remove a section and its descendants. Check the preview for warnings about links that would lose their targets. You can also remove files, directories, frontmatter and closing reference blocks.

```sh examples="remove-section"
mdrefit prepare remove 'docs/guide.md/# Guide/## Before sharing'
```

## Combine operations in one edit

Separate steps with a standalone `+`. Each step sees all earlier changes, including link repairs. For example, rename a file and then change the Install heading at its new path.

```sh examples="rename-and-update"
mdrefit prepare move docs/setup.md docs/install.md + update 'docs/install.md/# Setup/## Install' --scope heading --old Install --new Installation
```

Inspect `.diff` for links to `docs/install.md#installation`. For a folder move, use the same pattern with the new folder name.

```sh
mdrefit prepare move docs/tutorials guides/tutorials + \
  update "guides/tutorials/first-note.md/# First note/## Troubleshooting" \
  --scope heading --old Troubleshooting --new "Common problems"
```

Expect one ID for ten files and one replacement. Enter that ID in `COMBINED_ID`. Check the renamed heading in `guides/tutorials/first-note.md`, the relative paths inside it and the inbound link from `README.md`.

```sh placeholder="COMBINED_ID"
mdrefit query COMBINED_ID -s '.diff' -F raw
```

If the whole diff looks right, apply both steps with `mdrefit apply COMBINED_ID` using your ID. Query it again to review the reversal before using `mdrefit undo COMBINED_ID`.

You can update or remove a file inside a renamed folder in the same edit. If you also need to move a file into or out of that folder, apply the folder rename first. Then prepare the file move using the new paths.

A failed step leaves no partial review. Removing an absent item or replacing a matched value with itself gives a warning. If every step is already satisfied, preparation returns `noop` without an ID.

## Insert sections and manage frontmatter

Read Markdown from stdin and insert a section before a sibling.

```sh
printf '## Tips\n\nUse uv.\n' | mdrefit prepare insert "docs/setup.md/# Setup" --before "## Install"
```

Choose the example that matches your document. For TOML, use `@frontmatter.toml` with TOML content.

:::code-tabs

```sh label="Insert"
printf 'title: Guide\nstatus: draft\n' | mdrefit prepare insert docs/guide.md/@frontmatter.yaml
```

```sh label="Update" examples="update-frontmatter"
mdrefit prepare update docs/operations.md/@frontmatter.yaml --scope all --old 'status: reviewed' --new 'status: published'
```

```sh label="Remove"
mdrefit prepare remove docs/operations.md/@frontmatter.yaml
```

:::

## Scoped updates and contextual edits

Supply `--old` to replace every eligible occurrence. Choose `--scope` to control where mdrefit looks.

| `--scope` | Matches |
| - | - |
| `all` | Document after frontmatter or a section subtree, including code and links. Heading structure must stay intact. |
| `prose` | Prose and visible link labels. Excludes headings, code and link destinations. Requires `--old`. |
| `body` | Document preamble or the section's own text before the first child heading. |
| `heading` | Heading title or level (H1–H6). By default mdrefit repairs links to the changed heading. |
| `file_link` | Pass workspace-relative paths for `--old` and `--new`. The existing query string and fragment stay intact. |

To change a heading level, include the markers, as in `--scope heading --old "## Install" --new "### Install"`. To replace the entire heading, omit `--old` and give the complete new heading.

For frontmatter, target the metadata node explicitly and use `body` or `all`. For closing link definitions, target `@references` and use `body`, `all` or `file_link`.

**Omitting `--old` replaces the whole selected fragment.** Use `body` to keep a section's heading and children. With `all`, omitting `--old` works on a document, frontmatter or `@references`. A section requires `--old` with `all`.

Replace the direct body of `Install` with text from stdin.

```sh
printf 'Run `uv sync` to install dependencies.\n' | mdrefit prepare update "docs/setup.md/# Setup/## Install" --scope body --new-file -
```

To change only `installation` in the phrase `installation command`, include the leading space in `--after-context`. A context flag requires exactly one matching occurrence.

```sh
mdrefit prepare update "docs/setup.md/# Setup/## Install" --scope body \
  --old installation --new setup --after-context " command"
```

### Require one match or insert at a boundary

Use `--unique` when a second match would be a mistake. Each target must match exactly once. A missing or ambiguous match stops the entire preparation.

```sh examples="replace-prose"
mdrefit prepare update 'docs/setup.md/# Setup/## Install' --scope prose --old 'repository root' --new 'project root' --unique
```

To insert text between two phrases, pass an **empty** `--old` and at least one nonempty context flag. Here `--new "local "` includes a trailing space so the result reads `Run the local installation command`.

```sh
mdrefit prepare update "docs/setup.md/# Setup/## Install" --scope body \
  --before-context "Run the " --old "" --after-context "installation command" --new "local "
```

### Retarget a link without moving a file

Point the Operations link in `docs/guide.md` at the index. Supply both paths relative to the workspace root. The preview should show `[Operations](index.md)`. The link label stays unchanged.

```sh examples="retarget-link"
mdrefit prepare update docs/guide.md --scope file_link --old docs/operations.md --new docs/index.md
```

`file_link` requires a nonempty `--old` and rejects `--unique` and context flags. To limit the change, target a section or `@references`.

## Compose shell pipelines

Pass virtual paths from `query` to `--from-json -` to preserve escaping and whitespace. These shell examples use `&&` so preparation runs only when the producer succeeds. `-e` makes a query with no results exit with code `3`. Stop on failure to avoid previewing partial input.

### Move files to different destinations

Archive reviewed documents while preserving their directory structure. For drafts, change `reviewed` to `draft`. Atlas has one reviewed document (`docs/operations.md`) and no drafts.

```sh
ops=$(mdrefit query docs -e -F json \
  -s 'walk_fs | documents | select(.frontmatter.status == "reviewed") | {op: "move", paths: [.path], destination: ("archive/" + .path)}') &&
  printf '%s\n' "$ops" | mdrefit prepare --from-json -
```

The filter emits one operation per destination. `-F json` collects them into the single array that `prepare --from-json` expects. To keep the originals, change `"move"` to `"copy"`.

### Gather sections into one document

Move both `### Before` sections to a vacant `docs/before.md`. To gather H2 sections titled `FAQ` instead, use `.level == 2 and .title == "FAQ"` and a vacant `docs/faq.md`. Check the order, heading levels and any warnings about definitions left in the source files.

```sh
paths=$(mdrefit query docs -F ndjson -e -s 'walk_nodes | sections | select(.level == 3 and .title == "Before") | .path') &&
  printf '%s\n' "$paths" | mdrefit prepare move --from-json - --to docs/before.md
```

### Replace prose in files found by ripgrep

Use `rg` to find Markdown files and change `workspace` to `working directory`. You can use the same pattern for a project rename such as `OldTool` to `mdrefit`. Every file must have a match in prose. A file with matches only in code rejects the request. With `--unique` or either context flag, every target must have exactly one eligible match.

```sh
files=$(rg -l --path-separator / -g '*.md' 'workspace' docs) &&
  printf '%s\n' "$files" | mdrefit prepare update --from-lines - --scope prose --old workspace --new 'working directory'
```

> [!TIP]
> `--from-lines -` removes LF or CRLF and skips empty lines. It preserves surrounding spaces. Trim them in the producer if needed. Use virtual paths such as `docs/\[draft\].md` for a file named `docs/[draft].md`. The JSON route above preserves escaping automatically. On Windows, pass `--path-separator /` to `rg` or `fd`.

### Preview removal of small assets

Select non-Markdown assets within the 5 MiB file limit. The group must also fit the [20 MiB undo limit](/mdrefit/concepts/safety-and-transactions/#size-limits). **Leave this preview unapplied.** Both sample images are still in use, so expect unresolved link warnings.

```sh
assets=$(mdrefit query assets -e -F ndjson -s 'walk_fs | select(.kind == "file" and .n_bytes <= 5242880) | .path') &&
  printf '%s\n' "$assets" | mdrefit prepare remove --from-json -
```

## Inspect previews, recent edits, and export patches

In a fresh copy of Project Atlas, prepare a folder move and leave it pending.

```sh
mdrefit prepare move docs/tutorials guides/tutorials
```

Replace `MOVE_ID` below with the full preview ID. Use `mdrefit status -n 0` to [find a saved edit](/mdrefit/concepts/safety-and-transactions/#manage-saved-edits). The full ID keeps pointing to the same edit even if [stack positions change](/mdrefit/concepts/safety-and-transactions/#choose-the-right-edit).

`prepare` summarizes changes and automatic repairs. Query a bare edit ID for affected paths and totals. If `--limit` hides rows, select `.stats` for the whole edit. After apply, the preview describes undo (`undo_preview` in JSON).

**Review the whole edit before applying or undoing.** List the affected files first.

```sh placeholder="MOVE_ID"
mdrefit query MOVE_ID
```

To inspect a rename, filter `.changes[]` by the old name (`.old_path`) or the new one (`.path`). To read the resulting file, append **the new path** to the ID. Both commands inspect one file. Apply and undo still cover the whole edit.

```sh placeholder="MOVE_ID"
mdrefit query MOVE_ID -s '.changes[] | select(.old_path == "docs/tutorials/index.md") | .trimmed' --max-lines 80 -F raw
mdrefit query MOVE_ID/guides/tutorials/index.md
```

Compare [`.trimmed` and `.diff`](/mdrefit/reference/query-fields/#edit-fields) to choose how much to review. Use `-s '.diff' -F raw` for the complete changes. To save a patch, omit the suffix and choose a new output file. Redirection overwrites an existing file.

```sh placeholder="MOVE_ID"
mdrefit query MOVE_ID -F patch > edit.patch
```

Patch export preserves the BOM, line endings and missing final newline. The ID, direction and warnings go to stderr. Partial selections, binary content changes and empty directory changes prevent export. Use the saved ID to apply these edits.

If writing files fails, see [Incomplete edits](/mdrefit/concepts/safety-and-transactions/#incomplete-edits).

### Read a preview in a script

Choose [`-F json`](/mdrefit/reference/query-fields/#output-formats) when a script needs the review ID and warnings together. This POSIX shell example uses the standalone `jq` command to print warnings and review the diff only when preparation returned an ID. It never applies the edit.

```sh
review=$(mdrefit prepare move docs/setup.md docs/install.md -F json) &&
  printf '%s\n' "$review" | jq -r '.warnings[]' >&2 &&
  id=$(printf '%s\n' "$review" | jq -r '.edit_id // empty') &&
  if [ -n "$id" ]; then
    mdrefit query "$id" -s '.diff' -F raw
  fi
```

To filter [file changes](/mdrefit/reference/query-fields/#file-change-fields) inside mdrefit, use `-s '.changes[] | select(.derived)'`. When processing the saved edit's JSON with an external tool, read those records from `.items`.

## Audit links in CI

Run `mdrefit query -s '.audit.broken[]' --fail-if-any` from the workspace root to include links written in files such as `README.md`. To check only links written inside `docs`, narrow the root. This can miss a broken link from `README.md` to a moved guide.

```sh examples="audit-docs"
mdrefit query docs -s '.audit.broken[]' --fail-if-any
```

Each `-E` glob is relative to the workspace root, even when the scan starts at `docs`. For example, in your own repository use `docs/tests/fixtures/**` (the shorter `fixtures/**` misses it). Add `--error-format json` for JSON errors on stderr.

```sh
mdrefit --error-format json query docs -s '.audit.broken[]' --fail-if-any -E 'docs/tests/fixtures/**' -F json
```

In `-F json` mode, stdout is a plain JSON array of broken link objects and scan metadata goes to stderr. Project Atlas has no `docs/tests/fixtures/` directory (try `-E 'docs/archive/**'` to see exclusions), so the command prints `[]` and `scanned=15 excluded=0 skipped=0`. Check the scan counts even when the array is empty.

To check local links on pull requests and pushes to `main`, save the following GitHub Actions workflow.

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
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951 # v10.4.2
        with:
          python-version: "3.15"
      - name: Check local Markdown links
        run: uvx --python 3.15 --from git+https://github.com/Unril/mdrefit mdrefit query docs -s '.audit.broken[]' --fail-if-any -E 'docs/tests/fixtures/**'
```

Files omitted by your rules count as `excluded` and do not fail the check. Files the audit could not read count as `skipped`.

With `.audit.broken[]` and `--fail-if-any`, expect [exit code](/mdrefit/reference/cli/#exit-codes) `0` on a clean scan, `4` for broken links (even if files were skipped) or `5` for skipped files with no known broken links.
