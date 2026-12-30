"""Replay documented CLI workflows against a disposable Project Atlas copy."""

import re
import shlex
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from tests.assertions import snapshot_tree
from tests.cli.helpers import DiskCli

if TYPE_CHECKING:
    from scripts.generate_docs import Workflow, WorkflowStep

CATALOGUE = Path(__file__).resolve().parents[2] / "dev-docs/examples.yaml"


def _applied_files(name: str, original: dict[str, bytes]) -> dict[str, bytes]:
    """Specify the intended file edits independently of the preview and CLI output."""
    files = original.copy()
    if name == "rename":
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


def replay(
    name: str, workflow: Workflow, cli: DiskCli
) -> Iterator[tuple[WorkflowStep, str, str]]:
    """Check each step's effects before exposing its streams for comparison or refresh."""
    original = expected = snapshot_tree(cli.root)
    edit_id = ""
    state = None
    for step in workflow["steps"]:
        command = step["command"].replace("\\\n", "")
        if "EDIT_ID" in command:
            assert edit_id, f"{name}: prepare an edit before {command}"
            command = command.replace("EDIT_ID", edit_id)
        executable, action, *args = shlex.split(command)
        assert executable == "mdrefit", name
        assert action in {"query", "prepare", "apply", "undo"}, name
        code, stdout, stderr = cli.run(action, *args)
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
            if not edit_id:
                edit_id = row["edit_id"]
                assert edit_id in stdout.split() or edit_id in stderr.split(), command
            assert row["edit_id"] == edit_id, command
            assert row["status"] == state, command
            stdout = stdout.replace(edit_id, "EDIT_ID")
            stderr = stderr.replace(edit_id, "EDIT_ID")
        if stdout.startswith("diff --git "):
            # A blank context line contains one space. Keep the catalogue free of trailing spaces.
            assert "\n\n" not in stdout, command
            stdout = re.sub(r"(?m)^ $", "", stdout)
        yield step, stdout, stderr
