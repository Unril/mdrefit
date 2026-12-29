"""Generate Starlight CLI and MCP reference docs from the live CLI and MCP server."""

import argparse
import asyncio
import json
import re
from pathlib import Path
from typing import cast

from fastmcp import Client

from mdrefit.cli import app
from mdrefit.mcp import create_server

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
        "mdrefit prepare COMMAND [OPTIONS]",
        "mdrefit prepare STEP [+ STEP ...] [OPTIONS]\n"
        "mdrefit prepare --from-json FILE [OPTIONS]",
    )
    for operation in ("move", "copy"):
        command = f"mdrefit prepare {operation}"
        markdown = markdown.replace(
            f"{command} [OPTIONS] [ARGS...]",
            f"{command} SOURCE DESTINATION [OPTIONS]\n"
            f"{command} SOURCES... --to DESTINATION [OPTIONS]\n"
            f"{command} --from-json FILE --to DESTINATION [OPTIONS]\n"
            f"{command} --from-lines FILE --to DESTINATION [OPTIONS]",
        )
    normalized = re.sub(r"\n    [*-] ", "\n  - ", markdown)
    normalized = normalized.replace("\n* ", "\n- ")
    normalized = re.sub(r"\*(\[(?:choices|default): [^\n\]]+\])\*", r"_\1_", normalized)
    return _strip_repeated_global_options(normalized)


def render_dev_cli_markdown(markdown: str) -> str:
    """Render dev-docs/cli-reference.md from the Cyclopts app."""
    text = (
        "<!-- Generated from src/mdrefit/cli/commands.py by just docs. -->\n\n"
        + markdown.replace(
            "## Table of Contents",
            "Global options apply to every command. See the [CLI and MCP design](./cli-mcp-design.md) "
            "for ordered steps, object queries and edit history.\n\n## Table of Contents",
        )
    )
    return (
        text
        + "\nSee [CLI results](../README.md#cli-results) for output streams and exit codes.\n"
    )


_WORKFLOWS = "/mdrefit/guides/cli-workflows/"
_EDIT_TUTORIAL = "/mdrefit/guides/getting-started/#preview-apply-and-undo-an-edit"
_CLI_EXAMPLES = {
    "prepare": f"{_WORKFLOWS}#combine-operations-in-one-edit",
    "prepare move": f"{_WORKFLOWS}#rename-a-file-or-directory",
    "prepare copy": f"{_WORKFLOWS}#copy-content",
    "prepare insert": f"{_WORKFLOWS}#insert-sections-and-manage-frontmatter",
    "prepare remove": f"{_WORKFLOWS}#remove-content",
    "prepare update": f"{_WORKFLOWS}#scoped-updates-and-contextual-edits",
    "query": "/mdrefit/guides/querying-with-jq/#your-first-query",
    "apply": _EDIT_TUTORIAL,
    "undo": _EDIT_TUTORIAL,
    "status": f"{_WORKFLOWS}#inspect-previews-recent-edits-and-export-patches",
    "gc": "/mdrefit/concepts/safety-and-transactions/#manage-saved-edits",
    "mcp": "/mdrefit/guides/mcp-setup/",
}

_MCP_TOOL_ORDER = ("workspace", "query", "prepare_edit", "apply_edit", "undo_edit")

_CLI_EXIT_CODES_MD = """## Exit codes

| Exit | Meaning |
| -: | - |
| `0` | Success (or committed `apply` retry verified) |
| `1` | File, storage, store, symlink, or `EDIT_INCOMPLETE` failure |
| `2` | Invalid input, CLI flag, glob, or `VfsPath` |
| `3` | Conflict (including ambiguous edit ID prefixes, `FILE_CHANGED`, `UNDO_FILE_CHANGED`, `EDIT_EXPIRED` and `WORKSPACE_BUSY`) or zero matches with `-e` |
| `4` | `--fail-if-any` found a match (takes precedence over exit `5`) |
| `5` | The audit skipped paths. This takes precedence over `-e` unless `--fail-if-any` returned `4`. |
| `130` | Interrupted (`SIGINT`) |
"""

_MCP_RETURN_SHAPES_MD = """## Results and errors

Tools return JSON objects. Invalid input, conflicts and storage failures produce structured errors.

| Tool | Successful result |
| - | - |
| `workspace` | Absolute `workspace`, `source`, `scope`, `override_active` and `error: null` |
| `query` | A page of results. An edit ID, with or without a path suffix, adds `edit_id`, `mode` and `warnings`. |
| `prepare_edit` | A preview page with `edit_id`, `mode: "preview"`, `warnings`, whole-edit `stats`, `diff_stats` and `replacements`. If every step skips, only `status: "noop"` and `warnings` are returned. |
| `apply_edit` | `edit_id`, `status` (`"applied"` or `"verified"`), `stats`, `replacements` and `warnings` |
| `undo_edit` | `edit_id`, `status` (`"undone"` or `"noop"`), `stats`, `replacements` and `warnings` |

**Pages.** Read `items` in order. When `truncated` is true, continue with `query` and `skip=next_skip`. Keep the selection and use the full edit ID for a saved edit. On the last page `next_skip` is null.

**Direction.** A bare committed ID previews undo (`"undo_preview"`). A path under that ID reads the applied workspace (`"preview"`). Pending and undone IDs preview the forward edit.

**Audit coverage.** `meta` is null for preparation and for queries that never read `.audit`. Otherwise it combines the audited scopes into `scanned`, `excluded`, `skipped` and `total`. Lists longer than five examples include a separate `excluded_count` or `skipped_count`. See [query fields](/mdrefit/reference/query-fields/).

**Workspace.** `scope` identifies the default or the client conversation. `source` is one of `override`, `server`, `env`, `client`, `client_cwd`, `cwd` or `unresolved`. If inspection or reset cannot find a workspace, the tool returns a null `workspace`, `source: "unresolved"` and an `error` message.
"""


def _strip_repeated_global_options(body: str) -> str:
    """Remove global option bullets repeated on subcommands after the top section."""
    marker = "\n## mdrefit "
    split_at = body.find(marker)
    if split_at < 0:
        return body
    head, rest = body[:split_at], body[split_at:]
    option = re.compile(r"^- `(--[\w-]+)(?=[ ,`])", re.MULTILINE)
    global_names = set(option.findall(head))
    filtered = [
        line
        for line in rest.splitlines()
        if not ((match := option.match(line)) and match[1] in global_names)
    ]
    cleaned = re.sub(
        r"\*\*Parameters\*\*:\n+(?=##|\Z)",
        "",
        "\n".join(filtered),
    )
    return head + cleaned.rstrip() + "\n"


def _share_preview_options(body: str) -> str:
    """Keep the live preview flags on prepare and link to them from its steps."""
    header, marker, rest = body.partition("\n### mdrefit prepare ")
    if not marker:
        return body
    steps, end, tail = rest.partition("\n## ")
    shared = {
        line
        for line in header.splitlines()
        if line.startswith(("- `--result ", "- `--max-lines ", "- `--format,"))
    }
    steps = "\n".join(line for line in steps.split("\n") if line not in shared)
    return header + marker + steps + end + tail


def render_cli_markdown(markdown: str) -> str:
    """Render the Starlight CLI reference page from the Cyclopts app."""
    body = markdown.lstrip().replace(
        "mdrefit COMMAND [OPTIONS]", "mdrefit [GLOBAL OPTIONS] COMMAND [OPTIONS]", 1
    )
    if body.startswith("# "):
        body = body.split("\n", 1)[1].lstrip()
    toc_start = body.find("## Table of Contents\n")
    params_start = body.find("**Parameters**:", toc_start if toc_start >= 0 else 0)
    header = (
        "## Global options and commands\n\n"
        "Put global options before the command, as in `mdrefit -W ./project query docs`. "
        "See [virtual paths](/mdrefit/concepts/virtual-paths/) for selecting a section.\n\n"
    )
    if toc_start >= 0 and params_start > toc_start:
        body = body[:toc_start] + header + body[params_start:]
    elif params_start >= 0:
        body = body[:params_start] + header + body[params_start:]
    body = _share_preview_options(body)
    for command, url in _CLI_EXAMPLES.items():
        heading = f"## mdrefit {command}\n\n"
        links = f"[Guide to `{command}`]({url})"
        if command.startswith("prepare "):
            links += " · [Preview options](#mdrefit-prepare)"
        extra = ""
        if command == "prepare":
            extra = (
                "\n\n`--from-json` accepts a nonempty array of operation objects as in "
                "[MCP `prepare_edit`](/mdrefit/reference/mcp-tools/#prepare_edit) "
                "(excluding `patch`), plus optional CLI fields `include_ignored_glob` "
                "(all operations) and `before_context`, `after_context`, `unique` (`update`)."
            )
        elif command == "prepare copy":
            extra = (
                "\n\nWith `--select`, each source path is queried in order in the current "
                "draft and its string results are written to the destination."
            )
        elif command == "prepare insert":
            extra = (
                "\n\nOmit the content options to read piped text when stdin is free. "
                "`--from` and `--select` replace `--content` and `--content-file`."
            )
        elif command == "prepare update":
            extra = (
                "\n\nOmit the replacement options to read piped text when stdin is free. "
                "`--from` and `--select` replace `--new` and `--new-file` (and can still pair with `--old` or `--old-file`)."
            )
        body = body.replace(heading, f"{heading}{links}{extra}\n\n", 1)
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
    async with Client(create_server()) as client:
        tools = await client.list_tools()
    return [
        cast(dict[str, object], tool.model_dump(by_alias=True, exclude_none=True))
        for tool in tools
    ]


def _format_schema_type(meta: dict[str, object]) -> str:
    """Link named types to their definitions, including inside arrays and unions."""
    ref = meta.get("$ref")
    if isinstance(ref, str):
        name = ref.rsplit("/", 1)[-1]
        return f"[`{name}`](#{name.lower()})"
    if "const" in meta:
        return f"`{json.dumps(meta['const'])}`"
    enum_values = _as_list(meta.get("enum"))
    if enum_values:
        return ", ".join(f"`{json.dumps(item)}`" for item in enum_values)
    for key in ("oneOf", "anyOf"):
        branches = _as_list(meta.get(key))
        if branches:
            return " or ".join(
                _format_schema_type(_as_dict(branch)) for branch in branches
            )
    schema_type = meta.get("type")
    if schema_type == "array":
        items = _as_dict(meta.get("items"))
        kind = "nonempty array" if meta.get("minItems") == 1 else "array"
        return f"{kind} of {_format_schema_type(items)}" if items else kind
    kind = f"`{schema_type}`" if isinstance(schema_type, str) else "`any`"
    if "minimum" in meta and "maximum" in meta:
        return f"{kind} ({meta['minimum']} to {meta['maximum']})"
    if "minimum" in meta:
        return f"{kind} (>= {meta['minimum']})"
    if meta.get("minLength") == 1:
        return f"nonempty {kind}"
    return kind


def _escape_md_cell(value: str) -> str:
    """Escape pipe characters so generated Markdown table cells stay intact."""
    return value.replace("|", r"\|")


def _render_tool_params(schema: dict[str, object]) -> list[str]:
    """Render a Markdown parameter table for one MCP tool inputSchema."""
    props = _as_dict(schema.get("properties"))
    if not props:
        return ["_This tool takes no parameters._", ""]
    required = _as_str_set(schema.get("required"))
    lines = ["| Parameter | Description |", "| - | - |"]
    for param, raw_meta in props.items():
        meta = _as_dict(raw_meta)
        details = [
            "**Required**" if param in required else "Optional",
            _format_schema_type(meta),
        ]
        # _PathsOp.targets enforces this when resolving the draft, after schema validation.
        if param == "paths":
            details.append("Supply at least one path. mdrefit processes them in order.")
        if "default" in meta:
            details.append(f"Default `{json.dumps(meta['default'])}`")
        description = meta.get("description")
        if isinstance(description, str) and description:
            details.append(description.replace("\n", " "))
        lines.append(f"| `{param}` | {_escape_md_cell(' · '.join(details))} |")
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
    if name == "MoveOp":
        lines.extend(
            [
                "[Move a folder with MCP](/mdrefit/guides/mcp-setup/#typical-agent-workflow)",
                "",
            ]
        )
    elif name == "PatchOp":
        lines.extend(
            [
                "[Patch a section with MCP](/mdrefit/guides/mcp-setup/#patch-a-section)",
                "",
                "Start a hunk with `@@` or `@@ anchor text`. The first hunk may omit the header. "
                "Prefix context lines with a space, removals with `-` and additions with `+`. "
                "Only the last hunk may end with `*** End of File`.",
                "",
            ]
        )
    elif name == "UpdateOp":
        lines.extend(
            [
                f"[CLI example for `prepare update`]({_CLI_EXAMPLES['prepare update']})",
                "",
                '`repair_links` is accepted only when `scope` is `"heading"`. Setting `scope` to `"all"` on a section requires `old`.',
                "",
            ]
        )
    elif name.endswith("Op"):
        command = f"prepare {name.removesuffix('Op').lower()}"
        if example := _CLI_EXAMPLES.get(command):
            lines.extend([f"[CLI example for `{command}`]({example})", ""])
    if defn.get("properties"):
        lines.extend(_render_tool_params(defn))
    elif defn.get("enum"):
        lines.extend([f"Values: {_format_schema_type(defn)}", ""])
    elif defn.get("oneOf") or defn.get("anyOf"):
        lines.extend([_format_schema_type(defn), ""])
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
        "Start the stdio server with `mdrefit mcp`. [Connect your client](/mdrefit/guides/mcp-setup/), "
        "[walk through an edit](/mdrefit/guides/mcp-setup/#typical-agent-workflow) "
        "or look up [results and errors](#results-and-errors).",
        "",
        "For every tool except `workspace`, an optional [workspace override](/mdrefit/guides/mcp-setup/#workspace-resolution-order) selects the project for that call.",
        "",
    ]
    sorted_tools = sorted(
        tools, key=lambda tool: _MCP_TOOL_ORDER.index(str(tool["name"]))
    )
    for tool in sorted_tools:
        lines.extend(_render_tool_section(tool))
        if tool["name"] == "query":
            lines.extend(
                [
                    "Use `walk_fs` for the file tree or `walk_nodes` to include headings and metadata blocks. "
                    "Use `skip` and `limit` to [page through results](/mdrefit/guides/querying-with-jq/#query-from-mcp). "
                    "See [query fields](/mdrefit/reference/query-fields/) for values available to `select`.",
                    "",
                ]
            )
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
    cli = _cli_markdown()
    outputs = {
        DEV_CLI_DOC_PATH: render_dev_cli_markdown(cli),
        CLI_DOC_PATH: render_cli_markdown(cli),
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
