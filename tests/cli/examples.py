"""Replay documented CLI workflows against isolated sample files."""

import json
import re
import shlex
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from tests.assertions import snapshot_tree
from tests.cli.helpers import DiskCli

if TYPE_CHECKING:
    from scripts.generate_docs import Workflow, WorkflowCatalogue, WorkflowStep

CATALOGUE = Path(__file__).resolve().parents[2] / "dev-docs/examples.yaml"
ATLAS = Path(__file__).resolve().parents[1] / "fixtures/workspace"


def example_cli(
    catalogue: WorkflowCatalogue, workflow: Workflow, root: Path
) -> DiskCli:
    """Use Atlas by default or materialize the same files shown in the tutorial."""
    if "workspace" not in workflow:
        return DiskCli(shutil.copytree(ATLAS, root))
    root.mkdir()
    for filename, text in catalogue["workspaces"][workflow["workspace"]][
        "files"
    ].items():
        if Path(filename).name != filename or filename == "..":
            raise ValueError(f"Expected a sample filename, got {filename!r}")
        (root / filename).write_bytes(text.encode())
    return DiskCli(root)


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


def _applied_files(name: str, original: dict[str, bytes]) -> dict[str, bytes]:
    """Specify the intended file edits independently of the preview and CLI output."""
    files = original.copy()
    if name == "tutorial":
        files["guide.md"] = files["guide.md"].replace(b"# Setup", b"# Installation")
        files["index.md"] = files["index.md"].replace(b"#setup)", b"#installation)")
    elif name == "move":
        _move_tutorials(files)
    elif name == "rename":
        files["docs/install.md"] = files.pop("docs/setup.md").replace(
            b"## Install\n", b"## Installation\n"
        )
        for path in ("README.md", "docs/guide.md"):
            files[path] = files[path].replace(
                b"setup.md#install", b"install.md#installation"
            )
    elif name == "contents":
        files["docs/setup.md"] = files["docs/setup.md"].replace(
            b"## Requirements\n",
            b"## Contents\n- [Requirements](#requirements)\n- [Install](#install)\n## Requirements\n",
        )
    else:
        raise AssertionError(f"Specify the expected files after applying {name!r}")
    return files


def _prepared_id(stdout: str, stderr: str) -> str | None:
    """Structured reviews carry their own ID. Selections identify the edit on stderr."""
    if stdout.startswith("{") and not stderr:
        return json.loads(stdout).get("edit_id")
    match = re.search(r"^Prepared (\S+)", stderr + "\n" + stdout, re.MULTILINE)
    return match[1] if match else None


def replay(
    name: str, workflow: Workflow, cli: DiskCli
) -> Iterator[tuple[WorkflowStep, str, str]]:
    """Check each step's effects before exposing its streams for comparison or refresh."""
    original = expected = snapshot_tree(cli.root)
    edit_id = ""
    state = None
    for step in workflow["steps"]:
        command = step["command"].replace("\\\n", "")
        assert edit_id or "EDIT_ID" not in command, (
            f"{name}: prepare an edit before {command}"
        )
        command = command.replace("EDIT_ID", edit_id)
        executable, action, *args = shlex.split(command)
        assert executable == "mdrefit", name
        assert action in {"query", "prepare", "apply", "undo"}, name
        code, stdout, stderr = cli.run(
            "--color", "never", action, *args, stdin=step.get("stdin", ""), is_tty=True
        )
        assert code.value == step.get("exit_code", 0), (command, stderr)

        if "after" in step:
            state = step["after"]
            expected = (
                _applied_files(name, original) if state == "committed" else original
            )
        assert snapshot_tree(cli.root) == expected, command
        history = cli.json("status")
        if state is None:
            assert history == [], command
        else:
            (row,) = history
            edit_id = edit_id or _prepared_id(stdout, stderr)
            assert edit_id, command
            assert row["edit_id"] == edit_id, command
            assert row["status"] == state, command
            stdout = stdout.replace(edit_id, "EDIT_ID")
            stderr = stderr.replace(edit_id, "EDIT_ID")
        if stdout.startswith(("diff --git ", "--- ")):
            # A blank context line contains one space. Keep the catalogue free of trailing spaces.
            stdout = re.sub(r"(?m)^ $", "", stdout)
        yield step, stdout, stderr
