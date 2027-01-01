"""In-memory CLI integration harness and real-disk runners."""

import json
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from mdrefit.backend import EditBackend
from mdrefit.cli import ExitCode, main
from mdrefit.cli.context import CliDependencies
from mdrefit.domain.workspace import VirtualWorkspace
from mdrefit.errors import MdrefitError
from mdrefit.persistence import TransactionSummary
from tests.fakes import FakeBackend, PrepareCall, snapshot_workspace

DEFAULT_CLI_DOCS: dict[str, str | bytes] = {
    "docs/guide.md": (
        "---\nstatus: draft\n---\n\n# Guide\n\nIntro line.\n\n## Setup\n\nInstall uv.\n"
    ),
    "docs/links.md": (
        "# Links\n\n[Ok](guide.md) [Broken](missing.md) [Ext](https://example.com)\n"
    ),
}


@dataclass(frozen=True, slots=True)
class CliHarness:
    """In-memory CLI test harness wrapping CliDependencies, IO buffers, and call log."""

    deps: CliDependencies
    out: StringIO
    err: StringIO
    calls: list[tuple[str, str | None, object]]

    def run(self, argv: list[str]) -> ExitCode:
        return main(argv, deps=self.deps)

    def prepared_call(self) -> PrepareCall:
        __tracebackhide__ = True
        [(action, _root, payload)] = self.calls
        assert action == "prepare"
        assert isinstance(payload, PrepareCall)
        return payload


def make_cli(
    docs: dict[str, str | bytes] | None = None,
    *,
    stdin: str = "",
    is_tty: bool = False,
    error: MdrefitError | None = None,
    summaries: tuple[TransactionSummary, ...] | None = None,
) -> CliHarness:
    """Run CLI commands against a snapshot and a recording backend."""
    ws = snapshot_workspace(docs if docs is not None else DEFAULT_CLI_DOCS)
    calls: list[tuple[str, str | None, object]] = []
    out = StringIO()
    err = StringIO()

    def open_ws(root: str | None) -> VirtualWorkspace:
        calls.append(("open_workspace", root, None))
        return ws

    def open_be(root: str | None) -> EditBackend:
        return FakeBackend(label=root, calls=calls, error=error, summaries=summaries)

    def serve_mcp(root: str | None, workspace_tool: bool, skill: bool) -> None:
        calls.append(("mcp", root, (workspace_tool, skill)))

    deps = CliDependencies(
        open_workspace=open_ws,
        open_backend=open_be,
        serve_mcp=serve_mcp,
        stdin=StringIO(stdin),
        stdout=out,
        stderr=err,
        is_tty=is_tty,
    )
    return CliHarness(deps=deps, out=out, err=err, calls=calls)


@dataclass(frozen=True)
class DiskCli:
    """Run commands in one real workspace with fresh streams for each invocation."""

    root: Path

    def run(
        self, *args: str, stdin: str = "", is_tty: bool = False
    ) -> tuple[ExitCode, str, str]:
        out = StringIO()
        err = StringIO()
        deps = CliDependencies(
            stdin=StringIO(stdin),
            stdout=out,
            stderr=err,
            is_tty=is_tty,
            width=10_000 if is_tty else None,
        )
        code = main(["-W", str(self.root), *args], deps=deps)
        return code, out.getvalue(), err.getvalue()

    def text(self, *args: str, stdin: str = "") -> str:
        __tracebackhide__ = True
        code, out, err = self.run(*args, stdin=stdin)
        assert code is ExitCode.SUCCESS, (args, err)
        return out

    def json(self, *args: str, stdin: str = "") -> Any:
        return json.loads(self.text(*args, "-F", "json", stdin=stdin))
