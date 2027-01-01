"""Set up a disposable Atlas workspace and a private Codex home for live cases."""

import json
import os
import shutil
from collections.abc import Generator, Iterator
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import shorten
from uuid import uuid4

import pytest

from tests.evals import ROOT
from tests.evals.checks import Evaluate
from tests.evals.codex.runner import GRADE, run_codex
from tests.evals.trace import Record


@pytest.fixture
def atlas(atlas_source: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    # Windows TemporaryDirectory blocks Codex's sandbox user. Inherit the parent ACL.
    trial = ROOT / "work/tmp/evals" / uuid4().hex
    trial.mkdir(parents=True)
    try:
        root = shutil.copytree(atlas_source, trial / "atlas")
        # Stop ancestor discovery before the checkout's /work/ ignore rule.
        (root / ".git").mkdir()
        monkeypatch.delenv("MCP_WORKSPACE_ROOT", raising=False)
        monkeypatch.delenv("CODEX_WINDOWS_REGISTERED_CORE", raising=False)
        yield root
    finally:
        shutil.rmtree(trial)


@pytest.fixture
def codex_home(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Reuse the CLI login without loading the user's instructions or agents."""
    auth = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "auth.json"
    assert auth.is_file(), (
        "Sign in with codex login using file-based credential storage"
    )
    # Codex refuses to create its sandbox helpers under the OS temp directory.
    with TemporaryDirectory(dir=auth.parent, prefix="mdrefit-eval-") as directory:
        home = Path(directory)
        shutil.copyfile(auth, home / "auth.json")
        monkeypatch.setenv("CODEX_HOME", directory)
        yield home


@pytest.fixture
def evaluate(request: pytest.FixtureRequest, atlas: Path, codex_home: Path) -> Evaluate:
    return Evaluate(
        request.node.name.removeprefix("test_"),
        atlas,
        partial(run_codex, stash=request.node.stash),
    )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Include checks that run after Evaluate returns, even in discovery cases."""
    report = yield
    path = item.stash.get(GRADE, None)
    if report.when == "call" and path and not report.skipped:
        stats: Record = json.loads(path.read_bytes())
        stats["error"] = (
            shorten(call.excinfo.exconly(), width=300, placeholder="...")
            if call.excinfo
            else ""
        )
        path.write_text(json.dumps(stats, indent=2) + "\n", encoding="utf-8")
    return report
