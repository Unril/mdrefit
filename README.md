# mdrefit

<!-- mcp-name: io.github.Unril/mdrefit -->

[![CI](https://github.com/Unril/mdrefit/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Unril/mdrefit/actions/workflows/ci.yml) [![Docs](https://github.com/Unril/mdrefit/actions/workflows/docs.yml/badge.svg?branch=main)](https://github.com/Unril/mdrefit/actions/workflows/docs.yml) [![CodeQL](https://github.com/Unril/mdrefit/actions/workflows/codeql.yml/badge.svg?branch=main)](https://github.com/Unril/mdrefit/actions/workflows/codeql.yml) [![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/Unril/mdrefit/badge)](https://scorecard.dev/viewer/?uri=github.com/Unril/mdrefit) [![codecov](https://codecov.io/github/Unril/mdrefit/graph/badge.svg?token=F0QU1Z8F8W)](https://codecov.io/github/Unril/mdrefit) [![License: MIT](https://img.shields.io/badge/license-MIT-blue)](https://github.com/Unril/mdrefit/blob/main/LICENSE)

[![Python 3.15+](https://img.shields.io/badge/python-3.15%2B-blue)](https://www.python.org/) [![MCP](https://img.shields.io/badge/MCP-stdio%20server-6f42c1)](https://modelcontextprotocol.io/) [![Documentation](https://img.shields.io/badge/docs-unril.github.io%2Fmdrefit-5b87f5)](https://unril.github.io/mdrefit/) [![Platforms](https://img.shields.io/badge/platforms-Linux%20%7C%20macOS%20%7C%20Windows-black)](https://github.com/Unril/mdrefit)

CLI and MCP server for inspecting Markdown structure, auditing broken links, refactoring sections/files/folders, and repairing local links with reversible previews. Works from the terminal (`query`, `check-links`, `prepare`, `apply`, `undo`, `status`, `gc`, `mcp`) or as a lean 5-tool stdio MCP server for Claude, Codex, Grok, Pi, and Antigravity.

The first release is in development. With Python 3.15+ and [`uv`](https://docs.astral.sh/uv/), install from Git:

```sh
uv tool install git+https://github.com/Unril/mdrefit
mdrefit --version
```

Or run from a local checkout:

```sh
uv run --locked mdrefit query README.md -F tree
uv run --locked mdrefit check-links dev-docs
uv run --locked mdrefit mcp
```

Browse the [documentation](https://unril.github.io/mdrefit/) ([CLI reference](https://unril.github.io/mdrefit/reference/cli/), [MCP tool reference](https://unril.github.io/mdrefit/reference/mcp-tools/), and [`llms.txt`](https://unril.github.io/mdrefit/llms.txt)) for all commands, options, schemas, and defaults. Use `mdrefit --help` or `-h` for help and `mdrefit --version` for the installed version.

## Preview, apply, and undo

Every mutating command runs under `mdrefit prepare` without modifying files on disk and returns an 8-character hexadecimal `edit_id` (for example, `2e50d8e9`). Transaction state lives in a single global SQLite store (`~/.mdrefit/state.db`, overridable via `MDREFIT_STATE_DIR`) and expires after 1 day by default. Run `mdrefit status` to inspect recent edits with short stack indices (`-1`, `-2`, ...), or `mdrefit gc` to sweep expired entries sooner. No `.mdrefit/` folder or lock file is created inside user workspaces.

```sh
mdrefit query guide.md -F tree
mdrefit prepare update "guide.md/# Setup" --scope heading --old Setup --new Installation
mdrefit status
mdrefit prepare -1 --diff full
mdrefit apply -1
mdrefit undo -1
```

`-1`, `-2`, ... are CLI-only shorthand pointing at the current workspace's recent edits from `mdrefit status` (stable 8-hex `edit_id`s work everywhere and stay required on MCP).

Link repair is enabled by default for moves, copies, inserts, and heading renames (opt out with `--no-repair-links`). Pass `--diff stats|files|ops|trimmed|full` (default `files`) to tune preview detail, or `-F patch` to emit an uncolored untruncated unified diff suitable for `git apply`. Re-preview a pending `edit_id` or inspect a committed edit's reversed undo diff with `mdrefit prepare <edit_id>`.

### Example: query resolved links by section, then move a folder

On a copy of the sample workspace (`tests/fixtures/workspace/`), first find every H2 section under `docs/` that links to `notes/decisions.md` (resolving relative links across nested depths, ignoring code blocks and `.gitignore`d files, and pinning each match to its CommonMark `VfsPath` and line span -- hard to assemble with `rg` + `jq` alone):

```sh
mdrefit query docs -s 'select(.kind == "section" and .level == 2 and ((.links // []) | any(.resolved == "notes/decisions.md"))) | {section: .path, lines: "\(.line)-\(.end_line)", links: ([.links[] | select(.status == "ok") | .resolved] | unique)}'
```

```json
{"section":"docs/archive/old-guide.md/# Old guide/## Historical approach","lines":"5-10","links":["notes/decisions.md"]}
{"section":"docs/concepts/index.md/# Concepts/## Example questions","lines":"32-38","links":["notes/decisions.md"]}
{"section":"docs/concepts/notes.md/# Notes/## Ownership","lines":"33-37","links":["notes/decisions.md"]}
{"section":"docs/index.md/# Index/## Other material","lines":"13-21","links":["docs/archive/old-guide.md","notes/decisions.md","notes/glossary.md","notes/inventory.txt"]}
```

Now move `docs/tutorials` to `guides/tutorials` to preview all relocated files and automatic inbound link updates before touching disk:

```sh
mdrefit prepare move docs/tutorials guides/tutorials
```

Preview output (`derived` marks files updated automatically as a side effect of repairing links for the move):

```text
docs/concepts/index.md (+1 -1, derived)
docs/concepts/notes.md (+1 -1, derived)
docs/index.md (+2 -2, derived)
docs/operations.md (+1 -1, derived)
docs/reference/index.md (+1 -1, derived)
docs/tutorials/first-note.md -> guides/tutorials/first-note.md (+2 -2, moved, derived)
docs/tutorials/index.md -> guides/tutorials/index.md (+3 -3, moved, derived)
docs/tutorials/organize.md -> guides/tutorials/organize.md (+3 -3, moved, derived)
notes/glossary.md (+1 -1, derived)
README.md (+1 -1, derived)
Stats: +16 -16 lines
Edit ID: 2e50d8e9
```

Inspect the recent-edit stack with `mdrefit status` (defaults to 5 rows on a TTY; `-n 0` shows all):

```sh
mdrefit status
# ref  edit_id   status   updated_at            changes
# -1   2e50d8e9  pending  2026-12-25 21:43:44Z  +16 -16
```

Apply and undo with `-1` (or the explicit 8-hex `edit_id` `2e50d8e9`):

```sh
mdrefit apply -1
# Applied: 7 modified, 3 moved
# Edit ID: 2e50d8e9

mdrefit undo -1
# Undone: 7 modified, 3 moved
# Edit ID: 2e50d8e9
```

## CLI commands

| Group | Commands |
| - | - |
| Inspect | `query`, `check-links` |
| Edit | `prepare` (`EDIT_ID`, `--from-json`, or `move`, `copy`, `insert`, `remove`, `update`, `patch`) |
| Transactions | `apply`, `undo`, `status`, `gc` |
| Server | `mcp` |

## CLI results

`mdrefit query` embeds `purejq` (`--select` / `-s`, `--arg`, `--argjson`, `--slurp`) and built-in presets (`--template broken-links|links|backlinks|frontmatter`; both `broken-links` and `broken_links` are accepted). Query results compose cleanly with `prepare move|copy|remove|update --from-json -` and `--from-lines -`.

Results go to stdout (`-F tree`, `table`, `ndjson`, `json`, or `raw`), while `--meta`, warnings, and errors go to stderr. Global flags: `--workspace` / `-W`, `--error-format` (`human` or `json`), and `--color` (`auto`, `always`, or `never`).

| Exit | Meaning |
| -: | - |
| 0 | Success |
| 1 | File, storage, store, symlink, or recovery failure |
| 2 | Invalid input |
| 3 | Edit conflict, expired/wrong-workspace/out-of-range ref, or zero matches with `-e` / `--exit-status` |
| 4 | Broken local links |
| 5 | Incomplete link scan (skipped files), when no broken links were found |
| 130 | Interrupted |

## MCP server

Launch `mdrefit mcp` from the target workspace, set `MCP_WORKSPACE_ROOT` to its absolute path, pass the `workspace` tool argument per call, or call the `workspace` tool to inspect, set, or reset the active root for the current scope. Supported clients: latest versions of Claude CLI/App, Pi CLI, Codex CLI/App, Grok CLI, and Antigravity (AGY) CLI/App.

### Client setup

> **Pre-release notice:** `0.1.0` is not yet on PyPI. Until it is published, use `uvx --from git+https://github.com/Unril/mdrefit mdrefit mcp` (or `uv run --directory /abs/path/to/mdrefit --locked mdrefit mcp` from a local checkout).

CLI registration (Claude Code, Codex CLI, Grok CLI -- shown using the Git URL for pre-release):

```sh
claude mcp add --scope user mdrefit -- uvx --from git+https://github.com/Unril/mdrefit mdrefit mcp
codex mcp add mdrefit -- uvx --from git+https://github.com/Unril/mdrefit mdrefit mcp
grok mcp add mdrefit -- uvx --from git+https://github.com/Unril/mdrefit mdrefit mcp
```

JSON configuration for Antigravity (`~/.gemini/config/mcp_config.json`), Claude Desktop (`claude_desktop_config.json`), and Pi CLI (`.mcp.json` or `~/.config/mcp/mcp.json`, or run `/mcp-adapter setup`) -- shown for a local checkout:

```json
{
  "mcpServers": {
    "mdrefit": {
      "command": "uv",
      "args": [
        "run",
        "--directory",
        "/abs/path/to/mdrefit",
        "--locked",
        "mdrefit",
        "mcp"
      ],
      "env": {
        "MCP_WORKSPACE_ROOT": "/abs/path/to/workspace"
      }
    }
  }
}
```

Omit `env` if the client starts inside the workspace or if you pass `workspace` per call. After `0.1.0` is published to PyPI, shorten the command to `uvx mdrefit mcp` (see [MCP Server Setup](https://unril.github.io/mdrefit/guides/mcp-setup/) for copy-paste post-release snippets).

### Tools

| Tool | Purpose |
| - | - |
| `workspace` | Inspect, set, or reset the scoped workspace root |
| `query` | Traverse files, headings, frontmatter, links, and backlinks (`broken_links`, `links`, `backlinks`, `frontmatter`) |
| `prepare_edit` | Plan `move`, `copy`, `insert`, `remove`, or `update` (returning `edit_id`), or re-preview an existing `edit_id` |
| `apply_edit` | Apply a reviewed `edit_id` (or verify idempotently if already applied) |
| `undo_edit` | Reverse a committed `edit_id`, discard pending, or do nothing and succeed if absent |

## Platform and safety notes

- **Workspace scans:** Ignore rules match case-insensitively on Windows and case-sensitively elsewhere. They do not inspect Git's `core.ignoreCase` or per-volume settings (for example, `build/` can miss `BUILD/` on a case-insensitive macOS volume). Review previews before applying.
- **Concurrent file moves:** Avoid creating files at either end of a move while `mdrefit` applies or reverses it. On POSIX, another process can race into the destination after the final check.
- **Windows file metadata:** Applying or undoing an edit replaces the file. On NTFS, this removes alternate data streams such as `Zone.Identifier`. Undo restores Markdown content only.

## Documentation

- [Documentation site](https://unril.github.io/mdrefit/) ([CLI reference](https://unril.github.io/mdrefit/reference/cli/), [MCP tool reference](https://unril.github.io/mdrefit/reference/mcp-tools/), [`llms.txt`](https://unril.github.io/mdrefit/llms.txt))
- [Use cases](dev-docs/use-cases.md)
- [Engine architecture](dev-docs/architecture.md) and [contracts](dev-docs/architecture-contracts.md)
- [CLI and MCP design](dev-docs/cli-mcp-design.md) and [CLI reference](dev-docs/cli-reference.md)
- [Module layout](dev-docs/module-layout.md)
- [Performance benchmarks](dev-docs/performance.md)
- [CI and publishing](dev-docs/ci-and-publishing.md) and [distribution strategy](dev-docs/distribution-and-launch.md)
