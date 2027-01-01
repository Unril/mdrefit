---
title: CLI Workflows
description: Move files, split and merge documents, update frontmatter, export patches and check links in CI.
---

## Run a recipe

To reproduce the results below, start each recipe in a fresh copy of [Project Atlas](/mdrefit/guides/getting-started/#example-workspace). Multiline commands and pipelines use POSIX shell syntax. The examples separate stdout from stderr. Commands exit with code 0 unless stated otherwise.

`prepare` saves a preview. The commands use `-1` for the latest edit. Stop if preparation fails or returns `noop`, because `-1` could select an older edit. If you prepare another edit, use the original eight-character ID instead. Sample output uses `a1b2c3d4`. Files stay unchanged until you [apply the edit](/mdrefit/guides/getting-started/#preview-apply-and-undo-an-edit). To build on an earlier step, [combine the steps](#combine-operations-in-one-edit).

## Find sections and incoming links

Before moving a section, find its [virtual path](/mdrefit/concepts/virtual-paths/) and check incoming links. `-s` selects [what to return with jq](/mdrefit/guides/querying-with-jq/#how-to-read-a-query). [Terminal output](/mdrefit/reference/output-formats/) shows each path on its own line.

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

**Find exact section paths to reuse in commands.**

Use `traverse | sections` to visit each heading and `.path` to read its exact address.

```sh
mdrefit query docs/setup.md -s 'traverse | sections | .path'
```

```text title="stdout"
docs/setup.md/# Setup
docs/setup.md/# Setup/## Requirements
docs/setup.md/# Setup/## Install
```

Copy the filename and all parent headings, including the `#` marks. Quote the full path so the shell treats it as one argument.

**List pages linking to `Install` in filename order.**

```sh
mdrefit query 'docs/setup.md/# Setup/## Install' -s '[.backlinks[].document] | sort[]'
```

```text title="stdout"
README.md
docs/guide.md
```

The brackets collect the filenames into a list. `sort[]` sorts it and emits one filename at a time. For source lines, use `-s '.backlinks[] | {document, line}' -F table`.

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

**Rename `docs/tutorials` to `docs/guides`.**

```sh
mdrefit prepare move docs/tutorials docs/guides
```

```text title="stdout"
docs/concepts/index.md (+1 -1, derived)
docs/concepts/notes.md (+1 -1, derived)
docs/index.md (+2 -2, derived)
docs/operations.md (+1 -1, derived)
docs/reference/index.md (+1 -1, derived)
notes/glossary.md (+1 -1, derived)
README.md (+1 -1, derived)
docs/tutorials/first-note.md -> docs/guides/first-note.md (+0 -0, moved)
docs/tutorials/index.md -> docs/guides/index.md (+0 -0, moved)
docs/tutorials/organize.md -> docs/guides/organize.md (+0 -0, moved)
Prepared a1b2c3d4 · 10 files · +8 -8
```

## Extract a section into a new document

The First steps section links to Setup. The `docs/tutorials` directory already exists and has no `first-steps.md`.

**Turn `First steps` into a file named after its heading.**

Move a section into an existing directory to derive a filename from its heading.

```sh
mdrefit prepare move 'docs/guide.md/# Guide/## First steps' docs/tutorials
```

```text title="stdout"
docs/guide.md (+0 -4)
docs/tutorials/first-steps.md (+4 -0, new)
Prepared a1b2c3d4 · 2 files · +4 -4
```

The draft removes four lines from the guide and creates `first-steps.md`. To choose another name, supply a vacant file path.

Check the link from the new location. It goes up one directory to reach Setup.

```sh
mdrefit query -1/docs/tutorials/first-steps.md -s 'traverse | .links[]? | .target'
```

```text title="stdout"
../setup.md#install
```

```text title="stderr"
Apply preview · Edit ID: a1b2c3d4
```

To keep the source section, [copy it instead](#copy-content).

## Reorder sections

**Move `Before sharing` from last to first under `Guide`.**

Keep the same parent and use `--before` to place the section ahead of `First steps`.

```sh
mdrefit prepare move 'docs/guide.md/# Guide/## Before sharing' 'docs/guide.md/# Guide' --before '## First steps'
```

```text title="stdout"
docs/guide.md (+8 -7)
Prepared a1b2c3d4 · 1 file · +8 -7
```

The destination parent can also be in another document.

## Merge documents

Moving a directory into an **existing Markdown document** appends its direct Markdown files in case-sensitive filename order before any closing reference definitions. Assets and subdirectories stay behind.

**Identify which source files a merge into the guide would remove.**

```sh
mdrefit prepare move docs/tutorials docs/guide.md \
  --result '.changes[] | select(.action == "delete") | .path'
```

```text title="stdout"
docs/tutorials/first-note.md
docs/tutorials/index.md
docs/tutorials/organize.md
```

```text title="stderr"
warning: Append 3 files from docs/tutorials to docs/guide.md and remove the source files on apply.
warning: Applying this edit changes 11 files.
Prepared a1b2c3d4 · 11 files · +115 -115
```

Three source files would disappear. The full edit also updates the receiver and repairs links in seven other files.

Ignored files stay in place unless they match `--include-ignored`. See [Virtual Paths](/mdrefit/concepts/virtual-paths/) for how naming an ignored folder opts into that directory while nested `.gitignore` rules still apply. Check which files the preview removes before applying.

Frontmatter merges in the same order. For each top-level key, the last file that defines it wins, replacing the entire value. Other destination keys survive. All frontmatter must use the same format. Check the warnings and review `mdrefit query -1 -s '.diff' -F raw` before applying.

### Discard the source metadata

`docs/operations.md` has YAML frontmatter with `status: reviewed`. The destination `docs/guide.md` has no frontmatter.

**Merge the source body into the guide without its metadata.**

To discard the source metadata, remove it before moving the document in the same edit.

```sh
mdrefit prepare remove docs/operations.md/@frontmatter.yaml + \
  move docs/operations.md --to docs/guide.md --result '.stats' -F ndjson
```

```text title="stdout"
{"modified":3,"added":0,"deleted":1,"moved":0}
```

```text title="stderr"
warning: Append docs/operations.md to docs/guide.md and remove docs/operations.md on apply.
warning: Applying this edit changes 4 files.
Prepared a1b2c3d4 · 4 files · +88 -94
```

Inspect the receiver in the draft.

```sh
mdrefit query -1/docs/guide.md -s '.frontmatter' -F ndjson
```

```text title="stdout"
null
```

```text title="stderr"
warning: Append docs/operations.md to docs/guide.md and remove docs/operations.md on apply.
Apply preview · Edit ID: a1b2c3d4
```

The receiver gained the source body without acquiring its YAML block.

## Copy content

**Create a standalone tutorial while keeping `First steps` in the guide.**

```sh
mdrefit prepare copy 'docs/guide.md/# Guide/## First steps' docs/tutorials/first-steps.md
```

```text title="stdout"
docs/tutorials/first-steps.md (+4 -0, new)
Prepared a1b2c3d4 · 1 file · +4 -0
```

The copy links back to `../setup.md#install` from its new directory.

Copy also works on documents, other files, directories, frontmatter and closing reference blocks. To copy an entire document, give its path without the headings.

**Verify that a copied guide still links to Install from its new directory.**

```sh
mdrefit prepare copy docs/guide.md guides/guide-copy.md
```

```text title="stdout"
guides/guide-copy.md (+53 -0, new)
Prepared a1b2c3d4 · 1 file · +53 -0
```

Check the Setup link in the proposed copy. The path now starts with `../docs/` and still reaches Install.

```sh
mdrefit query '-1/guides/guide-copy.md/# Guide/## First steps' -s '.resolved_links[] | {target, resolved, status}' -F ndjson
```

```text title="stdout"
{"target":"../docs/setup.md#install","resolved":"docs/setup.md","status":"ok"}
```

```text title="stderr"
Apply preview · Edit ID: a1b2c3d4
```

## Remove content

**Preview removing `Before sharing` and its subsections.**

```sh
mdrefit prepare remove 'docs/guide.md/# Guide/## Before sharing'
```

```text title="stdout"
docs/guide.md (+0 -7)
Prepared a1b2c3d4 · 1 file · +0 -7
```

The summary shows seven deleted lines. Before applying, check the proposed workspace for broken links with `mdrefit query -1/. -s '.audit.broken[]' --fail-if-any`.

You can also remove files, directories, frontmatter and closing reference blocks.

## Combine operations in one edit

Separate steps with a standalone `+`. Each step sees all earlier changes, including link repairs. Follow the [file and heading rename](/mdrefit/guides/advanced-workflows/#rename-a-file-and-heading) through review, apply and undo.

**Rename a heading inside a folder moved earlier in the same edit.**

Use the new folder name in the second step. Request counts for the combined edit.

```sh
mdrefit prepare move docs/tutorials guides/tutorials + \
  update 'guides/tutorials/first-note.md/# First note/## Troubleshooting' \
  --scope heading --old Troubleshooting --new 'Common problems' \
  --result '.stats' -F ndjson
```

```text title="stdout"
{"modified":7,"added":0,"deleted":0,"moved":3}
```

```text title="stderr"
warning: Applying this edit changes 10 files.
Prepared a1b2c3d4 · 10 files · +17 -17 · 1 replacement
```

The heading change is inside a moved file. Three moves and seven other modifications share one ID.

Check the renamed heading in the proposed file at its new path.

```sh
mdrefit query -1/guides/tutorials/first-note.md \
  -s 'traverse | sections | select(.title == "Common problems") | .path'
```

```text title="stdout"
guides/tutorials/first-note.md/# First note/## Common problems
```

```text title="stderr"
Apply preview · Edit ID: a1b2c3d4
```

Check where the Tutorials link in `README.md` now points.

```sh
mdrefit query -1/README.md -s 'traverse | .links[]? | select(.label == "Tutorials") | .target'
```

```text title="stdout"
guides/tutorials/index.md
```

```text title="stderr"
Apply preview · Edit ID: a1b2c3d4
```

Check the link repairs and heading change together in the moved file.

```sh
mdrefit query -1 \
  -s '.changes[] | select(.path == "guides/tutorials/first-note.md") | .diff' -F raw
```

<!-- dprint-ignore -->
```diff title="stdout (selected lines)"
-1. Read the [guide](../guide.md).
+1. Read the [guide](../../docs/guide.md).
-## Troubleshooting
+## Common problems
```

```text title="stderr"
warning: Applying this edit changes 10 files.
Apply preview · Edit ID: a1b2c3d4
```

The example shows one file. Run `mdrefit query -1 -s '.diff' -F raw` to review all ten files before applying both steps with `mdrefit apply -1`. Query the diff again to review the reversal before using `mdrefit undo -1`.

You can update or remove a file inside a renamed folder in the same edit. If you also need to move a file into or out of that folder, apply the folder rename first. Then prepare the file move using the new paths.

A failed step leaves no partial review. Removing an absent item or replacing a matched value with itself gives a warning. If all steps skip or their effects cancel, preparation returns `noop` without an ID.

## Insert sections and manage frontmatter

**Insert `Tips` immediately before `Install`.**

Start stdin with the heading. Any blank line before it belongs to the preceding body.

```sh
printf '%s\n' '## Tips' '' 'Use uv.' | mdrefit prepare insert 'docs/setup.md/# Setup' --before '## Install'
```

```text title="stdout"
docs/setup.md (+4 -0)
Prepared a1b2c3d4 · 1 file · +4 -0
```

**Mark the document as published and preserve its other metadata.**

```sh
mdrefit prepare update docs/operations.md/@frontmatter.yaml --scope all --old 'status: reviewed' --new 'status: published'
```

```text title="stdout"
docs/operations.md (+1 -1)
Prepared a1b2c3d4 · 1 file · +1 -1 · 1 replacement
```

To insert or remove a whole block, target the block directly. For TOML, use `@frontmatter.toml` with TOML content.

**Add frontmatter to a document using YAML from stdin.**

```sh
printf '%s\n' 'title: Guide' 'status: draft' | mdrefit prepare insert docs/guide.md/@frontmatter.yaml
```

```text title="stdout"
docs/guide.md (+4 -0)
Prepared a1b2c3d4 · 1 file · +4 -0
```

**Remove the YAML block and its delimiters.**

```sh
mdrefit prepare remove docs/operations.md/@frontmatter.yaml
```

```text title="stdout"
docs/operations.md (+0 -6)
Prepared a1b2c3d4 · 1 file · +0 -6
```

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

**Rewrite the text directly under Install from stdin.**

```sh
printf '%s\n' 'Run `uv sync` to install dependencies.' | mdrefit prepare update 'docs/setup.md/# Setup/## Install' --scope body --new-file -
```

```text title="stdout"
docs/setup.md (+1 -6)
Prepared a1b2c3d4 · 1 file · +1 -6 · 1 replacement
```

A context flag requires exactly one eligible match per target.

**Replace `installation` only when it precedes `command`.**

Include the leading space in `' command'` so the context matches the original sentence.

```sh
mdrefit prepare update 'docs/setup.md/# Setup/## Install' --scope body \
  --old installation --new setup --after-context ' command'
```

```text title="stdout"
docs/setup.md (+1 -1)
Prepared a1b2c3d4 · 1 file · +1 -1 · 1 replacement
```

The sentence begins `Run the setup command`. The context itself is preserved.

### Require one match or insert at a boundary

Use `--unique` when a second match would be a mistake. Each target must match exactly once. A missing or ambiguous match stops the entire preparation.

**Replace “repository root” with “project root” without changing the shell example.**

Use `--scope prose` to skip code and `--unique` to require exactly one match.

```sh
mdrefit prepare update 'docs/setup.md/# Setup/## Install' --scope prose --old 'repository root' --new 'project root' --unique
```

```text title="stdout"
docs/setup.md (+1 -1)
Prepared a1b2c3d4 · 1 file · +1 -1 · 1 replacement
```

**Insert text between two known strings and check the spacing.**

Insert at a boundary with an empty `--old` and at least one nonempty context. Keep the trailing space in `'local '`.

```sh
mdrefit prepare update 'docs/setup.md/# Setup/## Install' --scope body \
  --before-context 'Run the ' --old '' --after-context 'installation command' --new 'local '
```

```text title="stdout"
docs/setup.md (+1 -1)
Prepared a1b2c3d4 · 1 file · +1 -1 · 1 replacement
```

Read the proposed section to check spacing and the unchanged code block.

```sh
mdrefit query '-1/docs/setup.md/# Setup/## Install'
```

````text title="stdout"
## Install

Run the local installation command from the repository root.

```sh
uv sync
```
````

```text title="stderr"
Apply preview · Edit ID: a1b2c3d4
```

### Retarget a link without moving a file

**Point the Operations link at the index and keep its label.**

Use workspace paths to change a link destination.

```sh
mdrefit prepare update docs/guide.md --scope file_link --old docs/operations.md --new docs/index.md
```

```text title="stdout"
docs/guide.md (+1 -1)
Prepared a1b2c3d4 · 1 file · +1 -1 · 1 replacement
```

The proposed link is `[Operations](index.md)`. Its label stays the same.

`file_link` requires a nonempty `--old` and rejects `--unique` and context flags. To limit the change, target a section or `@references`.

## Edit closing reference definitions

In `docs/operations.md`, `[inventory link][inventory]` uses the definition `[inventory]: ../notes/inventory.txt`. The destination `notes/decisions.md` has no definitions.

Use [`@references`](/mdrefit/concepts/virtual-paths/#read-closing-reference-definitions) to inspect the block before editing. Each example starts with the original files. Use the ID from the matching preview.

### Change a target without changing its label

**Change the destination shared by uses of a reference label.**

Retarget the definition. Give `file_link` both paths from the workspace root.

```sh
mdrefit prepare update docs/operations.md/@references --scope file_link --old notes/inventory.txt --new notes/review.txt
```

```text title="stdout"
docs/operations.md (+1 -1)
Prepared a1b2c3d4 · 1 file · +1 -1 · 1 replacement
```

Check the draft. The label stays the same and the new target is relative to `docs/operations.md`.

```sh
mdrefit query -1/docs/operations.md/@references
```

```text title="stdout"
[inventory]: ../notes/review.txt
```

```text title="stderr"
Apply preview · Edit ID: a1b2c3d4
```

### Copy definitions between folders

**Copy reference definitions into another directory and verify their targets.**

Copy just the definitions to another document. The original block stays in place.

```sh
mdrefit prepare copy docs/operations.md/@references notes/decisions.md/@references
```

```text title="stdout"
notes/decisions.md (+2 -0)
Prepared a1b2c3d4 · 1 file · +2 -0
```

Check that the copied link still reaches the same file. Both files now live in `notes`.

```sh
mdrefit query -1/notes/decisions.md/@references
```

```text title="stdout"
[inventory]: inventory.txt
```

```text title="stderr"
Apply preview · Edit ID: a1b2c3d4
```

### Merge labels and handle conflicts

**Add a reference label alongside the existing definition.**

Merge a new label into the existing block. Write its target relative to the document.

```sh
mdrefit prepare insert docs/operations.md/@references --content '[checklist]: reference/checklist.md'
```

```text title="stdout"
docs/operations.md (+1 -0)
Prepared a1b2c3d4 · 1 file · +1 -0
```

Verify that the draft contains both definitions.

```sh
mdrefit query -1/docs/operations.md/@references
```

```text title="stdout"
[inventory]: ../notes/inventory.txt
[checklist]: reference/checklist.md
```

```text title="stderr"
Apply preview · Edit ID: a1b2c3d4
```

**Check that repeating an identical definition creates no edit.**

The original file already defines `inventory` with this target.

```sh
mdrefit prepare insert docs/operations.md/@references --content '[inventory]: ../notes/inventory.txt'
```

```text title="stderr"
warning: docs/operations.md/@references (noop)
```

**See why a second target for the same label fails.**

Reusing a label for a different target fails. Choose a new label or use `update` to retarget existing uses.

```sh
mdrefit prepare insert docs/operations.md/@references --content '[inventory]: ../notes/review.txt'
```

```text title="stderr"
mdrefit: Conflicting merge reference definition: INVENTORY
```

Expected exit code **3**.

### Remove the block without breaking links

**Identify a reference that would lose its definition after removal.**

Leave this preview unapplied. Convert the remaining reference to an inline link before removing its definition.

```sh
mdrefit prepare remove docs/operations.md/@references
```

```text title="stdout"
docs/operations.md (+0 -1)
Prepared a1b2c3d4 · 1 file · +0 -1
```

```text title="stderr"
warning: Missing reference definitions leave unresolved uses in docs/operations.md
```

**Remove a definition without breaking the link that uses it.**

Start from the original file. Convert the only use to an inline link and remove the block in one edit.

```sh
mdrefit prepare update docs/operations.md --scope all --old '[inventory link][inventory]' --new '[inventory link](../notes/inventory.txt)' + remove docs/operations.md/@references
```

```text title="stdout"
docs/operations.md (+1 -2)
Prepared a1b2c3d4 · 1 file · +1 -2 · 1 replacement
```

Check that the link now points directly to the inventory file.

```sh
mdrefit query -1/docs/operations.md -s 'traverse | .links[]? | select(.target == "../notes/inventory.txt") | .target'
```

```text title="stdout"
../notes/inventory.txt
```

```text title="stderr"
Apply preview · Edit ID: a1b2c3d4
```

Verify that the draft no longer contains a closing reference block.

```sh
mdrefit query -1/docs/operations.md -s '.children[].kind'
```

```text title="stdout"
frontmatter
section
```

```text title="stderr"
Apply preview · Edit ID: a1b2c3d4
```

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

**Move the tutorials and check links into and out of the folder.**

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
Prepared a1b2c3d4 · 10 files · +16 -16
```

The preview lists three moves and seven automatic link repairs (`derived`). Files stay unchanged until you apply the edit.

Query the latest edit to see the totals for all ten files. This excerpt shows one move.

```sh
mdrefit query -1
```

```text title="stdout (selected lines)"
docs/tutorials/index.md -> guides/tutorials/index.md (+3 -3, moved)
Total · 10 files · +16 -16
```

```text title="stderr"
Apply preview · Edit ID: a1b2c3d4
```

Filter the changes by the old path. Use `.path` for the new name.

```sh
mdrefit query -1 -s '.changes[] | select(.old_path == "docs/tutorials/index.md") | .trimmed' --max-lines 80 -F raw
```

<!-- dprint-ignore -->
```diff title="stdout (selected lines)"
-4. Use the [review checklist](../reference/checklist.md).
+4. Use the [review checklist](../../docs/reference/checklist.md).
```

```text title="stderr"
warning: Applying this edit changes 10 files.
Apply preview · Edit ID: a1b2c3d4
```

Append the new path to `-1/` to read the proposed file.

```sh
mdrefit query -1/guides/tutorials/index.md
```

```text title="stdout (selected lines)"
4. Use the [review checklist](../../docs/reference/checklist.md).
Return to the [guide](../../docs/guide.md) for a broader overview of the workspace.
```

```text title="stderr"
Apply preview · Edit ID: a1b2c3d4
```

Review the full diff for all ten files. Check links inside the moved folder and links from other pages.

```sh
mdrefit query -1 -s '.diff' -F raw
```

<!-- dprint-ignore -->
```diff title="stdout" expandable={12}
diff --git a/docs/concepts/index.md b/docs/concepts/index.md
--- a/docs/concepts/index.md
+++ b/docs/concepts/index.md
@@ -21,7 +21,7 @@
 | How are details recorded? | [Notes](notes.md) |
 | What does a term mean? | [Glossary](../../notes/glossary.md) |

-Start with the model, then try the [first note tutorial](../tutorials/first-note.md).
+Start with the model, then try the [first note tutorial](../../guides/tutorials/first-note.md).

 ## Relationships

diff --git a/docs/concepts/notes.md b/docs/concepts/notes.md
--- a/docs/concepts/notes.md
+++ b/docs/concepts/notes.md
@@ -24,7 +24,7 @@

 > A note can be brief and still provide enough context to stand alone.

-The [first note tutorial](../tutorials/first-note.md) demonstrates the workflow.
+The [first note tutorial](../../guides/tutorials/first-note.md) demonstrates the workflow.

 ## Size

diff --git a/docs/index.md b/docs/index.md
--- a/docs/index.md
+++ b/docs/index.md
@@ -1,12 +1,12 @@
 # Index

-Browse [concepts](concepts/index.md), [tutorials](tutorials/index.md), and [reference](reference/index.md).
+Browse [concepts](concepts/index.md), [tutorials](../guides/tutorials/index.md), and [reference](reference/index.md).

 ## Paths through the collection

 | Reader | Start here | Next step |
 | --- | --- | --- |
-| New contributor | [Guide](guide.md) | [First note](tutorials/first-note.md) |
+| New contributor | [Guide](guide.md) | [First note](../guides/tutorials/first-note.md) |
 | Editor | [Notes](concepts/notes.md) | [Checklist](reference/checklist.md) |
 | Maintainer | [Operations](operations.md) | [Releases](../releases/README.md) |

diff --git a/docs/operations.md b/docs/operations.md
--- a/docs/operations.md
+++ b/docs/operations.md
@@ -52,7 +52,7 @@

 - [x] Record the [current guide](guide.md) and its incoming links.
   - [x] Find links in the [release notes](../releases/v1.md).
-  - [x] Check the [first tutorial](tutorials/first-note.md).
+  - [x] Check the [first tutorial](../guides/tutorials/first-note.md).
 - [ ] Save the inventory entry for comparison.

 ### After
diff --git a/docs/reference/index.md b/docs/reference/index.md
--- a/docs/reference/index.md
+++ b/docs/reference/index.md
@@ -14,7 +14,7 @@

 Examples describe this fixture workspace. Values such as `title` and `status` illustrate document metadata rather than a running service.

-For a guided introduction, see the [tutorials](../tutorials/index.md).
+For a guided introduction, see the [tutorials](../../guides/tutorials/index.md).

 ## Scope

diff --git a/docs/tutorials/first-note.md b/guides/tutorials/first-note.md
rename from docs/tutorials/first-note.md
rename to guides/tutorials/first-note.md
--- a/docs/tutorials/first-note.md
+++ b/guides/tutorials/first-note.md
@@ -1,8 +1,8 @@
 # First note

-1. Read the [guide](../guide.md).
+1. Read the [guide](../../docs/guide.md).
 2. Create a note.
-3. Link it to a [project](../concepts/projects.md).
+3. Link it to a [project](../../docs/concepts/projects.md).

 ## Write the note

diff --git a/docs/tutorials/index.md b/guides/tutorials/index.md
rename from docs/tutorials/index.md
rename to guides/tutorials/index.md
--- a/docs/tutorials/index.md
+++ b/guides/tutorials/index.md
@@ -7,7 +7,7 @@
 1. Create a focused note.
 2. Connect it to a project.
 3. [Organize related notes](organize.md).
-4. Use the [review checklist](../reference/checklist.md).
+4. Use the [review checklist](../../docs/reference/checklist.md).

 ## What you need

@@ -18,7 +18,7 @@
 | [First note](first-note.md) | A new note with a useful title |
 | [Organize notes](organize.md) | A small linked collection |

-You can read the [concepts](../concepts/index.md) first if you prefer an overview.
+You can read the [concepts](../../docs/concepts/index.md) first if you prefer an overview.

 ## Practice safely

@@ -32,4 +32,4 @@

 If an example does not make sense in your collection, adapt its subject while preserving the steps that demonstrate the relationship.

-Return to the [guide](../guide.md) for a broader overview of the workspace.
+Return to the [guide](../../docs/guide.md) for a broader overview of the workspace.
diff --git a/docs/tutorials/organize.md b/guides/tutorials/organize.md
rename from docs/tutorials/organize.md
rename to guides/tutorials/organize.md
--- a/docs/tutorials/organize.md
+++ b/guides/tutorials/organize.md
@@ -1,6 +1,6 @@
 # Organize notes

-Group related notes using the [project model](../concepts/projects.md).
+Group related notes using the [project model](../../docs/concepts/projects.md).

 ## Gather related pages

@@ -13,7 +13,7 @@

 ## Review the result

-- Open the [index](../index.md) and follow each changed link.
+- Open the [index](../../docs/index.md) and follow each changed link.
 - Check whether a page needs a clearer introduction.
 - Record any unresolved questions in the review.

@@ -32,4 +32,4 @@

 Ask another reader to find a page from the index. If the route is unclear, revise the index description before adding another directory.

-Keep the [guide](../guide.md) useful as a starting point.
+Keep the [guide](../../docs/guide.md) useful as a starting point.
diff --git a/notes/glossary.md b/notes/glossary.md
--- a/notes/glossary.md
+++ b/notes/glossary.md
@@ -14,7 +14,7 @@

 ## Related reading

-The [concepts index](../docs/concepts/index.md) explains the model. The [tutorial index](../docs/tutorials/index.md) provides examples of using it.
+The [concepts index](../docs/concepts/index.md) explains the model. The [tutorial index](../guides/tutorials/index.md) provides examples of using it.

 Use the same term consistently when adding a new page.

diff --git a/README.md b/README.md
--- a/README.md
+++ b/README.md
@@ -24,7 +24,7 @@
 | Area | Purpose |
 | --- | --- |
 | [Concepts](docs/concepts/index.md) | Explain the model |
-| [Tutorials](docs/tutorials/index.md) | Walk through common tasks |
+| [Tutorials](guides/tutorials/index.md) | Walk through common tasks |
 | [Reference](docs/reference/index.md) | Describe fields and checks |

 The [sample inventory](notes/inventory.txt) shows a small collection in plain text.
```

```text title="stderr"
warning: Applying this edit changes 10 files.
Apply preview · Edit ID: a1b2c3d4
```

From `guides/tutorials/first-note.md`, the link to `docs/guide.md` now goes up two directories.

If the changes look right, apply the edit.

```sh
mdrefit apply -1
```

```text title="stdout"
Applied a1b2c3d4 · 10 files
```

To review the reversal before undoing, rerun `mdrefit query -1 -s '.diff' -F raw`.

Undo the move and its link repairs.

```sh
mdrefit undo -1
```

```text title="stdout"
Undone a1b2c3d4 · 10 files
```

If `--limit` hides rows, select `.stats` for the whole edit. Filtering only changes what you see. Apply and undo still cover the whole edit. After apply, the preview describes undo (`undo_preview` in JSON).

Use `-s '.changes[]'` without `--limit` to list every affected entry, including empty directories. For text changes, compare [`.trimmed` and `.diff`](/mdrefit/reference/query-fields/#edit-fields). Use `-s '.diff' -F raw` for the full text diff.

If writing files fails, see [Incomplete edits](/mdrefit/concepts/safety-and-transactions/#incomplete-edits).

### Filter a multi-file edit

Start with a fresh copy of Project Atlas. Two documents link to Setup. Setup and the reference index both link to `notes/environment.txt`.

**Inspect automatic repairs, deleted content and changed line counts in one draft.**

Preview a rename and a removal together. Leave this edit unapplied because the removal would break two links.

```sh
mdrefit prepare move docs/setup.md docs/install.md + remove notes/environment.txt
```

```text title="stdout"
docs/guide.md (+1 -1, derived)
notes/environment.txt (+0 -5, deleted)
README.md (+1 -1, derived)
docs/setup.md -> docs/install.md (+0 -0, moved)
Prepared a1b2c3d4 · 4 files · +2 -7
```

```text title="stderr"
warning: Unresolved reference [sample environment](../../notes/environment.txt) in docs/reference/index.md
warning: Unresolved reference [environment sample](../notes/environment.txt) in docs/install.md
```

List files changed only by automatic repairs.

```sh
mdrefit query -1 -s '.changes[] | select(.derived) | .path'
```

```text title="stdout"
docs/guide.md
README.md
```

```text title="stderr"
warning: Unresolved reference [sample environment](../../notes/environment.txt) in docs/reference/index.md
warning: Unresolved reference [environment sample](../notes/environment.txt) in docs/install.md
warning: Applying this edit changes 4 files.
Apply preview · Edit ID: a1b2c3d4
```

This edit deletes one file, `notes/environment.txt`. Its `.before` value is a string, so `-F raw` preserves the original line endings.

```sh
mdrefit query -1 -s '.changes[] | select(.action == "delete") | .before' -F raw
```

```text title="stdout"
Example environment

Working directory: checkout root
Interpreter: Python 3.15 or later
Dependency manager: uv
```

```text title="stderr"
warning: Unresolved reference [sample environment](../../notes/environment.txt) in docs/reference/index.md
warning: Unresolved reference [environment sample](../notes/environment.txt) in docs/install.md
warning: Applying this edit changes 4 files.
Apply preview · Edit ID: a1b2c3d4
```

Rank files by the number of changed lines. Filtering does not narrow the edit.

```sh
mdrefit query -1 -s '.changes | sort_by(.added + .removed) | reverse | .[] | {path, added, removed}' -F ndjson
```

```text title="stdout"
{"path":"notes/environment.txt","added":0,"removed":5}
{"path":"README.md","added":1,"removed":1}
{"path":"docs/guide.md","added":1,"removed":1}
{"path":"docs/install.md","added":0,"removed":0}
```

```text title="stderr"
warning: Unresolved reference [sample environment](../../notes/environment.txt) in docs/reference/index.md
warning: Unresolved reference [environment sample](../notes/environment.txt) in docs/install.md
warning: Applying this edit changes 4 files.
Apply preview · Edit ID: a1b2c3d4
```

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

**Catch broken local links anywhere in the workspace.**

```sh
mdrefit query -s '.audit.broken[]' --fail-if-any -F ndjson
```

```text title="stderr"
meta: scanned=20 excluded=0 skipped=0 total=0
```

With no path, the scan starts at the workspace root. Broken targets go to stdout and scan counts go to stderr.

**Limit the audit to `docs` and check its coverage.**

Check outgoing links in `docs` and fail on broken targets.

```sh
mdrefit query docs -s '.audit.broken[]' --fail-if-any -F ndjson
```

```text title="stderr"
meta: scanned=15 excluded=0 skipped=0 total=0
```

All 15 expected documents were scanned. Check `scanned` and `excluded` against the intended scope. Empty stdout and `skipped=0` alone can also mean every file was excluded.

The narrower scan misses links written in `README.md`. Use the workspace scan in CI to catch those too. You can also [check a proposed move before applying it](/mdrefit/guides/advanced-workflows/#catch-broken-links-before-applying).

Each `-E` glob is relative to the workspace root, even when the scan starts at `docs`. For example, in your own repository use `docs/tests/fixtures/**` (the shorter `fixtures/**` misses it). Add `--error-format json` for JSON errors on stderr.

**Check scan coverage after excluding archived documents.**

```sh
mdrefit query docs -s '.audit.broken[]' --fail-if-any -E 'docs/archive/**' -F json
```

<!-- dprint-ignore -->
```json title="stdout"
[]
```

```text title="stderr"
meta: scanned=14 excluded=1 skipped=0 total=0
  excluded: docs/archive/old-guide.md
```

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
