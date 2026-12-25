import os
import shutil
from importlib.util import find_spec
from pathlib import Path

import pytest
from hypothesis import HealthCheck, Verbosity, settings

pytest.register_assert_rewrite(
    "tests.assertions",
    "tests.backend.support",
    "tests.cli.helpers",
    "tests.mcp.helpers",
)

ATLAS_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "workspace"

os.environ.setdefault("HYPOTHESIS_CROSSHAIR_MAX_UNINTERESTING_ITERATIONS", "20")

# The autouse _isolate_mdrefit_state_dir fixture is function-scoped.
# @given tests needing real directories must create a fresh tempfile.TemporaryDirectory() per example.
_COMMON_SUPPRESS = [HealthCheck.function_scoped_fixture]

settings.register_profile(
    "dev",
    max_examples=50,
    stateful_step_count=12,
    deadline=None,
    suppress_health_check=_COMMON_SUPPRESS,
)
settings.register_profile(
    "ci",
    max_examples=150,
    stateful_step_count=16,
    deadline=None,
    derandomize=True,
    print_blob=True,
    suppress_health_check=_COMMON_SUPPRESS,
)
settings.register_profile(
    "hypofuzz",
    backend="hypofuzz",
    max_examples=1000,
    stateful_step_count=24,
    deadline=None,
    suppress_health_check=_COMMON_SUPPRESS,
)
if find_spec("hypothesis_crosshair_provider") is not None:
    settings.register_profile(
        "crosshair",
        backend="crosshair",
        max_examples=50,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow, *_COMMON_SUPPRESS],
    )
settings.register_profile(
    "debug",
    max_examples=10,
    stateful_step_count=8,
    deadline=None,
    verbosity=Verbosity.verbose,
    suppress_health_check=_COMMON_SUPPRESS,
)
settings.load_profile(os.getenv("HYPOTHESIS_PROFILE", "dev"))


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--installed",
        action="store_true",
        help="Build/install and test release artifacts",
    )
    parser.addoption(
        "--dist-dir", help="Use prebuilt wheel and sdist from this directory"
    )


@pytest.fixture
def atlas_dir(tmp_path: Path) -> Path:
    """Copy the shared Atlas fixture workspace into a fresh temporary directory."""
    root = tmp_path / "atlas"
    shutil.copytree(ATLAS_FIXTURE, root)
    return root


@pytest.fixture(autouse=True)
def _isolate_mdrefit_state_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep every test isolated from the user's real ~/.mdrefit/ state directory."""
    monkeypatch.setenv("MDREFIT_STATE_DIR", str(tmp_path / "mdrefit-state"))
