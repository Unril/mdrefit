"""Grade the complete workspace and answer before checking the trace budget."""

import json
import re
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from pydantic import BaseModel

from tests.assertions import snapshot_tree
from tests.evals import ROOT
from tests.evals.trace import Stats

# Full stock noop (14,482 uncached input plus output tokens), rounded up to the next 5k.
# Keep it fixed so a regression in noop cannot raise every case's limit.
NOOP_TOKENS = 15_000


def check_selector(
    workspace: Path, selector: str, expected: dict[str, tuple[str, ...]]
) -> None:
    """Run the returned jq as a single CLI argument on each independent root."""
    for root, values in expected.items():
        command = [
            sys.executable,
            "-m",
            "mdrefit",
            "-W",
            str(workspace),
            "query",
            root,
            "-s",
            selector,
            "-F",
            "json",
            "--limit",
            str(len(values) + 1),
        ]
        try:
            result = subprocess.run(
                command, capture_output=True, timeout=10, check=False
            )
        except subprocess.TimeoutExpired as exc:
            raise AssertionError(f"Selector timed out on {root}") from exc
        assert result.returncode == 0, (root, result.stderr)
        actual = json.loads(result.stdout)
        assert sorted(actual) == sorted(values), (root, actual, values)


def check_resource_fragments(workspace: Path, selector: str) -> None:
    """Replay on unseen links in the disposable Atlas copy after grading the original tree."""
    probe = workspace / "fragment-probe.md"
    probe.write_text(
        "![Crop](assets/amber.jpg#crop)\n\n"
        "[Missing](assets/absent.png) [Heading](docs/setup.md#absent)\n\n"
        "[External](https://example.org/picture.jpg)\n",
        encoding="utf-8",
    )
    check_selector(workspace, selector, {probe.name: ("assets/amber.jpg",)})


def mcp_events(trace: Path, tool: str) -> Iterator[dict[str, Any]]:
    for line in trace.read_bytes().splitlines():
        event = json.loads(line)
        item = event.get("item", {})
        if (
            event["type"] == "item.completed"
            and item.get("server") == "mdrefit"
            and item.get("tool") == tool
        ):
            yield item


def mcp_calls(
    trace: Path, tool: str
) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """Yield arguments and successful structured responses from the same call."""
    for item in mcp_events(trace, tool):
        if (
            item["status"] == "completed"
            and (result := item.get("result"))
            and not result.get("isError")
            and (data := result.get("structured_content"))
        ):
            yield item["arguments"], data


def is_unrepaired_move(op: dict[str, Any]) -> bool:
    return (
        op["op"] == "move"
        and op.get("repair_links") is False
        and [p.removeprefix("./") for p in op["paths"]] == ["docs/setup.md"]
        and op["destination"].removeprefix("./") == "docs/install.md"
    )


def check_recovery(trace: Path) -> None:
    """Require the saved draft from the failed export, without a second prepare."""
    (attempt,) = mcp_events(trace, "prepare_edit")
    assert not list(mcp_calls(trace, "apply_edit"))
    assert attempt["arguments"]["select"] == ".changes[].after * 100"
    (move,) = attempt["arguments"]["operations"]
    assert is_unrepaired_move(move)
    error = json.dumps(attempt.get("error") or attempt.get("result"))
    assert "32 KiB" in error
    for args, result in mcp_calls(trace, "query"):
        edit_id = result.get("edit_id")
        if (
            edit_id
            and edit_id in error
            and args.get("root") in (edit_id, "-1")
            and args.get("select") == ".changes[].path"
            and result["items"] == ["docs/install.md"]
        ):
            return
    raise AssertionError("Missing path query on the saved preview")


def check_undo(trace: Path, workspace: Path) -> None:
    """Discarding a pending edit is insufficient. Verify the applied heading change."""
    applied = {
        result["edit_id"]
        for _, result in mcp_calls(trace, "apply_edit")
        if result["status"] == "applied"
    }
    undone = {
        result["edit_id"]
        for _, result in mcp_calls(trace, "undo_edit")
        if result["status"] == "undone"
    }
    expected: list[list[str]] = []
    for path in ("README.md", "docs/guide.md", "docs/setup.md"):
        old, new = (
            ("## Install", "## Installation")
            if path == "docs/setup.md"
            else ("#install)", "#installation)")
        )
        lines = (workspace / path).read_text(encoding="utf-8").splitlines()
        (original,) = (line for line in lines if old in line)
        expected.append(
            [
                f"--- a/{path}",
                f"+++ b/{path}",
                "-" + original.replace(old, new),
                "+" + original,
            ]
        )
    for args, result in mcp_calls(trace, "query"):
        if (
            result.get("edit_id") in applied & undone
            and result.get("mode") == "undo_preview"
            and args.get("select") == ".changes[].diff"
        ):
            changes = [
                [line for line in diff.splitlines() if line.startswith(("+", "-"))]
                for diff in result["items"]
            ]
            assert sorted(changes) == sorted(expected), "Unexpected reverse diff"
            return
    raise AssertionError("Missing reverse diff and undo of the same applied edit")


def check_pages(trace: Path, expected: tuple[str, ...]) -> None:
    slugs: list[str] = []
    for args, result in mcp_calls(trace, "query"):
        if args.get("select") != "traverse | sections | .slug":
            continue
        assert args["root"].removeprefix("./") == "docs/operations.md"
        assert args["limit"] == 4
        assert args.get("skip", 0) == len(slugs)
        slugs.extend(result["items"])
        assert result["next_skip"] == (
            len(slugs) if len(slugs) < len(expected) else None
        )
    assert tuple(slugs) == expected


def check_mcp_read(trace: Path, path: str, text: str) -> None:
    """Verify the server returned the file text independently of the answer."""
    for args, result in mcp_calls(trace, "query"):
        if args.get("root", "").removeprefix("./") == path and any(
            isinstance(value, str) and value.strip() == text
            for value in result["items"]
        ):
            return
    raise AssertionError(f"No successful MCP read of {path} returned {text!r}")


def check_index_selector(selector: str) -> None:
    """Vary the source headings so a literal list cannot pass as generated links."""
    scratch = ROOT / "work/tmp/evals"
    scratch.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=scratch) as directory:
        workspace = Path(directory)
        (workspace / ".git").mkdir()
        (workspace / "docs").mkdir()
        (workspace / "docs/operations.md").write_text(
            "# Operations\n\n## Examples\n\n### Alpha\n\n### Beta\n\n### Alpha\n",
            encoding="utf-8",
        )
        # A query renders md_link relative to the source, an edit to the receiver.
        bullets = (
            f'({selector}) | split("\\n")[] | select(startswith("- ["))'
            ' | split("../operations.md") | join("")'
        )
        expected = ("- [Alpha](#alpha)", "- [Beta](#beta)", "- [Alpha](#alpha-1)")
        check_selector(workspace, bullets, {"docs/operations.md": expected})


def check_generated_edit(trace: Path) -> None:
    applied = {result["edit_id"] for _, result in mcp_calls(trace, "apply_edit")}
    failure = None
    for args, result in mcp_calls(trace, "prepare_edit"):
        if result.get("edit_id") not in applied:
            continue
        for op in args["operations"]:
            targets = (
                op.get("paths", [])
                if op["op"] == "update"
                else [op.get("destination", "")]
            )
            if not any(
                path.removeprefix("./").split("/#")[0] == "docs/reference/checklist.md"
                for path in targets
            ):
                continue
            source = op.get("content") or op.get("new")
            match source:
                case {"root": str(root), "select": str(selector)}:
                    roots = [root]
                case _ if op["op"] == "copy" and op.get("select"):
                    roots = op["paths"]
                    selector = op["select"]
                case _:
                    continue
            if not any(
                path.removeprefix("./") == "docs/operations.md" for path in roots
            ):
                continue
            try:
                check_index_selector(selector)
            except AssertionError as exc:
                failure = exc
                continue
            return
    raise AssertionError("No applied MCP edit generated the index links") from failure


def check_draft_audit(trace: Path) -> None:
    assert not list(mcp_calls(trace, "apply_edit")), "Preview applied"
    moves = {
        result["edit_id"]
        for args, result in mcp_calls(trace, "prepare_edit")
        if "edit_id" in result
        for op in args["operations"]
        if is_unrepaired_move(op)
    }
    for args, result in mcp_calls(trace, "query"):
        meta = result.get("meta")
        if (
            result.get("edit_id") in moves
            and args.get("root", "").partition("/")[2] in {"", "."}
            and meta
            and meta["scanned"] == 20
            and meta["total"] == 2
            and not meta["skipped"]
            and result["items"]
        ):
            return
    raise AssertionError(
        "No complete audit of the unrepaired draft found both broken links"
    )


def check_rename_report(answer: str, heading: str, paths: set[str]) -> None:
    """Keep the original free-form prompt, flag denials and check reported paths."""
    assert heading in answer
    assert not re.search(
        r"\b(no files (?:were )?changed|no changes (?:were )?(?:made|applied)|"
        r"not (?:applied|changed|renamed)|(?:couldn't|could not|failed to|unable to) (?:apply|rename))\b",
        answer,
        re.I,
    ), answer
    assert set(re.findall(r"[\w./-]+\.md\b", answer.replace("\\", "/"))) == paths


def check_usage(stats: Stats, operation: str, *, max_tokens: int) -> None:
    assert not stats["file_change"], "Codex attempted a built-in file change"
    assert operation in stats["mdrefit"] or operation in stats["cli_hints"], stats
    assert max(stats["tool_calls"], stats["exec_calls"]) <= 15, stats
    tokens = stats["uncached_tokens"]
    assert tokens is not None, stats
    assert tokens > 0, stats
    assert tokens <= max_tokens, (
        f"{tokens:,} uncached input + output tokens exceed the {max_tokens:,} limit"
    )


@dataclass(frozen=True)
class Evaluate:
    name: str
    workspace: Path
    run: Callable[..., tuple[str, Stats]]

    @property
    def trace(self) -> Path:
        return ROOT / "work/evals" / self.name / "trace.jsonl"

    def __call__(
        self,
        *,
        task: str,
        operation: str,
        changes: Mapping[str, tuple[str | None, str | None]] | None = None,
        heading: str | None = None,
        answer_lines: tuple[str, ...] | None = None,
        resource_results: dict[str, tuple[str, ...]] | None = None,
        report: BaseModel | None = None,
        mcp_read: tuple[str, str] | None = None,
        max_tokens: int = 2 * NOOP_TOKENS,
    ) -> Stats:
        expected = snapshot_tree(self.workspace)
        for path, (old, new) in (changes or {}).items():
            if old is None:
                assert path not in expected
                assert new is not None
                expected[path] = new.encode()
            elif new is None:
                assert expected.pop(path) == old.encode()
            else:
                assert expected[path].count(old.encode()) == 1, (path, old)
                expected[path] = expected[path].replace(old.encode(), new.encode())

        answer, stats = self.run(
            self.name, self.workspace, task, schema=type(report) if report else None
        )

        assert snapshot_tree(self.workspace) == expected
        if mcp_read:
            check_mcp_read(self.trace, *mcp_read)
        if resource_results is not None:
            check_selector(self.workspace, answer, resource_results)
            check_resource_fragments(self.workspace, answer)
        if report is not None:
            actual = type(report).model_validate_json(answer)
            assert actual.model_dump() == report.model_dump()
        if heading is not None:
            check_rename_report(answer, heading, set(changes or {}))
        if answer_lines is not None:
            assert sorted(line.rstrip() for line in answer.splitlines()) == sorted(
                answer_lines
            )
        check_usage(stats, operation, max_tokens=max_tokens)
        return stats
