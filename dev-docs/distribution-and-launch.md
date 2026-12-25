# CLI distribution and launch strategy

**Recommendation** Publish one Python distribution on PyPI for the CLI and the local MCP server. Make `uvx` the quick way to try either interface and `uv tool install` the persistent CLI install. Use GitHub Releases and the official MCP Registry at launch. Add a direct Homebrew or WinGet package when it removes a specific setup problem users report. Distribution and directory requirements were checked on December 15, 2026.

## CLI install channels

| Channel | How users would run it | What we need to maintain |
| - | - | - |
| PyPI via uv | `uvx mdrefit query README.md -F tree` to try the CLI, `uv tool install mdrefit` to install it, and `uvx mdrefit mcp` as the MCP client's start command. | One package and one `mdrefit` console entry point. Ship a wheel and source distribution, and keep the `mcp` subcommand available in both. |
| PyPI via pipx | `pipx install --python 3.15 mdrefit` with a compatible interpreter available. An installed MCP client can then launch `mdrefit mcp` by its executable path. | The same PyPI package. Document this as a fallback for users who already use pipx. |
| Homebrew tap | Proposed `brew install Unril/tap/mdrefit` after making the tap available. | A formula that installs the upstream Python distribution and pins its dependency resources. Maintain it per release. |
| Windows portable and WinGet | Download and run `mdrefit.exe` from an official release archive. Proposed `winget install --id Unril.Mdrefit --exact` once its manifest is accepted. | A tested Windows executable with Python bundled, a stable versioned download and checksum, and a versioned WinGet manifest. |

At launch, Mac and Windows users can already get uv from `brew install uv` or `winget install --id astral-sh.uv --exact`, then use the same `mdrefit` commands. uv can obtain a managed Python interpreter. Show a version-pinned example such as `uvx --python 3.15 mdrefit@0.1.0 query README.md -F tree` for reproducing the demo. Explain where to find the executable if a graphical client has a different PATH, and point to `uv tool update-shell` if the persistent CLI install is outside the shell's PATH. [Install uv](https://docs.astral.sh/uv/getting-started/installation/) · [uv tool usage](https://docs.astral.sh/uv/guides/tools/) · [pipx examples](https://pipx.pypa.io/latest/reference/examples.html)

The exact-name lookups on the review date returned no public entry on PyPI or in Homebrew core. Recheck names before publishing or submitting a formula.

### Direct Homebrew install

If Mac users want installation and upgrades entirely through Brew:

1. Create a public `Unril/homebrew-tap` repository with `Formula/mdrefit.rb`.
2. Point the formula at the released source distribution and its SHA-256, using `python@3.15`, `Language::Python::Virtualenv`, and `virtualenv_install_with_resources`.
3. Generate dependency resources with `brew update-python-resources` and review dependency URLs and hashes.
4. Run `brew audit`, install through the tap on macOS, and use `brew test` to run `mdrefit query README.md -F tree` on a fixture.
5. Maintain dependency resources and Python version compatibility per release, especially for dependencies that build native code.
6. Consider `homebrew/core` after stable releases and a reliable source build that meets its acceptance rules.

References: [Maintaining a tap](https://docs.brew.sh/How-to-Create-and-Maintain-a-Tap) · [Python formulae](https://docs.brew.sh/Language-Specific-Formulae) · [Core acceptance](https://docs.brew.sh/Acceptable-Formulae)

### Direct Windows install and WinGet

If users need a CLI and MCP server that work without setting up uv or Python:

1. Prototype a Windows x64 console build with a pinned PyInstaller version supporting Python 3.15, freezing the same release entry point on Windows.
2. Ship a versioned ZIP containing the executable and license information.
3. Test on a clean Windows machine with no Python or uv installed: verify CLI exit codes, workspace paths containing spaces, and the MCP handshake, shutdown, and stdout protocol.
4. Confirm the bundle includes runtime resources and dependency metadata before advertising it.
5. Once the portable artifact is reliable, use WinGetCreate to generate a manifest with its version, x64 architecture, public HTTPS URL, and SHA-256. For a ZIP, use a nested portable installer and set `PortableCommandAlias` to `mdrefit`.
6. Validate the manifest and test install, upgrade, and uninstall before submitting it to `microsoft/winget-pkgs`.
7. Update the manifest on each new executable release (letting PyPI releases proceed independently of WinGet review). Add ARM64 only once there is a tested artifact.

References:

- [PyInstaller manual](https://www.pyinstaller.org/en/stable/)
- [PyInstaller changelog](https://pyinstaller.org/en/latest/CHANGES.html)
- [Create a WinGet manifest](https://learn.microsoft.com/en-us/windows/package-manager/package/manifest)
- [Portable installer fields](https://github.com/microsoft/winget-pkgs/blob/master/doc/manifest/schema/1.28.0/installer.md)
- [Submit to WinGet](https://learn.microsoft.com/en-us/windows/package-manager/package/repository)

## MCP discovery and installation

1. **Publish the canonical upstream listing.** Use `io.github.Unril/mdrefit` and the PyPI-backed `server.json` described in the [CI and publishing plan](./ci-and-publishing.md). Downstream catalogs choose what they ingest or show. Look for the entry in the target client or catalog after publishing and keep a direct `uvx` setup route in the README. [Official Registry and downstream catalogs](https://github.com/modelcontextprotocol/registry/blob/main/docs/modelcontextprotocol-io/about.mdx)
2. **Make the client setup easy to try.** Start by testing the supported client matrix (`Claude CLI/App`, `Pi CLI`, `Codex CLI/App`, `Grok CLI`, and `Antigravity CLI/App`) with a fresh workspace. Set the workspace root through the client or `MCP_WORKSPACE_ROOT`, then list the tools and preview a change before applying it to the demo fixture. Treat VS Code, Cursor, and Kiro as optional future targets outside the core supported matrix. [Codex MCP](https://developers.openai.com/codex/mcp) · [Claude Code stdio](https://code.claude.com/docs/en/mcp#option-3-add-a-local-stdio-server) · [VS Code install links](https://code.visualstudio.com/api/extension-guides/ai/mcp#install-an-mcp-server-from-configuration) · [Kiro configuration](https://kiro.dev/docs/mcp/configuration/)
3. **Choose directories that fit a local tool.** Once the repository is public, submit or claim the source listing on Glama. Consider one entry in `awesome-mcp-servers` after meeting its public repository and Glama backlink rules. PulseMCP's submission page reported a pause on the review date and directs publishers to the official Registry. Check catalog status before outreach. [Glama submissions](https://glama.ai/mcp/faq) · [Awesome MCP Servers rules](https://github.com/punkpeye/awesome-mcp-servers/blob/main/CONTRIBUTING.md) · [PulseMCP submissions](https://www.pulsemcp.com/submit)
4. **Consider one-click desktop packaging if it removes a real hurdle.** A Claude Desktop extension is a separate `.mcpb` artifact with its own packaging and directory review. Revisit it if users request a graphical setup and the local workspace workflow works in that client. [Claude Desktop extensions](https://www.anthropic.com/research/desktop-extensions)

## Public launch sequence

Publish `0.1.0` only after completing the [rehearsal checklist](./ci-and-publishing.md#rehearsal-and-recovery), including full contract verification against the packaged MCP server. Use the [visibility review](./ci-and-publishing.md#repository-and-account-setup) to check current files, history, and workflow logs before opening the source and demo to public access.

| Stage | What to ship and share | Evidence to collect |
| - | - | - |
| First release (0.1.0) | Make the reviewed source and demo public, publish to PyPI and the Registry, then link the package from the release. Lead with a folder move, two repaired links, and a preview. Provide a copyable command and a fixture users can try without credentials. | Successful fresh installs on Linux, macOS, and Windows. A recorded CLI run and a working MCP preview in the first supported clients. Track recurring setup issues. |
| Broader launch | Show a subtree move or heading rename that fixes links across files. Publish a short screencast, readable before/after diff, and a reproducible benchmark against ordinary agent editing. Use one technical LinkedIn post and consider a Show HN once readers can run the demo. | Correct targets, missed links, and unintended edits across the same fixtures, model, and prompts. Include failures and supported Markdown limits. [Benchmarks](./performance.md) · [Show HN guidelines](https://news.ycombinator.com/showhn.html) |
| Follow-up | Improve the quickstart and the client with the most setup failures. If Windows users keep asking for an install that works without uv, do the portable build and WinGet next. If Mac users mainly ask for Brew-managed upgrades, do the tap next. | Repeatable reports of the same blocker, plus a clean install and upgrade test for the new channel. |

### Landing page and launch assets

- **Use the GitHub README as the landing page.** Point PyPI, the MCP Registry, and launch posts there. Put the use case, demo, and CLI and MCP quickstarts near the top. Keep user guides and generated references in the live Astro Starlight documentation site under `docs/` (`https://unril.github.io/mdrefit/`), and keep internal engineering docs in `dev-docs/`.
- **Make the runnable terminal demo first.** Show a folder move, the repaired links in the preview, and what happens on apply and undo. Include copyable commands, a public fixture, and a static diff alongside the short recording.
- **Icon and social preview assets are shipped.** The brand icon (`docs/public/favicon.svg`, `docs/public/icon.png`, `docs/src/assets/logo.svg`) and social preview image (`docs/public/og-image.png`) are committed alongside the live Starlight documentation site under `docs/`. Reuse the social preview for GitHub link previews and launch posts.

Use plain search terms in the GitHub description and PyPI metadata, such as "Markdown refactoring", "move sections", and "repair links". Add relevant repository topics such as `markdown`, `cli`, and `mcp-server`. Describe verified link repair for files, folders and sections, including its limitations.

Reference: [GitHub topics](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/classifying-your-repository-with-topics)

### Measure adoption

Review GitHub traffic and referring sites weekly during launch, while the 14-day traffic window is available. Use PyPI downloads for trends and separate CI or mirror traffic where practical. Downloads count file requests, and successful use is better evidenced by reproducible user reports. Track what users tried, where setup failed, and whether anyone reused it on a second project. Use those signals to choose the next installer or client integration. [GitHub Traffic](https://docs.github.com/en/repositories/viewing-activity-and-data-for-your-repository/viewing-traffic-to-a-repository) · [PyPI download data](https://packaging.python.org/en/latest/guides/analyzing-pypi-package-downloads/)
