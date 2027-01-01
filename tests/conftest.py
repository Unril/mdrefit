import os
import shutil
from collections.abc import Iterator
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest
from hypothesis import HealthCheck, Verbosity, settings

pytest.register_assert_rewrite(
    "tests.assertions",
    "tests.backend.support",
    "tests.cli.helpers",
    "tests.cli.e2e.replay",
    "tests.mcp.helpers",
    "tests.smoke.installed_mcp",
)

os.environ.setdefault("HYPOTHESIS_CROSSHAIR_MAX_UNINTERESTING_ITERATIONS", "20")

settings.register_profile(
    "dev",
    max_examples=50,
    stateful_step_count=12,
    deadline=None,
)
settings.register_profile(
    "mutation", parent=settings.get_profile("dev"), derandomize=True
)
settings.register_profile(
    "ci",
    max_examples=150,
    stateful_step_count=16,
    deadline=None,
    derandomize=True,
    print_blob=True,
)
settings.register_profile(
    "hypofuzz",
    backend="hypofuzz",
    max_examples=1000,
    stateful_step_count=24,
    deadline=None,
)
if find_spec("hypothesis_crosshair_provider") is not None:
    settings.register_profile(
        "crosshair",
        backend="crosshair",
        max_examples=50,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow],
    )
settings.register_profile(
    "debug",
    max_examples=10,
    stateful_step_count=8,
    deadline=None,
    verbosity=Verbosity.verbose,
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


@pytest.fixture(scope="session")
def atlas_source() -> Path:
    """Read-only Atlas workspace shared by snapshots and disk copies."""
    return Path(__file__).resolve().parent / "fixtures" / "workspace"


@pytest.fixture
def atlas_dir(tmp_path: Path, atlas_source: Path) -> Path:
    """Copy the shared Atlas fixture workspace into a fresh temporary directory."""
    root = tmp_path / "atlas"
    shutil.copytree(atlas_source, root)
    return root


@pytest.fixture(scope="session")
def _state_parent() -> Iterator[Path]:
    """HypoFuzz runs fixtures after pytest releases its temporary path factory."""
    with TemporaryDirectory(prefix="mdrefit-state-") as directory:
        yield Path(directory)


@pytest.fixture(autouse=True)
def _isolate_mdrefit_state_dir(
    monkeypatch: pytest.MonkeyPatch, _state_parent: Path
) -> None:
    """Keep every test isolated from the user's real ~/.mdrefit/ state directory."""
    monkeypatch.setenv("MDREFIT_STATE_DIR", str(_state_parent / uuid4().hex))
