# mdrefit

<!-- mcp-name: io.github.Unril/mdrefit -->

![mdrefit selects the Requirements and Install headings in docs/setup.md with a jq query.](https://unril.github.io/mdrefit/og-image.png)

[![Documentation][docs-badge]][docs] [![Python 3.15+][python-badge]](https://www.python.org/) [![Linux, macOS and Windows][platforms-badge]][platforms] [![MCP stdio server][mcp-badge]][mcp-setup] [![MIT license][license-badge]](https://github.com/Unril/mdrefit/blob/main/LICENSE)

[![CI][ci-badge]][ci] [![Docs build][build-badge]][docs-build] [![CodeQL][codeql-badge]][codeql] [![Codecov][coverage-badge]][coverage] [![OpenSSF Scorecard][scorecard-badge]][scorecard] [![OpenSSF Best Practices][practices-badge]][practices]

**mdrefit** lets you work with Markdown headings like files. Query a section by its path, move it to another document, and preview the links that need to change. Apply or undo the whole edit from the CLI or an MCP client.

## Install

Use [uv](https://docs.astral.sh/uv/) to install the CLI and MCP server together. uv can download Python 3.15 for you.

**Upgrading?** Use your previous version to finish any edits you still need. Opening an older database [clears saved edits across all workspaces][upgrade]. Your files stay in place.

**Available now from Git.** Make sure Git is on your `PATH`.

```sh
uv tool install --python 3.15 git+https://github.com/Unril/mdrefit
mdrefit --version
```

**After 0.1.0 is published on PyPI**, install with `uv tool install --python 3.15 mdrefit` or try it once with `uvx --python 3.15 mdrefit --version`.

From a local checkout, use `uv run --locked mdrefit`. Run `mdrefit --help` for available commands or follow the [two-file tutorial][tutorial] to start from scratch.

## Query Markdown

Run `mdrefit query` from your workspace root to list the top-level entries. Pick a Markdown file and run `mdrefit query FILE -s 'traverse | sections | .path'` with its path. Each result names a section you can read or edit directly.

The examples below use the [Project Atlas files](https://github.com/Unril/mdrefit/tree/main/tests/fixtures/workspace). Substitute your own paths or follow along with [a copy of Atlas][sample].

<!-- examples:queries -->

Print a document’s heading tree.

```sh
mdrefit query docs/setup.md -s tree
```

```text title="stdout"
setup.md
└── Setup
    ├── Requirements
    └── Install
```

Use `traverse | sections` to visit each heading and `.path` to read its exact address.

```sh
mdrefit query docs/setup.md -s 'traverse | sections | .path'
```

```text title="stdout"
docs/setup.md/# Setup
docs/setup.md/# Setup/## Requirements
docs/setup.md/# Setup/## Install
```

Copy the filename and all parent headings, including the `#` marks. Quote the full path so the shell treats it as one argument.

Read only the Install section.

```sh
mdrefit query 'docs/setup.md/# Setup/## Install'
```

````text title="stdout"
## Install

Run the installation command from the repository root.

```sh
uv sync
```
````

Find the pages linking to Install with `.backlinks[].document`. This version sorts the filenames.

```sh
mdrefit query 'docs/setup.md/# Setup/## Install' -s '[.backlinks[].document] | sort[]'
```

```text title="stdout"
README.md
docs/guide.md
```

The brackets collect the filenames into a list. `sort[]` sorts it and emits one filename at a time. For source lines, use `-s '.backlinks[] | {document, line}' -F table`.

Read just the `status` field from a document’s frontmatter.

```sh
mdrefit query docs/operations.md -s '.frontmatter.status'
```

```text title="stdout"
reviewed
```

Check local links and heading anchors across the whole workspace.

```sh
mdrefit query -s '.audit.broken[]' --fail-if-any -F ndjson
```

```text title="stderr"
meta: scanned=20 excluded=0 skipped=0 total=0
```

With no path, the scan starts at the workspace root. Broken targets go to stdout and scan counts go to stderr.

<!-- /examples -->

In this scan, `total=0` means no broken targets were found. Check [the scan counts][audit] for skipped or excluded files.

## Preview, apply, and undo

Use a [disposable copy of Project Atlas][sample] for this edit.

Replace `MOVE_ID` in the commands below with the full ID from the preview.

<!-- examples:move -->

**Before** — Three files in `docs/tutorials` have links from seven other files. The path `guides/tutorials` is vacant.

Preview moving the tutorials and repairing their links.

```sh
mdrefit prepare move docs/tutorials guides/tutorials
```

```text title="stdout"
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
Prepared MOVE_ID · 10 files · +16 -16
```

**After** — The preview lists three moves and seven automatic link repairs (`derived`). Files stay unchanged until you apply the edit.

Append the new path to the ID to read the proposed file.

```sh placeholder="MOVE_ID"
mdrefit query MOVE_ID/guides/tutorials/index.md
```

```text title="stdout (selected lines)"
4. Use the [review checklist](../../docs/reference/checklist.md).
Return to the [guide](../../docs/guide.md) for a broader overview of the workspace.
```

```text title="stderr"
Apply preview · Edit ID: MOVE_ID
```

Review the full diff for all ten files. Check links inside the moved folder and links from other pages.

```sh placeholder="MOVE_ID"
mdrefit query MOVE_ID -s '.diff' -F raw
```

<!-- dprint-ignore -->
```diff title="stdout (selected lines)"
-1. Read the [guide](../guide.md).
+1. Read the [guide](../../docs/guide.md).
-| [Tutorials](docs/tutorials/index.md) | Walk through common tasks |
+| [Tutorials](guides/tutorials/index.md) | Walk through common tasks |
```

```text title="stderr"
warning: Applying this edit changes 10 files.
Apply preview · Edit ID: MOVE_ID
```

From `guides/tutorials/first-note.md`, the link to `docs/guide.md` now goes up two directories.

If the changes look right, apply the edit.

```sh placeholder="MOVE_ID"
mdrefit apply MOVE_ID
```

```text title="stdout"
Applied MOVE_ID · 10 files
```

**After** — Run the same diff query again to review the reversal.

Undo the move and its link repairs with the same ID.

```sh placeholder="MOVE_ID"
mdrefit undo MOVE_ID
```

```text title="stdout"
Undone MOVE_ID · 10 files
```

<!-- /examples -->

Run `mdrefit status` to find a saved edit. Both CLI and MCP accept the full ID, a unique prefix of 3-7 lowercase hex digits or a position such as `-1` for the newest edit. You can reapply an undone edit after mdrefit rechecks it.

**Retry with the full ID.** Applying or undoing keeps an edit in place, but new previews and history cleanup can change which edit `-1` selects.

## CLI commands

| Task | Command |
| - | - |
| Inspect a path or saved edit | `mdrefit query` with an optional [jq expression][jq] |
| Preview changes | `mdrefit prepare` with `move`, `copy`, `insert`, `remove` or `update` |
| Apply or reverse an edit | `mdrefit apply` or `mdrefit undo` |
| List or clean up saved edits | `mdrefit status` or `mdrefit gc` |
| Start the stdio server | `mdrefit mcp` |

Join steps with a standalone `+` or pass a JSON array with `prepare --from-json`. Each step sees the previous steps' changes. If every step is already satisfied, mdrefit returns `noop` without saving an edit ID.

Moves, copies, inserts and heading renames repair local links by default. Use `--no-repair-links` to opt out. **Check the destination before a rename.** Moving a Markdown file onto an existing Markdown file appends the source body and merges frontmatter instead of replacing the destination.

## CLI results

The CLI uses `text` in a terminal and `ndjson` when you pipe or redirect stdout. Use `-F text` for unquoted lines in a pipeline and `-F raw` to export one scalar without adding a newline. See [output formats][formats].

Results go to stdout. Errors and link audit diagnostics go to stderr. JSON edit results include `warnings`. For a complete patch, use [`-F patch` on a saved edit][patch].

For [link audits in CI][audit], check the [exit code][exit-codes] and the scan counts. A scan that excludes every Markdown file can report zero broken links.

## MCP server

Configure your [Model Context Protocol](https://modelcontextprotocol.io/) client to launch `mdrefit mcp` over stdio. For example, register the server with Claude Code directly from Git.

```sh
claude mcp add --scope user mdrefit -- uvx --python 3.15 --from git+https://github.com/Unril/mdrefit mdrefit mcp
```

After publication, use the [PyPI setup instructions](https://unril.github.io/mdrefit/guides/mcp-setup/#after-the-pypi-release).

Use `query` to inspect files, `prepare_edit` to preview a change, and `apply_edit` or `undo_edit` to act on its ID. With the same workspace and state directory, you can [review an agent's edit in the CLI][agent-review].

The [mdrefit agent skill](https://github.com/Unril/mdrefit/blob/main/src/mdrefit/skills/mdrefit/SKILL.md) covers common CLI and MCP workflows, jq fields and functions, and CLI options. Start the server with `mdrefit mcp --skill` to [publish the skill over MCP][agent-skill] or copy the folder into your agent's local skills directory.

See [MCP setup][mcp-setup] for other clients and the [tool reference][mcp-tools] for inputs and results.

## Platform and safety notes

- **File access.** Scans respect `.gitignore` by default. Queries and copies can read outside the workspace, including through symlinks. Writes stay inside the workspace and never follow symlinks or junctions.
- **Formatting.** Edits preserve untouched text, fenced code, indentation, the UTF-8 BOM and uniform line endings. A preview warns before converting a mixed-ending file to LF. Undo keeps LF on surviving files.
- **History.** The CLI and MCP server share `~/.mdrefit/state.db` by default. Set `MDREFIT_STATE_DIR` to choose another directory. Undo requires [retained history][history].
- **Recovery.** If you see `EDIT_INCOMPLETE`, [check the affected files][recovery] before continuing.

## Documentation

- [Documentation site][docs] and [`llms.txt`](https://unril.github.io/mdrefit/llms.txt)
- [CLI workflows][workflows], [command reference][cli] and [output formats][formats]
- [Virtual paths][paths], [query fields][fields] and [querying with jq][jq]
- [Safety, transactions and recovery][safety]

### Contributor guide

Start with [Contributing](https://github.com/Unril/mdrefit/blob/main/CONTRIBUTING.md) for setup and checks.

| Topic | Developer docs |
| - | - |
| Product scope | [User stories and requirements][dev-use-cases] and [comparison with other tools][dev-comparison] |
| Design | [Architecture and trade-offs][dev-architecture], [contracts][dev-contracts] and [worked scenarios][dev-scenarios] |
| Interfaces | [CLI and MCP design][dev-adapters], [generated CLI reference][dev-cli] and [query and preview data][dev-query] |
| Implementation | [Module layout][dev-layout], [lazy jq fields][dev-lazy] and [benchmarks][dev-performance] |
| Artwork | [Icon and social preview][dev-artwork] |
| Releases | [CI and publishing][dev-ci] and [distribution strategy][dev-distribution] |

[docs-badge]: https://img.shields.io/badge/docs-unril.github.io%2Fmdrefit-5b87f5
[python-badge]: https://img.shields.io/badge/python-3.15%2B-blue
[platforms-badge]: https://img.shields.io/badge/platforms-Linux%20%7C%20macOS%20%7C%20Windows-black
[platforms]: https://unril.github.io/mdrefit/concepts/safety-and-transactions/#platform-and-filesystem-notes
[mcp-badge]: https://img.shields.io/badge/MCP-stdio%20server-6f42c1
[license-badge]: https://img.shields.io/badge/license-MIT-blue
[ci-badge]: https://github.com/Unril/mdrefit/actions/workflows/ci.yml/badge.svg?branch=main
[ci]: https://github.com/Unril/mdrefit/actions/workflows/ci.yml
[build-badge]: https://github.com/Unril/mdrefit/actions/workflows/docs.yml/badge.svg?branch=main
[docs-build]: https://github.com/Unril/mdrefit/actions/workflows/docs.yml
[codeql-badge]: https://github.com/Unril/mdrefit/actions/workflows/codeql.yml/badge.svg?branch=main
[codeql]: https://github.com/Unril/mdrefit/actions/workflows/codeql.yml
[coverage-badge]: https://codecov.io/github/Unril/mdrefit/graph/badge.svg?token=F0QU1Z8F8W
[coverage]: https://codecov.io/github/Unril/mdrefit
[scorecard-badge]: https://api.scorecard.dev/projects/github.com/Unril/mdrefit/badge
[scorecard]: https://scorecard.dev/viewer/?uri=github.com/Unril/mdrefit
[practices-badge]: https://www.bestpractices.dev/projects/18718/badge
[practices]: https://www.bestpractices.dev/projects/18718
[docs]: https://unril.github.io/mdrefit/
[tutorial]: https://unril.github.io/mdrefit/guides/getting-started/
[sample]: https://unril.github.io/mdrefit/guides/getting-started/#example-workspace
[jq]: https://unril.github.io/mdrefit/guides/querying-with-jq/
[workflows]: https://unril.github.io/mdrefit/guides/cli-workflows/
[patch]: https://unril.github.io/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches
[audit]: https://unril.github.io/mdrefit/guides/cli-workflows/#audit-links-in-ci
[cli]: https://unril.github.io/mdrefit/reference/cli/
[exit-codes]: https://unril.github.io/mdrefit/reference/cli/#exit-codes
[mcp-setup]: https://unril.github.io/mdrefit/guides/mcp-setup/
[agent-skill]: https://unril.github.io/mdrefit/guides/mcp-setup/#give-an-agent-the-mdrefit-skill
[mcp-tools]: https://unril.github.io/mdrefit/reference/mcp-tools/
[agent-review]: https://unril.github.io/mdrefit/guides/mcp-setup/#review-an-agents-edit-in-the-cli
[paths]: https://unril.github.io/mdrefit/concepts/virtual-paths/
[fields]: https://unril.github.io/mdrefit/reference/query-fields/
[formats]: https://unril.github.io/mdrefit/reference/output-formats/
[safety]: https://unril.github.io/mdrefit/concepts/safety-and-transactions/
[upgrade]: https://unril.github.io/mdrefit/concepts/safety-and-transactions/#upgrading-to-retained-history
[history]: https://unril.github.io/mdrefit/concepts/safety-and-transactions/#manage-saved-edits
[recovery]: https://unril.github.io/mdrefit/concepts/safety-and-transactions/#incomplete-edits
[dev-use-cases]: https://github.com/Unril/mdrefit/blob/main/dev-docs/use-cases.md
[dev-comparison]: https://github.com/Unril/mdrefit/blob/main/dev-docs/agent-tool-comparison.md
[dev-architecture]: https://github.com/Unril/mdrefit/blob/main/dev-docs/architecture.md
[dev-contracts]: https://github.com/Unril/mdrefit/blob/main/dev-docs/architecture-contracts.md
[dev-scenarios]: https://github.com/Unril/mdrefit/blob/main/dev-docs/architecture-scenarios.md
[dev-adapters]: https://github.com/Unril/mdrefit/blob/main/dev-docs/cli-mcp-design.md
[dev-cli]: https://github.com/Unril/mdrefit/blob/main/dev-docs/cli-reference.md
[dev-query]: https://github.com/Unril/mdrefit/blob/main/dev-docs/query-and-preview.md
[dev-layout]: https://github.com/Unril/mdrefit/blob/main/dev-docs/module-layout.md
[dev-lazy]: https://github.com/Unril/mdrefit/blob/main/dev-docs/purejq-lazy-fields.md
[dev-performance]: https://github.com/Unril/mdrefit/blob/main/dev-docs/performance.md
[dev-artwork]: https://github.com/Unril/mdrefit/blob/main/dev-docs/icon-and-social-preview.md
[dev-ci]: https://github.com/Unril/mdrefit/blob/main/dev-docs/ci-and-publishing.md
[dev-distribution]: https://github.com/Unril/mdrefit/blob/main/dev-docs/distribution-and-launch.md
