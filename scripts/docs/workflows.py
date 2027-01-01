"""Render replayable CLI examples in the order chosen by each Markdown page."""

import shlex
from typing import NotRequired, TypedDict

from ruamel.yaml import YAML

from scripts.docs.markdown import SOURCES, block

CATALOGUE = SOURCES / "cli-examples.yaml"


class WorkflowStep(TypedDict):
    command: str
    note: NotRequired[str]
    effect: NotRequired[str]
    stdin: NotRequired[str]
    excerpt: NotRequired[list[str]]
    exit_code: NotRequired[int]
    after: NotRequired[str]
    stdout: str
    stderr: NotRequired[str]


class Workflow(TypedDict):
    description: str
    steps: list[WorkflowStep]


def _printf(text: str) -> str:
    """Quote literal Markdown for a POSIX shell without interpreting its contents."""
    if not text.endswith("\n"):
        raise ValueError("Sample input must end with a newline")
    return "printf '%s\\n' " + shlex.join(text.split("\n")[:-1])


def is_diff(stream: str) -> bool:
    return stream.startswith(("diff --git ", "--- "))


def display_diff(stream: str) -> str:
    """Keep blank context lines visible without trailing Markdown whitespace."""
    return "\n".join("" if line == "␠" else line for line in stream.split("\n"))


def _guide_step(step: WorkflowStep) -> str:
    """Keep commands copyable separately from the exact output of each stream."""
    command = step["command"]
    if "stdin" in step:
        command = f"{_printf(step['stdin'])} | {command}"
    blocks = [step["note"]] if "note" in step else []
    blocks.append(block(command, "sh"))
    output = step["stdout"].replace("{edit_id}", "a1b2c3d4")
    title = "stdout"
    language = "text"
    if is_diff(output):
        language = "diff"
        output = display_diff(output)
    elif command.endswith("-F json"):
        language = "json"
    if excerpt := step.get("excerpt"):
        if missing := [key for key in excerpt if key not in output]:
            raise ValueError(f"{command}: missing excerpt text {missing}")
        output = "\n".join(
            line for line in output.splitlines() if any(key in line for key in excerpt)
        )
        title = "stdout (selected lines)"
    if output:
        blocks.append(block(output, language, title=title))
    if stderr := step.get("stderr"):
        blocks.append(block(stderr.replace("{edit_id}", "a1b2c3d4"), title="stderr"))
    if code := step.get("exit_code"):
        blocks.append(f"Expected exit code **{code}**.")
    if effect := step.get("effect"):
        blocks.append(effect)
    return "\n\n".join(blocks)


def _block(name: str, example: Workflow) -> str:
    if not example["steps"]:
        raise ValueError(f"{name}: empty example")
    blocks = [f"**{example['description']}**"]
    blocks.extend(_guide_step(step) for step in example["steps"])
    return "\n\n".join(blocks)


def catalogue() -> dict[str, Workflow]:
    return YAML(typ="safe", pure=True).load(CATALOGUE)["examples"]


def sections() -> dict[str, str]:
    """Render the reviewed expectations without running commands."""
    return {name: _block(name, item) for name, item in catalogue().items()}
