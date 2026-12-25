"""Shared harness, Protocol types, and runners for CLI unit and integration tests."""

from dataclasses import dataclass
from io import StringIO
from typing import Protocol, cast

from mdrefit.backend import EditBackend
from mdrefit.cli import ExitCode, main
from mdrefit.cli.context import CliDependencies
from mdrefit.domain.intents import Operation
from mdrefit.domain.paths import VirtualWorkspace
from mdrefit.domain.preview import PreviewOptions
from mdrefit.errors import MdrefitError
from mdrefit.persistence.store import TransactionSummary
from tests.fakes import FakeBackend, FakeWorkspace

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

    def prepared_call(
        self, index: int = 0
    ) -> tuple[tuple[Operation, ...], str | None, bool, PreviewOptions]:
        __tracebackhide__ = True
        op_name, _root, payload = self.calls[index]
        assert op_name == "prepare", f"Expected prepare call at {index}, got {op_name}"
        return cast(
            tuple[tuple[Operation, ...], str | None, bool, PreviewOptions],
            payload,
        )

    def prepared_ops(self, index: int = 0) -> tuple[Operation, ...]:
        __tracebackhide__ = True
        return self.prepared_call(index)[0]


class MakeCli(Protocol):
    def __call__(
        self,
        docs: dict[str, str | bytes] | None = None,
        *,
        ignored: frozenset[str] = frozenset(),
        stdin: str = "",
        is_tty: bool = False,
        error: MdrefitError | None = None,
        summaries: tuple[TransactionSummary, ...] | None = None,
    ) -> CliHarness: ...


def build_cli_harness(
    docs: dict[str, str | bytes] | None = None,
    *,
    ignored: frozenset[str] = frozenset(),
    stdin: str = "",
    is_tty: bool = False,
    error: MdrefitError | None = None,
    summaries: tuple[TransactionSummary, ...] | None = None,
) -> CliHarness:
    """Construct a CliHarness backed by shared in-memory FakeWorkspace/FakeBackend."""
    ws = FakeWorkspace(
        docs if docs is not None else DEFAULT_CLI_DOCS,
        ignored=ignored,
    )
    calls: list[tuple[str, str | None, object]] = []
    out = StringIO()
    err = StringIO()

    def open_ws(root: str | None) -> VirtualWorkspace:
        calls.append(("open_workspace", root, None))
        return ws

    def open_be(root: str | None) -> EditBackend:
        return FakeBackend(
            ws, label=root, calls=calls, error=error, summaries=summaries
        )

    def serve_mcp(root: str | None) -> None:
        calls.append(("mcp", root, None))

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


def run_cli(argv: list[str], *, stdin: str = "") -> tuple[ExitCode, str, str]:
    """Run main(argv) against real disk with isolated stdin/stdout/stderr buffers."""
    out = StringIO()
    err = StringIO()
    deps = CliDependencies(stdin=StringIO(stdin), stdout=out, stderr=err, is_tty=False)
    code = main(argv, deps=deps)
    return code, out.getvalue(), err.getvalue()
