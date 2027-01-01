"""Raw and patch exports must be complete or leave stdout empty."""

from pathlib import Path

import pytest

from mdrefit.cli import ExitCode
from tests.cli.helpers import DiskCli


def test_raw_section_body_preserves_blank_lines_and_fences(tmp_path: Path) -> None:
    body = "\n```md\n## Example\n```\n\n"
    (tmp_path / "guide.md").write_bytes(f"# Guide\n{body}## Next\n".encode())
    code, out, err = DiskCli(tmp_path).run(
        "query", "guide.md/# Guide", "-s", ".body", "-F", "raw"
    )
    assert code is ExitCode.SUCCESS, err
    assert out == body


@pytest.mark.parametrize(
    ("statement", "valid"), [("raise ValueError()", True), ("if :", False)]
)
def test_export_python_body_for_compilation_without_execution(
    tmp_path: Path, statement: str, valid: bool
) -> None:
    source = f"```Python title\n---\ntitle: example\n---\n{statement}\n```\n"
    (tmp_path / "guide.md").write_bytes(source.encode())
    selector = '.all_code_blocks[] | select(.lang == "python") | .body'
    code, body, err = DiskCli(tmp_path).run(
        "query", "guide.md", "-s", selector, "-F", "raw"
    )
    assert code is ExitCode.SUCCESS, err
    assert body == statement + "\n"
    if valid:
        compile(body, "<stdin>", "exec")
    else:
        with pytest.raises(SyntaxError):
            compile(body, "<stdin>", "exec")


@pytest.mark.parametrize("diagram", ["graph TD\n  A --> B", "graph TD\n  A -->"])
def test_export_first_mermaid_block_with_configuration(
    tmp_path: Path, diagram: str
) -> None:
    content = f"---\ntitle: Example\n---\n{diagram}\n"
    source = f"~~~mermaid\n{content}~~~\n\n~~~mermaid\nother\n~~~\n"
    (tmp_path / "guide.md").write_bytes(source.encode())
    cli = DiskCli(tmp_path)
    args = ["query", "guide.md", "-F", "raw", "-s"]
    selector = '.all_code_blocks[] | select(.lang == "mermaid") | .code'
    code, out, err = cli.run(*args, f"first({selector})")
    assert code is ExitCode.SUCCESS, err
    assert out == content
    for selection in (
        selector,
        'first(.all_code_blocks[] | select(.lang == "py") | .code)',
    ):
        code, out, err = cli.run(*args, selection)
        assert code is ExitCode.INVALID_INPUT
        assert out == ""
        assert "exactly one scalar" in err


def test_large_raw_and_patch_exports_keep_the_entire_line(tmp_path: Path) -> None:
    line = "word " * 8000 + "end\n"
    (tmp_path / "long.md").write_bytes(line.encode())
    cli = DiskCli(tmp_path)
    assert cli.text("query", "long.md", "-F", "raw") == line
    patch = cli.text("prepare", "remove", "long.md", "-F", "patch")
    assert patch.endswith("-" + line)


def test_mixed_ending_warning_stays_out_of_patch_and_projected_raw(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.md").write_bytes(b"# Guide\r\n\nOld")
    cli = DiskCli(tmp_path)
    code, patch, err = cli.run(
        "prepare",
        "update",
        "a.md",
        "--scope",
        "prose",
        "--old",
        "Old",
        "--new",
        "New",
        "-F",
        "patch",
    )
    assert code is ExitCode.SUCCESS
    assert err.count("mixed line endings") == 1
    assert "mixed line endings" not in patch
    assert "+New\n" in patch
    code, raw, err = cli.run("query", "-1/a.md", "-F", "raw")
    assert code is ExitCode.SUCCESS
    assert raw == "# Guide\n\nNew"
    assert err.count("mixed line endings") == 1


@pytest.mark.parametrize("command", ["prepare", "query"])
def test_raw_export_refuses_multiple_strings(tmp_path: Path, command: str) -> None:
    (tmp_path / "a.md").write_bytes(b"# A\n")
    (tmp_path / "b.md").write_bytes(b"# B\n")
    if command == "prepare":
        (tmp_path / "out").mkdir()
        args = ["prepare", "copy", "a.md", "b.md", "--to", "out"]
    else:
        args = ["query"]

    flag = "--result" if command == "prepare" else "-s"
    code, out, err = DiskCli(tmp_path).run(*args, flag, '"a", "b"', "-F", "raw")
    assert code is ExitCode.INVALID_INPUT
    assert out == ""
    assert "exactly one scalar" in err
    if command == "prepare":
        assert DiskCli(tmp_path).json("status")[0]["edit_id"] in err


@pytest.mark.parametrize(
    "payload", [b"\x89PNG\xff", b"\x00\x01\x02"], ids=["invalid-utf8", "nul"]
)
def test_patch_refuses_binary_content_without_partial_output(
    tmp_path: Path, payload: bytes
) -> None:
    (tmp_path / "image.png").write_bytes(payload)
    cli = DiskCli(tmp_path)
    edit_id = cli.json("prepare", "copy", "image.png", "new.png")["edit_id"]

    code, out, err = cli.run("query", edit_id, "-F", "patch")
    assert code is ExitCode.INVALID_INPUT
    assert out == ""
    assert "new.png" in err
    assert "binary" in err
    assert err.lower().count("apply or undo by id") == 1
    assert edit_id in err
    assert not (tmp_path / "new.png").exists()

    cli.text("apply", edit_id)
    assert (tmp_path / "new.png").read_bytes() == payload


def test_projected_empty_directory_has_empty_text_listing(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    cli = DiskCli(tmp_path)
    edit_id = cli.json("prepare", "copy", "empty", "backup")["edit_id"]
    assert cli.text("query", f"{edit_id}/backup", "-F", "text") == ""


def test_patch_refuses_a_directory_only_change(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    cli = DiskCli(tmp_path)

    code, out, err = cli.run("prepare", "copy", "empty", "backup", "-F", "patch")
    assert code is ExitCode.INVALID_INPUT
    assert out == ""
    assert "directory" in err
    assert err.lower().count("apply or undo by id") == 1
    assert cli.json("status")[0]["edit_id"] in err


@pytest.mark.parametrize(
    ("leaf", "with_file"),
    [("", False), ("nested/empty", False), ("empty", True)],
    ids=["empty-root", "nested-empty", "mixed"],
)
def test_patch_refuses_partial_directory_move_before_and_after_apply(
    tmp_path: Path, leaf: str, *, with_file: bool
) -> None:
    (tmp_path / "old" / leaf).mkdir(parents=True)
    if with_file:
        (tmp_path / "old" / "a.md").write_bytes(b"hi\n")
    cli = DiskCli(tmp_path)
    edit_id = cli.json("prepare", "move", "old", "new")["edit_id"]
    patch = ("query", edit_id, "-F", "patch")

    code, out, err = cli.run(*patch)
    assert code is ExitCode.INVALID_INPUT, out
    assert out == ""
    assert "directory" in err

    cli.text("apply", edit_id)
    assert (tmp_path / "new" / leaf).is_dir()

    code, out, err = cli.run(*patch)
    assert code is ExitCode.INVALID_INPUT, out
    assert out == ""
    assert "directory" in err
