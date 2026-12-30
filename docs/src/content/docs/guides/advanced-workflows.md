---
title: Advanced Workflows
description: Review and undo a rename, catch broken links before applying a move, and refresh a generated contents section.
---

Start each workflow in a fresh, disposable copy of [Project Atlas](/mdrefit/guides/getting-started/#example-workspace). Run its steps in order in the same workspace. Multiline commands use POSIX shell syntax.

Use the eight-character ID returned by each `prepare` command. Enter it in that workflow’s field (`RENAME_ID`, `AUDIT_ID` or `CONTENTS_ID`). Each field fills only the commands for that workflow. The examples show stdout and stderr separately. Commands exit with code 0 unless stated otherwise.

## Rename a file and heading

<!-- examples:rename -->

**Before** — Two pages link to `docs/setup.md#install`. The path `docs/install.md` is vacant.

Rename the file, then the heading at its new path.

```sh
mdrefit prepare move docs/setup.md docs/install.md + update 'docs/install.md/# Setup/## Install' --scope heading --old Install --new Installation
```

```text title="stdout"
docs/guide.md (+1 -1, derived)
docs/setup.md -> docs/install.md (+1 -1, moved)
README.md (+1 -1, derived)
Prepared RENAME_ID · 3 files · +3 -3 · 1 replacement
```

**After** — The preview covers one move and two automatic link repairs. All three files on disk are unchanged.

List files changed only by automatic repairs. Filtering the preview leaves the entire edit in scope.

```sh placeholder="RENAME_ID"
mdrefit query RENAME_ID -s '.changes[] | select(.derived) | .path' -F plain
```

```text title="stdout"
docs/guide.md
README.md
```

```text title="stderr"
warning: Applying this edit changes 3 files.
Apply preview · Edit ID: RENAME_ID
```

Check the repaired targets in the proposed document’s backlinks.

```sh placeholder="RENAME_ID"
mdrefit query 'RENAME_ID/docs/install.md/# Setup/## Installation' -s '[.backlinks[].target] | sort[]' -F plain
```

```text title="stdout"
docs/install.md#installation
install.md#installation
```

```text title="stderr"
Apply preview · Edit ID: RENAME_ID
```

Review the full diff before applying. Look for both link repairs and the heading change.

```sh placeholder="RENAME_ID"
mdrefit query RENAME_ID -s '.diff' -F raw
```

<!-- dprint-ignore -->
```diff title="stdout"
diff --git a/docs/guide.md b/docs/guide.md
--- a/docs/guide.md
+++ b/docs/guide.md
@@ -4,7 +4,7 @@

 ## First steps

-Complete [Setup](setup.md#install).
+Complete [Setup](install.md#installation).

 ## Next steps

diff --git a/docs/setup.md b/docs/install.md
rename from docs/setup.md
rename to docs/install.md
--- a/docs/setup.md
+++ b/docs/install.md
@@ -25,7 +25,7 @@

 > The examples describe a local workspace; no shared service is required.

-## Install
+## Installation

 Run the installation command from the repository root.

diff --git a/README.md b/README.md
--- a/README.md
+++ b/README.md
@@ -2,7 +2,7 @@

 Project Atlas keeps a small collection of connected notes.

-Start with [Setup](docs/setup.md#install), then read the [guide](docs/guide.md).
+Start with [Setup](docs/install.md#installation), then read the [guide](docs/guide.md).

 See the [index][index] for the full collection.

```

```text title="stderr"
warning: Applying this edit changes 3 files.
Apply preview · Edit ID: RENAME_ID
```

Read the proposed document at its new path.

```sh placeholder="RENAME_ID"
mdrefit query RENAME_ID/docs/install.md
```

```text title="stdout (selected lines)"
## Installation
Run the installation command from the repository root.
```

```text title="stderr"
Apply preview · Edit ID: RENAME_ID
```

Audit the entire proposed workspace before applying the rename.

```sh placeholder="RENAME_ID"
mdrefit query RENAME_ID/. -s '.audit.broken[]' -F ndjson
```

```text title="stderr"
meta: scanned=20 excluded=0 skipped=0 total=0
Apply preview · Edit ID: RENAME_ID
```

If the labels stayed the same and you have approval, apply the edit.

```sh placeholder="RENAME_ID"
mdrefit apply RENAME_ID
```

```text title="stdout"
Applied RENAME_ID · 3 files · 1 replacement
```

**After** — The file is now `docs/install.md` on disk. Both referring files link to the new heading.

Verify the two incoming links on disk using the new address.

```sh
mdrefit query 'docs/install.md/# Setup/## Installation' -s '[.backlinks[].document] | sort[]' -F plain
```

```text title="stdout"
README.md
docs/guide.md
```

Review the inverse diff before undo. The rename now points back to `docs/setup.md` and the added lines restore `#install`.

```sh placeholder="RENAME_ID"
mdrefit query RENAME_ID -s '.diff' -F raw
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
Undo preview · Edit ID: RENAME_ID
```

Undo the same ID to restore the file, heading and links.

```sh placeholder="RENAME_ID"
mdrefit undo RENAME_ID
```

```text title="stdout"
Undone RENAME_ID · 3 files · 1 replacement
```

**After** — The original filename, Install heading and both links are back on disk.

Repeat undo with the same ID.

```sh placeholder="RENAME_ID"
mdrefit undo RENAME_ID
```

```text title="stdout"
Noop RENAME_ID · 0 files
```

The edit stays undone. No other edit is affected.

<!-- /examples -->

## Catch broken links before applying

<!-- examples:audit -->

**Before** — Two pages link to `docs/setup.md#install`. The path `docs/install.md` is vacant.

Deliberately disable repairs in a disposable copy. Leave this preview unapplied.

```sh
mdrefit prepare move docs/setup.md docs/install.md --no-repair-links
```

```text title="stdout"
docs/setup.md -> docs/install.md (+0 -0, moved)
Prepared AUDIT_ID · 1 file · +0 -0
```

Scan the entire projected workspace, including `README.md` outside `docs`.

```sh placeholder="AUDIT_ID"
mdrefit query AUDIT_ID/. -s '.audit.broken | sort_by(.document | ascii_downcase)[] | {document, target, status}' --fail-if-any -F ndjson
```

```text title="stdout"
{"document": "docs/guide.md", "target": "setup.md#install", "status": "broken_file"}
{"document": "README.md", "target": "docs/setup.md#install", "status": "broken_file"}
```

```text title="stderr"
meta: scanned=20 excluded=0 skipped=0 total=2
Apply preview · Edit ID: AUDIT_ID
```

Expected exit code **4**.

Both links still use the old filename. The scan found two broken targets and skipped no files.

Mark the pending edit undone.

```sh placeholder="AUDIT_ID"
mdrefit undo AUDIT_ID
```

```text title="stdout"
Undone AUDIT_ID · 0 files
```

**After** — No files need restoring because the move never ran. The same ID remains in history.

<!-- /examples -->

## Create and refresh a contents section

<!-- examples:contents -->

**Before** — `docs/setup.md` contains Requirements and Install under Setup. It has no Contents section.

Insert Contents first, then fill its body from the same draft. Exclude Contents from its own list. Use `--result` to print only changed paths.

```sh
mdrefit prepare insert 'docs/setup.md/# Setup' --before '## Requirements' --content '## Contents' + \
  update 'docs/setup.md/# Setup/## Contents' --scope body --from docs/setup.md \
  -s 'walk | sections | select(.level == 2 and .title != "Contents") | "- " + md_link' \
  --result '.changes[].path' -F plain
```

```text title="stdout"
docs/setup.md
```

```text title="stderr"
warning: Applying this edit changes 1 file.
Prepared CONTENTS_ID · 1 file · +3 -0 · 1 replacement
```

**After** — Only `docs/setup.md` would change. The new section still exists only in the preview.

Check that the list contains exactly two local links.

```sh placeholder="CONTENTS_ID"
mdrefit query 'CONTENTS_ID/docs/setup.md/# Setup/## Contents'
```

```text title="stdout"
## Contents
- [Requirements](#requirements)
- [Install](#install)
```

```text title="stderr"
Apply preview · Edit ID: CONTENTS_ID
```

Review the full diff before applying. Only the new heading and two links should be added.

```sh placeholder="CONTENTS_ID"
mdrefit query CONTENTS_ID -s '.diff' -F raw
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
Apply preview · Edit ID: CONTENTS_ID
```

Check that the insertion comes before Requirements, then apply the edit.

```sh placeholder="CONTENTS_ID"
mdrefit apply CONTENTS_ID
```

```text title="stdout"
Applied CONTENTS_ID · 1 file · 1 replacement
```

**After** — The Contents section is now on disk.

Drop the edit ID to verify the saved heading and both links against the preview.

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
mdrefit prepare update 'docs/setup.md/# Setup/## Contents' --scope body --from docs/setup.md -s 'walk | sections | select(.level == 2 and .title != "Contents") | "- " + md_link' -F json
```

<!-- dprint-ignore -->
```json title="stdout"
{"status": "noop", "warnings": ["docs/setup.md/# Setup/## Contents (noop)"]}
```

With unchanged headings, `noop` creates no ID. Stop here to avoid applying an older edit.

<!-- /examples -->
