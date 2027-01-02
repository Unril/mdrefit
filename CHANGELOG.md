# Changelog

All notable changes to `mdrefit` are documented in this file. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Version `0.1.0` has not yet been released.

## [Unreleased]

**Upgrading to schema 19 clears earlier edit history across all workspaces.** Use the previous version to finish any edits you still need to apply or undo. Opening the older database resets history and leaves workspace files in place.

### Added

- Query a Markdown node or saved edit with jq. Read exact source, list files with `traverse_fs`, explore headings with `traverse`, inspect backlinks and audit missing targets with `.audit.broken[]`.
- Return only summary fields for whole jq records (`path`, `kind` on nodes; `edit_id`, `status`, `mode`, `warnings` on edits; `path`, `action`, `old_path` on changes). Select additional fields explicitly, for example `{path, body}`.
- Read mixed line endings and warn before rewriting them as LF. Undo keeps LF on surviving files. Removed files return with their original bytes.
- Default CLI output to `text` in terminals and `ndjson` when captured, piped or redirected. Use `-F text` for unquoted lines in a pipeline and `-F raw` for a single exact string.
- Move, copy, insert, remove or update content. Split and merge documents with automatic link repair and merge frontmatter by key.
- Prepare an ordered transaction with `+` in the CLI or an operation array in MCP. Inspect the projected workspace with `query`, review `.trimmed` or export a complete diff with `-F patch`.
- Apply, undo and reapply edits by ID across CLI and MCP restarts. Undo independent edits out of order. Conflicting changes stop publication. If recovery is uncertain, `EDIT_INCOMPLETE` blocks replay of that edit.
- Use four stdio MCP tools (`query`, `prepare_edit`, `apply_edit`, `undo_edit`) by default with compact `$defs` and `$ref` schemas. MCP also accepts V4A `patch` hunks.
- Store history and locks outside the workspace in `~/.mdrefit/state.db` and `~/.mdrefit/locks/`. Override the location with `MDREFIT_STATE_DIR`. Cleanup covers interrupted edits and skips active writers.
- Follow the [documentation site](https://unril.github.io/mdrefit/) for CLI and MCP walkthroughs, transaction safety, generated references and `llms.txt`.
