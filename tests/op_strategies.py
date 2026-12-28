"""Shared Hypothesis strategies for Markdown text and edit operation payloads."""

from hypothesis import strategies as st

PLAIN_WORD = st.text(
    alphabet=st.sampled_from("abcdefghijklmnopqrstuvwxyz0123456789_-"),
    min_size=1,
    max_size=10,
)

_OP_TEXT = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789/_-# ", max_size=20)
_OP_PATHS = st.lists(_OP_TEXT, max_size=3)
_SELECT = st.sampled_from((".", ".[]", ".path", "")) | _OP_TEXT
_CONTENT = _OP_TEXT | st.fixed_dictionaries({"root": _OP_TEXT, "select": _SELECT})


def _update_payload(draw: st.DrawFn, *, include_cli_fields: bool) -> dict[str, object]:
    payload: dict[str, object] = {
        "op": "update",
        "paths": draw(_OP_PATHS),
        "scope": draw(
            st.sampled_from(("all", "prose", "body", "heading", "file_link"))
        ),
        "old": draw(st.none() | _OP_TEXT),
        "new": draw(_CONTENT),
        "repair_links": draw(st.none() | st.booleans()),
    }
    if include_cli_fields:
        payload["before_context"] = draw(st.none() | _OP_TEXT)
        payload["after_context"] = draw(st.none() | _OP_TEXT)
        payload["unique"] = draw(st.booleans())
    return payload


def _base_op_payload(
    draw: st.DrawFn,
    op: str,
    *,
    include_cli_fields: bool,
) -> dict[str, object]:
    if draw(st.integers(min_value=0, max_value=10)) == 0:
        return {"op": op, "unexpected_extra": 1}
    if op == "patch":
        return {
            "op": "patch",
            "path": draw(_OP_TEXT),
            "patch": draw(st.text(max_size=60)),
        }
    payload: dict[str, object]
    if op in ("move", "copy"):
        payload = {
            "op": op,
            "paths": draw(_OP_PATHS),
            "destination": draw(_OP_TEXT),
            "before": draw(st.none() | _OP_TEXT),
            "repair_links": draw(st.booleans()),
        }
        if op == "copy" and draw(st.booleans()):
            payload["select"] = draw(_SELECT)
    elif op == "insert":
        payload = {
            "op": op,
            "destination": draw(_OP_TEXT),
            "before": draw(st.none() | _OP_TEXT),
            "content": draw(_CONTENT),
            "repair_links": draw(st.booleans()),
        }
    elif op == "remove":
        payload = {"op": op, "paths": draw(_OP_PATHS)}
    else:
        payload = _update_payload(draw, include_cli_fields=include_cli_fields)
    if include_cli_fields:
        payload["include_ignored_glob"] = draw(st.none() | _OP_TEXT)
    return payload


@st.composite
def cli_op_payloads(draw: st.DrawFn) -> dict[str, object]:
    """Generate arbitrary CLI edit operation dicts including CLI-only fields."""
    op = draw(st.sampled_from(("move", "copy", "insert", "remove", "update")))
    return _base_op_payload(draw, op, include_cli_fields=True)


@st.composite
def mcp_op_payloads(draw: st.DrawFn) -> dict[str, object]:
    """Generate arbitrary lean MCP edit operation dicts (6 ops, no CLI-only fields)."""
    op = draw(st.sampled_from(("move", "copy", "insert", "remove", "update", "patch")))
    return _base_op_payload(draw, op, include_cli_fields=False)
