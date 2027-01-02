"""Unit tests for the WSL test runner argument and invocation wiring."""

import shutil
import subprocess
from pathlib import Path

import pytest

from scripts import test_wsl


def test_build_pytest_args_defaults_and_doc_exclusions() -> None:
    clean, args = test_wsl.build_pytest_args([])

    assert clean is False
    assert args == [
        *test_wsl.DEFAULT_PYTEST_ARGS,
        *test_wsl.DOC_TEST_IGNORES,
        test_wsl.DOC_TEST_DESELECT,
        *test_wsl.DEFAULT_TARGETS,
    ]


def test_build_pytest_args_flags_without_targets_preserve_defaults() -> None:
    clean, args = test_wsl.build_pytest_args(["-n", "0", "-k", "symlink"])

    assert clean is False
    assert args == [
        *test_wsl.DEFAULT_PYTEST_ARGS,
        "-n",
        "0",
        "-k",
        "symlink",
        *test_wsl.DOC_TEST_IGNORES,
        test_wsl.DOC_TEST_DESELECT,
        *test_wsl.DEFAULT_TARGETS,
    ]


def test_build_pytest_args_explicit_target_omits_defaults_and_keeps_doc_exclusions() -> (
    None
):
    clean, args = test_wsl.build_pytest_args(["tests/backend/test_publication.py"])

    assert clean is False
    assert args == [
        *test_wsl.DEFAULT_PYTEST_ARGS,
        "tests/backend/test_publication.py",
        *test_wsl.DOC_TEST_IGNORES,
        test_wsl.DOC_TEST_DESELECT,
    ]


def test_build_pytest_args_normalizes_windows_target_and_strips_clean() -> None:
    clean, args = test_wsl.build_pytest_args(
        ["--clean", r"tests\backend\test_publication.py::test_perm"]
    )

    assert clean is True
    assert args == [
        *test_wsl.DEFAULT_PYTEST_ARGS,
        "tests/backend/test_publication.py::test_perm",
        *test_wsl.DOC_TEST_IGNORES,
        test_wsl.DOC_TEST_DESELECT,
    ]


def test_build_pytest_args_keeps_explicitly_named_doc_test() -> None:
    _, args = test_wsl.build_pytest_args(["tests/cli/e2e/test_documented_skill.py"])

    assert args == [
        *test_wsl.DEFAULT_PYTEST_ARGS,
        "tests/cli/e2e/test_documented_skill.py",
    ]


def test_stage_name_is_deterministic(tmp_path: Path) -> None:
    prefix = "mdrefit-wsl-"
    first = test_wsl.stage_name(tmp_path)
    second = test_wsl.stage_name(tmp_path)

    assert first == second
    assert first.startswith(prefix)
    assert len(first.removeprefix(prefix)) == 8


def test_main_rejects_non_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_wsl.os, "name", "posix")

    with pytest.raises(SystemExit, match="just test"):
        test_wsl.main([])


def test_main_requires_wsl_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(_name: str) -> None:
        return None

    monkeypatch.setattr(test_wsl.os, "name", "nt")
    monkeypatch.setattr(shutil, "which", missing)

    with pytest.raises(SystemExit, match="wsl"):
        test_wsl.main([])


def test_main_invokes_wsl_and_returns_exit_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[list[str]] = []

    def find_wsl(name: str) -> str | None:
        return "C:/Windows/System32/wsl.exe" if name == "wsl" else None

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.append(command)
        return subprocess.CompletedProcess(command, 3)

    monkeypatch.setattr(test_wsl.os, "name", "nt")
    monkeypatch.setattr(shutil, "which", find_wsl)
    monkeypatch.setattr(subprocess, "run", run)

    code = test_wsl.main(["--clean", "-n", "0", "tests/backend/test_publication.py"])

    assert code == 3
    assert len(captured) == 1
    command = captured[0]
    assert command[:5] == ["C:/Windows/System32/wsl.exe", "--exec", "sh", "-eu", "-c"]
    assert 'stage="${XDG_CACHE_HOME:-$HOME/.cache}/$2"' in command[5]
    assert 'export TMPDIR="$stage/tmp"' in command[5]
    assert "rsync -rlt --delete" in command[5]
    assert "exec uv run --locked --group test pytest" in command[5]
    assert command[6:] == [
        "test_wsl",
        str(test_wsl.ROOT),
        test_wsl.stage_name(test_wsl.ROOT),
        "1",
        *test_wsl.DEFAULT_PYTEST_ARGS,
        "-n",
        "0",
        "tests/backend/test_publication.py",
        *test_wsl.DOC_TEST_IGNORES,
        test_wsl.DOC_TEST_DESELECT,
    ]
