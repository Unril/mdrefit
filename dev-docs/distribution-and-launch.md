# CLI distribution and launch strategy

The CLI and local MCP server share one Python package and one `mdrefit` entry point. Until the first PyPI release, use the [README installation instructions](../README.md) to install from GitHub.

## CLI install channels

Install the CLI with `uv tool install --python 3.15 git+https://github.com/Unril/mdrefit`. Run `mdrefit query README.md -F tree` from the checkout to check the installation. If the shell cannot find the executable, run `uv tool update-shell` and restart the shell.

## MCP discovery and installation

Configure the client to launch `mdrefit mcp` over stdio. Use the executable's full path if the graphical client has a different PATH. Set `MCP_WORKSPACE_ROOT` to the intended workspace and check it with `workspace()`. See the [client setup guide](https://unril.github.io/mdrefit/guides/mcp-setup/).

## Public launch sequence

Before announcing a release, complete the [release rehearsal](./ci-and-publishing.md#rehearsal-and-recovery). Check that signed-out visitors can open the README, demo and [documentation site](https://unril.github.io/mdrefit/). Keep the quickstart and demo in the README and the generated references in the site.

The site ships the brand icon in `docs/public/favicon.svg`, `docs/public/icon.png` and `docs/src/assets/logo.svg`. The social preview is `docs/public/og-image.png`.
