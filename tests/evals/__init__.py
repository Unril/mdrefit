"""Opt-in Codex cases and offline checks for their trace reader."""

from pathlib import Path

import pytest

pytest.register_assert_rewrite("tests.evals.checks")

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "src/mdrefit/skills/mdrefit/SKILL.md"
MODEL = "gpt-6-luna"
EFFORT = "max"
