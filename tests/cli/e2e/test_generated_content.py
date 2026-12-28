"""Generate replacement text from query results and verify the applied bytes."""

from pathlib import Path

from mdrefit.cli import ExitCode
from tests.cli.helpers import DiskCli


def test_generated_heading_keeps_the_exact_value(tmp_path: Path) -> None:
    guide = tmp_path / "guide.md"
    guide.write_bytes(b"# Old\nKeep\n")
    cli = DiskCli(tmp_path)
    target = "guide.md/# Old"

    cli.text(
        "prepare",
        "update",
        target,
        "--scope",
        "heading",
        "--old",
        "Old",
        "--from",
        target,
        "-s",
        '"New"',
    )
    cli.text("apply", "-1")
    assert guide.read_bytes() == b"# New\nKeep\n"


def test_only_an_explicit_empty_string_can_clear_a_body(tmp_path: Path) -> None:
    guide = tmp_path / "guide.md"
    guide.write_bytes(b"# Guide\nKeep\n")
    cli = DiskCli(tmp_path)
    target = "guide.md/# Guide"
    command = (
        "prepare",
        "update",
        target,
        "--scope",
        "body",
        "--from",
        target,
        "-s",
    )

    code, _, err = cli.run(*command, "empty")
    assert code is ExitCode.INVALID_INPUT
    assert "no results" in err
    assert guide.read_bytes() == b"# Guide\nKeep\n"

    assert cli.json("status") == []

    cli.text(*command, '""')
    cli.text("apply", "-1")
    assert guide.read_bytes() == b"# Guide\n"
