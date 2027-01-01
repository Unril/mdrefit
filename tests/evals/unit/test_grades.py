"""Grade offline Codex turns through the live fixtures and pytest report hook."""

import json
import subprocess
from pathlib import Path
from typing import BinaryIO
from unittest.mock import patch

import pytest

from tests.evals.checks import Evaluate
from tests.evals.codex import runner
from tests.evals.codex.discovery import test_discovery as discover
from tests.evals.trace import report


@pytest.fixture
def codex_home(tmp_path: Path) -> Path:
    return tmp_path


def fake_codex(
    command: list[str], *, stdout: BinaryIO, **_kwargs: object
) -> subprocess.CompletedProcess[bytes]:
    usage = {"input_tokens": 40, "cached_input_tokens": 0, "output_tokens": 10}
    query = {
        "type": "mcp_tool_call",
        "server": "mdrefit",
        "tool": "query",
        "status": "completed",
    }
    events = [
        {"type": "item.completed", "item": query},
        {"type": "turn.completed", "usage": usage},
    ]
    stdout.write("\n".join(map(json.dumps, events)).encode())
    return subprocess.CompletedProcess(command, 0)


@pytest.mark.parametrize("discovery", [False, True])
@pytest.mark.parametrize("fail", [False, True])
def test_case_grade_includes_checks_after_evaluate(
    request: pytest.FixtureRequest,
    evaluate: Evaluate,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    discovery: bool,
    fail: bool,
) -> None:
    monkeypatch.setattr(runner, "ROOT", tmp_path)

    def test_example(evaluate: Evaluate) -> None:
        evaluate(task="Check usage", operation="query")
        if fail:
            raise AssertionError("missing generated section")

    def invoke() -> None:
        if discovery:
            discover(evaluate, test_example, "automatic")
        else:
            test_example(evaluate)

    with (
        patch.object(runner.shutil, "which", return_value="offline"),
        patch.object(runner.subprocess, "run", side_effect=fake_codex),
    ):
        call = pytest.CallInfo[None].from_call(invoke, when="call")
    item: pytest.Item = request.node
    result = item.ihook.pytest_runtest_makereport(item=item, call=call)
    del item.stash[runner.GRADE]
    assert result.failed == fail
    name = "discovery/example/automatic" if discovery else evaluate.name
    trace = tmp_path / "work/evals" / name / "trace.jsonl"
    expected = "FAIL AssertionError: missing generated section" if fail else "PASS"
    assert f" {expected} tokens=50 " in report(trace)
