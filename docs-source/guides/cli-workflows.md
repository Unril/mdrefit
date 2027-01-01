---
title: CLI Workflows
description: Move files, split and merge documents, update frontmatter, export patches and check links in CI.
---

## Run a recipe

To reproduce the results below, start each recipe in a fresh copy of [Project Atlas](/mdrefit/guides/getting-started/#example-workspace). Multiline commands and pipelines use POSIX shell syntax. The examples separate stdout from stderr. Commands exit with code 0 unless stated otherwise.

`prepare` saves a preview. The commands use `-1` for the latest edit. Stop if preparation fails or returns `noop`, because `-1` could select an older edit. If you prepare another edit, use the original eight-character ID instead. Sample output uses `a1b2c3d4`. Files stay unchanged until you [apply the edit](/mdrefit/guides/getting-started/#preview-apply-and-undo-an-edit). To build on an earlier step, [combine the steps](#combine-operations-in-one-edit).

## Find sections and incoming links

Before moving a section, find its [virtual path](/mdrefit/concepts/virtual-paths/) and check incoming links. `-s` selects [what to return with jq](/mdrefit/guides/querying-with-jq/#how-to-read-a-query). [Terminal output](/mdrefit/reference/output-formats/) shows each path on its own line.

<!-- {example.heading-tree} -->

<!-- {example.list-sections} -->

<!-- {example.incoming-pages} -->

See the [query reference](/mdrefit/reference/query-fields/) for all fields and helpers.

## Rename a file or directory

Link repair runs automatically on moves, copies, inserts, and heading renames. Pass `--no-repair-links` when you explicitly want to skip link rewriting.

> [!WARNING]
> **Check the destination before a rename.** If `b.md` already exists as a Markdown document, `mdrefit prepare move a.md b.md` previews a [merge](#merge-documents). Applying it removes `a.md`. Adding `--to` does not change this behavior.

| Destination | What happens |
| - | - |
| Vacant path | Rename the source or create a copy at that path. |
| Existing directory | Keep a file or folder's original name inside the directory. A section gets a filename derived from its heading. |
| Existing Markdown document | Merge the source document or the folder's eligible direct Markdown files into the receiver. A move removes the merged files. A copy keeps them. |

In Atlas, `README.md` and `docs/guide.md` link to the Install heading in `docs/setup.md`. Seven files link into `docs/tutorials`. Both rename destinations are vacant.

<!-- {example.rename-file} -->

<!-- {example.rename-folder} -->

## Extract a section into a new document

The First steps section links to Setup. The `docs/tutorials` directory already exists and has no `first-steps.md`.

<!-- {example.extract} -->

To keep the source section, [copy it instead](#copy-content).

## Reorder sections

<!-- {example.reorder-section} -->

The destination parent can also be in another document.

## Merge documents

Moving a directory into an **existing Markdown document** appends its direct Markdown files in case-sensitive filename order before any closing reference definitions. Assets and subdirectories stay behind.

<!-- {example.merge} -->

Ignored files stay in place unless they match `--include-ignored`. See [Virtual Paths](/mdrefit/concepts/virtual-paths/) for how naming an ignored folder opts into that directory while nested `.gitignore` rules still apply. Check which files the preview removes before applying.

Frontmatter merges in the same order. For each top-level key, the last file that defines it wins, replacing the entire value. Other destination keys survive. All frontmatter must use the same format. Check the warnings and review `mdrefit query -1 -s '.diff' -F raw` before applying.

### Discard the source metadata

`docs/operations.md` has YAML frontmatter with `status: reviewed`. The destination `docs/guide.md` has no frontmatter.

<!-- {example.discard-metadata} -->

## Copy content

<!-- {example.copy-section} -->

Copy also works on documents, other files, directories, frontmatter and closing reference blocks. To copy an entire document, give its path without the headings.

<!-- {example.copy-document} -->

## Remove content

<!-- {example.remove-section} -->

You can also remove files, directories, frontmatter and closing reference blocks.

## Combine operations in one edit

Separate steps with a standalone `+`. Each step sees all earlier changes, including link repairs. Follow the [file and heading rename](/mdrefit/guides/advanced-workflows/#rename-a-file-and-heading) through review, apply and undo.

<!-- {example.combined} -->

The example shows one file. Run `mdrefit query -1 -s '.diff' -F raw` to review all ten files before applying both steps with `mdrefit apply -1`. Query the diff again to review the reversal before using `mdrefit undo -1`.

You can update or remove a file inside a renamed folder in the same edit. If you also need to move a file into or out of that folder, apply the folder rename first. Then prepare the file move using the new paths.

A failed step leaves no partial review. Removing an absent item or replacing a matched value with itself gives a warning. If all steps skip or their effects cancel, preparation returns `noop` without an ID.

## Insert sections and manage frontmatter

<!-- {example.insert-section} -->

<!-- {example.update-frontmatter} -->

To insert or remove a whole block, target the block directly. For TOML, use `@frontmatter.toml` with TOML content.

<!-- {example.add-metadata} -->

<!-- {example.remove-metadata} -->

## Scoped updates and contextual edits

Under Install, the sentence “Run the installation command from the repository root.” precedes a shell example. Each edit below starts with that original text.

Supply `--old` to replace every eligible occurrence. Choose `--scope` to control where mdrefit looks.

| `--scope` | Matches |
| - | - |
| `all` | Document after frontmatter or a section subtree, including code and links. Heading structure must stay intact. |
| `prose` | Prose and visible link labels. Excludes headings, code and link destinations. Requires `--old`. |
| `body` | Document preamble or the section's own text before the first child heading. |
| `heading` | Heading title or level (H1-H6). By default mdrefit repairs links to the changed heading. |
| `file_link` | Pass workspace-relative paths for `--old` and `--new`. The existing query string and fragment stay intact. |

To change a heading level, include the markers, as in `--scope heading --old "## Install" --new "### Install"`. To replace the entire heading, omit `--old` and give the complete new heading.

For frontmatter, target the metadata node explicitly and use `body` or `all`. For closing link definitions, target `@references` and use `body`, `all` or `file_link`.

**Omitting `--old` replaces the whole selected fragment.** Use `body` to keep a section's heading and children. With `all`, omitting `--old` works on a document, frontmatter or `@references`. A section requires `--old` with `all`.

<!-- {example.replace-body} -->

A context flag requires exactly one eligible match per target.

<!-- {example.context} -->

### Require one match or insert at a boundary

Use `--unique` when a second match would be a mistake. Each target must match exactly once. A missing or ambiguous match stops the entire preparation.

<!-- {example.replace-prose} -->

<!-- {example.boundary} -->

### Retarget a link without moving a file

<!-- {example.retarget-link} -->

`file_link` requires a nonempty `--old` and rejects `--unique` and context flags. To limit the change, target a section or `@references`.

## Edit closing reference definitions

In `docs/operations.md`, `[inventory link][inventory]` uses the definition `[inventory]: ../notes/inventory.txt`. The destination `notes/decisions.md` has no definitions.

Use [`@references`](/mdrefit/concepts/virtual-paths/#read-closing-reference-definitions) to inspect the block before editing. Each example starts with the original files. Use the ID from the matching preview.

### Change a target without changing its label

<!-- {example.retarget-definition} -->

### Copy definitions between folders

<!-- {example.copy-definitions} -->

### Merge labels and handle conflicts

<!-- {example.merge-definitions} -->

<!-- {example.equivalent-definition} -->

<!-- {example.conflicting-definition} -->

### Remove the block without breaking links

<!-- {example.remove-definitions} -->

<!-- {example.inline-reference} -->

## Compose shell pipelines

Pass virtual paths from `query` to `--from-json -` to preserve escaping and whitespace. These shell examples use `&&` so preparation runs only when the producer succeeds. `-e` makes a query with no results exit with code `3`. Stop on failure to avoid previewing partial input.

### Move files to different destinations

Archive reviewed documents while preserving their directory structure. For drafts, change `reviewed` to `draft`. Atlas has one reviewed document (`docs/operations.md`) and no drafts.

```sh
ops=$(mdrefit query docs -e -F json \
  -s 'traverse_fs | documents | select(.frontmatter.status == "reviewed") | {op: "move", paths: [.path], destination: ("archive/" + .path)}') &&
  printf '%s\n' "$ops" | mdrefit prepare --from-json -
```

The filter emits one operation per destination. `-F json` collects them into the single array that `prepare --from-json` expects. To keep the originals, change `"move"` to `"copy"`.

### Gather sections into one document

Move both `### Before` sections to a vacant `docs/before.md`. To gather H2 sections titled `FAQ` instead, use `.level == 2 and .title == "FAQ"` and a vacant `docs/faq.md`. Check the order, heading levels and any warnings about definitions left in the source files.

```sh
paths=$(mdrefit query docs -F ndjson -e -s 'traverse | sections | select(.level == 3 and .title == "Before") | .path') &&
  printf '%s\n' "$paths" | mdrefit prepare move --from-json - --to docs/before.md
```

### Replace prose in files found by ripgrep

Use `rg` to find Markdown files and change `workspace` to `working directory`. You can use the same pattern for a project rename such as `OldTool` to `mdrefit`. Every file must have a match in prose. A file with matches only in code rejects the request. With `--unique` or either context flag, every target must have exactly one eligible match.

```sh
files=$(rg -l -g '*.md' 'workspace' docs) &&
  printf '%s\n' "$files" | mdrefit prepare update --from-lines - --scope prose --old workspace --new 'working directory'
```

> [!TIP]
> `--from-lines -` accepts both `/` and `\` as separators. It removes LF or CRLF, skips empty lines and preserves surrounding spaces. Use virtual paths such as `docs/\[draft\].md` for a file named `docs/[draft].md`. The JSON route above preserves escaping automatically.

### Preview removal of small assets

Select non-Markdown assets within the 5 MiB file limit. The group must also fit the [20 MiB undo limit](/mdrefit/concepts/safety-and-transactions/#size-limits). **Leave this preview unapplied.** Both sample images are still in use, so expect unresolved link warnings.

```sh
assets=$(mdrefit query assets -e -F ndjson -s 'traverse_fs | select(.kind == "file" and .n_bytes <= 5242880) | .path') &&
  printf '%s\n' "$assets" | mdrefit prepare remove --from-json -
```

## Inspect previews, recent edits, and export patches

Run `mdrefit status -n 0` to [find a saved edit](/mdrefit/concepts/safety-and-transactions/#manage-saved-edits). The ID keeps pointing to the same edit even if [stack positions change](/mdrefit/concepts/safety-and-transactions/#choose-the-right-edit).

If you want a patch of the proposed move, run the following command after `prepare` and before `apply`. Choose a new output file. Redirection overwrites an existing file even if export fails.

```sh
mdrefit query -1 -F patch > edit.patch
```

The patch preserves changes to line endings, the BOM and the final newline. The ID, direction and warnings go to stderr. Patch export rejects partial selections, binary content changes and empty directory changes. You can still apply the saved ID.

<!-- {example.move} -->

If `--limit` hides rows, select `.stats` for the whole edit. Filtering only changes what you see. Apply and undo still cover the whole edit. After apply, the preview describes undo (`undo_preview` in JSON).

Use `-s '.changes[]'` without `--limit` to list every affected entry, including empty directories. For text changes, compare [`.trimmed` and `.diff`](/mdrefit/reference/query-fields/#edit-fields). Use `-s '.diff' -F raw` for the full text diff.

If writing files fails, see [Incomplete edits](/mdrefit/concepts/safety-and-transactions/#incomplete-edits).

### Filter a multi-file edit

Start with a fresh copy of Project Atlas. Two documents link to Setup. Setup and the reference index both link to `notes/environment.txt`.

<!-- {example.review-filters} -->

### Read a preview in a script

Choose [`-F json`](/mdrefit/reference/output-formats/) when a script needs the review ID and warnings together. This POSIX shell example uses the standalone `jq` command to print warnings and review the diff only when preparation returned an ID. It never applies the edit.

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

Atlas has 20 Markdown documents. Scanning `docs` covers 15 and leaves out the root `README.md`.

<!-- {example.audit-workspace} -->

<!-- {example.audit-docs} -->

The narrower scan misses links written in `README.md`. Use the workspace scan in CI to catch those too. You can also [check a proposed move before applying it](/mdrefit/guides/advanced-workflows/#catch-broken-links-before-applying).

Each `-E` glob is relative to the workspace root, even when the scan starts at `docs`. For example, in your own repository use `docs/tests/fixtures/**` (the shorter `fixtures/**` misses it). Add `--error-format json` for JSON errors on stderr.

<!-- {example.audit-exclusions} -->

With `-F json`, stdout is an array of broken links. Check the scan counts on stderr even when the array is empty.

To check local links on pull requests and pushes to `main`, save the following GitHub Actions workflow.

<!-- dprint-ignore -->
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
          python-version: '3.15'
      - name: Check local Markdown links
        run: uvx --python 3.15 --from git+https://github.com/Unril/mdrefit mdrefit query -s '.audit.broken[]' --fail-if-any -E 'docs/tests/fixtures/**'
```

This example tracks the development branch. After `0.1.0` is published on PyPI, pin that release by replacing `--from git+https://github.com/Unril/mdrefit mdrefit` with `mdrefit@0.1.0`.

Files omitted by your rules count as `excluded` and do not fail the check. Files the audit could not read count as `skipped`.

With `.audit.broken[]` and `--fail-if-any`, expect [exit code](/mdrefit/reference/cli/#exit-codes) `0` on a clean scan, `4` for broken links (even if files were skipped) or `5` for skipped files with no known broken links.
