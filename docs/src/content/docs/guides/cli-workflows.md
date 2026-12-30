---
title: CLI Workflows
description: Move files, split and merge documents, update frontmatter, export patches and check links in CI.
---

Start each recipe in a fresh copy of [Project Atlas](/mdrefit/guides/getting-started/#example-workspace). Multiline commands and pipelines use POSIX shell syntax. Output examples separate stdout from stderr. Commands exit with code 0 unless stated otherwise.

`prepare` saves a preview. Use its eight-character ID wherever that recipe shows a name ending in `_ID`. Files stay unchanged until you [review and apply the edit](/mdrefit/guides/getting-started/#preview-apply-and-undo-an-edit). To build on an earlier step without applying it first, [combine the steps](#combine-operations-in-one-edit).

## Find sections and incoming links

Before moving a section, find its [virtual path](/mdrefit/concepts/virtual-paths/) and check incoming links.

<!-- examples:find -->

**Before** — `docs/setup.md` has a Setup heading with two subsections, Requirements and Install.

List a document’s headings as section paths.

```sh
mdrefit query docs/setup.md -s 'walk_nodes | sections | .path' -F plain
```

```text title="stdout"
docs/setup.md/# Setup
docs/setup.md/# Setup/## Requirements
docs/setup.md/# Setup/## Install
```

Find the pages that link directly to the Install heading.

```sh
mdrefit query 'docs/setup.md/# Setup/## Install' -s '.backlinks[].document' -F plain
```

```text title="stdout"
docs/guide.md
README.md
```

To include the line number of each link, use `-s '.backlinks[] | {document, line}' -F table`.

<!-- /examples -->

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

<!-- examples:extract -->

**Before** — The `First steps` section links to Setup. The directory `docs/tutorials` exists and has no `first-steps.md`.

Move a section into an existing directory to derive a filename from its heading.

```sh
mdrefit prepare move 'docs/guide.md/# Guide/## First steps' docs/tutorials
```

```text title="stdout"
docs/guide.md (+0 -4)
docs/tutorials/first-steps.md (+4 -0, new)
Prepared EXTRACT_ID · 2 files · +4 -4
```

**After** — The draft removes four lines from the guide and creates `first-steps.md`. To choose another name, supply a vacant file path.

Check the link from the new location. It goes up one directory to reach Setup.

```sh placeholder="EXTRACT_ID"
mdrefit query EXTRACT_ID/docs/tutorials/first-steps.md -s 'walk_nodes | .links[]? | .target' -F plain
```

```text title="stdout"
../setup.md#install
```

```text title="stderr"
Apply preview · Edit ID: EXTRACT_ID
```

<!-- /examples -->

To keep the source section, [copy it instead](#copy-content).

## Reorder sections

<!-- examples:reorder -->

**Before** — In `docs/guide.md`, `First steps` comes first under Guide and `Before sharing` comes last.

Give the destination parent and the next sibling.

```sh
mdrefit prepare move 'docs/guide.md/# Guide/## Before sharing' 'docs/guide.md/# Guide' --before '## First steps'
```

```text title="stdout"
docs/guide.md (+8 -7)
Prepared REORDER_SECTION_ID · 1 file · +8 -7
```

**After** — The draft places `Before sharing` first, ahead of `First steps`.

<!-- /examples -->

The destination parent can also be in another document.

## Merge documents

Moving a directory into an **existing Markdown document** appends its direct Markdown files in case-sensitive filename order before any closing reference definitions. Assets and subdirectories stay behind.

<!-- examples:merge -->

**Before** — `docs/guide.md` exists. The three Markdown files directly inside `docs/tutorials` will be merged into it.

Preview the merge and list only the source files that applying it would remove.

```sh
mdrefit prepare move docs/tutorials docs/guide.md \
  --result '.changes[] | select(.action == "delete") | .path' -F plain
```

```text title="stdout"
docs/tutorials/first-note.md
docs/tutorials/index.md
docs/tutorials/organize.md
```

```text title="stderr"
warning: Append 3 files from docs/tutorials to docs/guide.md and remove the source files on apply.
warning: Applying this edit changes 11 files.
Prepared MERGE_ID · 11 files · +115 -115
```

**After** — Three source files would disappear. The full edit also updates the receiver and repairs links in seven other files.

<!-- /examples -->

Ignored files stay in place unless they match `--include-ignored`. See [Virtual Paths](/mdrefit/concepts/virtual-paths/) for how naming an ignored folder opts into that directory while nested `.gitignore` rules still apply. Check which files the preview removes before applying.

Frontmatter merges in the same order. For each top-level key, the last file that defines it wins, replacing the entire value. Other destination keys survive. All frontmatter must use the same format. Check the warnings and review `mdrefit query MERGE_ID -s '.diff' -F raw` before applying.

### Discard the source metadata

<!-- examples:discard -->

**Before** — `docs/operations.md` has YAML frontmatter. `docs/guide.md` has none.

To discard the source metadata, remove it before moving the document in the same edit.

```sh
mdrefit prepare remove docs/operations.md/@frontmatter.yaml + \
  move docs/operations.md --to docs/guide.md --result '.stats' -F ndjson
```

```text title="stdout"
{"modified": 3, "added": 0, "deleted": 1, "moved": 0}
```

```text title="stderr"
warning: Append docs/operations.md to docs/guide.md and remove docs/operations.md on apply.
warning: Applying this edit changes 4 files.
Prepared DISCARD_METADATA_ID · 4 files · +88 -94
```

Inspect the receiver in the draft.

```sh placeholder="DISCARD_METADATA_ID"
mdrefit query DISCARD_METADATA_ID/docs/guide.md -s '.frontmatter' -F ndjson
```

```text title="stdout"
null
```

```text title="stderr"
warning: Append docs/operations.md to docs/guide.md and remove docs/operations.md on apply.
Apply preview · Edit ID: DISCARD_METADATA_ID
```

The receiver gained the source body without acquiring its YAML block.

<!-- /examples -->

## Copy content

<!-- examples:copy -->

**Before** — The `First steps` section links to Setup. The directory `docs/tutorials` exists and has no `first-steps.md`.

Copy a section into a new file.

```sh
mdrefit prepare copy 'docs/guide.md/# Guide/## First steps' docs/tutorials/first-steps.md
```

```text title="stdout"
docs/tutorials/first-steps.md (+4 -0, new)
Prepared COPY_SECTION_ID · 1 file · +4 -0
```

**After** — The original section stays in place. The copy links back to `../setup.md#install`.

<!-- /examples -->

Copy also works on documents, other files, directories, frontmatter and closing reference blocks. To copy an entire document, give its path without the headings.

```sh
mdrefit prepare copy docs/guide.md guides/guide-copy.md
```

## Remove content

<!-- examples:remove -->

**Before** — In `docs/guide.md`, `First steps` comes first under Guide and `Before sharing` comes last.

Remove a section and its descendants. Check for links that would lose their targets.

```sh
mdrefit prepare remove 'docs/guide.md/# Guide/## Before sharing'
```

```text title="stdout"
docs/guide.md (+0 -7)
Prepared REMOVE_SECTION_ID · 1 file · +0 -7
```

**After** — Only `docs/guide.md` changes. The preview removes seven lines.

<!-- /examples -->

You can also remove files, directories, frontmatter and closing reference blocks.

## Combine operations in one edit

Separate steps with a standalone `+`. Each step sees all earlier changes, including link repairs. Follow the [file and heading rename](/mdrefit/guides/advanced-workflows/#rename-a-file-and-heading) through review, apply and undo.

<!-- examples:combined -->

**Before** — Three files in `docs/tutorials` have links from seven other files. The path `guides/tutorials` is vacant.

Use the new folder name in the second step. Request counts for the combined edit.

```sh
mdrefit prepare move docs/tutorials guides/tutorials + \
  update 'guides/tutorials/first-note.md/# First note/## Troubleshooting' \
  --scope heading --old Troubleshooting --new 'Common problems' \
  --result '.stats' -F ndjson
```

```text title="stdout"
{"modified": 7, "added": 0, "deleted": 0, "moved": 3}
```

```text title="stderr"
warning: Applying this edit changes 10 files.
Prepared COMBINED_ID · 10 files · +17 -17 · 1 replacement
```

**After** — The heading change is inside a moved file. Three moves and seven other modifications share one ID.

Check the renamed heading in the proposed file at its new path.

```sh placeholder="COMBINED_ID"
mdrefit query COMBINED_ID/guides/tutorials/first-note.md \
  -s 'walk_nodes | sections | select(.title == "Common problems") | .path' -F plain
```

```text title="stdout"
guides/tutorials/first-note.md/# First note/## Common problems
```

```text title="stderr"
Apply preview · Edit ID: COMBINED_ID
```

Check where the Tutorials link in `README.md` now points.

```sh placeholder="COMBINED_ID"
mdrefit query COMBINED_ID/README.md -s 'walk_nodes | .links[]? | select(.label == "Tutorials") | .target' -F plain
```

```text title="stdout"
guides/tutorials/index.md
```

```text title="stderr"
Apply preview · Edit ID: COMBINED_ID
```

<!-- /examples -->

Review all ten files, including relative links inside the moved folder, before applying.

```sh placeholder="COMBINED_ID"
mdrefit query COMBINED_ID -s '.diff' -F raw
```

If the whole diff looks right, apply both steps with `mdrefit apply COMBINED_ID` using your ID. Query it again to review the reversal before using `mdrefit undo COMBINED_ID`.

You can update or remove a file inside a renamed folder in the same edit. If you also need to move a file into or out of that folder, apply the folder rename first. Then prepare the file move using the new paths.

A failed step leaves no partial review. Removing an absent item or replacing a matched value with itself gives a warning. If all steps skip or their effects cancel, preparation returns `noop` without an ID.

## Insert sections and manage frontmatter

Read Markdown from stdin and insert a section before a sibling.

```sh
printf '## Tips\n\nUse uv.\n' | mdrefit prepare insert "docs/setup.md/# Setup" --before "## Install"
```

<!-- examples:metadata -->

**Before** — `docs/operations.md` has a YAML block with `status: reviewed`.

Target the YAML block directly.

```sh
mdrefit prepare update docs/operations.md/@frontmatter.yaml --scope all --old 'status: reviewed' --new 'status: published'
```

```text title="stdout"
docs/operations.md (+1 -1)
Prepared UPDATE_FRONTMATTER_ID · 1 file · +1 -1 · 1 replacement
```

**After** — The draft changes `status` to `published` and preserves the other keys.

<!-- /examples -->

To insert or remove a whole block, target the block directly. For TOML, use `@frontmatter.toml` with TOML content.

:::code-tabs

```sh label="Insert"
printf 'title: Guide\nstatus: draft\n' | mdrefit prepare insert docs/guide.md/@frontmatter.yaml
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
| `heading` | Heading title or level (H1-H6). By default mdrefit repairs links to the changed heading. |
| `file_link` | Pass workspace-relative paths for `--old` and `--new`. The existing query string and fragment stay intact. |

To change a heading level, include the markers, as in `--scope heading --old "## Install" --new "### Install"`. To replace the entire heading, omit `--old` and give the complete new heading.

For frontmatter, target the metadata node explicitly and use `body` or `all`. For closing link definitions, target `@references` and use `body`, `all` or `file_link`.

**Omitting `--old` replaces the whole selected fragment.** Use `body` to keep a section's heading and children. With `all`, omitting `--old` works on a document, frontmatter or `@references`. A section requires `--old` with `all`.

Replace the direct body of `Install` with text from stdin.

```sh
printf 'Run `uv sync` to install dependencies.\n' | mdrefit prepare update "docs/setup.md/# Setup/## Install" --scope body --new-file -
```

A context flag requires exactly one eligible match per target.

<!-- examples:context -->

**Before** — The Install section of `docs/setup.md` mentions the repository root once and contains a shell example.

Match `installation` only before `' command'`. Include the leading space in the context.

```sh
mdrefit prepare update 'docs/setup.md/# Setup/## Install' --scope body \
  --old installation --new setup --after-context ' command'
```

```text title="stdout"
docs/setup.md (+1 -1)
Prepared CONTEXT_ID · 1 file · +1 -1 · 1 replacement
```

**After** — The sentence begins `Run the setup command`. The context itself is preserved.

<!-- /examples -->

### Require one match or insert at a boundary

Use `--unique` when a second match would be a mistake. Each target must match exactly once. A missing or ambiguous match stops the entire preparation.

<!-- examples:unique -->

**Before** — The Install section of `docs/setup.md` mentions the repository root once and contains a shell example.

Replace one match in prose.

```sh
mdrefit prepare update 'docs/setup.md/# Setup/## Install' --scope prose --old 'repository root' --new 'project root' --unique
```

```text title="stdout"
docs/setup.md (+1 -1)
Prepared REPLACE_PROSE_ID · 1 file · +1 -1 · 1 replacement
```

**After** — The sentence ends in `project root.` The `uv sync` code block stays intact.

<!-- /examples -->

<!-- examples:boundary -->

**Before** — The Install section of `docs/setup.md` mentions the repository root once and contains a shell example.

Insert at a boundary with an empty `--old` and at least one nonempty context. Keep the trailing space in `'local '`.

```sh
mdrefit prepare update 'docs/setup.md/# Setup/## Install' --scope body \
  --before-context 'Run the ' --old '' --after-context 'installation command' --new 'local '
```

```text title="stdout"
docs/setup.md (+1 -1)
Prepared BOUNDARY_ID · 1 file · +1 -1 · 1 replacement
```

Read the proposed section to check spacing and the unchanged code block.

```sh placeholder="BOUNDARY_ID"
mdrefit query 'BOUNDARY_ID/docs/setup.md/# Setup/## Install'
```

````text title="stdout"
## Install

Run the local installation command from the repository root.

```sh
uv sync
```
````

```text title="stderr"
Apply preview · Edit ID: BOUNDARY_ID
```

<!-- /examples -->

### Retarget a link without moving a file

<!-- examples:retarget -->

**Before** — The Operations link in `docs/guide.md` points to `operations.md`. Both it and `index.md` exist in `docs`.

Use workspace paths to change a link destination.

```sh
mdrefit prepare update docs/guide.md --scope file_link --old docs/operations.md --new docs/index.md
```

```text title="stdout"
docs/guide.md (+1 -1)
Prepared RETARGET_LINK_ID · 1 file · +1 -1 · 1 replacement
```

**After** — The proposed link is `[Operations](index.md)`. Its label stays the same.

<!-- /examples -->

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

<!-- examples:move -->

**Before** — Three files in `docs/tutorials` have links from seven other files. The path `guides/tutorials` is vacant.

Preview moving the tutorials and repairing their links.

```sh
mdrefit prepare move docs/tutorials guides/tutorials
```

```text title="stdout"
docs/concepts/index.md (+1 -1, derived)
docs/concepts/notes.md (+1 -1, derived)
docs/index.md (+2 -2, derived)
docs/operations.md (+1 -1, derived)
docs/reference/index.md (+1 -1, derived)
docs/tutorials/first-note.md -> guides/tutorials/first-note.md (+2 -2, moved)
docs/tutorials/index.md -> guides/tutorials/index.md (+3 -3, moved)
docs/tutorials/organize.md -> guides/tutorials/organize.md (+3 -3, moved)
notes/glossary.md (+1 -1, derived)
README.md (+1 -1, derived)
Prepared MOVE_ID · 10 files · +16 -16
```

**After** — The preview lists three moves and seven automatic link repairs (`derived`). Files stay unchanged until you apply the edit.

<!-- /examples -->

Replace `MOVE_ID` below with the full preview ID. Use `mdrefit status -n 0` to [find a saved edit](/mdrefit/concepts/safety-and-transactions/#manage-saved-edits). The full ID keeps pointing to the same edit even if [stack positions change](/mdrefit/concepts/safety-and-transactions/#choose-the-right-edit).

Query the bare edit ID to see the affected paths and totals again. If `--limit` hides rows, select `.stats` for the whole edit. After apply, the preview describes undo (`undo_preview` in JSON).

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

<!-- examples:audit -->

**Before** — Project Atlas has 20 Markdown documents, including `README.md` outside `docs`.

Check local links and heading anchors across the whole workspace.

```sh
mdrefit query -s '.audit.broken[]' --fail-if-any
```

```text title="stderr"
meta: scanned=20 excluded=0 skipped=0 total=0
```

With no path, the scan starts at the workspace root. Broken targets go to stdout and scan counts go to stderr.

**Before** — The `docs` directory contains 15 readable Markdown documents with no broken local links.

Check outgoing links in `docs` and fail on broken targets.

```sh
mdrefit query docs -s '.audit.broken[]' --fail-if-any -F ndjson
```

```text title="stderr"
meta: scanned=15 excluded=0 skipped=0 total=0
```

Empty stdout and zero skipped files confirm a clean scan.

<!-- /examples -->

The narrower scan misses links written in `README.md`. Use the workspace scan in CI to catch those too. You can also [check a proposed move before applying it](/mdrefit/guides/advanced-workflows/#catch-broken-links-before-applying).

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
