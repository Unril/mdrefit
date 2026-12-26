---
title: Safety, Transactions, and Recovery
description: Understand mdrefit's preview-first lifecycle, formatting fidelity, global SQLite transaction store, conflict refusal, link repair rules, and MANUAL_RECOVERY procedure.
sidebar:
  order: 1
---

`mdrefit` separates planning from writing so both humans and AI agents can inspect every affected file and derived link update before changing anything on disk.

## Preview-first transaction lifecycle

Every mutating operation moves through explicit transaction states stored by `(edit_id, workspace_root)`:

```mermaid
stateDiagram-v2
    [*] --> pending: prepare / prepare_edit
    pending --> pending: prepare EDIT_ID (re-preview)
    pending --> [*]: undo (discarded)
    pending --> committed: apply / apply_edit
    committed --> committed: apply (verified) / prepare EDIT_ID
    committed --> [*]: undo (undone)
    pending --> manual_recovery: partial write failure
    committed --> manual_recovery: uncertain undo rollback
    manual_recovery --> [*]: repair disk + gc --include-busy
```

| Action | Starting state | Result | Disk writes |
| - | - | - | - |
| `prepare` / `prepare_edit` | None | `pending` (returns 8-character hexadecimal `edit_id`, e.g. `2e50d8e9`) | None |
| `prepare <edit_id>` / `prepare_edit(edit_id=...)` | `pending` or `committed` | Re-preview (forward or reversed undo diff) | None |
| `apply` / `apply_edit` | `pending` | `applied` (row becomes `committed`) | Yes |
| `apply` / `apply_edit` | `committed` | `verified` (idempotent retry) | None |
| `undo` / `undo_edit` | `committed` | `undone` (row and blobs deleted) | Yes |
| `undo` / `undo_edit` | `pending` | `discarded` (row and blobs deleted) | None |
| `undo` / `undo_edit` | Absent valid `edit_id` | `noop` (do nothing and succeed) | None |

Invalid `edit_id` handling:

- **Malformed ID** (not 8 hex characters, or invalid CLI stack ref such as `-0` / `-01`): raises `INVALID_OPERATION` on every command.
- **Absent, expired, or out-of-range `-N` ref**: raises `EDIT_EXPIRED` on `apply`, re-preview, and `undo -N`; `undo` on a genuinely absent valid 8-hex ID returns `noop`.
- **Wrong-workspace ID** (valid ID belonging to another workspace): raises `EDIT_EXPIRED` on `apply`, re-preview, and `undo`.
- **CLI-only stack indices (`-1`, `-2`, ...) and hex prefixes (3--7 lowercase hex chars):** `mdrefit status` assigns `-1`, `-2`, ... to live and unfinished `MANUAL_RECOVERY` (`busy`) workspace transactions ordered most recently updated first (excluding expired non-busy rows). On `prepare`, `apply`, and `undo`, a unique 3--7 hex prefix resolves against the same current-workspace list (0 matches raise `EDIT_EXPIRED`; 2+ matches raise `AMBIGUOUS` listing candidates). MCP tools accept strict 8-hex `edit_id` only.

## Global state directory

Runtime state lives outside your repositories so workspaces stay clean:

- `~/.mdrefit/state.db` -- single SQLite database storing transaction records and binary payloads (overridable via `MDREFIT_STATE_DIR`).
- `~/.mdrefit/locks/<hash>.lock` -- OS kernel lock files that release automatically when a process exits.

Key properties:

- **Shared between CLI and MCP:** Both the CLI and the MCP server read and write the same `state.db`, strictly scoped by `(edit_id, workspace_root)`. You can inspect or undo an agent's MCP edit from the CLI at any time.
- **1-day default TTL and immediate deletion:** Non-busy pending and committed rows expire after 1 day of inactivity and are automatically cleaned up the next time you run `prepare` in that workspace. Successful `undo` and pending discard delete the row and its blobs immediately.
- **Compaction on demand:** SQLite `VACUUM` runs only when you invoke `mdrefit gc` (accepting `--older-than`, `--all`, and `-F json`).
- **File and undo size caps:** `mdrefit` enforces a `5 MiB` (`5,242,880`-byte) per-file limit on reads, text edits, and deletions, plus a `20 MiB` per-transaction cap on stored undo data (`FILE_TOO_LARGE`). Unchanged files larger than `5 MiB` can still be moved/renamed and listed with `--heading-depth 0`, but cannot be edited or removed with reversible undo (filter them out in bulk remove queries when needed).

## Conflict checks and independent undo

Sharing a file with another edit does not automatically invalidate a transaction. `mdrefit` checks target ownership, placement, and inbound links against the reviewed snapshot and preserves unrelated external edits.

Apply or undo refuses **before writing anything** (`FILE_CHANGED` or `UNDO_FILE_CHANGED`) and retains the prior transaction state when:

- A target section, file, or destination changed incompatibly after preview.
- A scoped edit's reviewed `old` match set changed externally, or a scoped/contextual undo's exact committed occurrences or local context no longer match.
- Any part of a repeated heading path became ambiguous after an external edit. (When a document is unchanged, identical sibling headings remain undoable.)
- A new unreviewed inbound link would need rewriting on apply or undo.

Re-run `prepare` against the current files rather than forcing speculative recovery.

## Formatting fidelity and link repair guarantees

- **Byte-preserving edits:** `mdrefit` stores Markdown bodies as immutable strings and rewrites only touched spans. Untouched prose, hard line breaks, fenced code blocks, indentation, list formatting, UTF-8 BOM, and `CRLF`/`LF` line endings stay intact -- files are never globally reformatted. New files default to `LF` (or inherit the donor file's line ending on single-source extraction/copy).
- **Supported Markdown and links:** CommonMark/GFM headings (H1--H6), YAML (`---`) and TOML (`+++`) frontmatter, inline links, images (`![alt](path)`), and reference link definitions. Only local workspace paths and `#fragment` anchors are validated and rewritten; external `http(s)://` URLs are reported as `"external"` (never fetched), and `[[wikilinks]]` or site-root URLs (`/docs/...`) are left untouched.
- **Enabled by default:** Structural moves, copies, inserts, file relocations, and heading renames default to `repair_links=True` (opt out with `--no-repair-links` in the CLI or `"repair_links": false` in MCP).
- **Strict reviewed-only rule:** Both forward apply and undo refuse if an unreviewed inbound link appears after preview, so files you did not inspect are never silently edited.
- **Moving or copying sections into new files:** When undoing a move or copy that created a new file, `mdrefit` deletes that file only if you have not added independent content to it. If file-level links still point to the removed file, `mdrefit` emits a dangling-link warning; if new `#fragment` links targeting a moved section were added after preview, undo rejects with `UNDO_FILE_CHANGED` under `repair_links=True`.
- **CommonMark depth bounds:** Heading levels are constrained to H1--H6. Moves, merges, or updates that would push a heading past H6 fail before writing.

## Recovering from partial writes (`MANUAL_RECOVERY`)

> [!WARNING]
> Clearing a `busy` (`MANUAL_RECOVERY`) record removes recovery metadata from `state.db`; it does **not** undo partial changes on disk. Always inspect and repair the reported files first.

If publication fails partway through, `mdrefit` rolls back only verified writes in reverse order. When restoration itself is uncertain, it blocks replay, persists the transaction as `busy` (exempt from automatic TTL cleanup), and reports `MANUAL_RECOVERY` with `uncertain_paths`.

To resolve a `MANUAL_RECOVERY` record:

1. Inspect affected paths for the workspace (pass `-F json` for structured output):

   ```sh placeholder="/path/to/workspace"
   mdrefit -W /path/to/workspace status -F json
   ```

   Sample output showing a `busy` record requiring manual recovery:

   ```jsonc
   [
     {
       "ref": "-1",
       "edit_id": "2e50d8e9",
       "workspace_root": "/path/to/workspace",
       "status": "committed",
       "busy": true, // [!code warning] Exempt from automatic TTL cleanup until manually cleared.
       "diff_stats": "+16 -16",
       "created_at": "2026-12-25T19:00:00+00:00",
       "updated_at": "2026-12-25T19:00:05+00:00",
       "uncertain_paths": ["docs/guide.md", "docs/index.md"] // [!code warning] Inspect and reconcile these files on disk first.
     }
   ]
   ```

2. Inspect the reported `uncertain_paths` on disk and restore or finish the intended Markdown content manually (for example, using Git).

3. Clear the `busy` record for that specific workspace:

   ```sh placeholder="/path/to/workspace"
   mdrefit -W /path/to/workspace gc --include-busy
   ```

`--include-busy --all` is rejected intentionally so unresolved recovery records in other workspaces cannot be cleared accidentally.

## Platform and filesystem notes

- **Symlinks:** Edit operations refuse symlinks unconditionally with `SYMLINK_UNSUPPORTED`. Read-only link audits (`check-links`) skip symlinks and report exit `5` when skipped files occur with zero broken links found.
- **Ignore-rule case sensitivity:** `.gitignore` rules match case-insensitively on Windows and case-sensitively elsewhere. `mdrefit` does not inspect Git's `core.ignoreCase` or per-volume settings (for example, `build/` can miss `BUILD/` on a case-insensitive macOS volume). Review previews before applying.
- **Concurrent file moves:** Avoid creating files at either end of a move while `mdrefit` applies or reverses it. On POSIX, another process can race into the destination after the final check.
- **Windows file metadata:** Applying or undoing an edit replaces the file. On NTFS, this removes alternate data streams such as `Zone.Identifier`. Undo restores Markdown content only.
