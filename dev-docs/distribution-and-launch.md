# CLI distribution and launch strategy

The CLI and local MCP server share one Python package and one `mdrefit` entry point. Keep the [README installation instructions](../README.md#install) usable throughout the first release.

## CLI install channels

- **Before publication**, install from Git with `uv tool install --python 3.15 git+https://github.com/Unril/mdrefit`. In a checkout, use `uv run --locked mdrefit --version`.
- **After publication**, verify the exact release with `uvx --python 3.15 mdrefit@0.1.0 --version`. Expect `0.1.0`. Then check the default install with `uv tool install --python 3.15 mdrefit` in a clean environment.

Run `mdrefit query README.md` from the checkout to check the installation. If the shell cannot find the executable, run `uv tool update-shell` and restart the shell.

## MCP discovery and installation

Configure the client to launch `mdrefit mcp` over stdio. Use the executable's full path if the graphical client has a different `PATH`. Set `MCP_WORKSPACE_ROOT` to the intended workspace and check the top-level paths with `query(select=".children[].path")`. After publication, repeat with `uvx --python 3.15 mdrefit@0.1.0 mcp` using the [client setup guide](https://unril.github.io/mdrefit/guides/mcp-setup/#after-the-pypi-release).

## Public launch sequence

Follow the [release checklist](./ci-and-publishing.md#first-release-checklist-010) through rehearsal, approval, tagging and publication. Once both PyPI launch paths work, lead with PyPI in the README and installation guides. Keep Git as the development option and pin the release in the CI example.

Before announcing the release, check that signed-out visitors can open the README, demo and [documentation site](https://unril.github.io/mdrefit/). Keep the quickstart and demo in the README and the generated references on the site.

Follow the [icon and social preview guidelines](./icon-and-social-preview.md) to regenerate the site assets and update GitHub's social preview.
