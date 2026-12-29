"""Profile selection for filtered benchmark runs."""

import json
import sys
from pathlib import Path

import pytest

from tests.benchmarks import hotspots


def test_filtered_profile_report_excludes_older_dumps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "work/tmp/benchmarks"
    directory.mkdir(parents=True)
    report = directory / "profile.json"
    report.write_text(
        json.dumps({"benchmarks": [{"name": "test_update[100]"}]}), encoding="utf-8"
    )
    (directory / "profile-test_earlier.prof").touch()
    current = directory / "profile-test_update[100].prof"
    current.touch()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["hotspots"])
    profiles: list[Path] = []
    monkeypatch.setattr(hotspots, "show_hotspots", profiles.append)
    hotspots.main()
    assert profiles == [current.relative_to(tmp_path)]
