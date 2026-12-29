# CI and publishing

The [CI workflow](../.github/workflows/ci.yml) and [manual rehearsal](../.github/workflows/release.yml) test the package with read-only repository permissions. Package publication requires a separate decision. See the [distribution and launch strategy](./distribution-and-launch.md) for installation and client setup.

## Repository and account setup

Check the entry point, version, README and license in [pyproject.toml](../pyproject.toml). Keep `uv.lock` under version control. Review tracked files, Git history and workflow logs before public release. Confirm redistribution rights for code and fixtures and inspect both archives for private notes, local paths, private dependencies and unintended files.

## Pull request and main-branch CI

[CI](../.github/workflows/ci.yml) runs for pull requests and pushes to `main` (skipping handwritten `docs/**` edits while still running for generated `docs/src/content/docs/reference/**` files). It also accepts a [reusable workflow call](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows) from the manual rehearsal. [Docs](../.github/workflows/docs.yml) runs separately on `docs/**` and `.github/workflows/docs.yml` changes (and accepts `workflow_call`). [Deploy Docs](../.github/workflows/deploy-docs.yml) publishes the Starlight site to GitHub Pages automatically on `main` doc updates. All three workflows use [checkout](https://github.com/actions/checkout), and CI uses [setup-uv](https://github.com/astral-sh/setup-uv) with Python 3.15 and uv 0.14.0. Keep [action revisions pinned](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/find-and-customize-actions) and cache downloads by lockfile. [uv on GitHub Actions](https://docs.astral.sh/uv/guides/integration/github/)

| Job | Checks |
| - | - |
| Build on Linux (`ci.yml`) | Check workflow syntax with [actionlint](https://github.com/rhysd/actionlint), validate the Registry schema, run Ruff, complexipy, Vulture, deptry, `pyscn check src`, basedpyright, `uv check`, `scripts/generate_docs.py --check`, and `mdrefit query -s '.audit.broken[]' --fail-if-any` on `dev-docs`, `README.md`, `AGENTS.md`, `CONTRIBUTING.md`, `SECURITY.md`, and `CHANGELOG.md`. [Build](https://docs.astral.sh/uv/guides/package/) one wheel and sdist and check both with Twine and the [metadata tests](../tests/test_distribution.py). Upload the distributions, `server.json` and `SHA256SUMS` as one internal artifact. |
| Docs on Linux (`docs.yml`) | Install locked dependencies with `npm --prefix docs ci`. Run `npm --prefix docs run check` for `astro sync && tsc --noEmit`, then `npm --prefix docs run build` for the site, link validation and postbuild tests. |
| Test on Linux, Windows and macOS (`ci.yml`) | Download the same artifact, verify SHA-256 checksums, run native tests with branch coverage and report skips, and upload `coverage.xml` plus standard JUnit XML `junit.xml` (`report_type: test_results`) to Codecov via `CODECOV_TOKEN`. Install each distribution in its own temporary environment outside the checkout. Exercise the CLI and the [five stdio tools](../tests/smoke/installed_mcp.py), including `workspace`, read-only queries, link audits, and preview/apply/undo round-trips across all six MCP edit operations (`update`, `insert`, `remove`, `move`, `copy`, `patch`). |

The [`main` ruleset](https://github.com/Unril/mdrefit/rules/30533223) requires three GitHub Actions checks. Each check and its Codecov uploads use the platform name from `matrix.os`. To switch [runner images](https://github.com/actions/runner-images#available-images), change `runner` in the [CI matrix](../.github/workflows/ci.yml) and update the [workflow test](../tests/test_workflows.py). Keep the check names stable.

| Required check | Runner |
| - | - |
| `test (Linux)` | `ubuntu-latest` |
| `test (Windows)` | `windows-latest` |
| `test (macOS)` | `macos-15` |

We pinned macOS 15 after [hosted runners failed to pick up jobs](https://github.com/orgs/community/discussions/211885). If a job ends before any step runs, check its annotations and retry just that job. Increasing `timeout-minutes` only extends the time a job can run.

For local verification, run `just build` in a checkout with an empty `dist/`. Use `just test tests/test_distribution.py::test_built_metadata --dist-dir dist` to inspect the artifacts without installing them. Opt into `just smoke --dist-dir dist` to test those exact files. Without `--dist-dir`, `just smoke` builds both formats once. The [distribution tests](../tests/test_distribution.py) require exactly one mdrefit wheel and one source archive.

To rehearse on GitHub, select **Release rehearsal** on `main`. It runs the same CI jobs on the selected commit. Save the run URL, commit, matrix results and checksums. Treat a skipped job or a local build alone as incomplete evidence.

## Dependency updates and code scanning

[Dependabot](../.github/dependabot.yml) checks `uv` dependencies (`/`), Starlight docs `npm` dependencies (`/docs`, grouped minor and patch updates), and pinned GitHub Actions (`/`) weekly. Review changes to `pyproject.toml`, `uv.lock`, `docs/package*.json`, and action revisions with CI. Enable [Dependabot alerts and security updates](https://docs.github.com/en/code-security/dependabot/dependabot-security-updates/configuring-dependabot-security-updates) separately in repository settings.

The [CodeQL workflow](../.github/workflows/codeql.yml) scans Python and Actions workflows on pushes and pull requests to `main`, manual `workflow_dispatch` runs, and every Tuesday at 05:23 UTC on the public repository (it skips automatically on private repositories). Use [advanced setup](https://docs.github.com/en/code-security/code-scanning/enabling-code-scanning/configuring-advanced-setup-for-code-scanning) and check the first results in the Security tab before requiring the checks.

The [Scorecard workflow](../.github/workflows/scorecard.yml) runs OpenSSF Scorecard analysis on pushes to `main`, branch protection rule changes, manual `workflow_dispatch` runs, and every Sunday at 06:37 UTC on the public default branch, uploading `results.sarif` to GitHub Code Scanning and publishing results to `api.scorecard.dev` for the README badge.

**TODO (ClusterFuzzLite):** Defer adding a ClusterFuzzLite workflow (`.github/workflows/cifuzz.yml`, OpenSSF Scorecard `Fuzzing` `0 -> 10`) until `atheris` publishes Python 3.15 wheels ([`google/atheris#114`](https://github.com/google/atheris/issues/114)). Once supported, wire existing Hypothesis `@given` targets through `.hypothesis.fuzz_one_input`.

## Release workflow

The manual workflow calls CI on the selected revision. It stops after verification. It cannot create a tag, upload packages to PyPI or publish a GitHub Release.

### Registry manifest

The [Registry manifest](../server.json) uses the [versioned server schema](https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json). Update its server and package versions together with the Python package before tagging. Keep the positional `mcp` argument so clients launch the stdio server. Document `MCP_WORKSPACE_ROOT` for clients that start outside the intended workspace. Verify public repository access before publication.

Reference: [Server metadata format](https://github.com/modelcontextprotocol/registry/blob/main/docs/reference/server-json/generic-server-json.md)

## Rehearsal and recovery

Run the [local distribution checks and hosted rehearsal](#pull-request-and-main-branch-ci) before tagging. If a job fails or skips, inspect its logs and rerun the rehearsal on the corrected commit. Save results and checksums from the successful run together.

## First release checklist (0.1.0)

- Run `just check` and `just md-check` on changed docs.
- Complete the [local distribution checks and hosted release rehearsal](#pull-request-and-main-branch-ci). Verify the same artifacts passed on Linux, Windows and macOS.
- Confirm `pyproject.toml` and `server.json` share version `0.1.0` and `README.md` retains `<!-- mcp-name: io.github.Unril/mdrefit -->`.
- Verify fresh-client MCP setup (Claude CLI/App, Pi CLI, Codex CLI/App, Grok CLI, Antigravity CLI/App) and demo fixtures.
- Before tagging `v0.1.0`, confirm how the tested artifacts will be published. The [release workflow](#release-workflow) currently runs a rehearsal only. Complete the [visibility review](#repository-and-account-setup) and check that the repository and demo links work while signed out.
