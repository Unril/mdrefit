---
title: MCP Server Setup
description: Configure the lean 5-tool mdrefit stdio MCP server for Claude, Codex, Grok, Pi, Antigravity, or any stdio MCP client.
sidebar:
  order: 4
---

`mdrefit mcp` starts a lean stdio [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server over the same backend and transaction store used by the CLI.

## Lean 5-tool design

MCP tool schemas are sent to the model on every turn, so `mdrefit` keeps its MCP surface small and covers daily interactive work across 5 tools (and 5 edit operations: `move`, `copy`, `insert`, `remove`, `update`):

| Tool | Purpose |
| - | - |
| `workspace` | Inspect, set, or reset the active scoped workspace root |
| `query` | Traverse files, headings, frontmatter, links, and backlinks (`broken_links`, `links`, `backlinks`, `frontmatter`) |
| `prepare_edit` | Plan `move`, `copy`, `insert`, `remove`, or `update` (returning `edit_id`), or re-preview an existing `edit_id` |
| `apply_edit` | Apply a reviewed `edit_id`, or verify idempotently if already applied |
| `undo_edit` | Reverse a committed `edit_id`, discard pending, or do nothing and succeed if absent |

Specialized operations such as V4A `patch`, `--from-json` / `--from-lines` bulk pipes, `--slurp`, `--no-ignore`, `--exclude`, `--include-ignored`, contextual `update` flags, `-F patch`, `status`, and `gc` stay on the CLI to keep MCP context overhead minimal.

## Supported clients

`mdrefit mcp` works with **any standard stdio MCP client** (including Cursor, Zed, Windsurf, and VS Code). It is actively tested with the latest versions of:

- Claude CLI / App (Claude Code and Claude Desktop)
- Codex CLI / App
- Grok CLI
- Pi CLI
- Antigravity (AGY) CLI / App

## Client configuration

> [!NOTE]
> While `mdrefit` is in pre-release testing ahead of `0.1.0` on PyPI, launch it via Git (`uvx --python 3.15 --from git+https://github.com/Unril/mdrefit mdrefit mcp`) or from a local checkout (`uv run --directory /abs/path/to/mdrefit --locked mdrefit mcp`). Once `0.1.0` is published to PyPI, shorten the command to `uvx mdrefit mcp`.

### CLI registration (Claude Code, Codex CLI, Grok CLI)

:::code-tabs{sync="release"}

```sh label="Pre-release (Git)"
claude mcp add --scope user mdrefit -- uvx --python 3.15 --from git+https://github.com/Unril/mdrefit mdrefit mcp
codex mcp add mdrefit -- uvx --python 3.15 --from git+https://github.com/Unril/mdrefit mdrefit mcp
grok mcp add mdrefit -- uvx --python 3.15 --from git+https://github.com/Unril/mdrefit mdrefit mcp
```

```sh label="PyPI (0.1.0+)"
claude mcp add --scope user mdrefit -- uvx mdrefit mcp
codex mcp add mdrefit -- uvx mdrefit mcp
grok mcp add mdrefit -- uvx mdrefit mcp
```

:::

### JSON configuration (Antigravity, Claude Desktop, Pi CLI, and other stdio clients)

Use this config in Antigravity (`~/.gemini/config/mcp_config.json`), Claude Desktop (`claude_desktop_config.json`), or Pi CLI (`.mcp.json`, `~/.config/mcp/mcp.json`, or run `/mcp-adapter setup`). Annotations are stripped automatically when you copy.

:::code-tabs{sync="release"}

```jsonc label="Pre-release (Git)" placeholder="/abs/path/to/mdrefit,/abs/path/to/workspace"
{
  "mcpServers": {
    "mdrefit": {
      "command": "uv",
      "args": [
        "run",
        "--directory",
        "/abs/path/to/mdrefit",
        "--locked",
        "mdrefit",
        "mcp"
      ],
      "env": { // [!annotate] Omit `env` if the client starts inside the target workspace or passes `workspace` per tool call.
        "MCP_WORKSPACE_ROOT": "/abs/path/to/workspace"
      }
    }
  }
}
```

```jsonc label="PyPI (0.1.0+)" placeholder="/abs/path/to/workspace"
{
  "mcpServers": {
    "mdrefit": {
      "command": "uvx",
      "args": ["mdrefit", "mcp"],
      "env": { // [!annotate] Omit `env` if the client starts inside the target workspace or passes `workspace` per tool call.
        "MCP_WORKSPACE_ROOT": "/abs/path/to/workspace"
      }
    }
  }
}
```

:::

## Workspace resolution order

Every read and edit tool accepts an optional per-call `workspace` override (absolute directory or `~`-expanded). The server resolves the active root in this order:

1. Per-call `workspace` argument (`"argument"`).
2. Active scoped `workspace(path=...)` override (`"override"`).
3. Explicit server startup `--workspace` / `-W` flag (`"server"`).
4. `MCP_WORKSPACE_ROOT` environment variable (`"env"`).
5. Working directory metadata sent by the MCP client (`_meta`) (`"client"` / `"client_cwd"`).
6. Server process `cwd` (`"cwd"`).

Call `workspace()` with no arguments to inspect the resolved root and source, `workspace(path="/abs/path")` to set a session override, or `workspace(reset=true)` to clear it (JSON boolean `reset: true`).

## Typical agent workflow

1. Inspect structure or audit links before editing:

   ```json
   {
     "tool": "query",
     "arguments": { "root": "docs", "template": "backlinks" }
   }
   ```

2. Plan an edit (nothing is written to disk yet; note the returned `edit_id`):

   ```jsonc
   {
     "tool": "prepare_edit",
     "arguments": {
       "operation": {
         "op": "move",
         "source": "docs/tutorials",
         "destination": "docs/guides"
       },
       "diff": "files" // [!annotate] Compact default preview: lists affected files and line counts without dumping full diffs.
     }
   }
   ```

3. Optionally re-preview specific files in greater detail without changing transaction state:

   ```jsonc
   {
     "tool": "prepare_edit",
     "arguments": {
       "edit_id": "2e50d8e9", // [!annotate] MCP requires the explicit 8-hex `edit_id` (CLI-only `-1` stack refs are not accepted).
       "diff": "trimmed",
       "files": ["docs/index.md"]
     }
   }
   ```

4. Apply the reviewed edit (or call `undo_edit` to revert a committed edit or discard a pending one):

   ```json
   {
     "tool": "apply_edit",
     "arguments": { "edit_id": "2e50d8e9" }
   }
   ```

> [!TIP]
> CLI and MCP share `~/.mdrefit/state.db`. You can inspect, re-preview, apply, or undo any agent-created `edit_id` from your terminal with `mdrefit status`, `mdrefit prepare <edit_id>`, `mdrefit apply <edit_id>`, or `mdrefit undo <edit_id>`.

See the auto-generated [MCP Tool Reference](/mdrefit/reference/mcp-tools/) for exact parameter tables, JSON input schemas, and return shapes.
