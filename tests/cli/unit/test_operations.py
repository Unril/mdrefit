"""CLI unit tests for operations."""

import pytest
from hypothesis import event, given
from pydantic import TypeAdapter, ValidationError

from mdrefit.cli.operations import (
    CliCopyOp,
    CliEditOperation,
    CliInsertOp,
    CliMoveOp,
    CliUpdateOp,
)
from mdrefit.domain.intents import Insert, QuerySource, UpdateScope
from mdrefit.domain.paths import VfsPath
from mdrefit.errors import InputError, InputErrorCode
from mdrefit.operations import ContentQuery, expand_steps
from tests.assertions import raises_input
from tests.op_strategies import cli_op_payloads

_CLI_OP_ADAPTER: TypeAdapter[CliEditOperation] = TypeAdapter(CliEditOperation)


@pytest.mark.parametrize(
    ("payload", "field", "error"),
    [
        (
            {"op": "move", "paths": ["a.md"], "destination": "b.md", "typo": 1},
            "typo",
            "extra_forbidden",
        ),
        ({"op": "copy", "paths": "a.md", "destination": "b.md"}, "paths", "list_type"),
    ],
)
def test_cli_operation_rejects_extra_fields_and_scalar_paths(
    payload: dict[str, object], field: str, error: str
) -> None:
    with pytest.raises(ValidationError) as caught:
        _CLI_OP_ADAPTER.validate_python(payload)
    (issue,) = caught.value.errors()
    assert issue["loc"] == (payload["op"], field)
    assert issue["type"] == error


def test_expand_steps_rejects_nested_anchor() -> None:
    with raises_input(InputErrorCode.INVALID_PATH):
        expand_steps(
            [
                CliCopyOp(
                    op="copy", paths=["a.md"], destination="b.md", before="# A/## X"
                )
            ]
        )


def test_copy_and_generated_content_can_read_external_sources() -> None:
    copy = CliCopyOp(op="copy", paths=["../donor.md"], destination="local.md")
    insert = CliInsertOp(
        op="insert",
        destination="local.md",
        content=ContentQuery(root="/notes.md", select=".body"),
    )
    copied, generated = expand_steps([copy, insert])
    assert isinstance(copied.operation, Insert)
    assert copied.operation.content == VfsPath.parse_read("../donor.md")
    assert isinstance(generated.operation, Insert)
    assert generated.operation.content == QuerySource(
        root=VfsPath.parse_read("/notes.md"), select=".body"
    )


@pytest.mark.parametrize(
    "operation",
    [
        CliMoveOp(op="move", paths=["../donor.md"], destination="local.md"),
        CliMoveOp(op="move", paths=["local.md"], destination="/donor.md"),
        CliCopyOp(op="copy", paths=["local.md"], destination="C:/docs"),
    ],
    ids=["move-source", "move-destination", "copy-destination"],
)
def test_transfers_reject_external_write_paths(
    operation: CliMoveOp | CliCopyOp,
) -> None:
    with raises_input(InputErrorCode.INVALID_PATH):
        expand_steps([operation])


def test_expand_steps_rejects_empty_paths() -> None:
    with pytest.raises(ValidationError, match="at least 1"):
        CliMoveOp(op="move", paths=[], destination="b.md")


@pytest.mark.parametrize(
    "bad_update",
    [
        CliUpdateOp(
            op="update",
            paths=["a.md"],
            scope=UpdateScope.FILE_LINK,
            old="x.md",
            new="y.md",
            unique=True,
        ),
        CliUpdateOp(
            op="update",
            paths=["a.md"],
            scope=UpdateScope.FILE_LINK,
            old="",
            new="y.md",
        ),
        CliUpdateOp(
            op="update",
            paths=["a.md"],
            scope=UpdateScope.PROSE,
            old="",
            new="y",
            before_context="",
            after_context="",
        ),
    ],
    ids=["file-link-unique", "file-link-empty-old", "prose-empty-old-and-context"],
)
def test_expand_steps_rejects_invalid_updates(bad_update: CliUpdateOp) -> None:
    """Reject unsupported update flag combinations before planning."""
    with raises_input(InputErrorCode.INVALID_OPERATION):
        expand_steps([bad_update])


def test_remove_parses_paths_in_order() -> None:
    model = _CLI_OP_ADAPTER.validate_python({"op": "remove", "paths": ["a.md", "b.md"]})
    assert model.op == "remove"
    assert model.paths == ["a.md", "b.md"]


@given(payload=cli_op_payloads())
def test_cli_edit_operation_model_to_steps_typed(payload: dict[str, object]) -> None:
    try:
        model = _CLI_OP_ADAPTER.validate_python(payload)
        steps = expand_steps([model])
    except ValidationError:
        event("rejected:validation")
        return
    except InputError:
        event("rejected:input")
        return
    event(f"accepted:{model.op}")
    assert len(steps) == (1 if model.op == "insert" else len(model.paths))
    assert all(
        step.include_ignored_glob == model.include_ignored_glob for step in steps
    )
