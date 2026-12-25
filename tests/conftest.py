from pathlib import Path

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--installed",
        action="store_true",
        help="Build/install and test release artifacts",
    )
    parser.addoption(
        "--dist-dir", help="Use prebuilt wheel and sdist from this directory"
    )


@pytest.fixture(autouse=True)
def _isolate_mdrefit_state_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep every test isolated from the user's real ~/.mdrefit/ state directory."""
    monkeypatch.setenv("MDREFIT_STATE_DIR", str(tmp_path / "mdrefit-state"))
