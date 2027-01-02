"""Generate replacement text from query results and verify the applied bytes."""

from pathlib import Path

from mdrefit.cli import ExitCode
from tests.cli.helpers import DiskCli


def test_generated_index_and_section_refresh_retain_forward_sources(
    tmp_path: Path,
) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "setup.md").write_bytes(b"# Setup\n")
    (tmp_path / "index.md").write_bytes(b"# Guides\nOld\n# Notes\nKeep\n")
    cli = DiskCli(tmp_path)
    links = "traverse_fs | documents | md_link"
    copy = ("copy", "docs/setup.md", "--to", "backup.md")
    generate = ("copy", "docs", "-s", links, "--to", r".\lists\new.md")
    refresh = (
        "update",
        "index.md/# Guides",
        "--scope",
        "body",
        "--from",
        ".\\docs\\",
        "-s",
        links,
    )
    preview = cli.json(
        "prepare", *copy, "+", *generate, "+", *refresh, "--result", ".operations[]"
    )
    expected = [
        "copy: docs/setup.md -> backup.md",
        "generate: docs -> lists/new.md",
        "update: index.md/# Guides (from docs)",
    ]
    assert preview["items"] == expected
    edit_id = preview["edit_id"]
    cli.text("apply", edit_id)
    assert (tmp_path / "backup.md").read_bytes() == b"# Setup\n"
    assert (tmp_path / "lists/new.md").read_bytes() == b"[setup.md](../docs/setup.md)"
    assert (
        tmp_path / "index.md"
    ).read_bytes() == b"# Guides\n[setup.md](docs/setup.md)\n# Notes\nKeep\n"
    inverse = cli.json("query", edit_id, "-s", ".operations[]")
    assert inverse["mode"] == "undo_preview"
    assert inverse["items"] == expected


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


def test_generated_insert_and_copy_reject_empty_stream_but_accept_explicit_empty_string(
    tmp_path: Path,
) -> None:
    guide = tmp_path / "guide.md"
    guide.write_bytes(b"# Guide\n")
    cli = DiskCli(tmp_path)

    for cmd in (
        ("prepare", "insert", "out.md", "--from", "guide.md", "-s", "empty"),
        ("prepare", "copy", "guide.md", "--to", "out.md", "-s", "empty"),
    ):
        code, _, err = cli.run(*cmd)
        assert code is ExitCode.INVALID_INPUT
        assert "no results" in err
    assert cli.json("status") == []

    cli.text("prepare", "copy", "guide.md", "--to", "out.md", "-s", '""')
    cli.text("apply", "-1")
    assert (tmp_path / "out.md").read_bytes() == b""
