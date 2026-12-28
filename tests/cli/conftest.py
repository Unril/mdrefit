"""Real workspace fixture for CLI end-to-end tests."""

from pathlib import Path

import pytest

from .helpers import DiskCli


@pytest.fixture
def atlas_cli(atlas_dir: Path) -> DiskCli:
    return DiskCli(atlas_dir)
