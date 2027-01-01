"""Check the published jq catalogue against the public reference."""

import re
from pathlib import Path

from mdrefit.jq import selection
from scripts.docs.jq import catalogue
from scripts.docs.markdown import SITE_DOCS
from tests.docs import section


def test_common_queries_follow_catalogue_groups_and_questions() -> None:
    page = (SITE_DOCS / "reference/query-fields.md").read_text(encoding="utf-8")
    queries = section(page, "## Common queries")
    headings: list[str] = []
    for query in catalogue()["queries"].values():
        if group := query.get("group"):
            headings.append(f"### {group}")
        headings.append(f"#### {query['question']}")
    assert re.findall(r"^#{3,4} .+$", queries, re.MULTILINE) == headings
    assert "No results." in section(queries, "#### How can I skip nodes without links?")


def test_catalogue_covers_public_jq_helpers() -> None:
    source = Path(selection.__file__).read_text(encoding="utf-8")
    signatures = re.findall(r"^def ([a-z]\w*(?:\([^)]*\))?):", source, re.MULTILINE)
    assert set(catalogue()["functions"]) == set(signatures)


def test_public_reference_shows_one_catalogue_example_per_field_and_helper() -> None:
    data = catalogue()
    examples = {
        f"{record['selector'].removesuffix('.')}.{key}": field["examples"]
        for record in data["types"].values()
        for key, field in record["fields"].items()
    }
    examples.update(
        {name: helper["examples"] for name, helper in data["functions"].items()}
    )
    page = (SITE_DOCS / "reference/query-fields.md").read_text(encoding="utf-8")
    assert sorted(re.findall(r"^#### `([^`]+)`$", page, re.MULTILINE)) == sorted(
        examples
    )
    for name, cases in examples.items():
        selector, result = next(iter(cases.items()))
        body = section(page, f"#### `{name}`")
        _, example = re.split(r"^Example(?: on `[^`]+`)?:", body, flags=re.MULTILINE)
        assert f"`{selector}`" in example or f"\n{selector}\n" in example, name
        value = result.removesuffix("\n").replace("\n␠\n", "\n\n")
        assert (
            f"→ `{value}`" in example or f'title="Result"\n{value}\n```' in example
        ), name
    assert "`.kind` → `section`" in section(page, "#### `.kind`")
    assert '```text title="Result"' in section(page, "#### `tree`")
    assert '```diff title="Result"' in section(page, "#### `.diff`")


def test_reference_links_types_kinds_and_related_selectors() -> None:
    page = (SITE_DOCS / "reference/query-fields.md").read_text(encoding="utf-8")
    assert "[node](#node-fields) array" in page
    assert "[node](#node-fields) stream" in page
    assert "[document](#kind-document)" in page
    assert "[`.changes[].old_path`](#changesold_path) for moves" in page
    assert "[`.content`](#content)" in section(page, "#### `.body`")
