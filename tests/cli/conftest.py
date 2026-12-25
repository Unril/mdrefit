"""Shared fixtures for CLI unit tests."""

import pytest

from .helpers import MakeCli, build_cli_harness


@pytest.fixture
def make_cli() -> MakeCli:
    """Factory fixture producing in-memory CliHarness instances."""
    return build_cli_harness
