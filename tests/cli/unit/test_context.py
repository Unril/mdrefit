"""CLI dependency delegation and context lifetime."""

import pytest
from cyclopts import CycloptsError

from mdrefit.cli import ExitCode
from mdrefit.cli.commands import app
from mdrefit.cli.context import CLI_CONTEXT, CliDependencies


def test_default_serve_mcp_delegates(monkeypatch: pytest.MonkeyPatch) -> None:
    import mdrefit.mcp as mcp_mod

    served: list[tuple[str | None, bool, bool]] = []

    def fake_serve(
        *,
        workspace: str | None = None,
        workspace_tool: bool = False,
        skill: bool = False,
    ) -> None:
        served.append((workspace, workspace_tool, skill))

    monkeypatch.setattr(mcp_mod, "run_server", fake_serve)
    CliDependencies().serve_mcp("/proj", False, True)
    assert served == [("/proj", False, True)]


def test_direct_meta_invocation_resets_cli_context() -> None:
    """Direct app.meta calls do not leak CliContext on return or exception."""
    assert CLI_CONTEXT.get() is None
    result = app.meta([], console=None, error_console=None)
    assert result is ExitCode.INVALID_INPUT
    assert CLI_CONTEXT.get() is None

    with pytest.raises(CycloptsError):
        app.meta(["--definitely-unknown-option"], console=None, error_console=None)
    assert CLI_CONTEXT.get() is None
