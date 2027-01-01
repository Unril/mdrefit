"""Fill named Markdown blocks and single-use skill placeholders."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCES = ROOT / "docs-source"
SITE_DOCS = ROOT / "docs/src/content/docs"
SKILL = ROOT / "src/mdrefit/skills/mdrefit"


def block(content: str, language: str = "text", *, title: str = "") -> str:
    """Keep embedded fences and whitespace-sensitive output intact."""
    longest = max(map(len, re.findall(r"`{3,}", content)), default=2)
    fence = "`" * (longest + 1)
    label = f' title="{title}"' if title else ""
    if language in {"diff", "json"} and content.count("\n") > 20:
        label += " expandable={12}"
    preserve = (
        language in {"json", "diff"}
        or content.startswith("\n")
        or content.endswith("\n\n")
    )
    prefix = "<!-- dprint-ignore -->\n" if preserve else ""
    return f"{prefix}{fence}{language}{label}\n{content.removesuffix('\n')}\n{fence}"


def render(templates: dict[Path, str], fragments: dict[str, str]) -> dict[Path, str]:
    """Substitute whole-line slots once, allowing examples on multiple pages."""
    unused = set(fragments)
    pages: dict[Path, str] = {}
    slot = re.compile(r"^<!-- \{([\w.-]+)\} -->$", re.MULTILINE)
    for path, template in templates.items():
        keys = slot.findall(template)
        if len(keys) != template.count("<!-- {"):
            raise ValueError(f"{path}: malformed slot")
        if len(keys) != len(set(keys)):
            raise ValueError(f"{path}: repeated slot")
        if unknown := set(keys) - fragments.keys():
            raise ValueError(f"{path}: unknown slots {sorted(unknown)}")
        pages[path] = slot.sub(lambda match: fragments[match[1]], template)
        unused.difference_update(keys)
    if unused:
        raise ValueError(f"Unplaced fragments: {', '.join(sorted(unused))}")
    return pages
