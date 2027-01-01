"""Render tool input schemas from the in-process MCP server."""

import json
from typing import Any

from fastmcp import Client

from mdrefit.mcp import create_server

type Schema = dict[str, Any]

_PARAMETER_LINKS = {
    "before": "/mdrefit/guides/cli-workflows/#reorder-sections",
    "destination": "/mdrefit/concepts/virtual-paths/",
    "edit_id": "/mdrefit/concepts/safety-and-transactions/#choose-the-right-edit",
    "limit": "/mdrefit/guides/querying-with-jq/#query-from-mcp",
    "path": "/mdrefit/concepts/virtual-paths/",
    "paths": "/mdrefit/concepts/virtual-paths/",
    "repair_links": "/mdrefit/concepts/safety-and-transactions/#formatting-fidelity-and-link-repair-guarantees",
    "root": "/mdrefit/reference/query-fields/#choose-the-root",
    "select": "/mdrefit/reference/query-fields/",
    "skip": "/mdrefit/guides/querying-with-jq/#query-from-mcp",
    "workspace": "/mdrefit/guides/mcp-setup/#workspace-resolution-order",
}


def _schema_type(meta: Schema) -> str:
    """Link named types even inside arrays and unions."""
    if ref := meta.get("$ref"):
        name = ref.rsplit("/", 1)[-1]
        return f"[`{name}`](#{name.lower()})"
    if "const" in meta:
        return f"`{json.dumps(meta['const'])}`"
    if values := meta.get("enum"):
        return ", ".join(f"`{json.dumps(item)}`" for item in values)
    if branches := meta.get("oneOf") or meta.get("anyOf"):
        return " or ".join(map(_schema_type, branches))
    if meta.get("type") == "array":
        kind = "nonempty array" if meta.get("minItems") == 1 else "array"
        return f"{kind} of {_schema_type(meta['items'])}" if meta.get("items") else kind
    kind = f"`{meta.get('type', 'any')}`"
    if "minimum" in meta and "maximum" in meta:
        return f"{kind} ({meta['minimum']} to {meta['maximum']})"
    if "minimum" in meta:
        return f"{kind} (>= {meta['minimum']})"
    return f"nonempty {kind}" if meta.get("minLength") == 1 else kind


def _parameters(schema: Schema) -> str:
    required = schema.get("required", ())
    rows = ["| Parameter | Type | Default | Description |", "| - | - | - | - |"]
    for name, meta in schema["properties"].items():
        parameter = f"`{name}`"
        if target := _PARAMETER_LINKS.get(name):
            parameter = f"[{parameter}]({target})"
        default = "**Required**" if name in required else "Optional"
        if "default" in meta:
            default = f"`{json.dumps(meta['default'])}`"
        description = meta.get("description") or ""
        cells = (parameter, _schema_type(meta), default, description.replace("\n", " "))
        row = " | ".join(cell.replace("|", r"\|") for cell in cells)
        rows.append(f"| {row.rstrip()} |")
    return "\n".join(rows)


def _section(schema: Schema, description: str | None = None) -> str:
    if schema.get("properties"):
        body = _parameters(schema)
    elif "enum" in schema:
        body = f"Values: {_schema_type(schema)}"
    elif schema.get("type") == "object":
        body = "_This tool takes no parameters._"
    else:
        body = _schema_type(schema)
    intro = description or schema.get("description")
    return f"{intro.strip()}\n\n{body}" if intro else body


async def sections() -> dict[str, str]:
    async with Client(create_server()) as client:
        tools = await client.list_tools()
    blocks: dict[str, str] = {}
    definitions: dict[str, Schema] = {}
    for tool in tools:
        schema = tool.input_schema
        blocks[tool.name] = _section(schema, tool.description)
        for name, definition in schema.get("$defs", {}).items():
            if definitions.setdefault(name, definition) != definition:
                raise ValueError(f"Conflicting MCP definitions for {name}")
    for name, definition in definitions.items():
        blocks[name] = _section(definition)
    return blocks
