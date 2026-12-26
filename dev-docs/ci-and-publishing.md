# CI and publishing plan

**Status** The [CI workflow](../.github/workflows/ci.yml) and [manual rehearsal](../.github/workflows/release.yml) are ready for hosted verification. Both have read-only repository permissions. Neither publishes packages, tags or releases. The production steps below remain proposals for the [first release checklist](#first-release-checklist-010).

## Release destinations

The [distribution and launch strategy](./distribution-and-launch.md) covers `uvx` quickstarts, optional Homebrew and WinGet packages, and MCP discovery.

| Destination | What goes there | What users get |
| - | - | - |
| GitHub Releases | A release on `v0.1.0` with release notes, the tested wheel and source distribution, and their SHA-256 checksums. | A tagged source revision, change history, and downloadable artifacts for users who can access the repository. |
| PyPI | The `mdrefit` wheel and source distribution. This is the primary install channel for both interfaces. | `uv tool install mdrefit` for the CLI and `uvx mdrefit mcp` for the stdio server. |
| Official MCP Registry | Versioned `server.json` metadata under `io.github.Unril/mdrefit`, pointing to the matching PyPI package. | Discovery and launch metadata for clients and catalogs that consume the registry. |

TestPyPI is optional for rehearsing upload and is configured separately. The official MCP Registry resolves Python packages from production PyPI. The first release uses one package with local stdio. Treat container images, hosted servers, and client marketplace listings as separate distribution decisions. Verify installation in a real MCP client and publish setup instructions with the project.

References:

- [Registry overview](https://github.com/modelcontextprotocol/registry/blob/main/docs/modelcontextprotocol-io/about.mdx)
- [PyPI package support](https://github.com/modelcontextprotocol/registry/blob/main/docs/modelcontextprotocol-io/package-types.mdx#pypi-packages)
- [uv tool usage](https://docs.astral.sh/uv/guides/tools/)

## Repository and account setup

- **Package metadata.** Verify the release version, CLI entry point, README, and MIT license in [pyproject.toml](../pyproject.toml).
  - Keep `uv.lock` under version control for CI.
  - Confirm the extracted code and fixtures can be distributed.
  - Inspect both archives for private notes, local paths, private dependencies, and unintended files.
- **GitHub.** Enable Actions and allow the actions listed below.
  - Set read-only workflow defaults and enforce branch protection on `main` via two repository rulesets: `protect-main-history` (no bypass; blocks branch deletion and force pushes) and `protect-main-reviews-and-ci` (admin bypass enabled so direct fast-forward pushes remain possible; requires PR approval, up-to-date branches, and passing `test (ubuntu-latest)`, `test (windows-latest)`, and `test (macos-latest)` checks for non-admin changes).
  - Protect `v*` release tags with the `protect-release-tags` ruleset (blocks deletion, update, and force-push of existing `refs/tags/v*` tags).
  - Enable GitHub Immutable Releases on `Unril/mdrefit` so published releases automatically receive Sigstore release attestations (verifiable via `gh release verify` / `gh release verify-asset`) and lock their tag and assets upon publication.
  - Create `pypi` and optionally `mcp-registry` environments with deployment restrictions and required reviewers as needed on the public repository.
  - Review tracked files, Git history, and Actions logs before each public release.
- **PyPI.** Confirm the name is available or controlled by the maintainer.
  - For the first upload, create a pending GitHub Trusted Publisher using project `mdrefit`, owner `Unril`, repository `mdrefit`, and workflow filename `release.yml`.
  - Use the same environment name in PyPI and the GitHub job, or omit it from both when unavailable.
  - The project name remains available to other publishers until the first successful upload. For an existing project, configure the publisher in that project's settings.
- **MCP Registry.** Keep `<!-- mcp-name: io.github.Unril/mdrefit -->` in the package README before building the wheel and source distribution.
  - The marker must appear in the PyPI description and match the `server.json` name exactly.
  - Use a pinned release of the official `mcp-publisher` CLI with GitHub OIDC.

References:

- [uv packaging guide](https://docs.astral.sh/uv/guides/package/)
- [GitHub Environments](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)
- [GitHub Rulesets](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/creating-rulesets-for-a-repository)
- [Actions billing](https://docs.github.com/en/actions/concepts/billing-and-usage)
- [Visibility changes](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/managing-repository-settings/setting-repository-visibility)
- [PyPI first upload](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)
- [PyPI existing project](https://docs.pypi.org/trusted-publishers/adding-a-publisher/)
- [PyPI ownership verification](https://github.com/modelcontextprotocol/registry/blob/main/docs/modelcontextprotocol-io/package-types.mdx#pypi-packages)
- [Publisher CLI](https://github.com/modelcontextprotocol/registry/blob/main/docs/reference/cli/commands.md)

## Pull request and main-branch CI

[CI](../.github/workflows/ci.yml) runs for pull requests and pushes to `main` (skipping handwritten `docs/**` edits while still running for generated `docs/src/content/docs/reference/**` files). It also accepts a [reusable workflow call](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows) from the manual rehearsal. [Docs](../.github/workflows/docs.yml) runs separately on `docs/**` and `.github/workflows/docs.yml` changes (and accepts `workflow_call`). [Deploy Docs](../.github/workflows/deploy-docs.yml) publishes the Starlight site to GitHub Pages automatically on `main` doc updates. All three workflows use [checkout](https://github.com/actions/checkout), and CI uses [setup-uv](https://github.com/astral-sh/setup-uv) with Python 3.15 and uv 0.14.0. Keep [action revisions pinned](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/find-and-customize-actions) and cache downloads by lockfile. [uv on GitHub Actions](https://docs.astral.sh/uv/guides/integration/github/)

| Job | Checks |
| - | - |
| Build on Linux (`ci.yml`) | Check workflow syntax with [actionlint](https://github.com/rhysd/actionlint), validate the Registry schema, run Ruff, complexipy, Vulture, deptry, `pyscn check src`, basedpyright, `uv check`, `just docs --check`, and `mdrefit check-links` on `dev-docs`, `README.md`, `AGENTS.md`, `CONTRIBUTING.md`, `SECURITY.md`, and `CHANGELOG.md`. [Build](https://docs.astral.sh/uv/guides/package/) one wheel and sdist and check both with Twine and the [metadata tests](../tests/test_workflows.py). Upload the distributions, `server.json` and `SHA256SUMS` as one internal artifact. |
| Docs on Linux (`docs.yml`) | Install `docs/` dependencies from `docs/package-lock.json` (`npm --prefix docs ci`), type-check with `astro check` (`npm --prefix docs run check`), and build the Starlight site with `starlight-links-validator` (`npm --prefix docs run build`). |
| Test on Linux, Windows and macOS (`ci.yml`) | Download the same artifact, verify SHA-256 checksums, run native tests with branch coverage and report skips, and upload `coverage.xml` plus standard JUnit XML `junit.xml` (`report_type: test_results`) to Codecov via `CODECOV_TOKEN`. Install each distribution in its own temporary environment outside the checkout. Exercise the CLI and the [five stdio tools](../tests/smoke/installed_mcp.py), including `workspace`, read-only queries, link audits, and preview/apply/undo round-trips across all five lean MCP edit operations (`update`, `insert`, `remove`, `move`, `copy`) plus CLI `patch`. |

For local verification, run `just build` in a checkout with an empty `dist/`. Use `just test tests/test_workflows.py --dist-dir dist` to inspect the artifacts without installing them. Opt into `just smoke --dist-dir dist` to test those exact files. Without `--dist-dir`, `just smoke` builds both formats once. The [distribution tests](../tests/test_distribution.py) require exactly one mdrefit wheel and one source archive.

To rehearse on GitHub, select **Release rehearsal** on `main`. It runs the same CI jobs on the selected commit. Save the run URL, commit, matrix results and checksums. Treat a skipped job or a local build alone as incomplete evidence.

## Dependency updates and code scanning

[Dependabot](../.github/dependabot.yml) checks `uv` dependencies (`/`), Starlight docs `npm` dependencies (`/docs`, grouped minor/patch with `typescript` major updates ignored while `@astrojs/check` requires TypeScript 5/6), and pinned GitHub Actions (`/`) weekly. Review changes to `pyproject.toml`, `uv.lock`, `docs/package*.json`, and action revisions with CI. Enable [Dependabot alerts and security updates](https://docs.github.com/en/code-security/dependabot/dependabot-security-updates/configuring-dependabot-security-updates) separately in repository settings.

The [CodeQL workflow](../.github/workflows/codeql.yml) scans Python and Actions workflows on pushes and pull requests to `main`, manual `workflow_dispatch` runs, and every Tuesday at 05:23 UTC on the public repository (it skips automatically on private forks). Use [advanced setup](https://docs.github.com/en/code-security/code-scanning/enabling-code-scanning/configuring-advanced-setup-for-code-scanning) and check the first results in the Security tab before requiring the checks.

The [Scorecard workflow](../.github/workflows/scorecard.yml) runs OpenSSF Scorecard analysis on pushes to `main`, branch protection rule changes, manual `workflow_dispatch` runs, and every Sunday at 06:37 UTC on the public default branch, uploading `results.sarif` to GitHub Code Scanning and publishing results to `api.scorecard.dev` for the README badge.

**TODO (ClusterFuzzLite):** Defer adding a ClusterFuzzLite workflow (`.github/workflows/cifuzz.yml`, OpenSSF Scorecard `Fuzzing` `0 -> 10`) until `atheris` publishes Python 3.15 wheels ([`google/atheris#114`](https://github.com/google/atheris/issues/114)). Once supported, wire existing Hypothesis `@given` targets through `.hypothesis.fuzz_one_input`.

## Release workflow

**Proposed production jobs (not yet in `.github/workflows/release.yml`, which is currently a rehearsal stub calling `ci.yml`).** When implemented, start `.github/workflows/release.yml` via `workflow_dispatch` from `main` with an existing `vX.Y.Z` release tag after reviewing CI:

- Require the workflow ref to be `refs/heads/main`.
- Verify the tag format and that it points to a commit on `main`.
- Compare the tag version with the package and Registry versions before uploading, then build and test the tagged revision.
- Serialize production releases without canceling a run in progress.
- Keep these jobs in one workflow so each job follows verified results from the previous step (GitHub suppresses workflow runs triggered by a `release` event created with `GITHUB_TOKEN`).

| Job (proposed) | Actions and permissions |
| - | - |
| Validate, build, and test | Use read-only repository access. Build once from the tag, validate the wheel and source distribution metadata, and run the installed-package smoke checks. Pass the distributions, checksum manifest, and validated `server.json` between jobs using [`actions/upload-artifact`](https://github.com/actions/upload-artifact) and [`actions/download-artifact`](https://github.com/actions/download-artifact). Keep the two distributions in their own artifact so only those files reach PyPI. |
| Publish to PyPI | Use a separate GitHub-hosted Ubuntu job in environment `pypi` when configured. Grant `id-token: write` to this job and use [`pypa/gh-action-pypi-publish`](https://github.com/pypa/gh-action-pypi-publish) with Trusted Publishing. Download the tested distributions and upload them without rebuilding or checking out project code. Keep the action's default PyPI attestations enabled. |
| Verify the PyPI release | Wait for the exact version to be visible with a bounded retry. Compare the published file hashes with the build manifest, then exercise the pinned version, for example `uvx --python 3.15 mdrefit@0.1.0 query README.md -F tree` from a temporary fixture. Launch the pinned `mcp` command under the stdio test client. |
| Publish to the MCP Registry | After PyPI verification, run `mcp-publisher validate server.json`, `mcp-publisher login github-oidc`, and `mcp-publisher publish server.json` as a job with `id-token: write` and read access to the manifest. Read back the exact Registry version and verify the package, transport, and arguments. |
| Publish the GitHub Release | Give only the GitHub release job `contents: write` (and optionally `attestations: write` + `id-token: write` if adding `actions/attest-build-provenance`). Because Immutable Releases lock assets as soon as a release is published, create a draft release first (`gh release create --draft --verify-tag`), attach the tested distributions, `SHA256SUMS`, and `server.json`, and then publish (`gh release edit --draft=false`) so GitHub generates the Sigstore release attestation for all attached assets. Include release notes and links to the published package and listing. |

References:

- [Workflow triggers](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)
- [GitHub workflow artifacts](https://docs.github.com/en/actions/concepts/workflows-and-actions/workflow-artifacts)
- [PyPI JSON API](https://docs.pypi.org/api/json/)
- [Registry API](https://github.com/modelcontextprotocol/registry/blob/main/docs/reference/api/official-registry-api.md)
- [GitHub CLI releases](https://cli.github.com/manual/gh_release_create)

### Registry manifest

The [Registry manifest](../server.json) uses the [versioned server schema](https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json). Update its server and package versions together with the Python package before tagging. Keep the positional `mcp` argument so clients launch the stdio server. Document `MCP_WORKSPACE_ROOT` for clients that start outside the intended workspace. Verify public repository access before publication.

Reference: [Server metadata format](https://github.com/modelcontextprotocol/registry/blob/main/docs/reference/server-json/generic-server-json.md)

## Rehearsal and recovery

1. Rehearse the full build and install path with publishing disabled before enabling production upload jobs. Use a deliberately separate TestPyPI job and Trusted Publisher if an upload rehearsal is useful. Treat production PyPI files and Registry entries as public even if GitHub is still private.
2. Before tagging `v0.1.0`, verify the [first release checklist](#first-release-checklist-010), including the MCP contracts against the packaged server. Confirm the package name and publishing identity, review the supported host instructions and public demo, and verify an unauthenticated user can access the intended public project links.
3. If a later destination fails after publishing begins, keep the tag and original artifacts and follow the recovery table below.

> **Warning (PyPI filename immutability):** PyPI does not allow reusing an uploaded distribution filename, even after deletion. Verify hashes against `SHA256SUMS` before retrying any upload.

| Failure | Check | Action | Stop condition |
| - | - | - | - |
| One PyPI file is missing (partial upload) | Compare any uploaded PyPI file hashes against `SHA256SUMS` from the original build artifact | Upload only the unchanged missing file from that exact build | Stop if the uploaded hash does not match `SHA256SUMS`; publish a new version instead |
| Published PyPI release needs a code or metadata fix | Confirm the defect against the installed pinned version | Publish a new patch version and yank the broken release if appropriate | Never attempt to delete and re-upload the same version/filename |
| MCP Registry publish fails after PyPI succeeded | Confirm the exact PyPI version is visible and matches `SHA256SUMS` | Re-run the `mcp-publisher` step (`validate`, `login github-oidc`, `publish`) using the same `server.json` | Stop if `server.json` version or `mcp-name` marker mismatches PyPI |
| GitHub Release creation fails after PyPI/Registry succeeded | Confirm the existing tag and published PyPI/Registry versions (Immutable Releases cannot be edited after publication; unpublished drafts can still be updated or deleted) | Finish attaching the original distributions, checksums, and `server.json` to the draft release and publish with `gh release edit --draft=false` (or create a fresh draft with `gh release create --draft --verify-tag` if none exists) | Stop if the tag points to a different commit than the built artifact or if an incomplete release was already published |

References:

- [PyPI upload recovery](https://docs.pypi.org/publishing/troubleshooting/)
- [PyPI yanking](https://docs.pypi.org/project-management/yanking/)

## First release checklist (0.1.0)

- Run `just check` and `just md-check` on changed docs.
- Build artifacts with `just build`, inspect metadata with `just test tests/test_workflows.py --dist-dir dist`, and opt into `just smoke --dist-dir dist` across Linux, Windows, and macOS via the manual **Release rehearsal** workflow.
- Confirm `pyproject.toml` and `server.json` share version `0.1.0` and `README.md` retains `<!-- mcp-name: io.github.Unril/mdrefit -->`.
- Verify fresh-client MCP setup (Claude CLI/App, Pi CLI, Codex CLI/App, Grok CLI, Antigravity CLI/App), public repository links, and demo fixtures before tagging `v0.1.0`.
- Re-check PyPI package availability and Trusted Publisher settings before the first upload.
