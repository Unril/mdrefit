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

- `just docs-outdated` shows available upgrades, including major releases, without editing the project.
- `just docs-update` uses [npm-check-updates](https://github.com/raineorshine/npm-check-updates) to raise minor and patch versions in `docs/package.json` without prompting, then runs `npm update` to refresh installed dependencies and the lockfile. Minor releases of `0.x` packages can cross the previous version range.
- `just docs-update-major` runs the [Astro upgrade tool](https://docs.astro.build/en/upgrade-astro/) first, then lets you select remaining upgrades in npm-check-updates. Select major releases explicitly. npm installs the selected versions.
- `just docs-astro-upgrade` runs only the Astro upgrade tool for Astro and official integrations.

Of these recipes, `just update` runs only `docs-update`. After updating, review `docs/package.json` and `docs/package-lock.json`, then run `just docs-check` and `just docs-build`.

## Updating GitHub Actions

Run `just actions-update` to update workflow commit SHAs and version comments in place with [gha-update](https://gha-update.readthedocs.io/). The recipe uses `uvx` and formats the workflows with `dprint` to keep LF line endings on Windows.

Updates can cross major versions. Review `git diff -- .github/workflows` for breaking changes. Check tool versions in `with:` inputs and the [CLI guide's workflow example](docs/src/content/docs/guides/cli-workflows.md#audit-links-in-ci) separately. Run `just workflows` and `just test tests/test_github_workflows.py`.

## Checks before opening a PR

```sh
just format
just check-all
```

`just check-all` runs `just check` (workflows, static checks, tests and site validation), Markdown lint and link checks for the root guides and `dev-docs/`. If a stage in `just check` fails, the remaining Markdown and link checks still run. Rerun failed stages directly during repairs, then finish with `just check-all`.

By default, each stage prints its result and elapsed time. Warnings and failed checks show diagnostics. Use `just check-all --verbose`, `just check -v` or `just lint -v` for live output. `just test` and `just test-evals` summarize counts when you supply only paths. Any pytest flag, including `-n 0` or `-k`, shows pytest's own output.

- Run `just types` for Python or `just docs-check` to sync Astro content and check TypeScript and JavaScript marked with `// @ts-check`. If you add `.astro` components, add a component checker too. Plain `tsc` skips them.
- Run `just test -n 0 tests/backend/` for a focused serial test run.
- Run `just md-check README.md AGENTS.md` for Markdown lint or `just mdrefit query -s '.audit.broken[]' --fail-if-any README.md` for links.

`just docs-build` builds the site and validates links. The npm `postbuild` hook then tests the rendered diagrams and Markdown and LLM exports. To rerun those tests against the existing `docs/dist/` output, use `node --test docs/tests/exports.test.mjs`.

`just test tests/docs tests/cli/e2e/test_documented_queries.py tests/cli/e2e/test_documented_workflows.py tests/cli/e2e/test_documented_skill.py` checks generated docs and runs shared examples without Node.js. Use `just docs --check` for the freshness check alone. Edit [docs-source](docs-source/) when a matching template exists. Its `README.md` generates the repository README, `skill/` generates packaged references and all other Markdown paths mirror `docs/src/content/docs/`. Edit pages without templates directly.

- **CLI and MCP references** use Cyclopts help and the default server's tool schemas. Change option names, metavars, defaults and descriptions at their source. Keep page introductions, example links and navigation in the reference templates.
- Keep **jq examples** with their [fields](docs-source/jq/types.yaml) or [helpers](docs-source/jq/functions.yaml). The first selector appears in the public reference and CLI help. Keep task recipes, samples and shared guidance in [queries.yaml](docs-source/jq/queries.yaml). Set `group` on the first query in each section. Single-quote selectors and record exact stdout from a wide terminal with `--color never`. Use `|` for multiline results and `''` for no output. Keep JSON quotes inside the output. Add `related` entries for useful links to other selectors or helpers. Run `just docs` to refresh `describe` types and offline `mdrefit help jq` topics.
- Edit the [CLI output reference](docs/src/content/docs/reference/output-formats.md) directly. Keep exact output and exit-code expectations in [CLI tests](tests/cli/).
- **Runnable workflows** belong in [cli-examples.yaml](docs-source/cli-examples.yaml). Each workflow runs on a fresh copy of Project Atlas. Put one placeholder such as `<!-- {example.heading-tree} -->` on its own line. Reuse an ID across pages. Keep shell pipelines and one-off illustrations in Markdown.
- **[Portable skill](src/mdrefit/skills/mdrefit/SKILL.md)**. Edit the entry point, CLI and editing guides directly. Edit the [skill templates](docs-source/skill/) for layout and task-specific guidance. The generator fills each slot such as `<!-- {fields.node} -->` once per page and publishes clean Markdown. In `functions.yaml` and `queries.yaml`, `reference` routes entries to `docs-source/skill/<reference>.md` (helpers default to `mdrefit-jq`, matching `mdrefit-jq.md`). Keep extended helper guidance in `detail` and use examples that work without the tutorial workspace.

Start each workflow with a short `description` of the reader's goal. It appears above the example on every destination page. Put essential prerequisites in the description or the surrounding guide.

Give every `command` its own step. Add a `note` to introduce it or an `effect` to explain the result. Supply literal `stdin` when needed, `exit_code` for nonzero exits and `after` when edit history changes. Use `excerpt` to show only stdout lines containing selected strings.

Group workflows by task under the section comments. Use `-1` or `-1/path` after a successful preparation. In expected streams, `{edit_id}` matches the ID in that workflow’s history. In a diff, a line containing only `␠` represents a single space on a blank context line. Everything else is literal, including final newlines. Write empty stdout as `""` and omit empty stderr. Record the full streams even for excerpts.

Run `just update-examples rename` to refresh an intentional change to `rename`. Omit the names to refresh all workflows. Review the YAML diff before running `just docs`. Both `just docs` and `just docs --check` read saved output without running the examples. If you remove a template, remove its output or maintain it by hand.

CLI end-to-end tests check both streams, exit codes, history and file contents. For a new workflow that applies an edit, describe its expected changes in [the Atlas checks](tests/cli/e2e/replay.py). Undo must restore the original files.

Regenerate the docs and include the changes in your commit.

```sh
just docs
```

## Testing the skill

Use the `testing` group for offline tests. `just test-evals` tests the runners and graders without calling a model. These tests also run in `just check-all`. The `evals` group runs our live Atlas harness. The `nvidia` group runs SkillEvaluator separately.

Start with `just eval -k preflight` to check Codex setup without a model call. Live runs require approval. See [evaluation strategy](dev-docs/evals.md) for Atlas cases, paid commands, budgets and trace analysis.

## Pull requests

- Keep changes focused and add or update tests in the matching `tests/` subdirectory (`domain/`, `backend/`, `cli/`, `mcp/`, `benchmarks/`, `smoke/`).
- Do not modify `tests/fixtures/` unless a test specifically requires new fixture data.
- Use concise imperative commit subjects (for example, `Document local setup`), explain motivation and behavior, and include before-and-after examples for Markdown output changes.
