"""Check generated files, replacement slots and Markdown fences."""

import subprocess
import sys
from pathlib import Path

import pytest

from scripts.docs.markdown import ROOT, block, render


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("<!-- {unknown} -->", "unknown"),
        ("<!-- {cli.query} -->\n" * 2, "repeated"),
        ("No slot", "Unplaced"),
        ("<!-- {cli.query -->", "malformed"),
    ],
)
def test_invalid_slots(source: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        render({Path("cli.md"): source}, {"cli.query": "Query help"})


def test_templates_mix_references_and_reuse_examples_across_pages() -> None:
    guide, readme = Path("guide.md"), Path("README.md")
    slot = "<!-- {example.move} -->"
    templates = {guide: f"<!-- {{cli.query}} -->\n\n{slot}", readme: slot}
    assert render(templates, {"cli.query": "Query", "example.move": "Move"}) == {
        guide: "Query\n\nMove",
        readme: "Move",
    }


def test_generated_docs_are_current() -> None:
    # Match CI's isolated imports so test clients cannot alter FastMCP settings.
    subprocess.run(
        [sys.executable, "-I", "scripts/docs/generate.py", "--check"],
        cwd=ROOT,
        check=True,
        timeout=180,
    )


def test_nested_markdown_fences_stay_inside_the_sample() -> None:
    sample = "````md\n```sh\nmdrefit query .\n```\n````\n"
    assert block(sample) == f"`````text\n{sample}`````"
