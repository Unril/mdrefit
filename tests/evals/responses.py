"""Paid Luna comparison. Run explicitly with just eval-responses."""

import argparse
import asyncio
import json
import os
import re
import shutil
import sys
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from fastmcp import Client

from mdrefit.errors import InputError
from mdrefit.mcp import create_server
from mdrefit.query import QueryRoot
from tests.evals import EFFORT, MODEL, ROOT, SKILL, cases
from tests.evals.checks import Evaluate
from tests.evals.trace import Stats, summarize

EDIT_CASES = (
    cases.test_rename,
    cases.test_retarget,
    cases.test_generated_index,
    cases.test_insert,
    cases.test_merge,
    cases.test_extract,
    cases.test_undo,
)
CASES = (
    *cases.QUERY_CASES,
    cases.test_pagination,
    cases.test_recovery,
    *EDIT_CASES,
)
MODES = ("none", "main", "full")
OMIT = {
    "omit-frontmatter": ("frontmatter.md", "traverse_fs | documents"),
    "omit-resources": ("links.md", "traverse | .resolved_links[]?"),
}
REFERENCES = tuple(sorted(p.name for p in (SKILL.parent / "references").glob("*.md")))
OUTPUT = ROOT / "work/evals/responses"
type Record = dict[str, Any]


def cost(usage: Record) -> float:
    """Luna standard USD per million tokens, including 30-minute cache writes."""
    details = usage["input_tokens_details"]
    cached = details["cached_tokens"]
    writes = details["cache_write_tokens"]
    ordinary = usage["input_tokens"] - cached - writes
    return (
        ordinary * 0.10 + cached * 0.01 + writes * 0.125 + usage["output_tokens"] * 0.50
    ) / 1e6


RESERVE = 0.05


class Budget:
    """Reserve for concurrent calls and keep the reserve on ambiguous failures."""

    def __init__(self, dollars: float) -> None:
        self.remaining = dollars
        self.lock = threading.Condition()
        self.pending = 0
        self.stopped = ""

    def request(self, key: str, payload: Record) -> Record:
        body = json.dumps(payload).encode()
        # Even 250k input tokens at cache-write rates and 8k output cost under $0.05.
        if len(body) > 250_000:
            raise ValueError("Request exceeds input limit")
        with self.lock:
            while self.remaining < RESERVE and self.pending and not self.stopped:
                self.lock.wait()
            if self.remaining < RESERVE and not self.stopped:
                self.stopped = "API budget exhausted"
            if self.stopped:
                raise RuntimeError(self.stopped)
            self.remaining -= RESERVE
            self.pending += 1
        charged = RESERVE
        try:
            data = self.send(key, body)
            charged = cost(data["usage"])
            return data
        except (OSError, HTTPException, KeyError, ValueError, RuntimeError) as exc:
            with self.lock:
                self.stopped = f"API stopped ({type(exc).__name__})"
            raise RuntimeError(self.stopped) from exc
        finally:
            with self.lock:
                self.remaining += RESERVE - charged
                self.pending -= 1
                self.lock.notify_all()

    @staticmethod
    def send(key: str, body: bytes) -> Record:
        with closing(HTTPSConnection("api.openai.com", timeout=60)) as conn:
            conn.request(
                "POST",
                "/v1/responses",
                body,
                {"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            )
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError(f"Responses HTTP {response.status}")
            data: Record = json.load(response)
        return data


def instructions(mode: str) -> str:
    prompt = "Use the provided mdrefit MCP tools. The workspace is already configured."
    if mode != "none":
        prompt += "\n" + SKILL.read_text(encoding="utf-8")
    return prompt


def reference_text(name: str, mode: str) -> str:
    text = (SKILL.parent / "references" / name).read_text(encoding="utf-8")
    if mode not in OMIT or name != OMIT[mode][0]:
        return text
    (example,) = (
        block
        for block in re.findall(r"^Which .*?\n\n```text\n[^`]+\n```\n\n", text, re.M)
        if OMIT[mode][1] in block
    )
    return text.replace(example, "", 1)


async def tools_for(
    client: Client[Any], mode: str, *, editing: bool, undo: bool = False
) -> list[Record]:
    allowed = {"query", "prepare_edit"}
    if editing:
        allowed.add("apply_edit")
        if undo:
            allowed.add("undo_edit")
    tools: list[Record] = [
        {
            "type": "function",
            "name": t.name,
            "description": t.description,
            "parameters": t.input_schema,
            "strict": False,
        }
        for t in await client.list_tools()
        if t.name in allowed
    ]
    if mode == "full" or mode in OMIT:
        tools.append(
            {
                "type": "function",
                "name": "read_reference",
                "description": "Read one mdrefit skill reference.",
                "parameters": {
                    "type": "object",
                    "properties": {"name": {"type": "string", "enum": REFERENCES}},
                    "required": ["name"],
                    "additionalProperties": False,
                },
            }
        )
    return tools


def check_local(root: str) -> None:
    path = Path(root)
    if path.anchor or ".." in path.parts:
        raise ValueError("Query outside Atlas")


def check_edit_sources(op: Record) -> None:
    if op["op"] not in {"update", "insert", "patch", "copy", "move", "remove"}:
        raise ValueError("Unsupported Atlas operation")
    for path in op.get("paths", []):
        check_local(path)
    for field in ("new", "content"):
        source = op.get(field)
        if isinstance(source, dict):
            check_local(cast(Record, source)["root"])


def check_query_root(root: str) -> None:
    try:
        path = QueryRoot.parse(root).path
    except InputError:
        # Let the server report malformed paths so the model can correct them.
        return
    if path is not None and path.is_external:
        raise ValueError("Query outside Atlas")


def check_atlas_call(name: str, args: Record, *, editing: bool) -> None:
    if name == "query":
        check_query_root(args.get("root") or ".")
        return
    if editing and name in {"apply_edit", "undo_edit"}:
        return
    if name != "prepare_edit":
        raise ValueError("Unsupported tool")
    for op in args["operations"]:
        if editing:
            check_edit_sources(op)
            continue
        if (
            op.get("op") != "move"
            or op.get("paths") not in (["docs/setup.md"], ["./docs/setup.md"])
            or op.get("destination", "").removeprefix("./") != "docs/install.md"
        ):
            raise ValueError("Only the Atlas preview move is allowed")


async def execute(
    client: Client[Any], workspace: Path, mode: str, call: Record, *, editing: bool
) -> Record:
    name = call["name"]
    args = json.loads(call["arguments"])
    item: Record = {
        "type": "mcp_tool_call",
        "server": "mdrefit",
        "tool": name,
        "arguments": args,
        "status": "completed",
    }
    if (
        name == "read_reference"
        and (mode == "full" or mode in OMIT)
        and args["name"] in REFERENCES
    ):
        item.update(type="tool_call", server="local")
        data = reference_text(args["name"], mode)
    else:
        check_atlas_call(name, args, editing=editing)
        result = await client.call_tool(
            name, {**args, "workspace": str(workspace)}, raise_on_error=False
        )
        data = result.structured_content or [
            x.model_dump(mode="json") for x in result.content
        ]
        if result.is_error:
            item["status"] = "failed"
    item["result"] = {"structured_content": data}
    return item


def record(trace: Path, **event: Any) -> None:
    with trace.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event) + "\n")


async def converse(
    workspace: Path,
    task: str,
    mode: str,
    trace: Path,
    key: str,
    budget: Budget,
    *,
    editing: bool = False,
    undo: bool = False,
) -> str:
    history: list[Record] = [{"role": "user", "content": task}]
    calls = 0
    async with Client(create_server()) as client:
        tools = await tools_for(client, mode, editing=editing, undo=undo)
        allowed = {tool["name"] for tool in tools}
        payload = {
            "model": MODEL,
            "reasoning": {"effort": EFFORT},
            "max_output_tokens": 8000,
            "service_tier": "default",
            "store": False,
            "include": ["reasoning.encrypted_content"],
            "input": history,
            "instructions": instructions(mode),
            "tools": tools,
        }
        while True:
            response = await asyncio.to_thread(budget.request, key, payload)
            usage = response["usage"]
            record(
                trace,
                type="response",
                usage=usage,
                usd=cost(usage),
                status=response["status"],
            )
            if response["status"] != "completed":
                raise ValueError(str(response.get("incomplete_details")))
            outputs: list[Record] = response["output"]
            history.extend(outputs)
            actions = [item for item in outputs if item["type"] == "function_call"]
            if not actions:
                return "".join(
                    p["text"]
                    for item in outputs
                    if item["type"] == "message"
                    for p in item["content"]
                    if p["type"] == "output_text"
                ).strip()
            for call in actions:
                if call["name"] not in allowed:
                    raise ValueError(f"Unadvertised tool: {call['name']}")
                calls += 1
                if calls > 15:
                    raise ValueError("Tool call limit")
                item = await execute(client, workspace, mode, call, editing=editing)
                record(trace, type="item.completed", item=item)
                data = item["result"]["structured_content"]
                history.append(
                    {
                        "type": "function_call_output",
                        "call_id": call["call_id"],
                        "output": data if isinstance(data, str) else json.dumps(data),
                    }
                )


def finish(trace: Path) -> tuple[Stats, float]:
    usage: Counter[str] = Counter()
    usd = 0.0
    for line in trace.read_bytes().splitlines():
        event = json.loads(line)
        if event["type"] == "response":
            u = event["usage"]
            usd += event["usd"]
            usage.update(
                input_tokens=u["input_tokens"],
                output_tokens=u["output_tokens"],
                cached_input_tokens=u["input_tokens_details"]["cached_tokens"],
                cache_write_input_tokens=u["input_tokens_details"][
                    "cache_write_tokens"
                ],
                reasoning_output_tokens=u["output_tokens_details"]["reasoning_tokens"],
            )
    record(trace, type="turn.completed", usage=usage)
    return summarize(trace), usd


def trial(name: str, key: str, budget: Budget) -> bool:
    state = os.environ.get("MDREFIT_STATE_DIR")
    if (
        not state
        or Path(state).expanduser().resolve() == (Path.home() / ".mdrefit").resolve()
    ):
        raise RuntimeError(
            "Set MDREFIT_STATE_DIR to a disposable directory before running trials"
        )
    case_name, mode, _ = name.split("/")
    case = next(c for c in CASES if c.__name__ == "test_" + case_name)
    folder = OUTPUT / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "stats.json").unlink(missing_ok=True)
    trace = folder / "trace.jsonl"
    trace.write_bytes(b"")
    error = ""
    usd = 0.0
    stats = summarize(trace)

    def run(
        _name: str, workspace: Path, task: str, *, schema: object
    ) -> tuple[str, Stats]:
        nonlocal usd, stats
        (folder / "prompt.txt").write_text(task, encoding="utf-8")
        try:
            answer = asyncio.run(
                converse(
                    workspace,
                    task,
                    mode,
                    trace,
                    key,
                    budget,
                    editing=case in EDIT_CASES,
                    undo=case is cases.test_undo,
                )
            )
        finally:
            stats, usd = finish(trace)
        (folder / "answer.txt").write_text(answer, encoding="utf-8")
        return answer, stats

    scratch = ROOT / "work/tmp/evals"
    scratch.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=scratch) as tmp:
        workspace = shutil.copytree(
            ROOT / "tests/fixtures/workspace", Path(tmp) / "atlas"
        )
        (workspace / ".git").mkdir()
        (folder / "answer.txt").write_bytes(b"")
        try:
            case(Evaluate("responses/" + name, workspace, run))
        except (
            AssertionError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            RuntimeError,
        ) as exc:
            error = f"{type(exc).__name__} {exc}".strip()
    report = {**stats, "trial": name, "error": error, "usd": usd}
    (folder / "stats.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    sys.stdout.write(
        f"{name} {error or 'PASS'} {stats['tool_calls']} tools USD {usd:.7f}\n"
    )
    sys.stdout.flush()
    return not error


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=1, choices=range(1, 21))
    parser.add_argument("--mode", nargs="+", choices=(*MODES, *OMIT), default=MODES)
    parser.add_argument("--budget", type=float, required=True)
    parser.add_argument(
        "--case", nargs="+", choices=[c.__name__.removeprefix("test_") for c in CASES]
    )
    args = parser.parse_args()
    if not RESERVE <= args.budget <= 1:
        parser.error("Choose a budget between $0.05 and $1")
    key = os.environ.pop("OPENAI_PRO_API_KEY")
    budget = Budget(args.budget)
    tmp = ROOT / "work/tmp/evals"
    tmp.mkdir(parents=True, exist_ok=True)
    names = [
        f"{case.__name__.removeprefix('test_')}/{mode}/{i + 1}"
        for i in range(args.repeat)
        for case in CASES
        if not args.case or case.__name__.removeprefix("test_") in args.case
        for mode in dict.fromkeys(args.mode)
    ]
    with (
        TemporaryDirectory(dir=tmp) as state,
        ThreadPoolExecutor(max_workers=5) as pool,
    ):
        os.environ["MDREFIT_STATE_DIR"] = state

        def compare(name: str) -> bool:
            return trial(name, key, budget)

        results = list(pool.map(compare, names))
    sys.stdout.write(
        f"{sum(results)}/{len(results)} passed, USD including unresolved reserves {args.budget - budget.remaining:.7f}\n"
    )
    if not all(results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
