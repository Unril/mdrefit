"""Real workspace fixture for CLI end-to-end tests."""

from pathlib import Path

import pytest

from .helpers import DiskCli


@pytest.fixture
def atlas_cli(atlas_dir: Path) -> DiskCli:
    return DiskCli(atlas_dir)


@pytest.fixture
def guide_cli(tmp_path: Path) -> DiskCli:
    root = tmp_path / "ws"
    (root / "docs").mkdir(parents=True)
    (root / "docs/guide.md").write_bytes(
        b"# Guide\n\nIntro line.\n\n## Alpha\n\nOld alpha.\n"
    )
    return DiskCli(root)
