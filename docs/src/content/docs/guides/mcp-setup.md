---
title: MCP Server Setup
description: Configure the lean 5-tool mdrefit stdio MCP server for Claude, Codex, Grok, Pi, Antigravity, or any stdio MCP client.
sidebar:
  order: 4
---

`mdrefit mcp` starts a stdio [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server that shares edit history with the CLI. After [configuring your client](#client-configuration), call `workspace()`. Check that `workspace` names the project you intend to edit. If it is wrong or `null`, [set the root](#workspace-resolution-order) before querying.

## Lean 5-tool design

| Tool | Purpose |
| - | - |
| `workspace` | Inspect, set, or reset the active scoped workspace root |
| `query` | Traverse files, headings, frontmatter, links, and backlinks (`broken_links`, `links`, `backlinks`, `frontmatter`) |
| `prepare_edit` | Plan `move`, `copy`, `insert`, `remove`, or `update` (returning `edit_id`), or re-preview an existing `edit_id` |
| `apply_edit` | Apply a pending edit or verify an applied edit |
| `undo_edit` | Reverse an applied edit or discard a pending review |

For `edit_id`, use a full ID, unique 3–7 character lowercase hex prefix or position such as `"-1"` for the most recently updated edit. All three tools return the full ID. **Retry with that ID.** Undo removes an entry, so repeating `"-1"` can select a different edit.

To keep tool descriptions short, [shell pipelines, patches, contextual replacements and history maintenance](/mdrefit/guides/cli-workflows/) stay on the CLI.

## Supported clients

Use a stdio MCP client that supports JSON Schema references (`$defs` and `$ref`). The project targets these clients.

- Claude CLI / App (Claude Code and Claude Desktop)
- Codex CLI / App
- Grok CLI
- Pi CLI
- Antigravity (AGY) CLI / App

## Client configuration

> [!NOTE]
> During pre-release testing, use the Git command or a local checkout. The PyPI examples apply once `0.1.0` is published.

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

For the Git version, the client needs `uvx` and Git on its `PATH` and access to the repository. For a local checkout, `uv run --directory` starts the server in the mdrefit source directory. In either case, set `MCP_WORKSPACE_ROOT` to the project you want to edit.

:::code-tabs

```jsonc label="Local checkout" placeholder="/abs/path/to/mdrefit,/abs/path/to/workspace"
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
      "env": { // [!annotate] Set this path separately from the mdrefit checkout above.
        "MCP_WORKSPACE_ROOT": "/abs/path/to/workspace"
      }
    }
  }
}
```

```jsonc label="Pre-release (Git)" placeholder="/abs/path/to/workspace"
{
  "mcpServers": {
    "mdrefit": {
      "command": "uvx",
      "args": ["--python", "3.15", "--from", "git+https://github.com/Unril/mdrefit", "mdrefit", "mcp"],
      "env": { // [!annotate] Omit `env` if the client starts inside the target workspace or passes `workspace` per tool call.
        "MCP_WORKSPACE_ROOT": "/abs/path/to/workspace"
      }
    }
  }
}
```

:::

Once `0.1.0` is on PyPI, you can use the same `uvx` configuration with `"args": ["mdrefit", "mcp"]`.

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

## Typical agent workflow

These calls use the [current tool schemas](/mdrefit/reference/mcp-tools/). If you maintain a client, see [the upgrade notice](/mdrefit/concepts/safety-and-transactions/#planned-retained-history).

1. Check incoming links to the directory you plan to move. For a complete list, [read every page](/mdrefit/guides/querying-with-jq/#using-query-from-mcp).

   ```json
   {
     "tool": "query",
     "arguments": { "root": "docs/tutorials", "template": "backlinks" }
   }
   ```

2. Preview the rename to a vacant path and save the returned `edit_id`. Workspace files stay unchanged.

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

3. Inspect one of the affected files from the preview. Substitute its path for `docs/index.md`. If the filter hides other changes, `warnings` tells you how many entries you are seeing. Totals still cover the whole move.

   ```jsonc
   {
     "tool": "prepare_edit",
     "arguments": {
       "edit_id": "2e50d8e9", // [!annotate] Use the full ID returned by the preview.
       "diff": "trimmed",
       "files": ["docs/index.md"]
     }
   }
   ```

4. Omit `files` and review every affected path and warning. **Apply changes the entire move.** Check that `mode` is `preview` before applying. After apply, `undo_preview` shows the reversal. Both `trimmed` and `full` have a 40-line limit. Use `mdrefit prepare EDIT_ID -F patch` for a longer text diff. [Patch export](/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches) rejects binary content changes and empty directory moves.

5. Apply the reviewed edit. To undo it later, pass the same ID to `undo_edit`.

   ```json
   {
     "tool": "apply_edit",
     "arguments": { "edit_id": "2e50d8e9" }
   }
   ```

> [!TIP]
> Use `mdrefit status` in the same workspace to find an agent's edits. If a tool returns `EDIT_INCOMPLETE`, see [Incomplete edits](/mdrefit/concepts/safety-and-transactions/#incomplete-edits).

See the [MCP tool reference](/mdrefit/reference/mcp-tools/) for parameter tables and JSON input schemas.
