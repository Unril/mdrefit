"""Replay documented CLI workflows against isolated sample files."""

import argparse
import os
import re
import shlex
import shutil
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import patch

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.scalarstring import (
    DoubleQuotedScalarString,
    LiteralScalarString,
    SingleQuotedScalarString,
)

from scripts.docs.workflows import CATALOGUE, Workflow, WorkflowStep, is_diff
from tests.assertions import snapshot_tree
from tests.cli.helpers import DiskCli

ATLAS = Path(__file__).resolve().parents[2] / "fixtures/workspace"


def _move_tutorials(files: dict[str, bytes]) -> None:
    """Specify the two directions of link repair for the published folder move."""
    for name in ("first-note.md", "index.md", "organize.md"):
        source = files.pop(f"docs/tutorials/{name}")
        files[f"guides/tutorials/{name}"] = re.sub(
            rb"\]\(\.\./(?!\.\./)", b"](../../docs/", source
        )
    for path in ("README.md", "notes/glossary.md"):
        files[path] = files[path].replace(b"docs/tutorials/", b"guides/tutorials/")
    for path in ("docs/index.md", "docs/operations.md"):
        files[path] = files[path].replace(b"](tutorials/", b"](../guides/tutorials/")
    for path in (
        "docs/concepts/index.md",
        "docs/concepts/notes.md",
        "docs/reference/index.md",
    ):
        files[path] = files[path].replace(
            b"](../tutorials/", b"](../../guides/tutorials/"
        )


def _rename_setup(files: dict[str, bytes]) -> None:
    files["docs/install.md"] = files.pop("docs/setup.md").replace(
        b"## Install\n", b"## Installation\n"
    )
    for path in ("README.md", "docs/guide.md"):
        files[path] = files[path].replace(
            b"setup.md#install", b"install.md#installation"
        )


def _insert_contents(files: dict[str, bytes]) -> None:
    files["docs/setup.md"] = files["docs/setup.md"].replace(
        b"## Requirements\n",
        b"## Contents\n- [Requirements](#requirements)\n- [Install](#install)\n## Requirements\n",
    )


def _applied_files(name: str, original: dict[str, bytes]) -> dict[str, bytes]:
    """Specify the intended file edits independently of the preview and CLI output."""
    files = original.copy()
    edit = {
        "move": _move_tutorials,
        "rename": _rename_setup,
        "contents": _insert_contents,
    }.get(name)
    if edit is None:
        raise AssertionError(f"Specify the expected files after applying {name!r}")
    edit(files)
    return files


@dataclass(frozen=True, kw_only=True)
class Output:
    stdout: str
    stderr: str


def normalize(stream: str, edit_id: str | None) -> str:
    """Encode the history ID and blank diff context lines for the catalogue."""
    if "{edit_id}" in stream:
        raise ValueError("The CLI emitted the reserved {edit_id} placeholder")
    if edit_id:
        stream = stream.replace(edit_id, "{edit_id}")
    if is_diff(stream):
        if re.search(r"(?m)^␠$", stream):
            raise ValueError("The CLI emitted the reserved blank context marker ␠")
        stream = re.sub(r"(?m)^ $", "␠", stream)
    return stream


def replay(name: str, steps: list[WorkflowStep]) -> list[Output]:
    """Run one example with independent Atlas files and history."""
    if not __debug__:
        raise RuntimeError("The workflow checks require Python assertions.")
    with (
        TemporaryDirectory() as temp,
        patch.dict(os.environ, MDREFIT_STATE_DIR=str(Path(temp) / "state")),
    ):
        cli = DiskCli(shutil.copytree(ATLAS, Path(temp) / "workspace"))
        try:
            return _steps(name, steps, cli)
        except Exception as error:
            error.add_note(f"While replaying example {name!r}")
            raise


def _steps(name: str, steps: list[WorkflowStep], cli: DiskCli) -> list[Output]:
    original = snapshot_tree(cli.root)
    outputs: list[Output] = []
    edit_id = None
    state = None
    for step in steps:
        command = step["command"].replace("\\\n", "")
        executable, action, *args = shlex.split(command)
        assert executable == "mdrefit", name
        assert action in {"query", "prepare", "apply", "undo"}, name
        if any(arg == "-1" or arg.startswith("-1/") for arg in args):
            assert edit_id, f"{name}: prepare an edit before {command}"
        code, stdout, stderr = cli.run(
            "--color", "never", action, *args, stdin=step.get("stdin", ""), is_tty=True
        )
        assert code.value == step.get("exit_code", 0), (command, stderr)

        state = step.get("after", state)
        expected = _applied_files(name, original) if state == "committed" else original
        assert snapshot_tree(cli.root) == expected, command
        history = cli.json("status")
        if state is None:
            assert history == [], command
        else:
            (row,) = history
            if edit_id is None:
                assert action == "prepare", command
                assert code.value == 0, command
                assert state == "pending", command
                edit_id = row["edit_id"]
                assert isinstance(edit_id, str), command
                assert re.fullmatch("[0-9a-f]{8}", edit_id), command
            assert row["edit_id"] == edit_id, command
            assert row["status"] == state, command
        outputs.append(
            Output(stdout=normalize(stdout, edit_id), stderr=normalize(stderr, edit_id))
        )
    return outputs


def scalar(stream: str) -> str:
    if not stream:
        return SingleQuotedScalarString("")
    if re.search(r"(?m)[ \t]$", stream):
        return DoubleQuotedScalarString(stream)
    return LiteralScalarString(stream)


def main() -> None:
    """Refresh only the selected streams after checking every selected workflow."""
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 320
    yaml.indent(mapping=2, sequence=4, offset=2)
    catalogue = yaml.load(CATALOGUE)
    examples: dict[str, Workflow] = catalogue["examples"]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("names", nargs="*", help="workflow names (default: all)")
    names: list[str] = parser.parse_args().names
    if missing := set(names).difference(examples):
        parser.error(f"Unknown workflows: {sorted(missing)}")
    for name in names or examples:
        steps = examples[name]["steps"]
        for step, output in zip(steps, replay(name, steps), strict=True):
            step["stdout"] = scalar(output.stdout)
            if output.stderr:
                step["stderr"] = scalar(output.stderr)
            else:
                step.pop("stderr", None)
            if "effect" in step:
                # The round-trip loader preserves key order and comments.
                cast("CommentedMap[str, object]", step).move_to_end("effect")
    buffer = StringIO()
    yaml.dump(catalogue, buffer)
    updated = buffer.getvalue()
    assert YAML(typ="safe", pure=True).load(updated) == catalogue
    CATALOGUE.write_text(updated, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
