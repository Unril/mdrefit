---
title: Advanced Workflows
description: Review and undo a rename, catch broken links before applying a move, and refresh a generated contents section.
---

Start each workflow in a fresh, disposable copy of [Project Atlas](/mdrefit/guides/getting-started/#example-workspace). Run its steps in order in the same workspace. Multiline commands use POSIX shell syntax.

Run each workflow separately. `-1` selects the latest edit. Stop if `prepare` fails or returns `noop`, since an older edit may still be available. If you prepare another edit, use the original ID instead of `-1`. The examples use `a1b2c3d4` for illustration and show stdout and stderr separately. Commands exit with code 0 unless stated otherwise.

## Rename a file and heading

**Check how a single edit repairs both the filename and the heading fragment in incoming links.**

Two pages link to `docs/setup.md#install`. Move the file to the vacant path `docs/install.md`, then rename the heading there.

```sh
mdrefit prepare move docs/setup.md docs/install.md + update 'docs/install.md/# Setup/## Install' --scope heading --old Install --new Installation
```

```text title="stdout"
docs/guide.md (+1 -1, derived)
docs/setup.md -> docs/install.md (+1 -1, moved)
README.md (+1 -1, derived)
Prepared a1b2c3d4 · 3 files · +3 -3 · 1 replacement
```

The preview covers one move and two automatic link repairs. All three files on disk are unchanged.

Check both incoming destinations in the draft. The paths differ because the referring files live in different directories.

```sh
mdrefit query '-1/docs/install.md/# Setup/## Installation' -s '[.backlinks[].target] | sort[]'
```

```text title="stdout"
docs/install.md#installation
install.md#installation
```

```text title="stderr"
Apply preview · Edit ID: a1b2c3d4
```

Check that both links keep the Setup label and point to the renamed file and heading.

```sh
mdrefit query -1 -s '.diff' -F raw
```

<!-- dprint-ignore -->
```diff title="stdout (selected lines)"
-Complete [Setup](setup.md#install).
+Complete [Setup](install.md#installation).
rename from docs/setup.md
rename to docs/install.md
-## Install
+## Installation
-Start with [Setup](docs/setup.md#install), then read the [guide](docs/guide.md).
+Start with [Setup](docs/install.md#installation), then read the [guide](docs/guide.md).
```

```text title="stderr"
warning: Applying this edit changes 3 files.
Apply preview · Edit ID: a1b2c3d4
```

Audit the proposed workspace before applying the rename. A total of zero means the scan found no broken links.

```sh
mdrefit query -1/. -s '.audit.broken[]' -F ndjson
```

```text title="stderr"
meta: scanned=20 excluded=0 skipped=0 total=0
Apply preview · Edit ID: a1b2c3d4
```

If the labels stayed the same and you have approval, apply the edit.

```sh
mdrefit apply -1
```

```text title="stdout"
Applied a1b2c3d4 · 3 files · 1 replacement
```

The file is now `docs/install.md` on disk. Both referring files link to the new heading.

Verify the two incoming links on disk using the new address.

```sh
mdrefit query 'docs/install.md/# Setup/## Installation' -s '[.backlinks[].document] | sort[]'
```

```text title="stdout"
README.md
docs/guide.md
```

Inspect the reverse diff. After application the same query shows what undo will restore.

```sh
mdrefit query -1 -s '.diff' -F raw
```

<!-- dprint-ignore -->
```diff title="stdout (selected lines)"
-Complete [Setup](install.md#installation).
+Complete [Setup](setup.md#install).
rename from docs/install.md
rename to docs/setup.md
-## Installation
+## Install
-Start with [Setup](docs/install.md#installation), then read the [guide](docs/guide.md).
+Start with [Setup](docs/setup.md#install), then read the [guide](docs/guide.md).
```

```text title="stderr"
warning: Undoing this edit changes 3 files.
Undo preview · Edit ID: a1b2c3d4
```

Undo the rename to restore the file, heading and links.

```sh
mdrefit undo -1
```

```text title="stdout"
Undone a1b2c3d4 · 3 files · 1 replacement
```

The original filename, Install heading and both links are back on disk. Repeating undo with the same ID returns `noop` and leaves other edits alone.

## Catch broken links before applying

**Find the two pages that would still link to the old filename.**

Deliberately disable repairs in a disposable copy. Leave this preview unapplied.

```sh
mdrefit prepare move docs/setup.md docs/install.md --no-repair-links
```

```text title="stdout"
docs/setup.md -> docs/install.md (+0 -0, moved)
Prepared a1b2c3d4 · 1 file · +0 -0
```

Scan the entire projected workspace, including `README.md` outside `docs`.

```sh
mdrefit query -1/. -s '.audit.broken | sort_by(.document | ascii_downcase)[] | {document, target, status}' --fail-if-any -F ndjson
```

```text title="stdout"
{"document":"docs/guide.md","target":"setup.md#install","status":"broken_file"}
{"document":"README.md","target":"docs/setup.md#install","status":"broken_file"}
```

```text title="stderr"
meta: scanned=20 excluded=0 skipped=0 total=2
Apply preview · Edit ID: a1b2c3d4
```

Expected exit code **4**.

Both links still use the old filename. The scan found two broken targets and skipped no files.

Mark the pending edit undone.

```sh
mdrefit undo -1
```

```text title="stdout"
Undone a1b2c3d4 · 0 files
```

No files need restoring because the move never ran. The same ID remains in history.

## Create and refresh a contents section

In `docs/setup.md`, the Setup heading has two subsections, Requirements and Install. The example adds Contents ahead of both.

**Generate links to Requirements and Install, then verify that a second run produces no changes.**

Insert Contents first, then fill its body from the same draft. Exclude Contents from its own list. Use `--result` to print only changed paths.

```sh
mdrefit prepare insert 'docs/setup.md/# Setup' --before '## Requirements' --content '## Contents' + \
  update 'docs/setup.md/# Setup/## Contents' --scope body --from docs/setup.md \
  -s 'traverse | sections | select(.level == 2 and .title != "Contents") | "- " + md_link' \
  --result '.changes[].path'
```

```text title="stdout"
docs/setup.md
```

```text title="stderr"
warning: Applying this edit changes 1 file.
Prepared a1b2c3d4 · 1 file · +3 -0 · 1 replacement
```

Only `docs/setup.md` would change. The new section still exists only in the preview.

Check that the list contains exactly two local links.

```sh
mdrefit query '-1/docs/setup.md/# Setup/## Contents'
```

```text title="stdout"
## Contents
- [Requirements](#requirements)
- [Install](#install)
```

```text title="stderr"
Apply preview · Edit ID: a1b2c3d4
```

Review the full diff before applying. Only the new heading and two links should be added.

```sh
mdrefit query -1 -s '.diff' -F raw
```

<!-- dprint-ignore -->
```diff title="stdout"
diff --git a/docs/setup.md b/docs/setup.md
--- a/docs/setup.md
+++ b/docs/setup.md
@@ -2,6 +2,9 @@

 Prepare Project Atlas for local work.

+## Contents
+- [Requirements](#requirements)
+- [Install](#install)
 ## Requirements

 - Python 3.15 or later
```

```text title="stderr"
warning: Applying this edit changes 1 file.
Apply preview · Edit ID: a1b2c3d4
```

Check that the insertion comes before Requirements, then apply the edit.

```sh
mdrefit apply -1
```

```text title="stdout"
Applied a1b2c3d4 · 1 file · 1 replacement
```

The Contents section is now on disk.

Drop the `-1/` prefix to verify the saved heading and both links against the preview.

```sh
mdrefit query 'docs/setup.md/# Setup/## Contents'
```

```text title="stdout"
## Contents
- [Requirements](#requirements)
- [Install](#install)
```

Refresh just the body, excluding the Contents heading from the generated list.

```sh
mdrefit prepare update 'docs/setup.md/# Setup/## Contents' --scope body --from docs/setup.md -s 'traverse | sections | select(.level == 2 and .title != "Contents") | "- " + md_link' -F json
```

<!-- dprint-ignore -->
```json title="stdout"
{"status": "noop", "warnings": ["docs/setup.md/# Setup/## Contents (noop)"]}
```

With unchanged headings, `noop` creates no ID. Stop here to avoid applying an older edit.
