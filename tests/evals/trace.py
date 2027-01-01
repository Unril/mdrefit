"""Inspect saved eval traces offline."""

import argparse
import json
import re
import sys
from collections import Counter
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from textwrap import shorten
from typing import Any, TypedDict


class Stats(TypedDict):
    usage: dict[str, int]
    total_tokens: int | None
    uncached_tokens: int | None
    tool_calls: int
    exec_calls: int
    tools: dict[str, int]
    mdrefit: list[str]
    cli_hints: list[str]
    failed_calls: int
    first_failure: str
    file_change: bool
    timed_out: bool


def cli_operation(command: str) -> str | None:
    """Recognize simple CLI invocations. The trace retains the full shell command."""
    # A quoted jq selector can contain pipes and semicolons of its own.
    command = re.sub(r"""\s(?:-s|--select)[ =]+(['"]).*?\1""", " ", command)
    if "--help" in command or any(c in command for c in ";&|\n"):
        return None
    body = re.split(r"\s-(?:command|l?c)\s+", command, maxsplit=1, flags=re.I)[-1]
    match = re.match(
        r"""(?:uv run )?(?:\S+[/\\])?mdrefit(?:\.exe)?["']?\s+(?:-.*?\s+)?(query|apply|--version)\b""",
        body.strip(" '\""),
        re.I,
    )
    return match[1].lower() if match else None


type Record = dict[str, Any]


def failure_detail(item: Record) -> str:
    """Extract one short diagnostic from Codex or a Responses MCP result."""
    result: Record = item.get("result") or {}
    detail = (
        item.get("error")
        or item.get("message")
        or result.get("structured_content")
        or result.get("content")
        or item.get("aggregated_output")
    )
    match detail:
        case [{"text": str(message)}, *_]:
            detail = message
        case {"message": str(message)}:
            detail = message
        case _:
            pass
    if isinstance(detail, str) and detail.startswith("{"):
        with suppress(json.JSONDecodeError):
            match json.loads(detail):
                case {"error": {"message": str(message)}} | {"message": str(message)}:
                    detail = message
                case _:
                    detail = None
    if not isinstance(detail, str) or not detail.strip():
        return f"exit={item['exit_code']}" if item.get("exit_code") else "failed"
    return shorten(detail, width=110, placeholder="...")


def call_failed(item: Record) -> bool:
    return bool(
        item.get("status") in {"failed", "declined"}
        or item.get("exit_code")
        or item.get("error")
        or item.get("is_error")
        or (item.get("result") and item["result"].get("isError"))
    )


def events(trace: Path, *, timed_out: bool) -> Iterator[Record]:
    with trace.open("rb") as stream:
        for line in stream:
            # A killed CLI may leave a partial UTF-8 character or JSON record.
            if timed_out and not line.endswith(b"\n"):
                break
            yield json.loads(line)


def summarize(trace: Path, *, timed_out: bool = False) -> Stats:
    """Count completed calls once. Keep attempted patches even on interruption."""
    tools: Counter[str] = Counter()
    succeeded: set[str] = set()
    cli: set[str] = set()
    exec_calls = 0
    failed = 0
    first_failure = ""
    patch = False
    usage: dict[str, int] = {}
    for number, event in enumerate(events(trace, timed_out=timed_out), 1):
        if event["type"] in {"turn.failed", "error"} and not first_failure:
            first_failure = f"L{number} {failure_detail(event)}"
        if event["type"] == "turn.completed":
            usage = event["usage"]
        item = event.get("item", {})
        kind = item.get("type")
        patch |= kind == "file_change" or item.get("tool") in {
            "apply_patch",
            "write_file",
        }
        if event["type"] != "item.completed" or kind in {
            "agent_message",
            "reasoning",
            "todo_list",
            "error",
        }:
            continue
        # A wrapper can contain zero, one or several recorded actions.
        if kind == "tool_call" and item["tool"] in {"exec", "wait"}:
            exec_calls += int(item["tool"] == "exec")
            continue
        name = f"{item['server']}.{item['tool']}" if kind == "mcp_tool_call" else kind
        tools[name] += 1
        if call_failed(item):
            failed += 1
            if not first_failure:
                first_failure = f"L{number} {name} {failure_detail(item)}"
        elif kind == "mcp_tool_call" and item["server"] == "mdrefit":
            succeeded.add(item["tool"].removesuffix("_edit"))
        elif kind == "command_execution" and (
            operation := cli_operation(item["command"])
        ):
            cli.add(operation)
    total = usage["input_tokens"] + usage["output_tokens"] if usage else None
    uncached = total - usage["cached_input_tokens"] if total is not None else None
    return {
        "usage": usage,
        "total_tokens": total,
        "uncached_tokens": uncached,
        "tool_calls": tools.total(),
        "exec_calls": exec_calls,
        "tools": tools,
        "mdrefit": sorted(succeeded),
        "cli_hints": sorted(cli),
        "failed_calls": failed,
        "first_failure": first_failure,
        "file_change": patch,
        "timed_out": timed_out,
    }


def outcome(saved: Record) -> str:
    if saved.get("timed_out"):
        return "timeout"
    if error := saved.get("error"):
        return "FAIL " + shorten(error, width=100, placeholder="...")
    if "error" in saved:
        return "PASS"
    if code := saved.get("exit_code"):
        return f"exit={code}"
    return "ungraded"


def report(trace: Path) -> str:
    metadata = trace.with_name("stats.json")
    saved: Record = json.loads(metadata.read_bytes()) if metadata.exists() else {}
    stats = summarize(trace, timed_out=saved.get("timed_out", False))
    folder = trace.parent.resolve()
    case = saved.get("trial") or folder.name
    if folder.parent.parent.name == "discovery":
        case = f"{folder.parent.name}/{folder.name}"
    total = stats["total_tokens"]
    uncached = stats["uncached_tokens"]
    first = stats["first_failure"] or "-"
    return (
        f"{case} {outcome(saved)} tokens={total if total is not None else '?'} "
        f"uncached={uncached if uncached is not None else '?'} tools={stats['tool_calls']} "
        f"exec={stats['exec_calls']} failed={stats['failed_calls']} first={first} {trace}"
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "path", type=Path, help="saved trace.jsonl or directory of runs"
    )
    path: Path = parser.parse_args(argv).path
    traces = sorted(path.rglob("trace.jsonl")) if path.is_dir() else [path]
    if not traces:
        parser.error(f"no trace.jsonl under {path}")
    failed = False
    for trace in traces:
        try:
            sys.stdout.write(report(trace) + "\n")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            sys.stderr.write(f"{trace}: {exc}\n")
            failed = True
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
