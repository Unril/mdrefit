"""Shared Hypothesis payload strategies for CLI and MCP edit operation schemas."""

from hypothesis import strategies as st

_OP_TEXT = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789/_-# ", max_size=20)
_OP_TARGET = _OP_TEXT | st.lists(_OP_TEXT, max_size=3)


def _move_payload(draw: st.DrawFn) -> dict[str, object]:
    if draw(st.booleans()):
        items = draw(
            st.lists(
                st.fixed_dictionaries(
                    {
                        "source": _OP_TEXT,
                        "destination": _OP_TEXT,
                        "before": st.none() | _OP_TEXT,
                    }
                ),
                max_size=3,
            )
        )
        return {"op": "move", "items": items, "repair_links": draw(st.booleans())}
    return {
        "op": "move",
        "source": draw(st.none() | _OP_TARGET),
        "destination": draw(st.none() | _OP_TEXT),
        "before": draw(st.none() | _OP_TEXT),
        "repair_links": draw(st.booleans()),
        "drop_donor_frontmatter": draw(st.booleans()),
    }


def _update_payload(draw: st.DrawFn, *, include_cli_fields: bool) -> dict[str, object]:
    payload: dict[str, object] = {
        "op": "update",
        "target": draw(_OP_TARGET),
        "scope": draw(
            st.sampled_from(("all", "prose", "body", "heading", "file_link"))
        ),
        "old": draw(st.none() | _OP_TEXT),
        "new": draw(_OP_TEXT),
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
            "target": draw(_OP_TEXT),
            "patch": draw(st.text(max_size=60)),
        }
    payload: dict[str, object]
    if op == "move":
        payload = _move_payload(draw)
    elif op == "copy":
        payload = {
            "op": op,
            "source": draw(_OP_TARGET),
            "destination": draw(_OP_TEXT),
            "before": draw(st.none() | _OP_TEXT),
            "repair_links": draw(st.booleans()),
        }
    elif op == "insert":
        payload = {
            "op": op,
            "destination": draw(_OP_TEXT),
            "before": draw(st.none() | _OP_TEXT),
            "content": draw(_OP_TEXT),
            "repair_links": draw(st.booleans()),
        }
    elif op == "remove":
        payload = {"op": op, "target": draw(_OP_TARGET)}
    else:
        payload = _update_payload(draw, include_cli_fields=include_cli_fields)
    if include_cli_fields:
        payload["include_ignored_glob"] = draw(st.none() | _OP_TEXT)
    return payload


@st.composite
def cli_op_payloads(draw: st.DrawFn) -> dict[str, object]:
    """Generate arbitrary CLI edit operation dicts including CLI-only fields."""
    op = draw(st.sampled_from(("move", "copy", "insert", "remove", "update", "patch")))
    return _base_op_payload(draw, op, include_cli_fields=True)


@st.composite
def mcp_op_payloads(draw: st.DrawFn) -> dict[str, object]:
    """Generate arbitrary lean MCP edit operation dicts (5 ops, no CLI-only fields)."""
    op = draw(st.sampled_from(("move", "copy", "insert", "remove", "update")))
    return _base_op_payload(draw, op, include_cli_fields=False)
