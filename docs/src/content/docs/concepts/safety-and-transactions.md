---
title: Safety, Transactions, and Recovery
description: Preview and undo Markdown edits, understand conflict checks and link repair, and find out which files to check after an incomplete edit.
sidebar:
  order: 1
---

Review the diff before you apply an edit. If you see `EDIT_INCOMPLETE`, go to [Incomplete edits](#incomplete-edits).

## Preview-first transaction lifecycle

### Current behavior

Keep the full eight-character ID from the preview. CLI and MCP also accept a unique 3–7 character lowercase hex prefix or a position in the same workspace. `-1` selects the most recently updated entry. Applying an older edit can move it to the top.

A malformed reference returns `INVALID_OPERATION`. If a prefix matches multiple edits, mdrefit reports an `ambiguous` conflict. Use more characters or the full ID. An unmatched prefix, an out-of-range position or a full ID stored in another workspace returns `EDIT_EXPIRED`, even on undo.

Run `mdrefit prepare EDIT_ID --diff full` to see the proposed change before apply or the reversal after apply. Look for `Apply preview` or `Undo preview` beside the ID. In JSON and MCP, `mode` is `preview` or `undo_preview`. The [diff and export guide](/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches) explains line limits and file filters.

| Action | Result |
| - | - |
| Apply a pending edit | `applied` records the change. A successful retry returns `verified` without rewriting files. |
| Undo a pending edit | `discarded` removes the preview without changing workspace files. |
| Undo an applied edit | `undone` reverses the change and removes the record. |
| Undo a full ID that no longer exists | `noop` leaves files alone. This alone cannot tell you whether an earlier undo succeeded or the record expired. |

> [!WARNING]
> If an undo response is lost, check the files and retry with the full ID. Repeating `undo -1` can undo the next edit because the first one disappeared from the list.

### Planned retained history

**Compatibility notice for the planned history reset.** Edit requests, queries, merges and undo history will change. Before upgrading, finish any edits you need to apply or undo and resolve [incomplete edits](#incomplete-edits) in every workspace. The first use of the new history format will clear pending previews, undo data and diagnostics across all workspaces. Workspace files stay in place.

## Global state directory

Runtime state lives outside your repositories so workspaces stay clean:

- `~/.mdrefit/state.db` stores transaction records and binary payloads in SQLite. Set `MDREFIT_STATE_DIR` to change the state directory.
- `~/.mdrefit/locks/<hash>.lock` holds the workspace lock. The operating system releases it when the process exits.

### Inspect and clear history today

Run `mdrefit status -n 0` to see the selected workspace's live edits, including edits prepared by an agent. Ordinary records expire one day after their last update by default. Incomplete records remain visible until explicitly cleared.

`mdrefit gc` removes expired records from this workspace and compacts the database. Add `--all` for all workspaces. **`--older-than 0s` removes even recent previews and undo data.** Ordinary cleanup leaves flagged records alone. See [Incomplete edits](#incomplete-edits) before clearing diagnostics.

## Size limits

Each file read, edited or deleted must fit within 5 MiB (5,242,880 bytes). The whole edit can store up to 20 MiB of undo data. Exceeding either limit raises `FILE_TOO_LARGE`. You can still list larger files with `--heading-depth 0` and move or rename them if their content stays unchanged.

## Conflict checks and independent undo

Sharing a file with another edit does not automatically invalidate a transaction. `mdrefit` checks target ownership, placement, and inbound links against the reviewed snapshot and preserves unrelated external edits.

Apply or undo refuses **before writing anything** (`FILE_CHANGED` or `UNDO_FILE_CHANGED`) and retains the prior transaction state when:

- A target section, file, or destination changed incompatibly after preview.
- A scoped edit's reviewed `old` match set changed externally, or a scoped/contextual undo's exact committed occurrences or local context no longer match.
- Any part of a repeated heading path became ambiguous after an external edit. (When a document is unchanged, identical sibling headings remain undoable.)
- A new unreviewed inbound link would need rewriting on apply or undo.

Prepare a new edit against the current files and review the new diff.

## Formatting fidelity and link repair guarantees

- **Byte-preserving edits:** `mdrefit` stores Markdown bodies as immutable strings and rewrites only touched spans. Untouched prose, hard line breaks, fenced code blocks, indentation, list formatting, UTF-8 BOM, and `CRLF`/`LF` line endings stay intact. New files default to `LF` (or inherit the donor file's line ending on single-source extraction/copy).
- **Markdown.** Moves, merges and updates must keep headings within H1–H6. Documents can have YAML (`---`) or TOML (`+++`) frontmatter.
- **Local links.** mdrefit checks workspace paths and `#fragment` anchors in links, images and reference definitions. It reports web URLs as `"external"` without fetching them and leaves `[[wikilinks]]` and site-root URLs (`/docs/...`) untouched.
- **Enabled by default:** Moves, copies, inserts and heading updates repair links automatically. To skip repairs, use `--no-repair-links` in the CLI or `"repair_links": false` in MCP. For `update`, mdrefit accepts either setting only with `--scope heading` in the CLI or `"scope": "heading"` in MCP.
- **Moving or copying sections into new files:** When undoing a move or copy that created a new file, `mdrefit` deletes that file only if you have not added independent content to it. If file-level links still point to the removed file, `mdrefit` emits a dangling-link warning; if new `#fragment` links targeting a moved section were added after preview, undo rejects with `UNDO_FILE_CHANGED` under `repair_links=True`.

## Incomplete edits

`EDIT_INCOMPLETE` means mdrefit could not confirm whether it finished the edit or restored the original files. For example, a section move might have copied the section to its destination but left the original in place.

**Wait for any active writer to finish.** A record with `busy: true` can indicate a write in progress. These records remain visible in `mdrefit status` even beyond the `-n` limit.

1. Check the paths in the error or run `mdrefit status -F json` in the affected workspace. Find the matching `edit_id` and inspect `uncertain_paths`. If no paths are listed, inspect all files involved in the edit.
2. Compare the files with the intended result. For a move, check both the source and destination before removing any duplicate.
3. Correct any remaining differences yourself or prepare a new edit. The incomplete ID cannot be previewed, applied or undone. You can continue working without clearing it.

**Save the diagnostics for every flagged edit in the workspace before cleanup.** Clearing history never repairs files. Once you have checked all affected files and no writer is active, run `mdrefit -W /path/to/workspace gc --include-busy` to remove all flagged records in that workspace along with expired records. You cannot combine `--include-busy` with `--all`. Run `mdrefit status` in the same workspace to confirm the entries are gone.

If an upgrade requires a database schema reset, a flagged record in any workspace blocks the reset with `STORE_ERROR`. Use the version that wrote the records to inspect and clear them in each affected workspace before retrying the upgrade.

## Platform and filesystem notes

- **Symlinks:** Edit operations refuse symlinks unconditionally with `SYMLINK_UNSUPPORTED`. Read-only link audits (`check-links`) skip symlinks and report exit `5` when skipped files occur with zero broken links found.
- **Ignore-rule case sensitivity:** `.gitignore` rules match case-insensitively on Windows and case-sensitively elsewhere. `mdrefit` does not inspect Git's `core.ignoreCase` or per-volume settings (for example, `build/` can miss `BUILD/` on a case-insensitive macOS volume). Review previews before applying.
- **Concurrent file moves:** Avoid creating files at either end of a move while `mdrefit` applies or reverses it. On POSIX, another process can race into the destination after the final check.
- **Windows file metadata:** Applying or undoing an edit replaces the file. On NTFS, this removes alternate data streams such as `Zone.Identifier`. Undo restores Markdown content only.
