# Contributing

Thanks for helping improve `mdrefit`.

## Prerequisites

- Python `3.15+`
- Node.js `22.23.4+` (for Starlight docs checks and builds)
- [`uv`](https://docs.astral.sh/uv/)
- [`just`](https://github.com/casey/just) for the recipes below, plus PowerShell (`pwsh`) on Windows
- `actionlint` and `dprint` on your `PATH` for `just check`, and `markdownlint-cli2` for `just md-check`

## Local setup

Install the locked Python dependencies. If you only need the Python environment, you can run `uv sync --locked --all-groups` directly.

```sh
just setup
```

Read [AGENTS.md](AGENTS.md) for repository boundaries, coding conventions, and architecture invariants, and [dev-docs/architecture.md](dev-docs/architecture.md) for the layered design.

## Checks before opening a PR

```sh
just format
just check
just md-check
```

`just check` runs all required gates:

- **Docs and workflows:** workflow validation, CLI and Starlight doc drift checks, and the Starlight docs build with link validation.
- **Code quality:** Ruff lint/format, `dprint check`, `complexipy`, Vulture, `deptry`, and `pyscn` architecture checks.
- **Types and tests:** `astro check`, `basedpyright`, `uv check`, and `pytest`.

`just test` checks the generated CLI and MCP references without Node.js. Use `just docs --check` for that check alone or `just docs-build` for the full site and its links. If you edit CLI help text or MCP tool schemas, regenerate the reference docs and commit the updates:

```sh
just docs
```

For local link verification on edited Markdown files:

```sh
uv run --locked mdrefit check-links dev-docs
uv run --locked mdrefit check-links README.md
```

## Pull requests

- Keep changes focused and add or update tests in the matching `tests/` subdirectory (`domain/`, `backend/`, `cli/`, `mcp/`, `benchmarks/`, `smoke/`).
- Do not modify `tests/fixtures/` unless a test specifically requires new fixture data.
- Use concise imperative commit subjects (for example, `Document local setup`), explain motivation and behavior, and include before-and-after examples for Markdown output changes.
