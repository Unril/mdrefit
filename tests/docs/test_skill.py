"""Check skill routing and coverage independently of the tutorial workspace."""

import re

from scripts.docs.jq import catalogue
from scripts.docs.markdown import SKILL, SOURCES


def test_skill_needs_no_tutorial_workspace() -> None:
    for path in SKILL.rglob("*.md"):
        page = path.read_text(encoding="utf-8")
        assert "Atlas" not in page
        assert "<!-- {" not in page
    entry = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    assert "traverse | sections | .path" in entry
    assert ".audit.broken[]" in entry
    assert "prepare_edit" in entry
    routes = set(re.findall(r"\]\(references/([^#)]+)", entry))
    assert routes == {path.name for path in (SKILL / "references").glob("*.md")}


def test_skill_jq_covers_the_catalogue_without_sample_output() -> None:
    pages = {
        path.stem: (SKILL / "references" / path.name).read_text(encoding="utf-8")
        for path in (SOURCES / "skill").glob("*.md")
    }
    page = "\n".join(pages.values())
    data = catalogue()
    assert "guide.md" not in pages["mdrefit-jq"]
    assert "```diff" not in page
    assert not re.search(r"\b(eager|lazy)\b|[EL] ·", page, re.IGNORECASE)
    for signature, helper in data["functions"].items():
        assert f"`{signature}`" in pages[helper.get("reference", "mdrefit-jq")]
    for query in data["queries"].values():
        if reference := query.get("reference"):
            assert query["select"] in pages[reference]
    for name, record in data["types"].items():
        reference = "links" if name in {"link", "audit"} else "mdrefit-jq"
        label = "All nodes" if name == "node" else name.replace("_", " ").title()
        fields = {f".{key}" for key in record["fields"]}
        assert any(
            label in paragraph and set(re.findall(r"`(\.\w+)`", paragraph)) == fields
            for paragraph in pages[reference].split("\n\n")
        ), name
