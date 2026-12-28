---
title: MCP Server Setup
description: Connect a stdio MCP client, confirm the workspace and review an agent's Markdown changes from the CLI.
---

Let an agent prepare a Markdown edit and review it in your terminal before applying it. Your client launches `mdrefit mcp` as a stdio [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server. You don't need to start a separate process yourself.

## Supported clients

Choose a stdio client that supports JSON Schema references (`$defs` and `$ref`).

- [Register from the command line](#register-a-cli-client) for Claude Code, Codex CLI or App, or Grok CLI.
- [Use JSON configuration](#configure-a-client-with-json) for Antigravity (AGY), Claude Desktop, Pi CLI or another compatible client.

## Client configuration

During pre-release testing, use Git or a local checkout. The client must be able to find [`uv` and `uvx`](https://docs.astral.sh/uv/) on its `PATH`. For Git installs it also needs Git and access to the repository.

### Register a CLI client

Choose your client and run only its registration command.

:::code-tabs{sync="client"}

```sh label="Claude Code"
claude mcp add --scope user mdrefit -- uvx --python 3.15 --from git+https://github.com/Unril/mdrefit mdrefit mcp
```

```sh label="Codex"
codex mcp add mdrefit -- uvx --python 3.15 --from git+https://github.com/Unril/mdrefit mdrefit mcp
```

```sh label="Grok"
grok mcp add mdrefit -- uvx --python 3.15 --from git+https://github.com/Unril/mdrefit mdrefit mcp
```

:::

Next, [verify the workspace](#verify-the-workspace) in your client.

### Configure a client with JSON

Add the `mdrefit` entry to your existing `mcpServers` object or use the whole example for a new file.

| Client | Configuration |
| - | - |
| Antigravity | `~/.gemini/config/mcp_config.json` |
| Claude Desktop | `claude_desktop_config.json` |
| [Pi CLI](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/mcp.md) | `~/.pi/agent/mcp.json` for your user or `.pi/mcp.json` for a trusted project |

If you use the optional [pi-mcp-adapter](https://pi.dev/packages/pi-mcp-adapter) extension, run `/mcp-adapter setup` to configure it separately.

Replace the placeholder paths before copying. Use absolute paths with forward slashes, including on Windows (for example, `C:/projects/atlas-demo`). For a local checkout, `uv run --directory` starts the server inside the mdrefit source directory. Set `MCP_WORKSPACE_ROOT` separately to the project you want to **edit**. For a Git install, omit `env` if the client starts in the target workspace or passes `workspace` per call.

:::code-tabs

```json label="Local checkout" placeholder="/abs/path/to/mdrefit,/abs/path/to/workspace"
{
  "mcpServers": {
    "mdrefit": {
      "command": "uv",
      "args": ["run", "--directory", "/abs/path/to/mdrefit", "--locked", "mdrefit", "mcp"],
      "env": { "MCP_WORKSPACE_ROOT": "/abs/path/to/workspace" }
    }
  }
}
```

```json label="Pre-release (Git)" placeholder="/abs/path/to/workspace"
{
  "mcpServers": {
    "mdrefit": {
      "command": "uvx",
      "args": ["--python", "3.15", "--from", "git+https://github.com/Unril/mdrefit", "mdrefit", "mcp"],
      "env": { "MCP_WORKSPACE_ROOT": "/abs/path/to/workspace" }
    }
  }
}
```

:::

## Verify the workspace

Reload your client's MCP configuration and call `workspace` with `{}`. Check that `workspace` in the result is the absolute directory you intend to edit. For the example below, use a [copy of Project Atlas](/mdrefit/guides/getting-started/#example-workspace).

If the directory is wrong or `null`, stop. Call `workspace` with `{"path":"/abs/path/to/atlas-demo"}` using your actual path, then check `workspace` again. See [workspace resolution order](#workspace-resolution-order) if you expected a different default.

## Typical agent workflow

If you want to review the edit yourself, set that expectation in your first message. In a fresh copy of Atlas, try this prompt.

> Prepare a move from `docs/tutorials` to `docs/guides` and repair affected links. Stop if the destination already exists. Show me the full edit ID, a summary of changes and any warnings. Wait for my approval before applying.

The examples below show the arguments to each tool for a vacant destination.

1. Inspect incoming links with `query` and `{"root":"docs/tutorials","select":"walk_nodes | .backlinks[]?"}`.
2. Call `prepare_edit` once with all steps in order. Even a single step goes in an array. Preparation saves the review without changing the files.

   ```json
   { "operations": [{ "op": "move", "paths": ["docs/tutorials"], "destination": "docs/guides" }] }
   ```

3. Use the returned `edit_id` in place of `2e50d8e9`. If every step was already satisfied, the result is `noop` with warnings and no ID. Stop there.
4. Call `query` with `{"root":"2e50d8e9","select":".changes[] | {path,diff}"}`. While `truncated` is true, repeat the query with `skip` set to `next_skip`. Review all pages and warnings. To read a projected file, use `{"root":"2e50d8e9/docs/index.md"}`.
5. Once you approve the changes, either apply them in the CLI or have the agent call `apply_edit` with `{"edit_id":"2e50d8e9"}`. After application, `diff` previews the reversal and `raw` shows the applied file. Review that inverse diff before calling `undo_edit` with the same ID.

### Keep reviews short

List immediate paths with `select=".children[].path"` or written destinations with `select="walk_nodes | .links[]?.target"`. Read a section by its path. Review `.stats` first, then `.trimmed` for the edges of long changes and clipped paragraphs.

Each page holds up to 32 KiB of selected records. Keep the same query and continue with `skip=next_skip` while `truncated` is true. If one record is too large, select fewer fields, narrow the path or use the CLI for complete output. Lowering `limit` cannot split a record. If `prepare_edit` reports a saved ID on a result error, query that ID with a smaller selection.

In a broken-link audit, `skipped_count` or `excluded_count` means the corresponding list shows only examples. Skipped files leave the audit incomplete. Narrow the root or use the CLI to inspect all diagnostics.

### Review an agent's edit in the CLI

Once the agent returns the full `edit_id` from `prepare_edit`, open a terminal in the same workspace and use the same [state directory](/mdrefit/concepts/safety-and-transactions/#global-state-directory).

Run `mdrefit query EDIT_ID -s '.diff' -F raw` with that ID to [review the full diff](/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches). If you lose the ID, run `mdrefit status -n 0` to list all saved edits. Confirm the intended changes before applying. Only one side needs to apply the edit.

```mermaid
---
config:
  sequence:
    mirrorActors: false
    width: 70
    actorMargin: 16
---
sequenceDiagram
    accTitle: An agent prepares an edit for human review
    accDescr: The MCP client returns an ID. The reviewer queries and applies that ID in the CLI. The same diff query now previews undo.
    participant Agent as MCP
    participant M as mdrefit
    participant Human as CLI
    Agent->>M: prepare_edit
    M-->>Agent: Edit ID
    Human->>M: Review ID
    M-->>Human: Diff
    Human->>M: apply ID
    M-->>Human: Applied
    Agent->>M: Review ID
    M-->>Agent: Undo preview
```

### Move a folder and rename a heading together

Start with a fresh Atlas copy. Send both operations in one `prepare_edit` call. The second step uses the file's **new** path because it reads the draft left by the move.

```json
{
  "operations": [
    { "op": "move", "paths": ["docs/tutorials"], "destination": "guides/tutorials" },
    {
      "op": "update",
      "paths": ["guides/tutorials/first-note.md/# First note/## Troubleshooting"],
      "scope": "heading",
      "old": "Troubleshooting",
      "new": "Common problems"
    }
  ],
  "select": ".changes[] | {path,diff}"
}
```

Check the renamed heading and repaired links. One ID covers both steps, including undo. If either step fails, the workspace stays unchanged and no review is saved. See the [equivalent CLI edit](/mdrefit/guides/cli-workflows/#combine-operations-in-one-edit).

### Patch a section

Treat a section like a small file. In Project Atlas, call `query` with `{"root":"docs/setup.md/# Setup/## Install"}`. Find the first sentence under Install, then send this V4A hunk to `prepare_edit`. Review the diff before applying. The command in the code block stays unchanged.

```json
{
  "operations": [
    {
      "op": "patch",
      "path": "docs/setup.md/# Setup/## Install",
      "patch": "@@\n-Run the installation command from the repository root.\n+Run the following command from the repository root.\n"
    }
  ],
  "select": ".changes[] | {path,diff}"
}
```

| To change | Use |
| - | - |
| Specific lines in a section | `patch` on the section's direct body. Its heading and child sections stay outside the patch. |
| A heading, repeated text or frontmatter | `update` with the appropriate [scope](/mdrefit/guides/cli-workflows/#scoped-updates-and-contextual-edits). |
| A document or closing definitions | `patch` on the document after frontmatter, or target `@references` directly. |

If a hunk fails to match, read the current target with `query` and its exact path. Check the path and surrounding lines, then prepare a new patch against that text.

## Five MCP tools

| Tool | Purpose |
| - | - |
| `workspace` | Inspect, set, or reset the active scoped workspace root |
| `query` | Inspect a live path or an edit by ID, including its projected files and diff |
| `prepare_edit` | Review an ordered array of `move`, `copy`, `insert`, `remove`, `update` or `patch` steps |
| `apply_edit` | Apply a pending or undone edit, or verify a committed edit |
| `undo_edit` | Reverse an applied edit or mark a pending review undone |

Use a full ID, unique 3-7 character lowercase hex prefix or position such as `"-1"` for the newest edit. `query` on an edit, `apply_edit` and `undo_edit` return the full ID. **Retry with that ID.** Undo retains the review for reapplication. A new review or history cleanup can shift positions.

See the [MCP tool reference](/mdrefit/reference/mcp-tools/) for inputs and results.

## Choose the CLI or MCP

Both interfaces can query Markdown, prepare ordered edits, review changes, apply and undo. Use the same workspace and state directory to switch between them.

| Task | CLI | MCP |
| - | - | - |
| Edit with surrounding context | [Context flags](/mdrefit/guides/cli-workflows/#scoped-updates-and-contextual-edits) on `update` | [V4A hunks](#patch-a-section) in `patch` |
| Process many results | [Shell pipelines](/mdrefit/guides/cli-workflows/#compose-shell-pipelines) and jq arrays | [Page through records](/mdrefit/guides/querying-with-jq/#query-from-mcp) with `skip` and `limit` |
| Save a complete patch file | [Export with `-F patch`](/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches) | Review diff records with `query`. Use the CLI for file export. |
| List or clear history | [`status` and `gc`](/mdrefit/concepts/safety-and-transactions/#manage-saved-edits) | Use the CLI for these tasks. |

## Workspace resolution order

Every read and edit tool accepts an optional per-call `workspace` override (absolute directory or `~`-expanded). The server resolves the active root in this order:

1. Per-call `workspace` argument (`"argument"`).
2. Active scoped `workspace(path=...)` override (`"override"`).
3. Explicit server startup `--workspace` / `-W` flag (`"server"`).
4. `MCP_WORKSPACE_ROOT` environment variable (`"env"`).
5. Workspace roots in Codex `_meta["x-codex-turn-metadata"]["workspaces"]` (`"client"` for one root or `"client_cwd"` when the server runs in one of several roots).
6. Server process `cwd` (`"cwd"`).

For other clients, set `MCP_WORKSPACE_ROOT`, pass `workspace` per call or start the server in the target directory. mdrefit only reads roots from Codex turn metadata.

Use `workspace(path="/abs/path")` to set an override or `workspace(reset=true)` to clear it. Antigravity can supply a conversation ID. Without one, clients sharing the server process share the default override. It takes precedence over client metadata. On a shared server, pass `workspace` explicitly to every query, preview, apply and undo.

## Troubleshooting

- **Missing tools.** Check that the client can start `uvx` or `uv`. A desktop app may need the executable's absolute path. Confirm the client supports `$ref` and `$defs`.
- **Edit missing in the CLI.** Check the workspace and `MDREFIT_STATE_DIR` in both processes. Check [history retention](/mdrefit/concepts/safety-and-transactions/#manage-saved-edits) before trying another ID.
- **`EDIT_INCOMPLETE`.** [Inspect the affected files](/mdrefit/concepts/safety-and-transactions/#incomplete-edits) before attempting another edit.

## After the PyPI release

Once `0.1.0` is available on PyPI, use the shorter registration command for your client. For JSON, keep `"command": "uvx"` and use `"args": ["mdrefit", "mcp"]`.

:::code-tabs{sync="client"}

```sh label="Claude Code"
claude mcp add --scope user mdrefit -- uvx mdrefit mcp
```

```sh label="Codex"
codex mcp add mdrefit -- uvx mdrefit mcp
```

```sh label="Grok"
grok mcp add mdrefit -- uvx mdrefit mcp
```

:::
