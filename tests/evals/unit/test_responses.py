"""Exercise the paid runner against Atlas without sending API requests."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest

from tests.evals import SKILL
from tests.evals.responses import (
    Budget,
    Record,
    check_atlas_call,
    converse,
    finish,
    reference_text,
    trial,
)

USAGE = {
    "input_tokens": 1000,
    "input_tokens_details": {"cached_tokens": 500, "cache_write_tokens": 200},
    "output_tokens": 50,
    "output_tokens_details": {"reasoning_tokens": 20},
}


@pytest.mark.parametrize(
    ("mode", "name", "field"),
    [
        ("omit-frontmatter", "frontmatter.md", ".frontmatter"),
        ("omit-resources", "links.md", ".resolved_links[]"),
    ],
)
def test_omit_only_one_worked_example(mode: str, name: str, field: str) -> None:
    full = reference_text(name, "full").split("\n\n")
    variant = reference_text(name, mode).split("\n\n")
    question, selector = [part for part in full if part not in variant]
    assert question.startswith("Which ")
    assert selector.startswith("```text\n")
    assert field in selector
    assert variant == [part for part in full if part not in (question, selector)]
    assert any(f"`{field}`" in part for part in variant)


@pytest.mark.parametrize(
    "root", ["/outside.md", "-1//outside.md", "1234abcd//outside.md"]
)
def test_query_cannot_read_external_draft_paths(root: str) -> None:
    with pytest.raises(ValueError, match="outside Atlas"):
        check_atlas_call("query", {"root": root}, editing=False)


def test_apply_is_limited_to_edit_trials() -> None:
    with pytest.raises(ValueError, match="Unsupported tool"):
        check_atlas_call("apply_edit", {"edit_id": "12345678"}, editing=False)
    check_atlas_call("apply_edit", {"edit_id": "12345678"}, editing=True)


@pytest.mark.parametrize(
    "op",
    [
        {"op": "copy", "paths": ["../outside.md"]},
        {"op": "insert", "content": {"root": "../outside.md", "select": ".body"}},
        {"op": "update", "new": {"root": "/outside.md", "select": ".body"}},
    ],
)
def test_edits_cannot_import_external_text(op: Record) -> None:
    with pytest.raises(ValueError, match="outside Atlas"):
        check_atlas_call("prepare_edit", {"operations": [op]}, editing=True)


def test_trial_requires_isolated_history(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MDREFIT_STATE_DIR")
    with pytest.raises(RuntimeError, match="MDREFIT_STATE_DIR"):
        trial("recovery/full/1", "unused", Budget(1))
    monkeypatch.setenv("MDREFIT_STATE_DIR", "~/.mdrefit")
    with pytest.raises(RuntimeError, match="MDREFIT_STATE_DIR"):
        trial("recovery/full/1", "unused", Budget(1))


@pytest.mark.parametrize(
    ("case", "actions", "answer"),
    [
        (
            "pagination",
            [
                (
                    "query",
                    {
                        "root": "docs/operations.md",
                        "select": "traverse | sections | .slug",
                        "skip": skip,
                        "limit": 4,
                    },
                )
                for skip in (0, 4, 8)
            ],
            "operations,prepare-a-review,triage,review-handoff,routine-maintenance,move-a-guide,before,after,split-a-checklist,before-1,after-1",
        ),
        (
            "recovery",
            [
                (
                    "prepare_edit",
                    {
                        "operations": [
                            {
                                "op": "move",
                                "paths": ["docs/setup.md"],
                                "destination": "docs/install.md",
                                "repair_links": False,
                            }
                        ],
                        "select": ".changes[].after * 100",
                    },
                ),
                ("query", {"root": "-1", "select": ".changes[].path"}),
            ],
            "docs/install.md",
        ),
        (
            "undo",
            [
                (
                    "prepare_edit",
                    {
                        "operations": [
                            {
                                "op": "update",
                                "paths": ["docs/setup.md/# Setup/## Install"],
                                "scope": "heading",
                                "old": "Install",
                                "new": "Installation",
                            }
                        ]
                    },
                ),
                ("apply_edit", {"edit_id": "-1"}),
                ("query", {"root": "-1", "select": ".changes[].diff"}),
                ("undo_edit", {"edit_id": "-1"}),
            ],
            "restored",
        ),
    ],
)
def test_review_trials_with_real_mcp(
    tmp_path: Path, case: str, actions: list[tuple[str, Record]], answer: str
) -> None:
    calls = [
        {
            "type": "function_call",
            "name": name,
            "arguments": json.dumps(args),
            "call_id": str(i),
        }
        for i, (name, args) in enumerate(actions)
    ]
    message = {"type": "message", "content": [{"type": "output_text", "text": answer}]}
    turns = [
        {"status": "completed", "usage": USAGE, "output": output}
        for output in (calls, [message])
    ]
    budget = Budget(1)
    with (
        patch("tests.evals.responses.OUTPUT", tmp_path / "work/evals/responses"),
        patch("tests.evals.checks.ROOT", tmp_path),
        patch.object(budget, "send", side_effect=turns),
    ):
        assert trial(f"{case}/full/1", "unused", budget)


def test_rename_cannot_dispatch_undo(tmp_path: Path, atlas: Path) -> None:
    action = {"type": "function_call", "name": "undo_edit", "arguments": "{}"}
    turn = {"status": "completed", "usage": USAGE, "output": [action]}
    budget = Budget(1)
    with (
        patch.object(budget, "send", return_value=turn),
        pytest.raises(ValueError, match="Unadvertised tool: undo_edit"),
    ):
        asyncio.run(
            converse(
                atlas,
                "Rename",
                "full",
                tmp_path / "trace.jsonl",
                "unused",
                budget,
                editing=True,
            )
        )


def test_budget_refuses_calls_before_connecting() -> None:
    with patch("tests.evals.responses.HTTPSConnection") as connect:
        with pytest.raises(RuntimeError, match="budget"):
            Budget(0.01).request("unused", {})
        connect.assert_not_called()


def test_charge_and_refund_before_next_request() -> None:
    budget = Budget(0.0501)
    with patch("tests.evals.responses.HTTPSConnection") as connect:
        response = connect.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps({"usage": USAGE}).encode()
        budget.request("unused", {})
        budget.request("unused", {})
        assert budget.remaining == pytest.approx(0.04993)
        with pytest.raises(RuntimeError, match="exhausted"):
            budget.request("unused", {})
        assert connect.call_count == 2


def test_concurrent_request_waits_for_refund() -> None:
    budget = Budget(0.06)
    waiting = Event()
    wait = budget.lock.wait

    def observe_wait() -> bool:
        waiting.set()
        return wait(timeout=5)

    def send(key: str, body: bytes) -> Record:
        assert waiting.wait(5)
        return {"usage": USAGE}

    with (
        patch.object(budget.lock, "wait", side_effect=observe_wait),
        patch.object(budget, "send", side_effect=send),
        ThreadPoolExecutor(2) as pool,
    ):
        first = pool.submit(budget.request, "unused", {})
        second = pool.submit(budget.request, "unused", {})
        assert first.result() == second.result() == {"usage": USAGE}
    assert budget.remaining == pytest.approx(0.05983)


def test_timeout_stops_future_requests_and_replaces_stale_results(
    tmp_path: Path,
) -> None:
    budget = Budget(1)
    folder = tmp_path / "backlinks/none/1"
    folder.mkdir(parents=True)
    stats = folder / "stats.json"
    stats.write_text('{"usd":1}')
    with (
        patch("tests.evals.responses.OUTPUT", tmp_path),
        patch.object(budget, "send", side_effect=TimeoutError) as send,
    ):
        assert not trial("backlinks/none/1", "unused", budget)
        with pytest.raises(RuntimeError, match="API stopped"):
            budget.request("unused", {})
        send.assert_called_once()
    report = json.loads(stats.read_bytes())
    assert "TimeoutError" in report["error"]
    assert report["usd"] == 0
    assert budget.remaining == pytest.approx(0.95)


def test_malformed_preview_keeps_usage(tmp_path: Path) -> None:
    budget = Budget(1)
    action = {"type": "function_call", "name": "prepare_edit", "arguments": "{}"}
    turn = {"status": "completed", "usage": USAGE, "output": [action]}
    with (
        patch("tests.evals.responses.OUTPUT", tmp_path),
        patch.object(budget, "send", return_value=turn),
    ):
        assert not trial("draft_audit/main/1", "unused", budget)
    report = json.loads((tmp_path / "draft_audit/main/1/stats.json").read_bytes())
    assert "operations" in report["error"]
    assert report["usd"] == pytest.approx(0.000085)


@pytest.mark.parametrize(
    ("mode", "main", "references"),
    [("none", False, False), ("main", True, False), ("full", True, True)],
)
def test_compare_context_and_count_failed_turns(
    atlas: Path, tmp_path: Path, mode: str, *, main: bool, references: bool
) -> None:
    trace = tmp_path / "trace.jsonl"
    budget = Budget(1)
    query: Record = {
        "type": "function_call",
        "name": "query",
        "call_id": "read",
        "arguments": json.dumps({"root": "README.md"}),
    }
    turns = [
        {"status": "completed", "usage": USAGE, "output": [query]},
        {
            "status": "incomplete",
            "usage": USAGE,
            "incomplete_details": {"reason": "max_output_tokens"},
        },
    ]
    with (
        patch.object(budget, "request", side_effect=turns) as request,
        pytest.raises(ValueError, match="max_output_tokens"),
    ):
        asyncio.run(converse(atlas, "Read the title", mode, trace, "unused", budget))
    payload = request.call_args.args[1]
    assert (SKILL.read_text(encoding="utf-8") in payload["instructions"]) is main
    expected = {"query", "prepare_edit"}
    if references:
        expected.add("read_reference")
    assert {t["name"] for t in payload["tools"]} == expected
    assert "Project Atlas" in payload["input"][-1]["output"]
    stats, usd = finish(trace)
    assert stats["uncached_tokens"] == 1100
    assert stats["mdrefit"] == ["query"]
    assert usd == pytest.approx(0.00017)
