"""Generate public guides, references and the packaged jq field types."""

import argparse
import asyncio
import json
import re
import shlex
from pathlib import Path
from typing import NotRequired, TypedDict, cast

from fastmcp import Client
from ruamel.yaml import YAML

from mdrefit.cli import app
from mdrefit.mcp import create_server

ROOT = Path(__file__).resolve().parents[1]
DEV_CLI_DOC_PATH = ROOT / "dev-docs" / "cli-reference.md"
SKILL_REFS = ROOT / "src/mdrefit/skills/mdrefit/references"
SITE_DOCS = ROOT / "docs/src/content/docs"
REF_DIR = SITE_DOCS / "reference"
CLI_DOC_PATH = REF_DIR / "cli.md"
QUERY_DOC_PATH = REF_DIR / "query-fields.md"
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
    markdown = markdown.replace(
        "mdrefit query [OPTIONS] [ARGS]", "mdrefit query [ROOT] [OPTIONS]"
    )
    for operation in ("remove", "update"):
        command = f"mdrefit prepare {operation}"
        options = "--scope CHOICE [OPTIONS]" if operation == "update" else "[OPTIONS]"
        markdown = markdown.replace(
            f"{command} {options} [ARGS...]",
            f"{command} TARGETS... {options}\n"
            f"{command} --from-json FILE {options}\n"
            f"{command} --from-lines FILE {options}",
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
    normalized = normalized.replace(
        "mdrefit COMMAND [OPTIONS]", "mdrefit [GLOBAL OPTIONS] COMMAND [OPTIONS]", 1
    )
    # Each command group already links to its members with a summary.
    normalized = re.sub(
        r"## Table of Contents\n.*?(?=\*\*Parameters\*\*:)",
        "## Global options and commands\n\n",
        normalized,
        flags=re.DOTALL,
    )
    return _strip_repeated_global_options(_share_prepare_options(normalized))


def render_dev_cli_markdown(markdown: str) -> str:
    """Render dev-docs/cli-reference.md from the Cyclopts app."""
    text = (
        "<!-- Generated from src/mdrefit/cli/commands.py by just docs. -->\n\n"
        + markdown.replace(
            "## Global options and commands\n\n",
            "## Global options and commands\n\n"
            "Global options apply to every command. See the [CLI and MCP design](./cli-mcp-design.md) "
            "for ordered steps, object queries and edit history.\n\n",
        )
    )
    return (
        text + "\nSee [output streams](../README.md#cli-results) and "
        "[exit codes](../docs/src/content/docs/reference/cli.md#exit-codes).\n"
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

_MCP_TOOL_ORDER = ("query", "prepare_edit", "apply_edit", "undo_edit")

_CLI_EXIT_CODES_MD = """## Exit codes

| Exit | Meaning |
| -: | - |
| `0` | Success, including a no-op or a verified `apply` retry |
| `1` | File, symlink or storage failure, including `WRITE_FAILED` and `EDIT_INCOMPLETE` |
| `2` | Invalid input, such as a bad flag, JSON value, glob, path or workspace root |
| `3` | Conflict (including an ambiguous edit ID, `FILE_CHANGED` or `UNDO_FILE_CHANGED`), `EDIT_EXPIRED`, `WORKSPACE_BUSY` or no results with `-e` |
| `4` | `--fail-if-any` found at least one result |
| `5` | The link audit skipped paths |
| `130` | Interrupted by Ctrl+C (`SIGINT`) |

For a completed query, a match with `--fail-if-any` takes precedence over skipped paths. Skipped paths take precedence over an empty result with `-e`.
"""

_MCP_RETURN_SHAPES_MD = """## Results and errors

Tools return JSON objects. Invalid input, conflicts and storage failures produce structured errors.

| Tool | Successful result |
| - | - |
| `query` | A page of results. An edit ID, with or without a path suffix, adds `edit_id`, `mode` and `warnings`. |
| `prepare_edit` | A preview page with `edit_id`, `mode: "preview"`, `warnings`, whole-edit `stats`, `diff_stats` and `replacements`. If all steps skip or their effects cancel, only `status: "noop"` and `warnings` are returned. |
| `apply_edit` | `edit_id`, `status` (`"applied"` or `"verified"`), `stats`, `replacements` and `warnings` |
| `undo_edit` | `edit_id`, `status` (`"undone"` or `"noop"`), `stats`, `replacements` and `warnings` |

**Pages.** Read `items` in order. When `truncated` is true, continue with `query` and `skip=next_skip`. Keep the selection and use the full edit ID for a saved edit. On the last page `next_skip` is null.

**Audit coverage.** `meta` is null for preparation and for queries that never read `.audit`. Otherwise it combines the audited scopes into `scanned`, `excluded`, `skipped` and `total`. Lists longer than five examples include a separate `excluded_count` or `skipped_count`. See [query fields](/mdrefit/reference/query-fields/).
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


def _share_prepare_options(body: str) -> str:
    """Group identical step help, retaining each command's own usage and exceptions."""
    prefix, steps_start, rest = body.partition("\n### mdrefit prepare ")
    if not steps_start:
        raise ValueError("Cyclopts did not emit prepare steps")
    steps, end, tail = rest.partition("\n## ")
    parent = set(prefix.rpartition("\n## mdrefit prepare\n")[2].splitlines())
    by_option: dict[str, list[str]] = {}
    for step in steps.split(steps_start):
        command, *lines = step.splitlines()
        for line in lines:
            if line.startswith("- `--") and line not in parent:
                by_option.setdefault(line, []).append(command)

    table = [
        "### Shared step options",
        "",
        "The position of `--from-json` determines the input. "
        "`prepare --from-json FILE` reads an array of operations. "
        "`prepare move --from-json FILE --to DESTINATION` reads paths for one step.",
        "",
        "| Option | Applies to | Meaning |",
        "| - | - | - |",
    ]
    shared = {line for line in parent if line.startswith("- `--")}
    for line, commands in by_option.items():
        if len(commands) > 1:
            shared.add(line)
            flag, help_text = line.removeprefix("- ").split(": ", 1)
            table.append(
                f"| {flag} | {', '.join(commands)} | {_escape_md_cell(help_text)} |"
            )
    local = "\n".join(line for line in steps.split("\n") if line not in shared)
    return (
        prefix.rstrip()
        + "\n\n"
        + "\n".join(table)
        + "\n"
        + steps_start
        + local
        + end
        + tail
    )


def render_cli_markdown(markdown: str) -> str:
    """Render the Starlight CLI reference page from the Cyclopts app."""
    body = (
        markdown.partition("\n")[2]
        .lstrip()
        .replace(
            "## Global options and commands\n\n",
            "## Global options and commands\n\n"
            "Put global options before the command, as in `mdrefit -W ./project query docs`. "
            "See [virtual paths](/mdrefit/concepts/virtual-paths/) for selecting a section.\n\n",
        )
    )
    for command, url in _CLI_EXAMPLES.items():
        heading = f"## mdrefit {command}\n\n"
        links = f"[Guide to `{command}`]({url})"
        if command.startswith("prepare "):
            links += " · [Shared options](#shared-step-options)"
        elif command != "mcp":
            links += " · [Output formats](/mdrefit/reference/output-formats/)"
        extra = ""
        if command == "prepare":
            extra = (
                "\n\n`prepare --from-json FILE` accepts operations as in "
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


class OutputCatalogue(TypedDict):
    defaults: dict[str, str]
    commands: dict[str, list[str]]
    formats: dict[str, str]
    results: dict[str, list[str]]
    sections: dict[str, str]


def render_output_formats() -> str:
    """Render the CLI output reference from the developer catalogue."""
    data: OutputCatalogue = YAML(typ="safe", pure=True).load(
        ROOT / "dev-docs/output-formats.yaml"
    )
    terminal = data["defaults"]["terminal"]
    redirected = data["defaults"]["redirected"]
    lines = [
        "---",
        "title: Output Formats",
        "description: Choose a CLI output format for the terminal, shell pipelines and file exports.",
        "editUrl: false",
        "---",
        "",
        "<!-- Generated by scripts/generate_docs.py from dev-docs/output-formats.yaml. -->",
        "",
        f"mdrefit uses `{terminal}` when stdout goes to a terminal and `{redirected}` when you pipe or redirect it. "
        "Use `-F` or `--format` to override the default. Piping input alone leaves the default unchanged.",
        "",
        "## Supported formats",
        "",
        "| Command | Accepted formats |",
        "| - | - |",
    ]
    for command, names in data["commands"].items():
        link = f"[`{command}`](/mdrefit/reference/cli/#mdrefit-{command})"
        formats = ", ".join(f"`{name}`" for name in names)
        lines.append(f"| {link} | {formats} |")
    lines.extend(["", "| Format | Output |", "| - | - |"])
    for name, description in data["formats"].items():
        lines.append(f"| `{name}` | {description} |")
    lines.extend(
        [
            "",
            "## Default results",
            "",
            f"| Request | `{terminal}` | `{redirected}` |",
            "| - | - | - |",
        ]
    )
    for request, (text, stream) in data["results"].items():
        lines.append(f"| {request} | {text} | {stream} |")
    for title, body in data["sections"].items():
        lines.extend(["", f"## {title}", "", body.rstrip()])
    return "\n".join(lines) + "\n"


class Description(TypedDict):
    description: str
    detail: NotRequired[str]


class Field(Description):
    skill_notes: NotRequired[str]
    type: str
    kinds: NotRequired[list[str]]
    examples: dict[str, object]


class RecordType(Description):
    fields: dict[str, Field]
    sample: NotRequired[str]
    notes: NotRequired[str]
    skill_notes: NotRequired[str]


class Helper(Description):
    reference: NotRequired[str]
    input: str
    output: str
    example_root: NotRequired[str]
    examples: dict[str, object]


class CommonQuery(TypedDict):
    reference: NotRequired[str]
    select: str
    expected: list[object]


class Catalogue(TypedDict):
    queries: dict[str, CommonQuery]
    types: dict[str, RecordType]
    functions: dict[str, Helper]


def _field_types(data: Catalogue) -> str:
    """Keep record descriptions available without shipping or parsing the YAML catalogue."""
    lines = ['"""Generated from dev-docs/jq.yaml by just docs."""']
    for name, record in data["types"].items():
        lines.extend(["", f"{name.upper()} = {{"])
        for key, field in sorted(record["fields"].items()):
            lines.append(f"    {json.dumps(key)}: {json.dumps(field['type'])},")
        lines.append("}")
    return "\n".join(lines) + "\n"


def _examples(examples: dict[str, object], *, root: str, helper: bool = False) -> str:
    """Keep scalar lookups inline and show multiline results as copyable text."""
    lines: list[str] = []
    for expr, value in examples.items():
        if isinstance(value, str) and "\n" in value:
            diff = expr in {".diff", ".trimmed"}
            command = f"mdrefit query {root} -s {shlex.quote(expr)} -F raw"
            language = "diff" if diff else "text"
            if lines and lines[-1]:
                lines.append("")
            lines.extend([f"`{command}`", ""])
            if diff or value.startswith("\n") or value.endswith("\n\n"):
                lines.append("<!-- dprint-ignore -->")
            lines.extend([f"```{language}\n{value.removesuffix('\n')}\n```", ""])
        else:
            source = f"On `{root}`, " if helper else ""
            lines.append(
                f"- {source}`{expr}` → `{json.dumps(value, ensure_ascii=False)}`"
            )
    return "\n".join(lines).strip()


def _site_description(entry: Description) -> str:
    if detail := entry.get("detail"):
        return f"{entry['description']} {detail}"
    return entry["description"]


def _record_reference(name: str, record: RecordType) -> str:
    prefix = {
        "audit": ".audit",
        "link": ".resolved_links[]",
        "stats": ".stats",
        "change": ".changes[]",
    }.get(name, "")
    root = "EDIT_ID" if name in {"edit", "stats", "change"} else "guide.md"
    lines = [_site_description(record)]
    for key, field in record["fields"].items():
        title = f"`{prefix}.{key}`"
        detail = f"`{field['type']}`"
        if name == "node":
            detail += " · " + ", ".join(field.get("kinds", ["all nodes"]))
        lines.extend(["", f"### {title}", "", detail, "", _site_description(field)])
        lines.extend(["", _examples(field["examples"], root=root)])
    if notes := record.get("notes"):
        lines.extend(["", notes])
    return "\n".join(lines)


def _common_queries(data: Catalogue, reference: str | None = None) -> str:
    examples = "\n".join(
        f"- {question} `{query['select']}`"
        for question, query in data["queries"].items()
        if reference is None or query.get("reference", "jq") == reference
    )
    if reference in {"frontmatter", "links"}:
        return examples
    return (
        "Filter the stream with `select(...)` before collecting it. "
        "`unique` and `group_by(...)` take arrays. Wrap the stream in `[...]` first, "
        "then use `[]` to emit individual results.\n\n"
        f"{examples}"
    )


_RECORD_SUMMARIES = (
    "Use `keys` for field names or `describe` for types. "
    "Returning a whole node (`.`, `traverse`, `.children[]`) gives `path` and `kind`. "
    "A whole edit gives `edit_id`, `status`, `mode` and `warnings`. "
    "A change gives `path`, `action` and, for moves, `old_path`. "
    "Project other values explicitly, for example `traverse | sections | {path, title}`. Missing keys read as `null`."
)


def _jq_sections(data: Catalogue) -> dict[str, str]:
    """Build the public lookup page with runnable examples and their results."""
    sample = data["types"]["node"].get("sample", "").rstrip()
    sections = {
        "queries": _common_queries(data),
        "example": (
            f"{_RECORD_SUMMARIES}\n\n"
            "Each example shows one jq result for this input. On other files, `.links[]` can emit many results. "
            "Use `[.links[].target]` to collect them in one array. Start with only `guide.md` "
            "(UTF-8, LF, final newline) in the workspace.\n\n"
            f"```text\n{sample}\n```\n\n"
            "Run `mdrefit query ROOT -s 'EXPR' -F ndjson`. Choose the root separately from the expression.\n\n"
            "- For nodes, links and audits, use `guide.md`.\n"
            "- For helpers, use the path shown with the example. For instance, `mdrefit query . -s 'traverse_fs | files | .name' -F ndjson` starts at the workspace root.\n"
            "- For edits, file counts and changes, run `mdrefit prepare move guide.md manual.md` and use the returned ID. Leave the move unapplied."
        ),
    }
    for name, record in data["types"].items():
        sections[name] = _record_reference(name, record)
    helpers: list[str] = []
    for signature, helper in data["functions"].items():
        helpers.append(
            f"### `{signature}`\n\n({helper['input']} → {helper['output']}). {_site_description(helper)}\n"
        )
        root = helper.get("example_root", "guide.md")
        helpers.append(_examples(helper["examples"], root=root, helper=True))
        helpers.append("")
    sections["functions"] = "\n".join(helpers).rstrip()
    return sections


def _fill_sections(path: Path, label: str, sections: dict[str, str]) -> str:
    """Replace each generated section once, preserving the surrounding Markdown."""
    page = path.read_text(encoding="utf-8")
    pending = sections.copy()

    def replace(match: re.Match[str]) -> str:
        name = match[1]
        if name not in pending:
            raise ValueError(f"{path}: unknown or repeated {label} block {name}")
        return f"<!-- {label}:{name} -->\n\n{pending.pop(name)}\n\n<!-- /{label} -->"

    pattern = rf"<!-- {label}:([\w-]+) -->.*?<!-- /{label} -->"
    rendered, count = re.subn(pattern, replace, page, flags=re.DOTALL)
    if pending:
        raise ValueError(f"Missing {label} blocks in {path}: {', '.join(pending)}")
    if count != page.count(f"<!-- {label}:") or count != page.count(f"<!-- /{label}"):
        raise ValueError(f"{path}: unmatched {label} markers")
    return rendered


class WorkflowStep(TypedDict):
    command: str
    note: str
    effect: NotRequired[str]
    only: NotRequired[list[str]]
    stdin: NotRequired[str]
    excerpt: NotRequired[list[str]]
    stdout: str
    stderr: NotRequired[str]
    exit_code: NotRequired[int]
    after: NotRequired[str]


class Workflow(TypedDict):
    workspace: NotRequired[str]
    tags: list[str]
    before: NotRequired[str]
    steps: list[WorkflowStep]


class ExampleWorkspace(TypedDict):
    files: dict[str, str]


class WorkflowCatalogue(TypedDict):
    workspaces: dict[str, ExampleWorkspace]
    states: dict[str, str]
    examples: dict[str, Workflow]


def _printf(text: str) -> str:
    """Quote literal Markdown for a POSIX shell without interpreting its contents."""
    if not text.endswith("\n"):
        raise ValueError("Sample input must end with a newline")
    return "printf '%s\\n' " + shlex.join(text.split("\n")[:-1])


def _demo_setup(files: dict[str, str]) -> str:
    """Create the tutorial files once per shell from the replay fixture."""
    shell = ["mkdir mdrefit-demo && cd mdrefit-demo"]
    powershell = [
        "New-Item -ItemType Directory -Path mdrefit-demo",
        "Set-Location -LiteralPath mdrefit-demo",
    ]
    for path, text in files.items():
        shell.append(f"{_printf(text)} > {shlex.quote(path)}")
        values = ", ".join(
            "'" + line.replace("'", "''") + "'" for line in text.split("\n")
        )
        powershell.append(
            f"""Set-Content -LiteralPath '{path.replace("'", "''")}' -Encoding utf8NoBOM -NoNewline -Value ({values} -join "`n")"""
        )
    return "\n".join(
        [
            ':::code-tabs{sync="shell"}',
            "",
            '```sh label="POSIX shell or Git Bash"',
            " && \\\n  ".join(shell),
            "```",
            "",
            '```powershell label="PowerShell 7+"',
            " &&\n  ".join(powershell),
            "```",
            "",
            ":::",
        ]
    )


def _query_transcript(step: WorkflowStep) -> str:
    """Pair a home-page query with its result. The shell prompt marks what to copy."""
    output = step["stdout"] + step.get("stderr", "")
    fence = "````" if "```" in output else "```"
    return f"**{step['note']}**\n\n{fence}sh\n$ {step['command']}\n{output.removesuffix('\n')}\n{fence}"


def _guide_step(step: WorkflowStep, edit_id: str) -> str:
    """Keep commands copyable separately from the exact output of each stream."""
    command = step["command"]
    if "stdin" in step:
        command = f"{_printf(step['stdin'])} | {command}"
    placeholder = ' placeholder="EDIT_ID"' if "EDIT_ID" in command else ""
    blocks = [step["note"], f"```sh{placeholder}\n{command}\n```"]
    output = step["stdout"]
    title = "stdout"
    language = "text"
    if output.startswith(("diff --git ", "--- ")):
        language = "diff"
    elif command.endswith("-F json"):
        language = "json"
    if excerpt := step.get("excerpt"):
        if missing := [key for key in excerpt if key not in output]:
            raise ValueError(f"{command}: missing excerpt text {missing}")
        output = "\n".join(
            line for line in output.splitlines() if any(key in line for key in excerpt)
        )
        title = "stdout (selected lines)"
    if output:
        fence = "````" if "```" in output else "```"
        # Preserve JSON spacing, blank diff context and leading blank body lines.
        preserve = language != "text" or output.startswith("\n")
        prefix = "<!-- dprint-ignore -->\n" if preserve else ""
        blocks.append(
            f'{prefix}{fence}{language} title="{title}"\n{output.removesuffix("\n")}\n{fence}'
        )
    if stderr := step.get("stderr"):
        blocks.append(f'```text title="stderr"\n{stderr.removesuffix("\n")}\n```')
    if code := step.get("exit_code"):
        blocks.append(f"Expected exit code **{code}**.")
    if effect := step.get("effect"):
        blocks.append(f"**After** — {effect}" if "after" in step else effect)
    return "\n\n".join(blocks).replace("EDIT_ID", edit_id)


def _workflow_guides() -> dict[Path, str]:
    """Route each example to its tagged guide sections in catalogue order."""
    catalogue: WorkflowCatalogue = YAML(typ="safe", pure=True).load(
        ROOT / "dev-docs/examples.yaml"
    )
    paths = {
        "start": SITE_DOCS / "guides/getting-started.md",
        "paths": SITE_DOCS / "concepts/virtual-paths.md",
        "readme": ROOT / "README.md",
        "home": SITE_DOCS / "index.md",
        "cli": SITE_DOCS / "guides/cli-workflows.md",
        "query": SITE_DOCS / "guides/querying-with-jq.md",
        "advanced": SITE_DOCS / "guides/advanced-workflows.md",
    }
    groups: dict[str, dict[str, list[str]]] = {name: {} for name in paths}
    groups["start"]["setup"] = [_demo_setup(catalogue["workspaces"]["demo"]["files"])]
    states = catalogue["states"]
    for name, example in catalogue["examples"].items():
        tags = example["tags"]
        if not example["steps"] or not tags or len(set(tags)) != len(tags):
            raise ValueError(f"{name}: expected steps and distinct destination tags")
        # Starlight shares a placeholder's value across every block on a page.
        edit_id = name.upper().replace("-", "_") + "_ID"
        for tag in tags:
            guide, section = tag.split("/")
            steps = [
                step
                for step in example["steps"]
                if "only" not in step or guide in step["only"]
            ]
            blocks = groups[guide].setdefault(section, [])
            if tag == "home/queries":
                blocks.extend(_query_transcript(step) for step in steps)
            else:
                if section != "queries" and "before" in example:
                    before = f"**Before** — {states[example['before']]}"
                    if before not in blocks:
                        blocks.append(before)
                blocks.extend(_guide_step(step, edit_id) for step in steps)

    guides: dict[Path, str] = {}
    for guide, path in paths.items():
        sections = {key: "\n\n".join(items) for key, items in groups[guide].items()}
        guides[path] = _fill_sections(path, "examples", sections)
    return guides


def _skill_fields(key: str, record: RecordType) -> str:
    """Group keys by where they apply, independent of how they are loaded."""
    default = "All nodes" if key == "node" else key.title()
    groups: dict[str, list[str]] = {}
    for name, field in record["fields"].items():
        kinds = ", ".join(sorted(field.get("kinds", [])))
        groups.setdefault(kinds or default, []).append(f"`.{name}`")
    return "\n".join(
        f"- **{label}** {' '.join(fields)}" for label, fields in groups.items()
    )


def _skill_helpers(data: Catalogue, reference: str) -> str:
    return "\n".join(
        f"- `{signature}` {helper['description']}"
        for signature, helper in data["functions"].items()
        if helper.get("reference", "jq") == reference
    )


def skill_references(data: Catalogue) -> dict[Path, str]:
    """Keep task-specific lookups beside the workflows that use them."""
    records = data["types"]
    jq = [
        "# mdrefit jq reference",
        "Use `mdrefit query ROOT -s 'EXPR'` or MCP `query(root=..., select=...)`. "
        "A path selects one node. A bare edit ID selects one review. `ID/path` reads the result, "
        "`ID/.` its workspace. `-1` selects the latest edit. `./abc` forces a live path.",
        _RECORD_SUMMARIES,
        "Emit records separately for paging. "
        "`[EXPR]` collects the stream into one item.",
        "## Common queries",
        "Start at the workspace or a directory. Project only the fields you need.",
        _common_queries(data, "jq"),
        "## Helpers",
        _skill_helpers(data, "jq"),
        "## Nodes",
    ]
    links = [
        "Pass the selector to MCP `query(root=..., select=...)` or `mdrefit query ROOT -s 'EXPR'`. "
        "`traverse | .resolved_links[]?` emits one record per link, including images and definitions, "
        "from the entire input directory, document or section.",
        _common_queries(data, "links"),
        _skill_helpers(data, "links"),
        records["link"]["description"],
    ]
    for key, record in records.items():
        blocks = links if key in {"link", "audit"} else jq
        if key == "edit":
            blocks.append("## Edit reviews")
        blocks.extend(
            (
                _skill_fields(key, record),
                record.get("skill_notes", record["description"]),
            )
        )
    field = records["node"]["fields"]["frontmatter"]
    frontmatter = [
        "# Query frontmatter",
        _common_queries(data, "frontmatter"),
        _skill_helpers(data, "frontmatter"),
        field.get("skill_notes", field["description"]),
    ]
    generation = [_skill_helpers(data, "generation")]
    for name, blocks in (("links", links), ("generation", generation)):
        source = ROOT / f"dev-docs/skill-{name}.md"
        title, _, workflow = source.read_text(encoding="utf-8").partition("\n")
        blocks.insert(0, title)
        blocks.append(workflow.strip())
    return {
        SKILL_REFS / f"{name}.md": "\n\n".join(parts) + "\n"
        for name, parts in (
            ("mdrefit-jq", jq),
            ("frontmatter", frontmatter),
            ("links", links),
            ("generation", generation),
        )
    }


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
        "Each tool accepts an optional [workspace override](/mdrefit/guides/mcp-setup/#workspace-resolution-order) for that call.",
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
                    "A bare ID such as `2e50d8e9` previews apply for a pending or undone edit (`preview`) "
                    "and undo for a committed edit (`undo_preview`). "
                    "Use `2e50d8e9/.` for the workspace or `2e50d8e9/docs/install.md` for a file. "
                    "These paths read the proposed or already applied result (`preview`).",
                    "",
                    "See [query fields and jq helpers](/mdrefit/reference/query-fields/) for `select` expressions. "
                    "Use `skip` and `limit` to [page through results](/mdrefit/guides/querying-with-jq/#query-from-mcp).",
                    "",
                ]
            )
        elif tool["name"] == "prepare_edit":
            lines.extend(
                [
                    "For example, rename a file to a vacant path and return file counts. "
                    "Use the returned `edit_id` as the `query` root to inspect the diff before applying.",
                    "",
                    "```json",
                    '{ "operations": [{ "op": "move", "paths": ["docs/setup.md"], "destination": "docs/install.md" }], "select": ".stats" }',
                    "```",
                    "",
                ]
            )
    defs = _collect_schema_defs(sorted_tools)
    if defs:
        lines.extend(
            [
                "## Schema definitions",
                "",
                "mdrefit processes each `paths` array in order on the same draft.",
                "",
            ]
        )
        for def_name, defn in defs.items():
            lines.extend(_render_def_section(def_name, defn))
    lines.append(_MCP_RETURN_SHAPES_MD.rstrip())
    return "\n".join(lines).rstrip() + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Fail if generated docs or jq field types are missing or stale.",
    )
    args = parser.parse_args()

    tools = asyncio.run(_get_mcp_tools())
    cli = _cli_markdown()
    jq: Catalogue = YAML(typ="safe", pure=True).load(ROOT / "dev-docs/jq.yaml")
    outputs = {
        ROOT / "src/mdrefit/jq/_field_types.py": _field_types(jq),
        DEV_CLI_DOC_PATH: render_dev_cli_markdown(cli),
        **skill_references(jq),
        QUERY_DOC_PATH: _fill_sections(QUERY_DOC_PATH, "jq", _jq_sections(jq)),
        CLI_DOC_PATH: render_cli_markdown(cli),
        REF_DIR / "output-formats.md": render_output_formats(),
        MCP_DOC_PATH: render_mcp_markdown(tools),
        **_workflow_guides(),
    }
    if args.check:
        stale = [
            path.relative_to(ROOT).as_posix()
            for path, expected in outputs.items()
            if not path.is_file() or path.read_text(encoding="utf-8") != expected
        ]
        if stale:
            raise SystemExit(
                f"Generated files are missing or stale: {', '.join(stale)}. Run 'just docs'."
            )
        return

    for path, content in outputs.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
