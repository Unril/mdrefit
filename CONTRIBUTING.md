# Contributing

Thanks for helping improve `mdrefit`.

## Prerequisites

- Python `3.15+`
- Node.js `22.23.4+` (for Starlight docs checks and builds)
- [`uv`](https://docs.astral.sh/uv/)
- [`just`](https://github.com/casey/just) for the recipes below, plus PowerShell (`pwsh`) on Windows
- `actionlint` and `dprint` on your `PATH` for `just check`, and `markdownlint-cli2` for `just md-check`
- The native [`pngquant` CLI](https://pngquant.org/) on your `PATH` only if you run [`just icons`](dev-docs/icon-and-social-preview.md#regenerate-and-review)

## Local setup

Run `just` at the repository root to list recipes by task. Install all locked Python dependency groups with:

```sh
just setup
```

Site recipes install locked npm dependencies when `docs/node_modules` is missing. See [AGENTS.md](AGENTS.md) for repository conventions and [architecture.md](dev-docs/architecture.md) for the layered design.

## Updating documentation dependencies

Run `npm --prefix docs outdated` to compare installed, wanted and latest versions. Use `just docs-update` to update within the ranges in `docs/package.json`. Review `docs/package-lock.json`, then run `just docs-check` and `just docs-build`. The broader `just update` also upgrades Python dependencies and dprint plugins and starts the interactive Astro upgrade.

## Checks before opening a PR

```sh
just format
just check-all
```

`just check-all` runs `just check` (workflows, static checks, tests and site validation), Markdown lint and link checks for the root guides and `dev-docs/`. Use the exit-code summary to rerun failed components directly during repairs. Finish with `just check-all`.

- Run `just types` for Python or `just docs-check` to sync Astro content and check TypeScript and JavaScript marked with `// @ts-check`. If you add `.astro` components, add a component checker too. Plain `tsc` skips them.
- Run `just test -n 0 tests/backend/` for a focused serial test run.
- Run `just md-check README.md AGENTS.md` for Markdown lint or `just mdrefit query -s '.audit.broken[]' --fail-if-any README.md` for links.

`just docs-build` builds the site and validates links. The npm `postbuild` hook then tests the rendered diagrams and Markdown and LLM exports. To rerun those tests against the existing `docs/dist/` output, use `node --test docs/tests/exports.test.mjs`.

`just test` checks generated docs and runs shared examples without Node.js. Use `just docs --check` for the freshness check alone. Edit the source that owns the change.

- **CLI and MCP references** come from CLI help and MCP tool schemas.
- **jq fields and functions** belong in [jq.yaml](dev-docs/jq.yaml) with their example results. Keep explanations outside the generated blocks on the [query fields page](docs/src/content/docs/reference/query-fields.md).
- **Project Atlas commands shared by the guides and skill** belong in [examples.yaml](dev-docs/examples.yaml). Add `examples="list-sections read-section"` after `sh` on the opening code fence. The generator inserts the named commands in that order. Keep one-off examples in their guide.

Regenerate the docs and include the changes in your commit.

```sh
just docs
```

## Pull requests

- Keep changes focused and add or update tests in the matching `tests/` subdirectory (`domain/`, `backend/`, `cli/`, `mcp/`, `benchmarks/`, `smoke/`).
- Do not modify `tests/fixtures/` unless a test specifically requires new fixture data.
- Use concise imperative commit subjects (for example, `Document local setup`), explain motivation and behavior, and include before-and-after examples for Markdown output changes.
