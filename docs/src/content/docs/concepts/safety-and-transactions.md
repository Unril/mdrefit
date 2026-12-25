---
title: Safety, Transactions, and Recovery
description: Understand mdrefit's preview-first lifecycle, global SQLite transaction store, conflict refusal, link repair rules, and MANUAL_RECOVERY procedure.
sidebar:
  order: 1
---

`mdrefit` separates planning from writing so both humans and AI agents can inspect every affected file and derived link update before changing anything on disk.

## Preview-first transaction lifecycle

Every mutating operation moves through explicit transaction states stored by `(edit_id, workspace_root)`:

| Action | Starting state | Result | Disk writes |
| - | - | - | - |
| `prepare` / `prepare_edit` | None | `pending` (returns 8-hex `edit_id`) | None |
| `prepare <edit_id>` / `prepare_edit(edit_id=...)` | `pending` or `committed` | Re-preview (forward or reversed undo diff) | None |
| `apply` / `apply_edit` | `pending` | `applied` (row becomes `committed`) | Yes |
| `apply` / `apply_edit` | `committed` | `verified` (idempotent retry) | None |
| `undo` / `undo_edit` | `committed` | `undone` (row and blobs deleted) | Yes |
| `undo` / `undo_edit` | `pending` | `discarded` (row and blobs deleted) | None |
| `undo` / `undo_edit` | Absent valid 8-hex ID | `noop` (idempotent) | None |

Malformed (non-8-hex) IDs raise `INVALID_OPERATION` on every command. Absent, expired, or wrong-workspace valid 8-hex IDs raise `EDIT_EXPIRED` on `apply` and re-preview; wrong-workspace IDs also fail fast with `EDIT_EXPIRED` on `undo`.

## Global state directory

Runtime state lives outside your repositories so workspaces stay clean:

- `~/.mdrefit/state.db` -- single SQLite database storing transaction records and binary payloads (overridable via `MDREFIT_STATE_DIR`).
- `~/.mdrefit/locks/<hash>.lock` -- OS kernel lock files that release automatically when a process exits.

Key properties:

- **Shared between CLI and MCP:** Both adapters read and write the same `state.db`, strictly scoped by `(edit_id, workspace_root)`. You can inspect or undo an agent's MCP edit from the CLI at any time.
- **1-day default TTL and immediate deletion:** Non-busy pending and committed rows expire after 1 day of inactivity and are opportunistically swept on new registrations for the active locked workspace. Successful `undo` and pending discard delete the row and its blobs immediately.
- **Compaction on demand:** SQLite `VACUUM` runs only when you invoke `mdrefit gc` (accepting `--older-than`, `--all`, and `-F json`).
- **Undo size cap:** Opaque (non-Markdown) files larger than `5 MiB` (`5242880` bytes) are excluded from the reversible payload cap; filter them out in bulk queries when needed.

## Conflict checks and independent undo

Sharing a file with another edit does not automatically invalidate a transaction. `mdrefit` checks target ownership, placement, and inbound links against the reviewed snapshot and preserves unrelated external edits.

Apply or undo refuses **before writing anything** (`FILE_CHANGED` or `UNDO_FILE_CHANGED`) and retains the prior transaction state when:

- A target section, file, or destination changed incompatibly after preview.
- A scoped edit's reviewed `old` match set changed externally, or a scoped/contextual undo's exact committed occurrences or local context no longer match.
- Any part of a repeated heading path became ambiguous after an external edit. (When a document is unchanged, identical sibling headings remain undoable.)
- A new unreviewed inbound link would need rewriting on apply or undo.

Re-run `prepare` against the current files rather than forcing speculative recovery.

## Link repair guarantees and bounds

- **Enabled by default:** Structural moves, copies, inserts, file relocations, and heading renames default to `repair_links=True` (opt out with `--no-repair-links` in the CLI or `"repair_links": false` in MCP).
- **Strict reviewed-only rule:** Both forward apply and undo refuse if an unreviewed inbound link appears after preview, so files you did not inspect are never silently edited.
- **Extraction undo consistency:** Undoing an extraction deletes the created receiver file only when it contains no independent added content, emitting a dangling-link warning if file-level inbound links remain. Late `#fragment` links targeting the moved section still reject with `UNDO_FILE_CHANGED` under `repair_links=True`.
- **CommonMark depth bounds:** Heading levels are constrained to H1--H6. Moves, merges, or updates that would push a heading past H6 fail before writing.

## Recovering from partial writes (`MANUAL_RECOVERY`)

> [!WARNING]
> Clearing a `busy=1` record removes recovery metadata from `state.db`; it does **not** undo partial changes on disk. Always inspect and repair the reported files first.

If publication fails partway through, `mdrefit` rolls back only verified writes in reverse order. When restoration itself is uncertain, it blocks replay, persists the transaction with `busy=1` (exempt from automatic TTL cleanup), and reports `MANUAL_RECOVERY` with `uncertain_paths`.

To resolve a `MANUAL_RECOVERY` record:

1. Inspect affected paths for the workspace:

   ```sh
   mdrefit -W /path/to/workspace status
   ```

2. Inspect the reported `uncertain_paths` on disk and restore or finish the intended Markdown content manually (for example, using Git).

3. Clear the `busy=1` record for that specific workspace:

   ```sh
   mdrefit -W /path/to/workspace gc --include-busy
   ```

`--include-busy --all` is rejected intentionally so unresolved recovery records in other workspaces cannot be cleared accidentally.

## Platform and filesystem notes

- **Symlinks:** Edit operations refuse symlinks unconditionally with `SYMLINK_UNSUPPORTED`. Read-only link audits (`check-links`) skip symlinks and report exit `5` when no broken links are found.
- **Ignore-rule case sensitivity:** `.gitignore` rules and cache directory names match case-insensitively on Windows and case-sensitively elsewhere. `mdrefit` does not inspect Git's `core.ignoreCase` or per-volume settings (for example, `build/` can miss `BUILD/` on a case-insensitive macOS volume). Review previews before applying.
- **Concurrent file moves:** Avoid creating files at either end of a move while `mdrefit` applies or reverses it. On POSIX, another process can race into the destination after the final check.
- **Windows file metadata:** Applying or undoing an edit replaces the file. On NTFS, this removes alternate data streams such as `Zone.Identifier`. Undo restores Markdown content only.
