# CI and publishing

The [CI workflow](../.github/workflows/ci.yml) tests the package with read-only repository permissions. The [manual release workflow](../.github/workflows/release.yml) defaults to a rehearsal. Only an explicit `publish` run can upload to PyPI. See the [distribution and launch strategy](./distribution-and-launch.md) for installation and client setup.

## Repository and account setup

Check the entry point, version, README and license in [pyproject.toml](../pyproject.toml). Keep `uv.lock` under version control. Review tracked files, Git history and workflow logs before public release. Confirm redistribution rights for code and fixtures and inspect both archives for private notes, local paths, private dependencies and unintended files.

## Pull request and main-branch CI

[CI](../.github/workflows/ci.yml) runs for pull requests and pushes to `main` (skipping handwritten `docs/**` edits while still running for generated `docs/src/content/docs/reference/**` files). It also accepts a [reusable workflow call](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows) from the manual rehearsal. [Docs](../.github/workflows/docs.yml) runs separately on `docs/**` and `.github/workflows/docs.yml` changes (and accepts `workflow_call`). [Deploy Docs](../.github/workflows/deploy-docs.yml) publishes the Starlight site to GitHub Pages automatically on `main` doc updates. All three workflows use [checkout](https://github.com/actions/checkout), and CI uses [setup-uv](https://github.com/astral-sh/setup-uv) with Python 3.15 and uv 0.14.0. Keep [action revisions pinned](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/find-and-customize-actions) and cache downloads by lockfile. [uv on GitHub Actions](https://docs.astral.sh/uv/guides/integration/github/)

| Job | Checks |
| - | - |
| Build on Linux (`ci.yml`) | Check workflow syntax with [actionlint](https://github.com/rhysd/actionlint), validate the Registry schema, run Ruff, complexipy, Vulture, deptry, `pyscn check src`, basedpyright, `uv check`, `scripts/docs/generate.py --check`, and `mdrefit query -s '.audit.broken[]' --fail-if-any` on `dev-docs`, `README.md`, `AGENTS.md`, `CONTRIBUTING.md`, `SECURITY.md`, and `CHANGELOG.md`. [Build](https://docs.astral.sh/uv/guides/package/) one wheel and sdist and check both with Twine and the [metadata tests](../tests/test_distribution.py). Upload the distributions, `server.json` and `SHA256SUMS` as one internal artifact. |
| Docs on Linux (`docs.yml`) | Install locked dependencies with `npm --prefix docs ci`. Run `npm --prefix docs run check` for `astro sync && tsc --noEmit`, then `npm --prefix docs run build` for the site, link validation and postbuild tests. |
| Test on Linux and Windows (`ci.yml`) | Download the same artifact, verify SHA-256 checksums, run native tests with branch coverage and report skips, and upload `coverage.xml` plus standard JUnit XML `junit.xml` (`report_type: test_results`) to Codecov via `CODECOV_TOKEN`. Install each distribution in its own temporary environment outside the checkout. Exercise the CLI and the [stdio tools](../tests/smoke/installed_mcp.py) with `--workspace-tool` and `--skill` (checking skill resources including `skill://mdrefit/references/mdrefit-jq.md`), including read-only queries, link audits, and preview/apply/undo round-trips across all six MCP edit operations (`update`, `insert`, `remove`, `move`, `copy`, `patch`). |

Keep the [`main` ruleset](https://github.com/Unril/mdrefit/rules/30533223) in sync with the active checks below. Each check and its Codecov uploads use the platform name from `matrix.os`. To switch [runner images](https://github.com/actions/runner-images#available-images), change `runner` in the [CI matrix](../.github/workflows/ci.yml) and update the [workflow test](../tests/test_github_workflows.py). Keep the check names stable.

| Required check | Runner |
| - | - |
| `test (Linux)` | `ubuntu-latest` |
| `test (Windows)` | `windows-latest` |

**macOS CI is temporarily paused** because [hosted jobs still fail to acquire a runner](https://github.com/Unril/mdrefit/actions/runs/52655401883/job/162950856718). This also affects manual release runs. Before the release candidate rehearsal, restore `macOS` with `macos-15` in the matrix and its test. Once the job runs successfully, require `test (macOS)` again on `main`.

For local verification, run `just build` in a checkout with an empty `dist/`. Use `just test tests/test_distribution.py::test_built_metadata --dist-dir dist` to inspect the artifacts without installing them. Opt into `just smoke --dist-dir dist` to test those exact files. Without `--dist-dir`, `just smoke` builds both formats once. The [distribution tests](../tests/test_distribution.py) require exactly one mdrefit wheel and one source archive.

On GitHub, select **Release** on `main` and leave the mode at `rehearse`. Save the run URL, commit, matrix results and checksums. A two-platform run leaves macOS unverified. The protected job is intentionally skipped in this mode.

## Dependency updates and code scanning

[Dependabot](../.github/dependabot.yml) checks `uv` dependencies (`/`), Starlight docs `npm` dependencies (`/docs`, grouped minor and patch updates), and pinned GitHub Actions (`/`) weekly. Review changes to `pyproject.toml`, `uv.lock`, `docs/package*.json`, and action revisions with CI. Enable [Dependabot alerts and security updates](https://docs.github.com/en/code-security/dependabot/dependabot-security-updates/configuring-dependabot-security-updates) separately in repository settings.

The [CodeQL workflow](../.github/workflows/codeql.yml) scans Python and Actions workflows on pushes and pull requests to `main`, manual `workflow_dispatch` runs, and every Tuesday at 05:23 UTC on the public repository (it skips automatically on private repositories). Use [advanced setup](https://docs.github.com/en/code-security/code-scanning/enabling-code-scanning/configuring-advanced-setup-for-code-scanning) and check the first results in the Security tab before requiring the checks.

The [Scorecard workflow](../.github/workflows/scorecard.yml) runs OpenSSF Scorecard analysis on pushes to `main`, branch protection rule changes, manual `workflow_dispatch` runs, and every Sunday at 06:37 UTC on the public default branch, uploading `results.sarif` to GitHub Code Scanning and publishing results to `api.scorecard.dev` for the README badge.

**TODO (ClusterFuzzLite):** Defer adding a ClusterFuzzLite workflow (`.github/workflows/cifuzz.yml`, OpenSSF Scorecard `Fuzzing` `0 -> 10`) until `atheris` publishes Python 3.15 wheels ([`google/atheris#114`](https://github.com/google/atheris/issues/114)). Once supported, wire existing Hypothesis `@given` targets through `.hypothesis.fuzz_one_input`.

## Release workflow

Each manual run on `main` calls CI once. Choose the mode before starting the run.

- **`rehearse` (default)** stops after CI. Pushes and pull requests run CI independently and cannot trigger publication.
- **`verify`** also requests approval for the [`pypi` environment](https://github.com/Unril/mdrefit/settings/environments). After approval it downloads `mdrefit-distributions` from that run and compares the wheel, source archive and `server.json` against `SHA256SUMS`. It needs no release tag and never contacts PyPI for publication.
- **`publish`** uses the same approval and checksum checks. Approve only after matching the run SHA to the approved release commit and checking the build log. The job requires a stable `X.Y.Z` version and a `vX.Y.Z` tag pointing to the run SHA. It sends only the tested wheel and source archive to PyPI. It cannot create a tag, register an MCP server or publish a GitHub Release.

The protected job alone has `id-token: write`. It runs outside reusable CI, with no source checkout, rebuild or stored PyPI token. Only `publish` invokes [uv Trusted Publishing](https://docs.astral.sh/uv/guides/integration/github/#publishing-to-pypi). A successful `verify` run checks the approval and artifact path but cannot confirm the PyPI account binding.

### Trusted Publisher setup

1. Restrict the [GitHub environment](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments) named `pypi` to the branch `main`. Require review by `Unril` and allow self-review so the owner can approve a solo release.
2. Before the first upload, configure a [pending publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/) in [PyPI account settings](https://pypi.org/manage/account/publishing/). Use project `mdrefit`, owner `Unril`, repository `mdrefit`, workflow filename `release.yml` and environment `pypi`. This does not reserve the project name.
3. Use `verify` to test the protected job without uploading. Check that the job waits for approval and that the upload step is skipped.

### Registry manifest

The [Registry manifest](../server.json) uses the [versioned server schema](https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json). Update its server and package versions together with the Python package before tagging. Keep the positional `mcp` argument so clients launch the stdio server. Document `MCP_WORKSPACE_ROOT` for clients that start outside the intended workspace. Verify public repository access before publication.

Reference: [Server metadata format](https://github.com/modelcontextprotocol/registry/blob/main/docs/reference/server-json/generic-server-json.md)

## Rehearsal and recovery

Run the [local distribution checks and hosted rehearsal](#pull-request-and-main-branch-ci) before tagging. If a required job fails or skips, inspect its logs and rerun on the corrected commit. Save results and checksums from the successful run together. Each dispatch builds its own archives. Use the publishing run's hashes to verify the PyPI files. If an upload is interrupted, compare the files already on PyPI before retrying.

## First release checklist (0.1.0)

- Run `just check-all` on the candidate commit.
- Check the README in the wheel and source distribution. Use public HTTPS links and a [public image URL](https://packaging.python.org/en/latest/guides/making-a-pypi-friendly-readme/#adding-images) so the description works outside GitHub. Keep [Git installation](../README.md#install) available until the [PyPI checks](./distribution-and-launch.md#cli-install-channels) pass.
- Complete the [local distribution checks and hosted release rehearsal](#pull-request-and-main-branch-ci). Verify the same artifacts passed on Linux, Windows and macOS.
- Confirm `pyproject.toml` and `server.json` share version `0.1.0` and `README.md` retains `<!-- mcp-name: io.github.Unril/mdrefit -->`.
- Verify fresh-client MCP setup (Claude CLI/App, Pi CLI, Codex CLI/App, Grok CLI, Antigravity CLI/App) and demo fixtures.
- Complete [Trusted Publisher setup](#trusted-publisher-setup) and the [visibility review](#repository-and-account-setup). Check the repository and demo links while signed out.
- With separate release approval, tag the tested commit `v0.1.0`. Run [Release](#release-workflow) in `publish` mode on that same `main` commit. If `main` has advanced, stop and review the candidate again.
