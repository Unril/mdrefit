"""Generate public guides, references, skill pages and jq field types."""

import argparse
import asyncio
import sys
from pathlib import Path

# Isolated script execution (-I) omits the repository from the import path.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.docs import cli, jq, mcp, workflows
from scripts.docs.markdown import ROOT, SITE_DOCS, SKILL, SOURCES, render


def _destination(path: Path) -> Path:
    if path == SOURCES / "README.md":
        return ROOT / "README.md"
    if path.parent == SOURCES / "skill":
        return SKILL / "references" / path.name
    return SITE_DOCS / path.relative_to(SOURCES)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="Report stale files without writing."
    )
    check = parser.parse_args().check
    templates = {
        _destination(path): path.read_text(encoding="utf-8")
        for path in SOURCES.rglob("*.md")
    }
    data = jq.catalogue()
    fragments = jq.skill_sections(data)
    for prefix, sections in (
        ("cli", cli.sections(templates[SITE_DOCS / "reference/cli.md"])),
        ("mcp", asyncio.run(mcp.sections())),
        ("jq", jq.sections(data)),
        ("example", workflows.sections()),
    ):
        fragments.update({f"{prefix}.{name}": body for name, body in sections.items()})
    outputs = render(templates, fragments) | jq.outputs(data)
    stale: list[str] = []
    for path, content in outputs.items():
        if path.is_file() and path.read_text(encoding="utf-8") == content:
            continue
        if check:
            stale.append(path.relative_to(ROOT).as_posix())
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8", newline="\n")
    if stale:
        raise SystemExit(
            f"Generated files are missing or stale: {', '.join(stale)}. Run 'just docs'."
        )


if __name__ == "__main__":
    main()
