# Changelog

All notable changes to `mdrefit` are documented in this file. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Version `0.1.0` has not yet been released.

## [Unreleased]

### Added

- Unified Cyclopts CLI (`query`, `check-links`, `prepare`, `apply`, `undo`, `status`, `gc`, `mcp`) with embedded `purejq` queries, built-in templates (`broken_links`, `links`, `backlinks`, `frontmatter`), and composable `--from-json` / `--from-lines` pipelines.
- Lean 5-tool FastMCP stdio server (`workspace`, `query`, `prepare_edit`, `apply_edit`, `undo_edit`) supporting `move`, `copy`, `insert`, `remove`, and `update` operations with `$defs`/`$ref` schemas for Claude, Codex, Grok, Pi, and Antigravity.
- Preview-first transactional edits with 5-level diff modes (`stats`, `files`, `ops`, `trimmed`, `full`), `-F patch` export, automatic bidirectional link repair, strict reviewed-only conflict checks, independent out-of-order undo, and `MANUAL_RECOVERY` tracking.
- Global runtime state under `~/.mdrefit/state.db` (SQLite + `JSONB`) and `~/.mdrefit/locks/` (OS kernel locks), overridable via `MDREFIT_STATE_DIR`, leaving no hidden files inside user workspaces.
- Public Astro Starlight documentation site at `https://unril.github.io/mdrefit/` with Getting Started, CLI Workflows, MCP Server Setup, and Safety/Transactions guides, auto-generated CLI and MCP tool references, link validation, and `llms.txt` generation.
