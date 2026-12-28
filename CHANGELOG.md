# Changelog

All notable changes to `mdrefit` are documented in this file. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Version `0.1.0` has not yet been released.

## [Unreleased]

### Added

- Prepare ordered steps with `+` or an operation array. Inspect the projected workspace and complete diffs with `query`. Append document bodies and merge frontmatter by key.

- Retain undone edits for reapplication across CLI and MCP restarts. Apply and undo preserve creation order. History cleanup covers interrupted edits and skips active writers. **Upgrading to schema 15 clears earlier edit history across all workspaces.**

- Unified CLI (`query`, `check-links`, `prepare`, `apply`, `undo`, `status`, `gc`, `mcp`) with embedded `jq` queries (`purejq`), shared views (`broken-links`, `links`, `backlinks`, `frontmatter`), and composable `--from-json` / `--from-lines` pipelines.
- Lean 5-tool stdio MCP server (`workspace`, `query`, `prepare_edit`, `apply_edit`, `undo_edit`) supporting `move`, `copy`, `insert`, `remove`, `update` and `patch` operations with compact `$defs`/`$ref` schemas for Claude, Codex, Grok, Pi, and Antigravity.
- Preview-first transactional edits with change views (`stats`, `files`, `ops`, `trimmed`, `diff`), `-F patch` export, automatic bidirectional link repair, strict reviewed-only conflict checks, independent out-of-order undo, and `EDIT_INCOMPLETE` tracking.
- Global runtime state under `~/.mdrefit/state.db` (SQLite) and `~/.mdrefit/locks/` (OS kernel locks), overridable via `MDREFIT_STATE_DIR`, leaving no hidden files inside user workspaces.
- Public Astro Starlight documentation site at `https://unril.github.io/mdrefit/` with Getting Started, CLI Workflows, MCP Server Setup, and Safety/Transactions guides, auto-generated CLI and MCP tool references, link validation, and `llms.txt` generation.
