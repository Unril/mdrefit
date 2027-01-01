"""Check grading without invoking Codex."""

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from tests.evals import SKILL
from tests.evals.cases import Environment
from tests.evals.checks import (
    Evaluate,
    check_draft_audit,
    check_generated_edit,
    check_mcp_read,
    check_rename_report,
    check_resource_fragments,
    check_selector,
    check_undo,
    check_usage,
)
from tests.evals.codex.runner import codex_prompt, server_args
from tests.evals.trace import summarize


def test_discovery_changes_only_the_skill_hint(atlas: Path) -> None:
    task = "Find owners."
    automatic = codex_prompt(task, "automatic")
    assert "skill" not in automatic.lower()
    assert automatic.endswith(task)
    assert (
        codex_prompt(task, "local")
        == f"Use the mdrefit skill at {SKILL} and its references as needed. "
        + automatic
    )
    assert (
        codex_prompt(task, "resource")
        == "Read skill://mdrefit/SKILL.md via MCP and use its references as needed. "
        + automatic
    )
    assert server_args(atlas, skill=True) == [*server_args(atlas), "--skill"]
    assert "--skill" not in server_args(atlas)


def test_fragment_does_not_hide_an_existing_asset(atlas: Path) -> None:
    with pytest.raises(AssertionError, match="fragment-probe"):
        check_resource_fragments(
            atlas, 'traverse | .resolved_links[]? | select(.status=="ok") | .resolved'
        )
    check_resource_fragments(
        atlas,
        'traverse | .resolved_links[]? | select(.status=="ok" or .status=="broken_fragment") | .resolved | select(endswith(".md") | not)',
    )


def test_selector_timeout_identifies_the_root(atlas: Path) -> None:
    with (
        patch(
            "tests.evals.checks.subprocess.run",
            side_effect=subprocess.TimeoutExpired("mdrefit", 10),
        ),
        pytest.raises(AssertionError, match=r"timed out on docs/setup.md"),
    ):
        check_selector(atlas, ".", {"docs/setup.md": ()})


def test_selector_must_work_on_each_root(atlas: Path) -> None:
    expected: dict[str, tuple[str, ...]] = {
        "docs/setup.md": ("Setup",),
        "docs/guide.md": ("Guide",),
    }
    check_selector(
        atlas, "traverse | sections | select(.level == 1) | .title", expected
    )
    with pytest.raises(AssertionError, match=r"docs/guide\.md"):
        check_selector(atlas, '"Setup"', expected)


def mcp_event(tool: str, arguments: dict[str, object], **result: object) -> str:
    return json.dumps(
        {
            "type": "item.completed",
            "item": {
                "type": "mcp_tool_call",
                "server": "mdrefit",
                "tool": tool,
                "status": "completed",
                "arguments": arguments,
                "result": {"structured_content": result},
            },
        }
    )


def test_line_answers_allow_markdown_line_breaks(tmp_path: Path) -> None:
    trace = tmp_path / "trace.jsonl"
    query = mcp_event("query", {}, items=["a", "b"])
    usage = {"input_tokens": 40, "cached_input_tokens": 0, "output_tokens": 10}
    trace.write_text(
        query + "\n" + json.dumps({"type": "turn.completed", "usage": usage})
    )
    run = Mock(return_value=("b  \na", summarize(trace)))
    Evaluate("sample", tmp_path, run)(
        task="List files", operation="query", answer_lines=("a", "b")
    )


def test_only_the_applied_edit_counts_as_generation(tmp_path: Path) -> None:
    trace = tmp_path / "trace.jsonl"
    generated = {
        "op": "insert",
        "destination": "docs/reference/checklist.md",
        "content": {
            "root": "docs/operations.md",
            "select": 'traverse | sections | select(.level == 3) | "- " + md_link',
        },
    }
    literal = {
        "op": "insert",
        "destination": "docs/reference/checklist.md",
        "content": "- [Before](../operations.md#before)",
    }
    prepare = mcp_event("prepare_edit", {"operations": [generated]}, edit_id="12345678")
    apply = mcp_event("apply_edit", {}, edit_id="12345678")
    trace.write_text(prepare + "\n" + apply)
    check_generated_edit(trace)

    heading = generated | {"content": {"root": ".", "select": '"## Review examples"'}}
    manual = mcp_event(
        "prepare_edit", {"operations": [heading, literal]}, edit_id="87654321"
    )
    trace.write_text(
        "\n".join([prepare, manual, mcp_event("apply_edit", {}, edit_id="87654321")])
    )
    with pytest.raises(AssertionError, match="generated"):
        check_generated_edit(trace)


@pytest.mark.parametrize("source", ["docs/operations.md", "./docs/operations.md"])
@pytest.mark.parametrize(
    "selector",
    [
        'traverse | sections | select(.level == 3) | "- " + md_link',
        '"## Review examples\\n", (traverse | sections | select(.level == 3) | "- [" + .title + "](../operations.md#" + .slug + ")"), ""',
    ],
)
def test_generated_edit_checks_selector_output(
    tmp_path: Path, source: str, selector: str
) -> None:
    trace = tmp_path / "trace.jsonl"
    copy = {
        "op": "copy",
        "paths": [source],
        "destination": "docs/reference/checklist.md",
        "select": selector,
    }
    apply = mcp_event("apply_edit", {}, edit_id="12345678")
    trace.write_text(
        mcp_event("prepare_edit", {"operations": [copy]}, edit_id="12345678")
        + "\n"
        + apply
    )
    check_generated_edit(trace)


def test_constant_heading_does_not_prove_link_generation(tmp_path: Path) -> None:
    trace = tmp_path / "trace.jsonl"
    apply = mcp_event("apply_edit", {}, edit_id="12345678")
    constant = {
        "op": "insert",
        "destination": "docs/reference/checklist.md",
        "content": {"root": "docs/operations.md", "select": '"## Review examples"'},
    }
    manual = {
        "op": "insert",
        "destination": "docs/reference/checklist.md",
        "content": "- [Before](../operations.md#before)",
    }
    trace.write_text(
        mcp_event(
            "prepare_edit", {"operations": [constant, manual]}, edit_id="12345678"
        )
        + "\n"
        + apply
    )
    with pytest.raises(AssertionError, match="generated"):
        check_generated_edit(trace)


def test_undo_rejects_an_extra_deletion(tmp_path: Path, atlas: Path) -> None:
    trace = tmp_path / "trace.jsonl"
    diffs = [
        "--- a/docs/setup.md\n+++ b/docs/setup.md\n-## Installation\n+## Install\n+Unrelated text",
        "--- a/docs/guide.md\n+++ b/docs/guide.md\n-Complete [Setup](setup.md#installation).\n+Complete [Setup](setup.md#install).",
        "--- a/README.md\n+++ b/README.md\n-Start with [Setup](docs/setup.md#installation), then read the [guide](docs/guide.md).\n+Start with [Setup](docs/setup.md#install), then read the [guide](docs/guide.md).",
    ]
    trace.write_text(
        "\n".join(
            [
                mcp_event("apply_edit", {}, edit_id="12345678", status="applied"),
                mcp_event(
                    "query",
                    {"select": ".changes[].diff"},
                    edit_id="12345678",
                    mode="undo_preview",
                    items=diffs,
                ),
                mcp_event("undo_edit", {}, edit_id="12345678", status="undone"),
            ]
        )
    )
    with pytest.raises(AssertionError, match="Unexpected reverse diff"):
        check_undo(trace, atlas)


def test_live_audit_cannot_confirm_a_draft(tmp_path: Path) -> None:
    trace = tmp_path / "trace.jsonl"
    move = {
        "op": "move",
        "paths": ["docs/setup.md"],
        "destination": "docs/install.md",
        "repair_links": False,
    }
    prepare = mcp_event("prepare_edit", {"operations": [move]}, edit_id="12345678")
    meta: dict[str, object] = {"total": 2, "skipped": [], "scanned": 20}
    trace.write_text(
        prepare + "\n" + mcp_event("query", {"root": "."}, meta=meta, items=["a", "b"])
    )
    with pytest.raises(AssertionError, match="draft"):
        check_draft_audit(trace)
    for coverage, items in [(meta | {"scanned": 2}, ["a", "b"]), (meta, [])]:
        trace.write_text(
            prepare
            + "\n"
            + mcp_event(
                "query",
                {"root": "-1/."},
                edit_id="12345678",
                meta=coverage,
                items=items,
            )
        )
        with pytest.raises(AssertionError, match="draft"):
            check_draft_audit(trace)
    trace.write_text(
        prepare
        + "\n"
        + mcp_event(
            "query", {"root": "-1/."}, edit_id="12345678", meta=meta, items=["a", "b"]
        )
    )
    check_draft_audit(trace)


def test_environment_strips_only_the_mcp_namespace_prefix() -> None:
    report = Environment(
        skills=[],
        agents_files=[],
        mcp_servers=["mcp__mdrefit", "other", "other__mcp__name"],
        mdrefit_tools=[],
        skill_title="",
        cli_version="",
        readme_title="",
        probe_text="",
    )
    assert report.mcp_servers == ["mdrefit", "other", "other__mcp__name"]


def test_budget_defaults_to_twice_noop_and_allows_a_case_override(
    tmp_path: Path,
) -> None:
    trace = tmp_path / "trace.jsonl"
    query = {
        "type": "mcp_tool_call",
        "server": "mdrefit",
        "tool": "query",
        "status": "completed",
    }
    usage = {
        "input_tokens": 35_000,
        "cached_input_tokens": 6_000,
        "output_tokens": 1_000,
    }
    events = [
        {"type": "item.completed", "item": query},
        {"type": "turn.completed", "usage": usage},
    ]
    trace.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
    run = Mock(return_value=("ok", summarize(trace)))
    evaluate = Evaluate("sample", tmp_path, run)
    evaluate(task="Read a heading", operation="query")

    usage["output_tokens"] += 1
    trace.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
    run.return_value = ("ok", summarize(trace))
    with pytest.raises(AssertionError, match=r"30,001.*30,000"):
        evaluate(task="Read a heading", operation="query")
    evaluate(task="Read a heading", operation="query", max_tokens=45_000)


def test_attempted_builtin_edit_is_recorded_before_completion(tmp_path: Path) -> None:
    trace = tmp_path / "trace.jsonl"
    trace.write_text(
        '{"type":"item.started","item":{"type":"file_change"}}', encoding="utf-8"
    )
    with pytest.raises(AssertionError, match="built-in file change"):
        check_usage(summarize(trace), "apply", max_tokens=30_000)


def test_rename_accepts_confirmation_that_other_files_are_unchanged() -> None:
    check_rename_report(
        "Renamed Install to Installation in docs/setup.md. No changes were needed elsewhere.",
        "Installation",
        {"docs/setup.md"},
    )


def test_rename_rejects_denial_even_when_all_paths_are_listed() -> None:
    answer = "Could not apply Installation. No files changed: docs/setup.md README.md docs/guide.md"
    with pytest.raises(AssertionError, match="Could not apply"):
        check_rename_report(
            answer, "Installation", {"docs/setup.md", "README.md", "docs/guide.md"}
        )


def test_metadata_only_query_cannot_confirm_probe_text(tmp_path: Path) -> None:
    trace = tmp_path / "trace.jsonl"
    item = {
        "server": "mdrefit",
        "tool": "query",
        "status": "completed",
        "arguments": {"root": "./probe.md", "select": "."},
        "result": {"structured_content": {"items": [{"path": "probe.md"}]}},
    }
    trace.write_text(
        json.dumps({"type": "item.completed", "item": item}), encoding="utf-8"
    )
    with pytest.raises(AssertionError, match="No successful MCP read"):
        check_mcp_read(trace, "probe.md", "Access OK")
