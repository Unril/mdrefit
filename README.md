# mdrefit

<!-- mcp-name: io.github.Unril/mdrefit -->

![mdrefit: CLI and MCP server for Markdown refactoring](docs/public/og-image.png)

[![CI](https://github.com/Unril/mdrefit/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Unril/mdrefit/actions/workflows/ci.yml) [![Docs](https://github.com/Unril/mdrefit/actions/workflows/docs.yml/badge.svg?branch=main)](https://github.com/Unril/mdrefit/actions/workflows/docs.yml) [![CodeQL](https://github.com/Unril/mdrefit/actions/workflows/codeql.yml/badge.svg?branch=main)](https://github.com/Unril/mdrefit/actions/workflows/codeql.yml) [![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/Unril/mdrefit/badge)](https://scorecard.dev/viewer/?uri=github.com/Unril/mdrefit) [![OpenSSF Best Practices](https://www.bestpractices.dev/projects/18718/badge)](https://www.bestpractices.dev/projects/18718) [![codecov](https://codecov.io/github/Unril/mdrefit/graph/badge.svg?token=F0QU1Z8F8W)](https://codecov.io/github/Unril/mdrefit) [![License: MIT](https://img.shields.io/badge/license-MIT-blue)](https://github.com/Unril/mdrefit/blob/main/LICENSE)

[![Python 3.15+](https://img.shields.io/badge/python-3.15%2B-blue)](https://www.python.org/) [![MCP](https://img.shields.io/badge/MCP-stdio%20server-6f42c1)](https://modelcontextprotocol.io/) [![Documentation](https://img.shields.io/badge/docs-unril.github.io%2Fmdrefit-5b87f5)](https://unril.github.io/mdrefit/) [![Platforms](https://img.shields.io/badge/platforms-Linux%20%7C%20macOS%20%7C%20Windows-black)](https://github.com/Unril/mdrefit)

CLI and MCP server for inspecting Markdown structure, auditing broken links, refactoring sections/files/folders, and repairing local links with reversible previews. Edits preserve untouched bytes, code blocks, indentation, BOM, and `CRLF`/`LF` line endings verbatim without reformatting whole files. Works from the terminal (`query`, `check-links`, `prepare`, `apply`, `undo`, `status`, `gc`, `mcp`) or with any standard stdio MCP client (tested with Claude, Codex, Grok, Pi, and Antigravity).

The first release is in development. With [`uv`](https://docs.astral.sh/uv/) (which downloads and manages Python `3.15+` automatically), install from Git:

```sh
uv tool install --python 3.15 git+https://github.com/Unril/mdrefit
mdrefit --version
```

Or run from a local checkout:

```sh
uv run --locked mdrefit query README.md -F tree
uv run --locked mdrefit check-links dev-docs
uv run --locked mdrefit mcp
```

Browse the [documentation](https://unril.github.io/mdrefit/) ([Getting Started](https://unril.github.io/mdrefit/guides/getting-started/), [Querying with jq](https://unril.github.io/mdrefit/guides/querying-with-jq/), [CLI Workflows](https://unril.github.io/mdrefit/guides/cli-workflows/), [MCP Setup](https://unril.github.io/mdrefit/guides/mcp-setup/), [CLI Reference](https://unril.github.io/mdrefit/reference/cli/), [MCP Tool Reference](https://unril.github.io/mdrefit/reference/mcp-tools/), and [`llms.txt`](https://unril.github.io/mdrefit/llms.txt)). Use `mdrefit --help` or `-h` for help and `mdrefit --version` for the installed version.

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

`-1`, `-2`, ... and unique 3--7 hex prefixes are CLI-only interactive shorthand pointing at the current workspace's recent edits from `mdrefit status` (stable 8-hex `edit_id`s work everywhere and stay required on MCP).

Link repair is enabled by default for moves, copies, inserts, and heading renames (opt out with `--no-repair-links`). Pass `--diff stats|files|ops|trimmed|full` (default `files`) to tune preview detail, or `-F patch` to emit an uncolored untruncated unified diff suitable for `git apply`. Re-preview a pending `edit_id` or inspect a committed edit's reversed undo diff with `mdrefit prepare <edit_id>`.

### Example: move a folder with automatic link repair, then query links

Move `docs/tutorials` to `guides/tutorials` to preview all relocated files and automatic inbound/outbound link updates before touching disk:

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

Inspect recent edits, apply, and undo with `-1` (or the explicit 8-hex `edit_id` `2e50d8e9`):

```sh
mdrefit status
# ref  edit_id   status   updated_at            changes
# -1   2e50d8e9  pending  2026-12-25 21:43:44Z  +16 -16

mdrefit apply -1
# Applied: 7 modified, 3 moved
# Edit ID: 2e50d8e9

mdrefit undo -1
# Undone: 7 modified, 3 moved
# Edit ID: 2e50d8e9
```

Query every H2 section under `docs/` that links to `notes/decisions.md` using built-in `jq` filtering (resolving relative links across nested directories, ignoring code blocks and `.gitignore`d files, and pinning each match to its virtual path `file.md/# Heading` and line number):

```sh
mdrefit query docs --arg t notes/decisions.md -F table \
  -s 'select(.level == 2 and .links[]?.resolved == $t) | {section: .path, line}'
```

```text
section                                                       line
docs/archive/old-guide.md/# Old guide/## Historical approach  5
docs/concepts/index.md/# Concepts/## Example questions        32
docs/concepts/notes.md/# Notes/## Ownership                   33
docs/index.md/# Index/## Other material                       13
```

## CLI commands

| Group | Commands |
| - | - |
| Inspect | `query`, `check-links` |
| Edit | `prepare` (`EDIT_ID`, `--from-json`, or `move`, `copy`, `insert`, `remove`, `update`, `patch`) |
| Transactions | `apply`, `undo`, `status`, `gc` |
| Server | `mcp` |

## CLI results

`mdrefit query` includes built-in `jq` filtering (`--select` / `-s`, `--arg`, `--argjson`, `--slurp`; no external `jq` install needed) and built-in presets (`--template broken-links|links|backlinks|frontmatter`; both `broken-links` and `broken_links` are accepted). Results write to stdout (`-F tree|table|ndjson|json|raw`); `--meta`, warnings, and errors write to stderr.

Exit codes: `0` success, `1` storage/file/symlink/recovery error, `2` invalid input, `3` conflict / expired or out-of-range ref / empty `-e` match, `4` broken local links, `5` skipped files with zero broken links, `130` interrupted. See the [CLI Reference](https://unril.github.io/mdrefit/reference/cli/#exit-codes) and [CLI Workflows](https://unril.github.io/mdrefit/guides/cli-workflows/#audit-links-in-ci) for full details and CI pipelines.

## MCP server

Launch `mdrefit mcp` from the target workspace, set `MCP_WORKSPACE_ROOT`, or call the `workspace` tool to inspect, set, or reset the active root. Works with any standard stdio MCP client (actively tested with Claude CLI/App, Pi CLI, Codex CLI/App, Grok CLI, and Antigravity CLI/App).

The server exposes 5 lean tools (`workspace`, `query`, `prepare_edit`, `apply_edit`, `undo_edit`). Pre-release registration example:

```sh
claude mcp add --scope user mdrefit -- uvx --python 3.15 --from git+https://github.com/Unril/mdrefit mdrefit mcp
```

See [MCP Server Setup](https://unril.github.io/mdrefit/guides/mcp-setup/) for Codex, Grok, Antigravity, Claude Desktop, and Pi configs (and post-`0.1.0` `uvx mdrefit mcp` snippets), plus the [MCP Tool Reference](https://unril.github.io/mdrefit/reference/mcp-tools/) for schemas and return shapes.

## Platform and safety notes

See [Safety, Transactions, and Recovery](https://unril.github.io/mdrefit/concepts/safety-and-transactions/) for formatting guarantees, symlink handling, `.gitignore` case sensitivity, concurrent move caveats, Windows NTFS metadata behavior, and `MANUAL_RECOVERY` steps.

## Documentation

User guides and reference:

- [Documentation site](https://unril.github.io/mdrefit/) ([`llms.txt`](https://unril.github.io/mdrefit/llms.txt))
- [Getting Started](https://unril.github.io/mdrefit/guides/getting-started/)
- [Querying with jq](https://unril.github.io/mdrefit/guides/querying-with-jq/)
- [CLI Workflows](https://unril.github.io/mdrefit/guides/cli-workflows/)
- [MCP Server Setup](https://unril.github.io/mdrefit/guides/mcp-setup/)
- [Safety, Transactions, and Recovery](https://unril.github.io/mdrefit/concepts/safety-and-transactions/)
- [CLI Reference](https://unril.github.io/mdrefit/reference/cli/) and [MCP Tool Reference](https://unril.github.io/mdrefit/reference/mcp-tools/)

Architecture and contributor docs:

- [Use cases](dev-docs/use-cases.md)
- [Engine architecture](dev-docs/architecture.md) and [contracts](dev-docs/architecture-contracts.md)
- [CLI and MCP design](dev-docs/cli-mcp-design.md) and [CLI reference](dev-docs/cli-reference.md)
- [Module layout](dev-docs/module-layout.md)
- [Performance benchmarks](dev-docs/performance.md)
- [CI and publishing](dev-docs/ci-and-publishing.md) and [distribution strategy](dev-docs/distribution-and-launch.md)
