"""Place Cyclopts help in the public CLI reference."""

import re

from cyclopts.docs import generate_markdown_docs

from mdrefit.cli import app

_OPTION_LINKS = {
    "--select": "/mdrefit/reference/query-fields/",
    "--result": "/mdrefit/reference/query-fields/#edit-fields",
    "--format": "/mdrefit/reference/output-formats/#choose-a-format",
    "--limit": "/mdrefit/reference/output-formats/#limit-reviews-and-history",
    "--max-lines": "/mdrefit/reference/query-fields/#trimmed",
    "--before": "/mdrefit/guides/cli-workflows/#reorder-sections",
    "--scope": "/mdrefit/guides/cli-workflows/#scoped-updates-and-contextual-edits",
    "--from-json": "/mdrefit/guides/cli-workflows/#compose-shell-pipelines",
    "--root": "/mdrefit/reference/query-fields/#choose-the-root",
    "--edit-id": "/mdrefit/concepts/safety-and-transactions/#choose-the-right-edit",
}


def _link_option(match: re.Match[str]) -> str:
    label = match[1]
    flag = match[2]
    if target := _OPTION_LINKS.get(flag):
        return f"- [{label}]({target}):"
    return match[0]


def _command(command: str, body: str) -> str:
    """Keep global and preview groups at their parent commands."""
    invocation = f"mdrefit {command}"
    # Cyclopts 5.11 prefixes the first custom usage line with the command chain.
    body = body.replace(f"{invocation} {command} ", f"{invocation} ", 1)
    parts: list[str] = []
    for panel in re.split(r"\n\n(?=\*\*)", body):
        if panel.startswith(("**Global options**:", "**Commands**:")):
            continue
        if panel.startswith("**Preview**:") and command != "prepare":
            continue
        parts.append(panel)
    body = "\n\n".join(parts).replace(
        "**Parameters**:\n\n- `--", "**Options**:\n\n- `--"
    )
    return re.sub(r"(?m)^- (`(?:[A-Z-]+, )?(--[\w-]+)[^`]*`):", _link_option, body)


def sections(page: str) -> dict[str, str]:
    """Render recursively so Cyclopts inherits names and default visibility."""
    markdown = generate_markdown_docs(app, generate_toc=False)
    markdown = re.sub(r"(?m)^\* ", "- ", markdown)
    markdown = re.sub(r"\*(\[(?:choices|default): [^\n\]]+\])\*", r"_\1_", markdown)
    root, *commands = re.split(r"(?m)^#{2,3} mdrefit (.+)\n", markdown)
    usage, _, options = root.removeprefix("# mdrefit\n\n").partition(
        "**Global options**:"
    )
    blocks = {"usage": usage.strip(), "global": options.partition("\n\n**")[0].strip()}
    for command, body in zip(commands[::2], commands[1::2], strict=True):
        blocks[command.replace(" ", "-")] = _command(command, body.strip())

    rows = ["| Command | Purpose |", "| - | - |"]
    for name in re.findall(r"^## mdrefit (\S+)$", page, re.MULTILINE):
        if name in app:
            summary = app[name].help.partition("\n")[0]
            rows.append(f"| [`{name}`](#mdrefit-{name}) | {summary} |")
    blocks["index"] = "\n".join(rows)
    return blocks
