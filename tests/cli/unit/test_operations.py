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
from mdrefit.domain.intents import Insert, QuerySource, Step, UpdateScope
from mdrefit.domain.paths import VfsDestination, VfsPath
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
        ({"op": "copy", "paths": "a.md", "destination": "b.md"}, "paths", "tuple_type"),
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


@pytest.mark.parametrize(
    "payload",
    [
        {"op": "move", "paths": ["a.md"], "destination": "b.md"},
        {"op": "copy", "paths": ["a.md"], "destination": "b.md"},
        {"op": "insert", "destination": "b.md", "content": "text"},
        {"op": "remove", "paths": ["a.md"]},
        {"op": "update", "paths": ["a.md"], "scope": "prose", "old": "a", "new": "b"},
    ],
    ids=["move", "copy", "insert", "remove", "update"],
)
def test_cli_operations_apply_ignore_overrides(payload: dict[str, object]) -> None:
    model = _CLI_OP_ADAPTER.validate_python({**payload, "include_ignored_glob": "*.md"})
    (step,) = expand_steps([model])
    assert step.include_ignored_glob == "*.md"


def test_expand_steps_rejects_nested_anchor() -> None:
    with raises_input(InputErrorCode.INVALID_PATH):
        expand_steps(
            [
                CliCopyOp(
                    op="copy", paths=("a.md",), destination="b.md", before="# A/## X"
                )
            ]
        )


def test_copy_and_generated_content_can_read_external_sources() -> None:
    copy = CliCopyOp(op="copy", paths=("../donor.md",), destination="local.md")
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
        CliMoveOp(op="move", paths=("../donor.md",), destination="local.md"),
        CliMoveOp(op="move", paths=("local.md",), destination="/donor.md"),
        CliCopyOp(op="copy", paths=("local.md",), destination="C:/docs"),
    ],
    ids=["move-source", "move-destination", "copy-destination"],
)
def test_transfers_reject_external_write_paths(
    operation: CliMoveOp | CliCopyOp,
) -> None:
    with raises_input(InputErrorCode.INVALID_PATH):
        expand_steps([operation])


def test_selected_copy_expands_one_query_per_source_in_order() -> None:
    copy = CliCopyOp(
        op="copy", paths=("b.md", "a.md"), destination="out.md", select=".body"
    )
    target = VfsDestination.parse("out.md")
    assert expand_steps([copy]) == tuple(
        Step(
            operation=Insert(
                content=QuerySource(root=VfsPath.parse(path), select=".body"),
                destination=target,
            )
        )
        for path in ("b.md", "a.md")
    )


def test_selected_copy_rejects_empty_expression() -> None:
    with pytest.raises(ValidationError) as error:
        CliCopyOp(op="copy", paths=("a.md",), destination="out.md", select="")
    (issue,) = error.value.errors()
    assert issue["loc"] == ("select",)
    assert issue["type"] == "string_too_short"


def test_operation_rejects_empty_paths() -> None:
    with pytest.raises(ValidationError, match="at least 1"):
        CliMoveOp(op="move", paths=(), destination="b.md")


@pytest.mark.parametrize(
    ("field", "replacement"), [("paths", ("c.md",)), ("select", ".title")]
)
def test_operation_and_nested_query_are_frozen(field: str, replacement: object) -> None:
    operation = CliUpdateOp(
        op="update",
        paths=("a.md",),
        scope=UpdateScope.BODY,
        new=ContentQuery(root="b.md", select=".body"),
    )
    assert isinstance(operation.new, ContentQuery)
    model = operation if field == "paths" else operation.new
    with pytest.raises(ValidationError, match="frozen_instance"):
        setattr(model, field, replacement)


@pytest.mark.parametrize(
    "bad_update",
    [
        CliUpdateOp(
            op="update",
            paths=("a.md",),
            scope=UpdateScope.FILE_LINK,
            old="x.md",
            new="y.md",
            unique=True,
        ),
        CliUpdateOp(
            op="update",
            paths=("a.md",),
            scope=UpdateScope.FILE_LINK,
            old="",
            new="y.md",
        ),
        CliUpdateOp(
            op="update",
            paths=("a.md",),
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
    assert model.paths == ("a.md", "b.md")
    assert model.model_dump(mode="json")["paths"] == ["a.md", "b.md"]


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
