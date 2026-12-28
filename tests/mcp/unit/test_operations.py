"""MCP unit tests for operations."""

from hypothesis import event, example, given
from pydantic import TypeAdapter, ValidationError

from mdrefit.domain.intents import Remove, Step
from mdrefit.domain.paths import VfsPath
from mdrefit.errors import (
    ConflictError,
    InputError,
    Reason,
)
from mdrefit.mcp.operations import McpEditOperation
from mdrefit.operations import expand_steps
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
        assert steps
        return
    event("mcp_op:conflict")
    assert reason in (Reason.AMBIGUOUS, Reason.CONSTRAINT)
