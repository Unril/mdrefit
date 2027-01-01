"""Render executable jq examples, portable references and runtime field types."""

import json
import re
import shlex
from functools import cache
from pathlib import Path
from typing import NotRequired, TypedDict

from ruamel.yaml import YAML

from scripts.docs.markdown import ROOT, SOURCES, block
from scripts.docs.workflows import display_diff, is_diff


class Sample(TypedDict):
    description: str
    content: str


class Entry(TypedDict):
    description: str
    detail: NotRequired[str]
    root: NotRequired[str]
    group: NotRequired[str]
    related: NotRequired[list[str]]
    examples: dict[str, str]


class Field(Entry):
    sample: NotRequired[str]
    type: str
    kinds: NotRequired[list[str]]


class RecordType(TypedDict):
    description: str
    detail: NotRequired[str]
    fields: dict[str, Field]
    selector: str
    sample: NotRequired[str]
    root: NotRequired[str]
    summary: NotRequired[list[str]]
    optional_summary: NotRequired[dict[str, str]]
    skill_notes: NotRequired[str]


class Helper(Entry):
    reference: NotRequired[str]
    input: str
    output: str


class CommonQuery(TypedDict):
    group: NotRequired[str]
    question: str
    explanation: NotRequired[str]
    root: NotRequired[str]
    reference: NotRequired[str]
    select: str
    expected: str


class Catalogue(TypedDict):
    samples: dict[str, Sample]
    defaults: dict[str, str]
    guidance: dict[str, str]
    queries: dict[str, CommonQuery]
    types: dict[str, RecordType]
    functions: dict[str, Helper]


@cache
def catalogue() -> Catalogue:
    folder = SOURCES / "jq"
    yaml = YAML(typ="safe", pure=True)
    return Catalogue(
        **yaml.load(folder / "queries.yaml"),
        **yaml.load(folder / "types.yaml"),
        **yaml.load(folder / "functions.yaml"),
    )


def _field_types(data: Catalogue) -> str:
    """Keep record descriptions available without shipping or parsing the YAML catalogue."""
    lines = ['"""Generated from docs-source/jq/types.yaml by just docs."""']
    for name, record in data["types"].items():
        lines.extend(["", f"{name.upper()} = {{"])
        for key, field in sorted(record["fields"].items()):
            lines.append(f"    {json.dumps(key)}: {json.dumps(field['type'])},")
        lines.append("}")
    return "\n".join(lines) + "\n"


_RECORD_HEADINGS: dict[str, str] = {
    "node": "Node fields",
    "code_block": "Code block fields",
    "link": "Link fields",
    "audit": "Audit fields",
    "edit": "Edit fields",
    "stats": "File counts",
    "change": "File change fields",
}
_KIND = re.compile(r"\b(directory|file|document|section|frontmatter|references)\b")


def _record_link(name: str) -> str:
    target = _RECORD_HEADINGS[name].lower().replace(" ", "-")
    label = "link record" if name == "link" else name.replace("_", " ")
    return f"[{label}](#{target})"


def _type_link(value: str) -> str:
    if value.endswith("[]"):
        return _type_link(value[:-2]) + " array"
    if value in _RECORD_HEADINGS:
        return _record_link(value)
    if value == "resolved link":
        return "[resolved link](#link-fields)"
    if value in {"nodes", "strings"}:
        return _type_link(value[:-1]) + " stream"
    return _KIND.sub(r"[\1](#kind-\1)", value)


def _entry_link(name: str) -> str:
    anchor = re.sub(r"[^\w ]", "", name).replace(" ", "-")
    return f"[`{name}`](#{anchor})"


def _selector(label: str, selector: str) -> str:
    if len(selector) > 60 or "\n" in selector or "`" in selector:
        return f"{label}\n\n{block(selector)}"
    return f"{label} `{selector}`"


def _result(output: str, *, example: str = "") -> str:
    inline = example and "\n" not in example
    prefix = f"{example}\n\n" if example else ""
    if not output:
        return f"{example} → No results." if inline else prefix + "No results."
    if is_diff(output):
        return prefix + block(display_diff(output), "diff", title="Result")
    value = output.removesuffix("\n")
    if inline and value == value.strip() and re.fullmatch(r"[^`\n]{1,72}", value):
        return f"{example} → `{value}`"
    return prefix + block(output, title="Result")


def _entry_body(entry: Entry, *, default_root: str = "") -> str:
    selector, output = next(iter(entry["examples"].items()))
    root = entry.get("root", default_root)
    source = f" on `{root}`" if root else ""
    example = _selector(f"Example{source}:", selector)
    parts = [_description(entry), _result(output, example=example)]
    if related := entry.get("related"):
        parts.append("**See also:** " + ", ".join(map(_entry_link, related)))
    return "\n\n".join(parts)


def _description(entry: RecordType | Entry) -> str:
    if detail := entry.get("detail"):
        return f"{entry['description']} {detail}"
    return entry["description"]


def _sample(data: Catalogue, name: str) -> str:
    sample = data["samples"][name]
    return sample["description"] + "\n\n" + block(sample["content"], title=name)


def _summaries(data: Catalogue, *, linked: bool = False) -> dict[str, str]:
    summaries: dict[str, str] = {}
    for key, record in data["types"].items():
        if fields := record.get("summary"):
            prefix = record["selector"].removesuffix(".")
            optional = record.get("optional_summary", {})
            names: list[str] = []
            for name in [*fields, *optional]:
                label = _entry_link(f"{prefix}.{name}") if linked else f"`{name}`"
                if name in optional:
                    label += f" {optional[name]}"
                names.append(label)
            title = _record_link(key) if linked else key.replace("_", " ").title()
            summaries[title] = ", ".join(names)
    return summaries


def _record_reference(name: str, record: RecordType, data: Catalogue) -> str:
    prefix = record["selector"].removesuffix(".")
    root = record.get("root", data["defaults"]["root"])
    blocks = [] if name == "node" else [f"### {_RECORD_HEADINGS[name]}"]
    blocks.append(_description(record))
    if sample := record.get("sample"):
        blocks.append(_sample(data, sample))
    blocks.append(f"Examples use `{root}` as `ROOT` unless stated otherwise.")
    index: dict[str, list[str]] = {}
    entries: list[str] = []
    group = ""
    for key, field in record["fields"].items():
        if "group" in field:
            group = field["group"]
            entries.append(f"### {group}")
        selector = f"{prefix}.{key}"
        index.setdefault(group, []).append(_entry_link(selector))
        entries.append(f"#### `{selector}`")
        detail = f"**Type:** {_type_link(field['type'])}"
        if name == "node":
            kinds = ", ".join(field.get("kinds", []))
            detail += "\\\n**Available on:** " + (
                _type_link(kinds) if kinds else "[all nodes](#node-kinds)"
            )
        entries.append(detail)
        entries.append(_entry_body(field))
    if group:
        rows = [f"| {label} | {', '.join(links)} |" for label, links in index.items()]
        blocks.append("\n".join(["| Group | Fields |", "| - | - |", *rows]))
    else:
        blocks.append(", ".join(index[""]))
    return "\n\n".join([*blocks, *entries])


def _command(query: CommonQuery, defaults: dict[str, str]) -> str:
    root = query.get("root", defaults["query_root"])
    return shlex.join(["mdrefit", "query", root, "-s", query["select"]])


def _query(query: CommonQuery, defaults: dict[str, str]) -> str:
    command = _command(query, defaults)
    blocks = [f"### {query['group']}"] if "group" in query else []
    blocks.extend([f"#### {query['question']}", block(command, "sh")])
    blocks.append(_result(query["expected"]))
    if explanation := query.get("explanation"):
        blocks.append(explanation)
    return "\n\n".join(blocks)


def sections(data: Catalogue) -> dict[str, str]:
    defaults = data["defaults"]
    summaries = "\n".join(
        f"| {key} | {fields} |" for key, fields in _summaries(data, linked=True).items()
    )
    sections = data["guidance"].copy()
    sections["prepare"] = (
        f"For edit examples, run `mdrefit {defaults['prepare']}`. "
        f"Replace `{defaults['edit_root']}` with the returned ID and leave the move unapplied."
    )
    sections["summaries"] = f"| Record | Summary fields |\n| - | - |\n{summaries}"
    sections["sample"] = _sample(data, defaults["sample"])
    sections["outline"] = block(data["functions"]["tree"]["examples"]["tree"])
    for name, record in data["types"].items():
        sections[name] = _record_reference(name, record, data)
    helpers: list[str] = []
    for signature, helper in data["functions"].items():
        if group := helper.get("group"):
            helpers.append(f"### {group}")
        helpers.append(f"#### `{signature}`")
        helpers.append(
            f"{_type_link(helper['input'])} → {_type_link(helper['output'])}"
        )
        helpers.append(_entry_body(helper, default_root=defaults["root"]))
    sections["functions"] = "\n\n".join(helpers)
    sections["queries"] = "\n\n".join(
        _query(q, defaults) for q in data["queries"].values()
    )
    return sections


def _skill_fields(key: str, record: RecordType) -> str:
    """Group keys by where they apply, independent of how they are loaded."""
    default = "All nodes" if key == "node" else key.replace("_", " ").title()
    groups: dict[str, list[str]] = {}
    for name, field in record["fields"].items():
        kinds = ", ".join(sorted(field.get("kinds", [])))
        groups.setdefault(kinds or default, []).append(f"`.{name}`")
    return "\n".join(
        f"- **{label}** {' '.join(fields)}" for label, fields in groups.items()
    )


def skill_sections(data: Catalogue) -> dict[str, str]:
    records = data["types"]
    slots = {
        "summaries": "\n".join(
            f"- {key} → {fields}" for key, fields in _summaries(data).items()
        )
    }
    slots["description.link"] = records["link"]["description"]
    for key, record in records.items():
        notes = record.get("skill_notes", record["description"])
        slots[f"fields.{key}"] = f"{_skill_fields(key, record)}\n\n{notes}"

    groups: dict[str, list[str]] = {}
    for name, helper in data["functions"].items():
        key = "helpers." + helper.get("reference", "mdrefit-jq")
        groups.setdefault(key, []).append(f"- `{name}` {helper['description']}")
    for query in data["queries"].values():
        if ref := query.get("reference"):
            body = _selector(query["question"], query["select"])
            groups.setdefault(f"queries.{ref}", []).append(body)
    for key, lines in groups.items():
        slots[key] = ("\n\n" if key.startswith("queries.") else "\n").join(lines)
    return slots


def _help(data: Catalogue) -> str:
    topics: dict[str, list[str]] = {
        "": [
            "mdrefit help jq [fields | functions | examples | .FIELD | FUNCTION]",
            data["guidance"]["roots"],
            data["guidance"]["projection"],
            "\n".join(f"{key}: {value}" for key, value in _summaries(data).items()),
            "Try mdrefit help jq .backlinks or mdrefit help jq toc",
        ],
        "fields": [],
        "functions": [],
        "examples": [
            "Replace sample paths with your own and EDIT_ID with a saved edit ID."
        ],
    }
    for query in data["queries"].values():
        topics["examples"].append(
            f"{query['question']}\n  {_command(query, data['defaults'])}"
        )
    for name, record in data["types"].items():
        label = name.replace("_", " ").title()
        fields = record["fields"]
        topics["fields"].append(f"{label}\n  " + " ".join(f".{key}" for key in fields))
        for key, field in fields.items():
            owner = ", ".join(field.get("kinds", [label]))
            root = field.get("root", record.get("root", data["defaults"]["root"]))
            selector = next(iter(field["examples"]))
            topics.setdefault(f".{key}", []).append(
                f".{key} ({field['type']}) — {owner}\n{field['description']}\n  On {root}: {selector}"
            )
    for signature, helper in data["functions"].items():
        topics["functions"].append(f"{signature}  {helper['description']}")
        name = signature.partition("(")[0]
        root = helper.get("root", data["defaults"]["root"])
        topics.setdefault(name, []).append(
            f"{signature}  {helper['input']} → {helper['output']}\n"
            f"{_description(helper)}\n  On {root}: {next(iter(helper['examples']))}"
        )
    pages = {key: "\n\n".join(entries) + "\n" for key, entries in topics.items()}
    header = '"""Generated from docs-source/jq/ by just docs."""\n\n# fmt: off\n'
    return header + f"TOPICS = {json.dumps(pages, indent=4, ensure_ascii=False)}\n"


def outputs(data: Catalogue) -> dict[Path, str]:
    return {
        ROOT / "src/mdrefit/jq/_field_types.py": _field_types(data),
        ROOT / "src/mdrefit/cli/_jq_help.py": _help(data),
    }
