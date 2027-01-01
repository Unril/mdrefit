"""Check the generated CLI and MCP references."""

import re

from scripts.docs.markdown import SITE_DOCS
from tests.docs import section

_CLI_REFERENCE = SITE_DOCS / "reference/cli.md"


def test_cli_index_links_to_each_visible_command_in_page_order() -> None:
    from mdrefit.cli import app

    page = _CLI_REFERENCE.read_text(encoding="utf-8")
    names = re.findall(r"^## mdrefit (\w+)$", page, re.MULTILINE)
    assert names
    assert set(names) == {
        name for name in app if not name.startswith("-") and app[name].show
    }
    assert re.findall(r"\[`(\w+)`\]\(#mdrefit-\1\)", page) == names
    for flag in ("--workspace,", "--error-format ", "--color "):
        assert page.count(flag) == 1


def test_mcp_reference_distinguishes_required_nullable_and_bounded_inputs() -> None:
    page = _CLI_REFERENCE.with_name("mcp-tools.md").read_text(encoding="utf-8")
    assert "| Parameter | Type | Default | Description |" in page
    assert (
        "| [`limit`](/mdrefit/guides/querying-with-jq/#query-from-mcp) | `integer` (1 to 1000) | `100` |"
        in page
    )
    assert (
        "| `operations` | nonempty array of [`McpEditOperation`](#mcpeditoperation) | **Required** |"
        in page
    )
    assert "[`repair_links`]" in page
    assert "| `boolean` or `null` | `null` | Only for heading." in page
    assert page.count("### `ContentQuery`") == 1


def test_prepare_usage_shows_each_supported_input_form() -> None:
    reference = _CLI_REFERENCE.read_text(encoding="utf-8")
    usage = reference.splitlines()
    assert "mdrefit mdrefit " not in reference
    assert "mdrefit [GLOBAL OPTIONS] COMMAND [OPTIONS]" in usage
    assert "mdrefit query [ROOT] [OPTIONS]" in usage
    for form in (
        "STEP [+ STEP ...]",
        "--from-json FILE",
        "move SOURCE DESTINATION",
        "move SOURCES... --to DESTINATION",
        "copy --from-json FILE --to DESTINATION",
        "remove --from-lines FILE",
        "update TARGETS... --scope SCOPE",
    ):
        assert f"mdrefit prepare {form} [OPTIONS]" in usage
    assert "[ARGS" not in reference


def test_cli_reference_keeps_preview_options_on_prepare_and_step_flags_local() -> None:
    page = _CLI_REFERENCE.read_text(encoding="utf-8")
    prepare, _, steps = section(page, "## mdrefit prepare").partition("\n### ")
    assert (
        "- [`--result EXPR`](/mdrefit/reference/query-fields/#edit-fields)" in prepare
    )
    assert (
        "- [`--max-lines LINES`](/mdrefit/reference/query-fields/#trimmed)" in prepare
    )
    assert "`--result EXPR`" not in steps
    assert "`--max-lines LINES`" not in steps
    source = "[`--from-json FILE`](/mdrefit/guides/cli-workflows/#compose-shell-pipelines)"
    assert f"{source}: Read a nonempty JSON array" in prepare
    assert f"{source}: Read a JSON array or NDJSON" in steps
    flags = {
        "move": "--to",
        "copy": "--select",
        "insert": "--content",
        "update": "--scope",
    }
    for command, flag in flags.items():
        assert f"`{flag}" in section(page, f"### mdrefit prepare {command}")


def test_cli_reference_shows_relevant_step_options_and_defaults() -> None:
    page = _CLI_REFERENCE.read_text(encoding="utf-8")
    assert "_[default: human]_" in page
    for hidden in ("False", "()", '""'):
        assert f"[default: {hidden}]" not in page
    assert "_[choices: all, prose," in page
    assert "(default 40)" in page
