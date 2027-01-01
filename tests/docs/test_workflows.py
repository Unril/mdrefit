"""Check workflow placement and published Markdown."""

from scripts.docs.markdown import SITE_DOCS
from tests.docs import section


def test_workflow_guides_render_streams_and_notes() -> None:
    guides = SITE_DOCS / "guides"
    query = (guides / "querying-with-jq.md").read_text(encoding="utf-8")
    assert '```json title="stdout"' in query
    advanced = (guides / "advanced-workflows.md").read_text(encoding="utf-8")
    assert advanced.index("Prepared a1b2c3d4") < advanced.index(
        "The preview covers one move"
    )
    assert '```text title="stderr"' in advanced
    assert "Expected exit code **4**." in advanced


def test_move_review_uses_one_id_and_labels_excerpted_output() -> None:
    page = (SITE_DOCS / "guides/cli-workflows.md").read_text(encoding="utf-8")
    move = section(
        page, "## Inspect previews, recent edits, and export patches"
    ).partition("\n### ")[0]
    assert 'diff title="stdout (selected lines)"' in move
    assert 'diff title="stdout" expandable={12}' in move
    assert "Prepared a1b2c3d4" in move
    assert "mdrefit apply -1" in move
    assert "mdrefit undo -1" in move
    assert "EDIT_ID" not in move


def test_generated_input_examples_preserve_markdown_as_literal_text() -> None:
    cli = (SITE_DOCS / "guides/cli-workflows.md").read_text(encoding="utf-8")
    assert (
        r"printf '%s\n' 'Run `uv sync` to install dependencies.' | mdrefit prepare update"
        in cli
    )
