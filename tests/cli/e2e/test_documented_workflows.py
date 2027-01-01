"""Verify the documented CLI workflows against Project Atlas."""

from io import StringIO

import pytest
from ruamel.yaml import YAML

from scripts.docs.workflows import WorkflowStep, catalogue
from tests.cli.e2e.replay import normalize, replay, scalar

EXAMPLES = catalogue()


@pytest.mark.parametrize("name", EXAMPLES)
def test_documented_workflow(name: str) -> None:
    steps = EXAMPLES[name]["steps"]
    for step, output in zip(steps, replay(name, steps), strict=True):
        assert output.stdout == step["stdout"], step["command"]
        assert output.stderr == step.get("stderr", ""), step["command"]


@pytest.mark.parametrize(
    ("stream", "expected"),
    [
        ("", ""),
        ('{"edit_id":"1234abcd"}\n', '{"edit_id":"{edit_id}"}\n'),
        ("deadbeef\n", "deadbeef\n"),
        ("ordinary\n \n", "ordinary\n \n"),
        ("diff --git a/x b/x\n \n \n-\n+\n", "diff --git a/x b/x\n␠\n␠\n-\n+\n"),
        ("--- a/x\n+++ b/x\n ", "--- a/x\n+++ b/x\n␠"),
        ("  indented\n\n", "  indented\n\n"),
    ],
)
def test_stream_snapshot(stream: str, expected: str) -> None:
    normalized = normalize(stream, "1234abcd")
    assert normalized == expected

    buffer = StringIO()
    YAML().dump({"stdout": scalar(normalized)}, buffer)
    assert YAML(typ="safe", pure=True).load(buffer.getvalue()) == {"stdout": expected}


@pytest.mark.parametrize("stream", ["{edit_id}", "diff --git a/x b/x\n␠\n"])
def test_reserved_markers_cannot_mask_cli_output(stream: str) -> None:
    with pytest.raises(ValueError, match="reserved"):
        normalize(stream, "1234abcd")


@pytest.mark.parametrize("reference", ["-1", "-1/docs/install.md"])
def test_recent_edit_requires_a_previous_prepare(reference: str) -> None:
    with pytest.raises(AssertionError, match="prepare an edit before"):
        replay("move", [{"command": f"mdrefit query {reference}", "stdout": ""}])


def test_replay_rejects_an_incomplete_rename() -> None:
    # This move succeeds, but skips the documented heading change and anchor repairs.
    steps: list[WorkflowStep] = [
        {
            "command": "mdrefit prepare move docs/setup.md docs/install.md",
            "stdout": "",
            "after": "pending",
        },
        {"command": "mdrefit apply -1", "stdout": "", "after": "committed"},
    ]
    with pytest.raises(AssertionError, match="mdrefit apply"):
        replay("rename", steps)
