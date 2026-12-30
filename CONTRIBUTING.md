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

Run `npm --prefix docs outdated` to compare installed, wanted and latest versions. Use `just docs-update` to update within the ranges in `docs/package.json`. Review `docs/package-lock.json`, then run `just docs-check` and `just docs-build`. The broader `just update` also updates GitHub Actions pins, upgrades Python dependencies and dprint plugins and starts the interactive Astro upgrade.

## Updating GitHub Actions

Run `just actions-update` to update workflow commit SHAs and version comments in place with [gha-update](https://gha-update.readthedocs.io/). The recipe uses `uvx` and formats the workflows with `dprint` to keep LF line endings on Windows.

Updates can cross major versions. Review `git diff -- .github/workflows` for breaking changes. Check tool versions in `with:` inputs and the [CLI guide's workflow example](docs/src/content/docs/guides/cli-workflows.md#audit-links-in-ci) separately. Run `just workflows` and `just test tests/test_workflows.py`.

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
- **Runnable workflows** belong in [examples.yaml](dev-docs/examples.yaml). Use `tags` to choose a page and slot. Keep `home/queries`, `readme/queries` and `skill/queries` together for common queries. The home page shows terminal sessions, the README separates commands from output and the skill lists commands only. Use `start/…` for Getting Started, `paths/…` for virtual paths, `cli/…` for everyday edits, `query/…` for jq recipes and `advanced/…` for walkthroughs. Keep shell pipelines and one-off illustrations in Markdown.

Each workflow starts on a fresh copy of Project Atlas unless `workspace` names a sample in `workspaces`. Getting Started uses the same files for shell setup and replay. Reference a shared starting state in `before`, then list the steps in order.

Give every command its own step, including diff reviews. Use `note` for the action and an optional `effect` to explain the result. Use `only: [cli]` to limit a step to one guide or `excerpt` to display lines containing selected strings. Tests still execute every step and check both full streams. Record `command` and `stdout`, plus literal `stdin` and `stderr` when present, `exit_code` for nonzero exits and `after` when edit history changes.

Write `EDIT_ID` wherever a step uses the full ID from `prepare`. Each workflow gets its own placeholder on the site, such as `RENAME_ID` for `rename`. Starlight shares a field’s value across all matching blocks on a page.

After an intentional CLI output change, run `just update-examples`. It replays the workflows, refreshes `stdout` and `stderr`, then regenerates the guides and skill. Review the diff before committing. Normal tests only read the catalogue.

The refresh still checks exit codes, history and file contents. For a new workflow that applies an edit, describe its expected changes in [the Atlas checks](tests/cli/examples.py). Both tests and refresh compare the entire saved workspace with that expectation. Undo must restore the original files.

To add a new slot such as `query/start`, place `<!-- examples:start -->` and `<!-- /examples -->` on separate lines in the jq guide, outside code fences. The generator fills that slot in catalogue order. Edit generated examples in YAML.

Regenerate the docs and include the changes in your commit.

```sh
just docs
```

## Pull requests

- Keep changes focused and add or update tests in the matching `tests/` subdirectory (`domain/`, `backend/`, `cli/`, `mcp/`, `benchmarks/`, `smoke/`).
- Do not modify `tests/fixtures/` unless a test specifically requires new fixture data.
- Use concise imperative commit subjects (for example, `Document local setup`), explain motivation and behavior, and include before-and-after examples for Markdown output changes.
