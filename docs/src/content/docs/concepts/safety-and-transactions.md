---
title: Safety, Transactions, and Recovery
description: Preview and undo Markdown edits, understand conflict checks and link repair, and find out which files to check after an incomplete edit.
sidebar:
  order: 2
---

Review the diff before you apply or undo an edit. If the files have changed, check [conflicts](#conflict-checks-and-independent-undo). For `EDIT_INCOMPLETE`, follow the [recovery steps](#incomplete-edits).

> [!WARNING]
> [Upgrading to retained history](#upgrading-to-retained-history) clears older saved edits across all workspaces. Finish any edits you need to apply or undo before opening the older database with this version.

## How edits change state

`mdrefit status` shows the saved state of each edit. Preparation saves a `pending` edit when changes remain after the final step. If all steps skip or their effects cancel, it returns `noop` with any warnings and saves no ID.

If a result expression fails **after** the edit was saved, the error includes its ID. Run `mdrefit query EDIT_ID` to inspect it. Preparing again would create a second review.

```mermaid
stateDiagram-v2
    accTitle: Saved states of one edit
    accDescr: Apply a pending edit to commit it. Undo a pending or committed edit and you can apply it again under the same ID.
    [*] --> pending: prepare
    pending --> committed: apply
    pending --> undone: undo
    committed --> undone: undo
    undone --> committed: apply
```

### What apply and undo do

The result of a command describes what just happened. For example, a successful `apply` returns `applied`, and `status` then shows `committed`. Run `mdrefit query EDIT_ID -s '.diff' -F raw` to see what the next change would do.

| Saved state | Diff shows | Apply result | Undo result |
| - | - | - | - |
| `pending` | Proposed change | `applied` after rechecking the review | `undone` without touching files |
| `committed` | Reversal | `verified` after checking the result without rewriting it | `undone` after reversing the change |
| `undone` | Proposed change again | `applied` after rechecking the original review | `noop` without touching files |

JSON and MCP label the forward diff `preview` and the reversal `undo_preview`. A content query such as `query EDIT_ID/guide.md` shows the projected file for a pending or undone edit and the verified current file for a committed edit. See [diffs and patch export](/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches) for line limits and file filters.

### Choose the right edit

Keep the full eight-character ID from the preview. CLI and MCP also accept a unique 3-7 character lowercase hex prefix or a negative position in the same workspace (`-1` selects the most recently created edit, `-2` the second newest, and so on). Applying or undoing an edit preserves its position.

A malformed reference returns `INVALID_OPERATION`. If a prefix matches multiple edits, mdrefit reports an `ambiguous` conflict. Use more characters or the full ID. An unmatched prefix, an out-of-range position or a full ID stored in another workspace returns `EDIT_EXPIRED`, even on undo.

If a full ID is absent from **all** history, query and apply return `EDIT_EXPIRED`. Undo returns `noop`. Check the files if you are unsure whether an earlier undo succeeded.

> [!WARNING]
> Retry with the full ID. Preparing another edit or collecting history can change which edit `-1` selects.

### Upgrading to retained history

Use the previous version to finish any edits you need to apply or undo. Save diagnostics and resolve [incomplete edits](#incomplete-edits). Opening an incompatible database resets it to the current schema and removes saved edits across all workspaces. Workspace files stay in place. If an active writer blocks the reset, wait for it to finish before retrying.

## Global state directory

The CLI and MCP server share history when they use the same workspace and state directory. By default, mdrefit keeps both the database and locks outside your repositories.

- `~/.mdrefit/state.db` stores transaction records and binary payloads in SQLite. Set `MDREFIT_STATE_DIR` to change the state directory.
- `~/.mdrefit/locks/<hash>.lock` holds the workspace lock. The operating system releases it when the process exits. If another mdrefit command holds the lock for more than 5 seconds, the waiting command exits with `WORKSPACE_BUSY` (exit `3`); wait for the active command to finish and retry.

### Manage saved edits

Run `mdrefit status -n 0` to see the workspace's retained edits ordered newest-first by creation time (the `updated_at` column reflects the last state change). One day after the last state change, an edit becomes eligible for cleanup. It stays available until collected.

Preparing a new edit can collect old history. Near the approximate 1 GiB target for saved edits across all workspaces, mdrefit removes older records first and warns if it removes recent ones. SQLite can reuse freed space, so the database file may remain larger.

`mdrefit gc` removes eligible records in this workspace and compacts the database. Add `--all` for all workspaces. Pass `--older-than` as `<N>s`, `<N>m`, `<N>h`, or `<N>d` (default `1d`). **`--older-than 0s` removes even recent previews, undo data and diagnostics.** Cleanup skips active writers. Save [incomplete edit](#incomplete-edits) diagnostics before cleanup.

## Size limits

Budget about 5 MiB per file read, edited or deleted and 20 MiB of retained data for the whole edit. Undoing a copy needs proof of ownership. Undoing a deletion needs the original bytes. Oversized inputs raise `FILE_TOO_LARGE`. You can still list larger files with `-s 'traverse_fs | files | .path'` and move them unchanged. Review the size warning before applying.

## Conflict checks and independent undo

Suppose you update Installation, then edit Configuration in the same file. You can undo the first edit by ID while keeping the second. mdrefit checks which text belongs to the edit, where it belongs and which incoming links need repair.

When those checks fail, apply reports `FILE_CHANGED` or undo reports `UNDO_FILE_CHANGED` **before writing anything**. The saved state stays the same. Common causes include the following.

- A target section, file, or destination changed incompatibly after preview.
- The text you wanted to replace now matches in different places.
- Before undo, someone changed the replacement text or the nearby context needed to identify it.
- An external edit made a heading path ambiguous. Repeated sibling headings are safe to undo while the document stays unchanged.
- A new unreviewed inbound link would need rewriting on apply or undo.

Inspect the current files and prepare a new edit for the changes you still want. If a failure occurred **during** a write, mdrefit attempts to reverse only the writes it can verify. If it cannot confirm the result, follow the [incomplete edit procedure](#incomplete-edits).

## Formatting fidelity and link repair guarantees

- **Formatting.** mdrefit rewrites only touched spans. Untouched prose, hard line breaks, fenced code blocks, indentation, list formatting, UTF-8 BOM and uniform `CRLF`/`LF` line endings stay intact. New files default to `LF` or inherit the source file's uniform line ending on single-source extraction or copy.
- **Mixed line endings.** A preview warns once per file that a rewrite will convert to LF, including link repairs. A move without a rewrite preserves the original bytes. Undo keeps LF on surviving files and restores deleted files byte for byte. If another file needs conversion after review, prepare a fresh edit.
- **Markdown.** Moves, merges and updates must keep headings within H1-H6. Documents can have YAML (`---`) or TOML (`+++`) frontmatter.
- **Local links.** mdrefit checks workspace paths and `#fragment` anchors in links, images and reference definitions. It reports web URLs as `"external"` without fetching them and leaves `[[wikilinks]]` and site-root URLs (`/docs/...`) untouched.
- **Automatic repairs.** Moves, copies, inserts and heading updates repair links by default. To skip repairs, use `--no-repair-links` in the CLI or `"repair_links": false` in MCP. For `update`, mdrefit accepts either setting only with `--scope heading` in the CLI or `"scope": "heading"` in MCP.
- **Undoing a file move.** If the old path is free, undo moves the regular file now at the destination back to it, preserving later edits. If you reused the destination for a different file, inspect its contents before undoing. A rename-only diff shows just the paths. Undo edits made at the new path first if you want to reverse those too. Their saved paths do not follow the file back. Directory moves still require the original members.
- **Undoing extraction or copy.** Undo deletes a new file only if you have added no independent content. Remaining links to the file trigger a dangling-link warning. With repairs enabled, a new `#fragment` link to a moved section blocks undo with `UNDO_FILE_CHANGED`.
- **Restoring a removed section.** With repairs enabled, undo stops if a working link would lose its target or its reference definition, even when the definition was elsewhere in the document. Restore the missing file, heading or definition and retry. A definition updated to point to a moved file still works. Links that were already broken can return unchanged.

## Incomplete edits

`EDIT_INCOMPLETE` means mdrefit could not confirm whether it finished the edit or restored the original files. For example, a section move might have copied the section to its destination but left the original in place.

**Wait for any active writer to finish.** The status table shows `busy` during a write and `incomplete` when a write left a flag behind. Both remain visible beyond the `-n` limit. In JSON, check `incomplete` because both cases have `busy: true`.

1. Run `mdrefit status -F json` in the affected workspace. Save the error and the record for your `edit_id` before [cleanup](#manage-saved-edits). Check `uncertain_paths`. If the list is empty, inspect every file involved in the edit.
2. Compare the files with the intended result. For a move, check both the source and destination before removing any duplicate.
3. Correct any remaining differences yourself or prepare a new edit. The incomplete ID cannot be previewed, applied or undone. You can continue working without clearing it.

Incomplete edits expire like other edits. Removing the record never repairs files.

## Platform and filesystem notes

- **Linked files and directories.** Query and copy follow readable links, including during scans and outside the workspace (see [virtual paths](/mdrefit/concepts/virtual-paths/)). A copy has its own contents. Writing through a symlink or junction fails with `SYMLINK_UNSUPPORTED`. Link audits report unreadable links and directory cycles as skipped.
- **Ignore-rule case sensitivity.** Name rules files exactly `.gitignore`. Their patterns match case-insensitively on Windows and case-sensitively elsewhere. `mdrefit` does not inspect Git's `core.ignoreCase` or per-volume settings.
- **Concurrent file moves.** Avoid creating files at either end of a move while `mdrefit` applies or reverses it. On POSIX, another process can race into the destination after the final check.
- **Windows file metadata.** Applying or undoing an edit replaces the file. On NTFS, this removes alternate data streams such as `Zone.Identifier`. Undo restores Markdown content only.
