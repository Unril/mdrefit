# Contributing

Thanks for helping improve `mdrefit`.

## Prerequisites

- Python `3.15+`
- Node.js `22.23.4+` (for Starlight docs checks and builds)
- [`uv`](https://docs.astral.sh/uv/)
- [`just`](https://github.com/casey/just) for the recipes below, plus PowerShell (`pwsh`) on Windows
- `actionlint` and `dprint` on your `PATH` for `just check`, and `markdownlint-cli2` for `just md-check`

## Local setup

Run `just` at the repository root to list recipes by task. Install all locked Python dependency groups with:

```sh
just setup
```

Site recipes install locked npm dependencies when `docs/node_modules` is missing. See [AGENTS.md](AGENTS.md) for repository conventions and [architecture.md](dev-docs/architecture.md) for the layered design.

## Checks before opening a PR

```sh
just format
just check-all
```

`just check-all` runs `just check` (workflows, static checks, tests and site validation), Markdown lint and link checks for the root guides and `dev-docs/`. Use the exit-code summary to rerun failed components directly during repairs. Finish with `just check-all`.

- Run `just types` for Python or `just docs-check` for Astro.
- Run `just test -n 0 tests/backend/` for a focused serial test run.
- Run `just md-check README.md AGENTS.md` for Markdown lint or `just mdrefit query -s '.audit.broken[]' --fail-if-any README.md` for links.

`just test` checks the generated CLI and MCP references without Node.js. Use `just docs --check` for that check alone or `just docs-build` for the full site and its links. If you edit CLI help text or MCP tool schemas, regenerate the reference docs and commit the updates:

```sh
just docs
```

## Pull requests

- Keep changes focused and add or update tests in the matching `tests/` subdirectory (`domain/`, `backend/`, `cli/`, `mcp/`, `benchmarks/`, `smoke/`).
- Do not modify `tests/fixtures/` unless a test specifically requires new fixture data.
- Use concise imperative commit subjects (for example, `Document local setup`), explain motivation and behavior, and include before-and-after examples for Markdown output changes.
