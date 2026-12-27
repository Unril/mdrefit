"""Generate Starlight CLI and MCP reference docs from the live CLI and MCP server."""

import argparse
import asyncio
import json
import re
from pathlib import Path
from typing import cast

from fastmcp import Client

from mdrefit.cli import app
from mdrefit.mcp import mcp

ROOT = Path(__file__).resolve().parents[1]
DEV_CLI_DOC_PATH = ROOT / "dev-docs" / "cli-reference.md"
REF_DIR = ROOT / "docs" / "src" / "content" / "docs" / "reference"
CLI_DOC_PATH = REF_DIR / "cli.md"
MCP_DOC_PATH = REF_DIR / "mcp-tools.md"


def _as_dict(value: object) -> dict[str, object]:
    """Return value as a string-keyed dict when it is a mapping, else empty."""
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _as_list(value: object) -> list[object]:
    """Return value as a list when it is a list, else empty."""
    return cast(list[object], value) if isinstance(value, list) else []


def _as_str_set(value: object) -> set[str]:
    """Return string items from a list value."""
    return {item for item in _as_list(value) if isinstance(item, str)}


def _cli_markdown() -> str:
    """Expand usage forms Cyclopts omits and normalize Markdown for both references."""
    markdown = app.generate_docs()
    markdown = markdown.replace(
        "mdrefit prepare COMMAND [OPTIONS] [ARGS]",
        "mdrefit prepare COMMAND [OPTIONS] [ARGS]\n"
        "mdrefit prepare EDIT-ID [OPTIONS]\n"
        "mdrefit prepare --from-json FILE [OPTIONS]",
    )
    for operation in ("move", "copy"):
        command = f"mdrefit prepare {operation}"
        markdown = markdown.replace(
            f"{command} [OPTIONS] [ARGS...]",
            f"{command} SOURCE DESTINATION [OPTIONS]\n"
            f"{command} SOURCES... --to DESTINATION [OPTIONS]\n"
            f"{command} --from-json FILE [--to DESTINATION] [OPTIONS]\n"
            f"{command} --from-lines FILE --to DESTINATION [OPTIONS]",
        )
    normalized = re.sub(r"\n    [*-] ", "\n  - ", markdown)
    normalized = normalized.replace("\n* ", "\n- ")
    normalized = re.sub(r"\*(\[(?:choices|default): [^\n\]]+\])\*", r"_\1_", normalized)
    return _strip_repeated_global_options(normalized)


def render_dev_cli_markdown() -> str:
    """Render dev-docs/cli-reference.md from the Cyclopts app."""
    markdown = _cli_markdown()
    text = (
        "<!-- Generated from src/mdrefit/cli/commands.py by just docs. -->\n\n"
        + markdown.replace(
            "## Table of Contents",
            "Global options apply to every command. See the [CLI and MCP design](./cli-mcp-design.md) "
            "for planned changes to edit history.\n\n## Table of Contents",
        )
    )
    return (
        text
        + "\nSee [CLI results](../README.md#cli-results) for output streams and exit codes.\n"
    )


_GLOBAL_OPTION_LINES = frozenset(
    {
        "- `--workspace, -W STR`: Workspace root directory (overrides `MCP_WORKSPACE_ROOT` and cwd).",
        "- `--error-format CHOICE`: Stderr diagnostic format (human or json). _[choices: human, json]_ _[default: human]_",
        "- `--color CHOICE`: ANSI color policy (auto, always, or never). _[choices: auto, always, never]_ _[default: auto]_",
    }
)

_CLI_EXIT_CODES_MD = """## Exit codes

| Exit | Meaning |
| -: | - |
| `0` | Success (or committed `apply` retry verified) |
| `1` | File, storage, store, symlink, or `EDIT_INCOMPLETE` failure |
| `2` | Invalid input, CLI flag, glob, or `VfsPath` |
| `3` | Conflict (including ambiguous edit ID prefixes, `FILE_CHANGED`, `UNDO_FILE_CHANGED`, `EDIT_EXPIRED` and `WORKSPACE_BUSY`) or zero matches with `-e` |
| `4` | Broken local links found (takes precedence over exit `5`) |
| `5` | Incomplete link scan (skipped files), with zero broken links found |
| `130` | Interrupted (`SIGINT`) |
"""

_MCP_RETURN_SHAPES_MD = """## Return shapes and errors

Tools return JSON objects. Invalid inputs, conflicts and storage errors raise structured `MdrefitError` diagnostics. If inspection or reset cannot resolve a workspace, the tool returns `workspace: null`, `source: "unresolved"` and an `error` message.

| Tool | Key response fields |
| - | - |
| `workspace` | `workspace` (absolute path), `source` (`"override"`, `"server"`, `"env"`, `"client"`, `"client_cwd"`, or `"cwd"`), `scope`, `override_active`, `error` (`null` on success) |
| `query` | `items` (summaries, template results or values from `select`), `truncated`, `next_skip` and `meta` (`scanned`, `excluded`, `skipped`, `total` for `broken_links`, otherwise `null`) |
| `prepare_edit` | `edit_id` (8-hex), `mode` (`"preview"` or `"undo_preview"`), `summary`, `diff`, `stats`, `diff_stats`, `replacements`, `warnings` |
| `apply_edit` | `edit_id`, `status` (`"applied"` or `"verified"`), `stats`, `replacements`, `warnings` |
| `undo_edit` | `edit_id`, `status` (`"undone"`, `"discarded"`, or `"noop"`), `stats`, `replacements`, `warnings` |
"""


def _strip_repeated_global_options(body: str) -> str:
    """Remove global option bullets repeated on subcommands after the top section."""
    marker = "\n## mdrefit "
    split_at = body.find(marker)
    if split_at < 0:
        return body
    head, rest = body[:split_at], body[split_at:]
    filtered = [line for line in rest.splitlines() if line not in _GLOBAL_OPTION_LINES]
    cleaned = re.sub(
        r"\*\*Parameters\*\*:\n+(?=##|\Z)",
        "",
        "\n".join(filtered),
    )
    return head + cleaned.rstrip() + "\n"


def render_cli_markdown() -> str:
    """Render the Starlight CLI reference page from the Cyclopts app."""
    body = _cli_markdown().lstrip()
    if body.startswith("# "):
        body = body.split("\n", 1)[1].lstrip()
    toc_start = body.find("## Table of Contents\n")
    params_start = body.find("**Parameters**:", toc_start if toc_start >= 0 else 0)
    header = (
        "## Global options and commands\n\n"
        "Global options (`-W`/`--workspace`, `--error-format`, `--color`) are accepted on every command.\n\n"
    )
    if toc_start >= 0 and params_start > toc_start:
        body = body[:toc_start] + header + body[params_start:]
    elif params_start >= 0:
        body = body[:params_start] + header + body[params_start:]
    return (
        "---\n"
        "title: CLI Reference\n"
        "description: Auto-generated CLI command and flag reference for mdrefit.\n"
        "editUrl: false\n"
        "---\n\n"
        "<!-- Generated by scripts/generate_docs.py. Do not edit manually. -->\n\n"
        + body.rstrip()
        + "\n\n"
        + _CLI_EXIT_CODES_MD
    )


async def _get_mcp_tools() -> list[dict[str, object]]:
    """List tool definitions from the in-process FastMCP server."""
    async with Client(mcp) as client:
        tools = await client.list_tools()
    return [
        cast(dict[str, object], tool.model_dump(by_alias=True, exclude_none=True))
        for tool in tools
    ]


def _format_schema_type(meta: dict[str, object]) -> str:
    """Format a JSON Schema field type without raw table-breaking pipes."""
    ref = meta.get("$ref")
    if isinstance(ref, str):
        return ref.rsplit("/", 1)[-1]
    if "const" in meta:
        return json.dumps(meta["const"])
    enum_values = _as_list(meta.get("enum"))
    if enum_values:
        return ", ".join(json.dumps(item) for item in enum_values)
    for key in ("oneOf", "anyOf"):
        branches = _as_list(meta.get(key))
        if branches:
            return ", ".join(
                _format_schema_type(_as_dict(branch)) for branch in branches
            )
    schema_type = meta.get("type")
    if schema_type == "array":
        items = _as_dict(meta.get("items"))
        return f"array[{_format_schema_type(items)}]" if items else "array"
    return schema_type if isinstance(schema_type, str) else "any"


def _escape_md_cell(value: str) -> str:
    """Escape pipe characters so generated Markdown table cells stay intact."""
    return value.replace("|", r"\|")


def _render_tool_params(schema: dict[str, object]) -> list[str]:
    """Render a Markdown parameter table for one MCP tool inputSchema."""
    props = _as_dict(schema.get("properties"))
    if not props:
        return ["_This tool takes no parameters._", ""]
    required = _as_str_set(schema.get("required"))
    lines = [
        "| Parameter | Type | Required | Default | Description |",
        "| - | - | :-: | - | - |",
    ]
    for param, raw_meta in props.items():
        meta = _as_dict(raw_meta)
        p_type = _escape_md_cell(_format_schema_type(meta))
        is_req = "Yes" if param in required else "No"
        default = (
            f"`{_escape_md_cell(json.dumps(meta['default']))}`"
            if "default" in meta
            else "-"
        )
        desc_raw = meta.get("description")
        p_desc = (
            _escape_md_cell(desc_raw.replace("\n", " "))
            if isinstance(desc_raw, str)
            else ""
        )
        desc_cell = f" {p_desc} " if p_desc else " "
        lines.append(f"| `{param}` | `{p_type}` | {is_req} | {default} |{desc_cell}|")
    lines.append("")
    return lines


def _render_tool_section(tool: dict[str, object]) -> list[str]:
    """Render one MCP tool heading and parameter table."""
    name = str(tool["name"])
    desc_raw = tool.get("description")
    desc = (
        desc_raw.strip()
        if isinstance(desc_raw, str) and desc_raw.strip()
        else "No description provided."
    )
    schema = _as_dict(tool.get("inputSchema"))
    return [
        f"## `{name}`",
        "",
        desc,
        "",
        *_render_tool_params(schema),
    ]


def _collect_schema_defs(
    tools: list[dict[str, object]],
) -> dict[str, dict[str, object]]:
    """Collect and sort unique $defs entries across all tool input schemas."""
    defs: dict[str, dict[str, object]] = {}
    for tool in tools:
        schema = _as_dict(tool.get("inputSchema"))
        for def_name, raw_def in _as_dict(schema.get("$defs")).items():
            if def_name not in defs:
                defs[def_name] = _as_dict(raw_def)
    return dict(sorted(defs.items()))


def _render_def_section(name: str, defn: dict[str, object]) -> list[str]:
    """Render one JSON Schema $defs entry as plain Markdown."""
    lines = [f"### `{name}`", ""]
    desc_raw = defn.get("description")
    if isinstance(desc_raw, str) and desc_raw.strip():
        lines.extend([desc_raw.strip(), ""])
    if defn.get("properties"):
        lines.extend(_render_tool_params(defn))
    elif enum_values := _as_list(defn.get("enum")):
        rendered = ", ".join(f"`{json.dumps(item)}`" for item in enum_values)
        lines.extend([f"Values: {rendered}", ""])
    else:
        for key in ("oneOf", "anyOf"):
            if branches := _as_list(defn.get(key)):
                rendered = ", ".join(
                    f"`{_format_schema_type(_as_dict(branch))}`" for branch in branches
                )
                lines.extend([f"One of: {rendered}", ""])
                break
    return lines


def render_mcp_markdown(tools: list[dict[str, object]]) -> str:
    """Render the Starlight MCP tool reference page."""
    lines = [
        "---",
        "title: MCP Tool Reference",
        "description: Auto-generated schema reference for mdrefit MCP tools.",
        "editUrl: false",
        "---",
        "",
        "<!-- Generated by scripts/generate_docs.py. Do not edit manually. -->",
        "",
        "Start the stdio server with `mdrefit mcp`. See [MCP Server Setup](/mdrefit/guides/mcp-setup/) for client configuration and workspace resolution.",
        "",
    ]
    sorted_tools = sorted(tools, key=lambda item: str(item["name"]))
    for tool in sorted_tools:
        lines.extend(_render_tool_section(tool))
    defs = _collect_schema_defs(sorted_tools)
    if defs:
        lines.extend(["## Schema definitions", ""])
        for def_name, defn in defs.items():
            lines.extend(_render_def_section(def_name, defn))
    lines.append(_MCP_RETURN_SHAPES_MD.rstrip())
    return "\n".join(lines).rstrip() + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Fail if generated docs are missing or stale.",
    )
    args = parser.parse_args()

    tools = asyncio.run(_get_mcp_tools())
    outputs = {
        DEV_CLI_DOC_PATH: render_dev_cli_markdown(),
        CLI_DOC_PATH: render_cli_markdown(),
        MCP_DOC_PATH: render_mcp_markdown(tools),
    }
    if args.check:
        stale = [
            path.relative_to(ROOT).as_posix()
            for path, expected in outputs.items()
            if not path.is_file() or path.read_text(encoding="utf-8") != expected
        ]
        if stale:
            raise SystemExit(
                f"Generated docs are missing or stale: {', '.join(stale)}. Run 'just docs'."
            )
        return

    for path, content in outputs.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
