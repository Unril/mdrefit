"""Inspect saved runs without contacting either model provider."""

import json
from pathlib import Path

import pytest
from dirty_equals import IsPartialDict

from tests.evals.trace import main, summarize


def test_usage_counts_cached_input_once_and_separates_wrappers(tmp_path: Path) -> None:
    trace = tmp_path / "trace.jsonl"
    query = {
        "type": "mcp_tool_call",
        "server": "mdrefit",
        "tool": "query",
        "arguments": {"root": "probe.md"},
    }
    shell = {"type": "command_execution", "exit_code": 1}
    usage = {"input_tokens": 500, "cached_input_tokens": 300, "output_tokens": 60}
    events = [
        {"type": "item.started", "item": query},
        {"type": "item.completed", "item": query | {"status": "completed"}},
        {"type": "item.completed", "item": {"type": "tool_call", "tool": "exec"}},
        {"type": "item.completed", "item": shell},
        {"type": "item.completed", "item": {"type": "agent_message"}},
        {"type": "turn.completed", "usage": usage},
    ]
    trace.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")

    stats = summarize(trace)

    assert stats == IsPartialDict(
        tools={"mdrefit.query": 1, "command_execution": 1},
        tool_calls=2,
        exec_calls=1,
        failed_calls=1,
        total_tokens=560,
        uncached_tokens=260,
        mdrefit=["query"],
    )


@pytest.mark.parametrize(
    ("command", "operations"),
    [
        ("mdrefit -W . query docs", ["query"]),
        ("pwsh.exe -Command \"mdrefit query . -s 'traverse | .path'\"", ["query"]),
        ("mdrefit query . --select 'traverse | .path'", ["query"]),
        ("mdrefit query . --select 'traverse | .path' | sort", []),
        ('mdrefit query . -s "traverse | .path"', ["query"]),
        ('mdrefit query . -s "traverse | .path" | sort', []),
        ("mdrefit query . -s '.path'; echo done", []),
        (
            """pwsh.exe -Command 'mdrefit --workspace="my notes" apply 12345678'""",
            ["apply"],
        ),
        ("echo mdrefit query", []),
        ('echo "check; mdrefit apply 12345678"', []),
        ("mdrefit apply --help", []),
    ],
)
def test_shell_evidence(tmp_path: Path, command: str, operations: list[str]) -> None:
    trace = tmp_path / "trace.jsonl"
    item = {"type": "command_execution", "command": command, "exit_code": 0}
    trace.write_text(
        json.dumps({"type": "item.completed", "item": item}), encoding="utf-8"
    )

    stats = summarize(trace)

    assert stats["cli_hints"] == operations
    assert stats["mdrefit"] == []


def test_timeout_retains_completed_calls(tmp_path: Path) -> None:
    trace = tmp_path / "trace.jsonl"
    trace.write_text(
        '{"type":"item.completed","item":{"type":"web_search"}}\n{"type":"item.st',
        encoding="utf-8",
    )
    stats = summarize(trace, timed_out=True)
    assert stats["timed_out"] is True
    assert stats["total_tokens"] is None
    assert stats["uncached_tokens"] is None
    assert stats["tools"] == {"web_search": 1}


@pytest.mark.parametrize(
    ("metadata", "outcome"),
    [
        ({"trial": "rename/main/1", "error": ""}, "PASS"),
        (
            {"trial": "rename/main/1", "error": "ValueError Tool call limit"},
            "FAIL ValueError Tool call limit",
        ),
        ({"exit_code": 0}, "ungraded"),
        ({"exit_code": 3}, "exit=3"),
    ],
)
def test_report_separates_outcome_from_first_failure(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    metadata: dict[str, object],
    outcome: str,
) -> None:
    folder = tmp_path / "rename"
    folder.mkdir()
    trace = folder / "trace.jsonl"
    failure = {
        "type": "mcp_tool_call",
        "server": "mdrefit",
        "tool": "query",
        "status": "failed",
        "result": {
            "structured_content": [
                {"text": json.dumps({"message": "Bad selector\n" + "x" * 500})}
            ]
        },
    }
    events = [
        {"type": "item.completed", "item": failure},
        {
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "exit_code": 2,
                "aggregated_output": "later",
            },
        },
        {
            "type": "turn.completed",
            "usage": {
                "input_tokens": 70,
                "cached_input_tokens": 20,
                "output_tokens": 10,
            },
        },
    ]
    raw = "\n".join(map(json.dumps, events)).encode()
    trace.write_bytes(raw)
    (folder / "stats.json").write_text(json.dumps(metadata), encoding="utf-8")

    main([str(tmp_path)])

    line = capsys.readouterr().out.strip()
    assert line.startswith(f"{metadata.get('trial', 'rename')} {outcome} ")
    assert "tokens=80 uncached=60 tools=2 exec=0 failed=2" in line
    assert "first=L1 mdrefit.query Bad selector" in line
    assert "later" not in line
    assert len(line.splitlines()) == 1
    assert len(line) < 280 + len(str(trace))
    assert line.endswith(str(trace))
    assert trace.read_bytes() == raw


def test_report_interrupted_codex(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trace = tmp_path / "trace.jsonl"
    trace.write_bytes(
        b'{"type":"item.completed","item":{"type":"web_search"}}\n{"type":"\xc3'
    )
    (tmp_path / "stats.json").write_text('{"timed_out":true}', encoding="utf-8")
    main([str(trace)])
    assert "timeout tokens=? uncached=? tools=1" in capsys.readouterr().out


@pytest.mark.parametrize(
    "event",
    [
        {"type": "turn.failed", "error": {"message": "Quota exceeded"}},
        {
            "type": "error",
            "message": json.dumps({"error": {"message": "Quota exceeded"}}),
        },
    ],
)
def test_ungraded_discovery_trace_identifies_case_and_turn_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], event: dict[str, object]
) -> None:
    folder = tmp_path / "discovery" / "backlinks" / "automatic"
    folder.mkdir(parents=True)
    trace = folder / "trace.jsonl"
    trace.write_text(json.dumps(event), encoding="utf-8")

    main([str(folder)])

    line = capsys.readouterr().out
    assert line.startswith("backlinks/automatic ungraded ")
    assert "first=L1 Quota exceeded" in line
