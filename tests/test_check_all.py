"""Exercise the local check report without launching the project checks."""

import runpy
import subprocess
from pathlib import Path

import pytest

main = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts/check_all.py")
)["main"]


def test_custom_pytest_flags_stream_and_keep_the_exit_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command == ["pytest", "-q", "tests/my file.py", "-k", "one or two"]
        assert kwargs.get("stdout") is None
        return subprocess.CompletedProcess(command, 5)

    monkeypatch.setattr(subprocess, "run", run)
    assert (
        main(["test", "pytest", "-q", "--", "tests/my file.py", "-k", "one or two"])
        == 5
    )


@pytest.mark.parametrize("name", ["test", "test-wsl"])
def test_compact_test_keeps_counts_and_warning_context(
    name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    output = (
        "..s [100%]\n"
        "==== warnings summary ====\n"
        "tests/example.py:23\n  UserWarning: old option\n    use_new_option()\n"
        "==== short test summary info ====\n"
        "SKIPPED [1] tests/example.py:5: missing permission\n"
        "2 passed, 1 skipped, 1 warning in 0.04s\n"
    )

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command == ["pytest", "-q", "tests/my file.py"]
        return subprocess.CompletedProcess(command, 0, stdout=output)

    monkeypatch.setattr(subprocess, "run", run)
    assert main([name, "pytest", "-q", "--", "tests/my file.py"]) == 0

    report = capsys.readouterr().out
    assert f"OK {name} (" in report
    assert "2 passed, 1 skipped, 1 warning" in report
    assert (
        "tests/example.py:23\n  UserWarning: old option\n    use_new_option()" in report
    )
    assert "missing permission" not in report
    assert "[100%]" not in report


def test_arch_shows_warnings_but_hides_informational_clones(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    output = "⚠ Found 1 clone (informational)\nwarning: missing config\n"

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command == ["pyscn", "check"]
        return subprocess.CompletedProcess(command, 0, stdout=output)

    monkeypatch.setattr(subprocess, "run", run)
    assert main(["arch", "pyscn", "check", "--"]) == 0
    report = capsys.readouterr().out
    assert "warning: missing config" in report
    assert "clone" not in report


def test_final_check_continues_independent_stages_and_reports_failures(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[list[str]] = []

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if len(calls) == 1:
            return subprocess.CompletedProcess(command, 4)
        if "README.md" in command:
            return subprocess.CompletedProcess(command, 2, stdout="broken link\n")
        return subprocess.CompletedProcess(command, 0, stdout="routine output\n")

    monkeypatch.setattr(subprocess, "run", run)
    assert main(["check-all"]) == 1

    report = capsys.readouterr().out
    assert "broken link" in report
    assert "routine output" not in report
    assert "workflows=4" in report
    assert "README.md=2" in report
    assert any("md-check" in " ".join(call) for call in calls)
    assert any("CHANGELOG.md" in call for call in calls)
    assert all("lint" not in " ".join(call) for call in calls)
