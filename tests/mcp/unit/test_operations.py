"""MCP unit tests for operations."""

import pytest
from hypothesis import event, example, given
from pydantic import TypeAdapter, ValidationError

from mdrefit.domain.intents import Remove, Step
from mdrefit.domain.paths import VfsPath
from mdrefit.errors import (
    ConflictError,
    InputError,
    InputErrorCode,
    Reason,
)
from mdrefit.mcp.operations import McpEditOperation
from mdrefit.operations import expand_steps
from tests.assertions import raises_input
from tests.op_strategies import mcp_op_payloads

_MCP_OP_ADAPTER: TypeAdapter[McpEditOperation] = TypeAdapter(McpEditOperation)


def test_remove_expands_paths_in_order_including_duplicates() -> None:
    model = _MCP_OP_ADAPTER.validate_python(
        {"op": "remove", "paths": ["b.md", "a.md", "b.md"]}
    )
    a = Step(operation=Remove(target=VfsPath.parse("a.md")))
    b = Step(operation=Remove(target=VfsPath.parse("b.md")))
    assert expand_steps([model]) == (b, a, b)


@example(payload={"op": "patch", "path": "guide.md", "patch": "@@\n-old\n+new\n"})
@example(
    payload={
        "op": "copy",
        "paths": ["", ""],
        "destination": "",
        "before": None,
        "repair_links": False,
    }
)
@given(payload=mcp_op_payloads())
def test_validated_mcp_requests_expand_to_steps_or_typed_errors(
    payload: dict[str, object],
) -> None:
    """Validated MCP edit operations produce steps or raise typed validation/conflict errors."""
    try:
        model = _MCP_OP_ADAPTER.validate_python(payload)
        steps = expand_steps([model])
    except ValidationError, InputError:
        event("mcp_op:invalid")
        return
    except ConflictError as exc:
        reason = exc.reason
    else:
        event("mcp_op:valid")
        if model.op == "insert" or model.op == "patch":
            assert len(steps) == 1
        else:
            assert len(steps) == len(model.paths)
        return
    event("mcp_op:conflict")
    assert reason in (Reason.AMBIGUOUS, Reason.CONSTRAINT)


@pytest.mark.parametrize(
    "payload",
    [
        {"op": "remove", "paths": ["."]},
        {"op": "move", "paths": ["./"], "destination": "handbook.md"},
        {"op": "copy", "paths": [""], "destination": "out"},
    ],
    ids=["remove", "move", "copy"],
)
def test_operations_reject_workspace_root_source(payload: dict[str, object]) -> None:
    model = _MCP_OP_ADAPTER.validate_python(payload)
    with raises_input(InputErrorCode.INVALID_OPERATION):
        expand_steps([model])


def test_operation_paths_normalize_dot_and_dot_slash() -> None:
    from mdrefit.domain.intents import (
        Insert,
        Move,
        Patch,
        QuerySource,
        Remove,
        Update,
        UpdateScope,
    )
    from mdrefit.mcp.operations import PatchOp
    from mdrefit.operations import (
        ContentQuery,
        CopyOp,
        InsertOp,
        MoveOp,
        RemoveOp,
        UpdateOp,
    )

    assert ContentQuery(root=".", select=".title").to_source().root == VfsPath()
    assert ContentQuery(root="./.", select=".title").to_source().root == VfsPath()
    assert ContentQuery(root="./docs/a.md", select=".title").to_source().root == (
        VfsPath.parse("docs/a.md")
    )
    copy_root = expand_steps(
        [CopyOp(op="copy", paths=(".",), destination="./out", select=".path")]
    )
    assert isinstance(copy_root[0].operation, Insert)
    assert copy_root[0].operation.destination.path == VfsPath.parse("out")
    assert copy_root[0].operation.content == QuerySource(root=VfsPath(), select=".path")
    copy_rel = expand_steps(
        [CopyOp(op="copy", paths=("./a.md",), destination="out.md")]
    )
    assert isinstance(copy_rel[0].operation, Insert)
    assert copy_rel[0].operation.content == VfsPath.parse("a.md")
    move_rel = expand_steps([MoveOp(op="move", paths=("./a.md",), destination=".")])
    assert isinstance(move_rel[0].operation, Move)
    assert move_rel[0].operation.destination.path == VfsPath()
    assert move_rel[0].operation.source == VfsPath.parse("a.md")
    rm_rel = expand_steps([RemoveOp(op="remove", paths=("./a.md",))])
    assert isinstance(rm_rel[0].operation, Remove)
    assert rm_rel[0].operation.target == VfsPath.parse("a.md")
    insert, update, patch = expand_steps(
        [
            InsertOp(op="insert", destination="./", content="a"),
            UpdateOp(
                op="update",
                paths=("./a.md",),
                scope=UpdateScope.PROSE,
                old="a",
                new="b",
            ),
            PatchOp(op="patch", path="./a.md", patch="@@\n-old\n+new\n"),
        ]
    )
    assert isinstance(insert.operation, Insert)
    assert insert.operation.destination.path == VfsPath()
    assert isinstance(update.operation, Update)
    assert isinstance(patch.operation, Patch)
    assert update.operation.target == patch.operation.target == VfsPath.parse("a.md")
