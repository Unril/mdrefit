# mdrefit

<!-- mcp-name: io.github.Unril/mdrefit -->

![mdrefit: CLI and MCP server for Markdown refactoring](docs/public/og-image.png)

[![CI](https://github.com/Unril/mdrefit/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Unril/mdrefit/actions/workflows/ci.yml) [![Docs](https://github.com/Unril/mdrefit/actions/workflows/docs.yml/badge.svg?branch=main)](https://github.com/Unril/mdrefit/actions/workflows/docs.yml) [![CodeQL](https://github.com/Unril/mdrefit/actions/workflows/codeql.yml/badge.svg?branch=main)](https://github.com/Unril/mdrefit/actions/workflows/codeql.yml) [![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/Unril/mdrefit/badge)](https://scorecard.dev/viewer/?uri=github.com/Unril/mdrefit) [![OpenSSF Best Practices](https://www.bestpractices.dev/projects/18718/badge)](https://www.bestpractices.dev/projects/18718) [![codecov](https://codecov.io/github/Unril/mdrefit/graph/badge.svg?token=F0QU1Z8F8W)](https://codecov.io/github/Unril/mdrefit) [![License: MIT](https://img.shields.io/badge/license-MIT-blue)](https://github.com/Unril/mdrefit/blob/main/LICENSE)

[![Python 3.15+](https://img.shields.io/badge/python-3.15%2B-blue)](https://www.python.org/) [![MCP](https://img.shields.io/badge/MCP-stdio%20server-6f42c1)](https://modelcontextprotocol.io/) [![Documentation](https://img.shields.io/badge/docs-unril.github.io%2Fmdrefit-5b87f5)](https://unril.github.io/mdrefit/) [![Platforms](https://img.shields.io/badge/platforms-Linux%20%7C%20macOS%20%7C%20Windows-black)](https://github.com/Unril/mdrefit)

Use mdrefit from a terminal or MCP client to inspect Markdown, reorganize sections and files, and repair local links. Preview the changes before applying them. Untouched text, code blocks, indentation, BOM and line endings stay intact.

The first release is in development. With [`uv`](https://docs.astral.sh/uv/) (which downloads and manages Python `3.15+` automatically), install from Git:

```sh
uv tool install --python 3.15 git+https://github.com/Unril/mdrefit
mdrefit --version
```

From a local checkout, prefix commands with `uv run --locked`. Try these read-only checks from the repository root.

```sh
uv run --locked mdrefit query README.md
uv run --locked mdrefit query dev-docs -s '.audit.broken[]' --fail-if-any
```

Run `mdrefit --help` for commands or follow [Getting Started](https://unril.github.io/mdrefit/guides/getting-started/) to rename a heading in a scratch project.

## Preview, apply, and undo

`mdrefit prepare` saves a preview outside your workspace and returns an eight-character `edit_id`. Moves, copies, inserts and heading renames repair links by default. Use `--no-repair-links` to opt out.

### Example: move a folder with automatic link repair, then query links

Run the move with an installed `mdrefit` from a disposable copy of [the sample workspace](tests/fixtures/workspace/). Start with a vacant `guides/tutorials` destination. Stop if preparation fails.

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
docs/tutorials/first-note.md -> guides/tutorials/first-note.md (+2 -2, moved)
docs/tutorials/index.md -> guides/tutorials/index.md (+3 -3, moved)
docs/tutorials/organize.md -> guides/tutorials/organize.md (+3 -3, moved)
notes/glossary.md (+1 -1, derived)
README.md (+1 -1, derived)
Prepared 2e50d8e9 · 10 files · +16 -16
```

Substitute your ID for `2e50d8e9`. Preparation lists affected files. Inspect the complete diff before applying. Use `-F patch` to export it. Patch export rejects binary content changes and moves that include empty directories.

```sh
mdrefit status
mdrefit query 2e50d8e9 -s '.diff' -F raw
```

Apply only after reviewing all affected files.

```sh
mdrefit apply 2e50d8e9
# Applied 2e50d8e9 · 10 files
```

To reverse the move, preview the same ID again and review the inverse before running `undo`.

```sh
mdrefit query 2e50d8e9 -s '.diff' -F raw
```

If the inverse is correct, undo the move.

```sh
mdrefit undo 2e50d8e9
# Undone 2e50d8e9 · 10 files
```

Both CLI and MCP accept a full ID, a unique 3-7 character lowercase hex prefix or a position. `-1` selects the newest preview. Apply and undo keep its position. You can apply an undone edit again after mdrefit rechecks it. **Retry with the full ID** because new previews and garbage collection can shift positions.

**Before upgrading**, finish any edits you need to apply or undo. Opening older history with this version [clears saved edits across all workspaces](https://unril.github.io/mdrefit/concepts/safety-and-transactions/#upgrading-to-retained-history).

For a separate read-only example, run this query from the checkout root. It lists H2 sections that link to `notes/decisions.md` in the sample workspace.

```sh
uv run --locked mdrefit -W tests/fixtures/workspace query docs --arg t notes/decisions.md -F table \
  -s 'walk_nodes | sections | select(.level == 2 and .resolved_links[]?.resolved == $t) | {section: .path, line}'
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
| Inspect | `query` |
| Edit | `prepare` with `move`, `copy`, `insert`, `remove` or `update`. Join steps with `+` or pass an array with `--from-json`. |
| Transactions | `apply`, `undo`, `status`, `gc` |
| Server | `mcp` |

## CLI results

Use `mdrefit query` to inspect live files or a saved edit. A file or section returns its source. Use `-s 'walk_fs | files | .path' -F plain` for one file per line, `-s 'walk_nodes | sections | .path'` for headings or `-s '.changes[].path'` on an edit. Results go to stdout. Errors and broken-link scan diagnostics go to stderr. JSON edit results include a `warnings` field.

| Exit | Meaning |
| - | - |
| `0` | Success |
| `1` | File, storage, symlink or incomplete edit error |
| `2` | Invalid input |
| `3` | Conflict, `WORKSPACE_BUSY` lock timeout, expired or out-of-range reference, or no results with `-e` |
| `4` | `--fail-if-any` found a match |
| `5` | The link audit skipped files without finding breakage |
| `130` | Interrupted |

See the [CLI Reference](https://unril.github.io/mdrefit/reference/cli/#exit-codes) for flags and [CLI Workflows](https://unril.github.io/mdrefit/guides/cli-workflows/#audit-links-in-ci) for CI pipelines.

## MCP server

Configure your stdio client to launch `mdrefit mcp`. Set `MCP_WORKSPACE_ROOT` to the project you intend to edit and confirm the resolved path with `workspace()` before querying.

The server exposes 5 lean tools (`workspace`, `query`, `prepare_edit`, `apply_edit`, `undo_edit`). Pre-release registration example:

```sh
claude mcp add --scope user mdrefit -- uvx --python 3.15 --from git+https://github.com/Unril/mdrefit mdrefit mcp
```

See [MCP Server Setup](https://unril.github.io/mdrefit/guides/mcp-setup/) for Codex, Grok, Antigravity, Claude Desktop, and Pi configs (and post-`0.1.0` `uvx mdrefit mcp` snippets), plus the [MCP Tool Reference](https://unril.github.io/mdrefit/reference/mcp-tools/) for schemas and return shapes.

## Platform and safety notes

CLI and MCP share `~/.mdrefit/state.db` outside your workspace. `MDREFIT_STATE_DIR` overrides the state directory. Use `mdrefit status` to inspect recent edits and `mdrefit gc` to clean up history.

If you see `EDIT_INCOMPLETE`, follow [the recovery steps in Safety, Transactions, and Recovery](https://unril.github.io/mdrefit/concepts/safety-and-transactions/) to check the affected files. The same guide covers formatting, symlinks, ignore rules, concurrent moves and Windows file metadata.

## Documentation

User guides and reference:

- [Documentation site](https://unril.github.io/mdrefit/) ([`llms.txt`](https://unril.github.io/mdrefit/llms.txt))
- [Getting Started](https://unril.github.io/mdrefit/guides/getting-started/)
- [Querying with jq](https://unril.github.io/mdrefit/guides/querying-with-jq/)
- [CLI Workflows](https://unril.github.io/mdrefit/guides/cli-workflows/)
- [MCP Server Setup](https://unril.github.io/mdrefit/guides/mcp-setup/)
- [Safety, Transactions, and Recovery](https://unril.github.io/mdrefit/concepts/safety-and-transactions/)
- [CLI Reference](https://unril.github.io/mdrefit/reference/cli/) and [MCP Tool Reference](https://unril.github.io/mdrefit/reference/mcp-tools/)

### Contributor guide

| What do you need to know? | Start here |
| - | - |
| What should users be able to do? | [User stories and requirements](dev-docs/use-cases.md) |
| Why is the engine designed this way? | [Architecture, boundaries and trade-offs](dev-docs/architecture.md) |
| What fields can I query and what will I see? | [Query data, CLI output and preview examples](dev-docs/query-and-preview.md) |
| What must a component accept, return or reject? | [Types, protocols and behavioral contracts](dev-docs/architecture-contracts.md) |
| How do the components interact in a specific case? | [Worked scenarios and failure paths](dev-docs/architecture-scenarios.md) |
| What does each interface expose? | [CLI and MCP design](dev-docs/cli-mcp-design.md) and [generated CLI reference](dev-docs/cli-reference.md) |
| Where do I make and test a change? | [Module layout](dev-docs/module-layout.md) and [performance benchmarks](dev-docs/performance.md) |
| How does mdrefit compare with other tools? | [Markdown editing tools](dev-docs/agent-tool-comparison.md) |
| How do releases reach users? | [CI and publishing](dev-docs/ci-and-publishing.md) and [distribution strategy](dev-docs/distribution-and-launch.md) |
