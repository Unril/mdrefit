"""Isolated MCP unit tests using shared DI doubles and operation schema fuzzing."""

import threading
from types import SimpleNamespace
from typing import cast

import pytest
from fastmcp import Client, Context
from hypothesis import event, example, given
from hypothesis import strategies as st
from pydantic import TypeAdapter, ValidationError

from mdrefit.backend import EditBackend, WorkspaceInfo, WorkspaceRoots
from mdrefit.domain.intents import Operation
from mdrefit.domain.paths import VirtualWorkspace
from mdrefit.domain.preview import PreviewOptions
from mdrefit.errors import (
    CommitError,
    ConflictError,
    InputError,
    InputErrorCode,
    MdrefitError,
    Reason,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from mdrefit.mcp import (
    McpDependencies,
    WorkspaceState,
    create_server,
    discover_client_roots,
)
from mdrefit.operations import McpEditOperation
from tests.fakes import FakeBackend, FakeWorkspace

from .helpers import call_error_payload, call_ok

_MCP_OP_ADAPTER: TypeAdapter[McpEditOperation] = TypeAdapter(McpEditOperation)
_OP_TEXT = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789/_-# ", max_size=20)
_OP_TARGET = _OP_TEXT | st.lists(_OP_TEXT, max_size=3)


def _make_deps(
    workspaces: dict[str, dict[str, str]],
    *,
    default_workspace: str | None = None,
    fallback_workspace: str | None = None,
    fallback_source: str = "cwd",
    error: MdrefitError | None = None,
) -> tuple[McpDependencies, list[tuple[str, str | None, object]]]:
    calls: list[tuple[str, str | None, object]] = []

    def resolve(roots: WorkspaceRoots) -> WorkspaceInfo:
        if roots.explicit is not None:
            if roots.explicit not in workspaces:
                raise StorageError(
                    StorageErrorCode.INVALID_WORKSPACE,
                    f"Unknown workspace: {roots.explicit}",
                )
            return WorkspaceInfo(root=roots.explicit, source="explicit")
        if roots.client is not None:
            clients = (
                (roots.client,)
                if isinstance(roots.client, str)
                else tuple(roots.client)
            )
            chosen = clients[0] if len(clients) == 1 else ""
            if chosen not in workspaces:
                raise StorageError(
                    StorageErrorCode.INVALID_WORKSPACE,
                    f"Unknown or ambiguous client root: {roots.client}",
                )
            return WorkspaceInfo(root=chosen, source="client")
        if fallback_workspace is None:
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                "No workspace configured.",
            )
        return WorkspaceInfo(root=fallback_workspace, source=fallback_source)

    def open_ws(roots: WorkspaceRoots) -> VirtualWorkspace:
        info = resolve(roots)
        calls.append(("open_workspace", info.root, None))
        return FakeWorkspace(workspaces[info.root])

    def open_be(roots: WorkspaceRoots) -> EditBackend:
        info = resolve(roots)
        return FakeBackend(
            FakeWorkspace(workspaces[info.root]),
            label=info.root,
            calls=calls,
            error=error,
            edit_id="abcdef01",
            summary=f"preview:{info.root}",
            undo_summary=f"undo_preview:{info.root}",
            diff="",
            undo_diff="",
            preview_warnings=("warn-1",),
            undo_warnings=(),
        )

    deps = McpDependencies(
        open_workspace=open_ws,
        open_backend=open_be,
        resolve_workspace=resolve,
        default_workspace=default_workspace,
    )
    return deps, calls


async def test_workspace_tool_get_set_reset_and_error_isolation() -> None:
    """workspace inspects unresolved/resolved roots, persists set, guards errors, and resets."""
    workspaces = {
        "/ws/a": {"a.md": "# A\n\n[ok](a.md)\n"},
        "/ws/b": {"b.md": "# B\n\n[miss](nope.md)\n"},
    }
    deps, _ = _make_deps(workspaces, fallback_workspace=None)
    server = create_server(deps)

    async with Client(server) as client:
        unresolved = await call_ok(client, "workspace")
        assert unresolved == {
            "workspace": None,
            "source": "unresolved",
            "override_active": False,
            "scope": "default",
            "error": "INVALID_WORKSPACE: No workspace configured.",
        }

        updated = await call_ok(client, "workspace", {"path": "/ws/a"})
        assert updated == {
            "workspace": "/ws/a",
            "source": "override",
            "override_active": True,
            "scope": "default",
            "error": None,
        }

        bad_set = await call_error_payload(client, "workspace", {"path": "/ws/missing"})
        assert bad_set["error"] == "StorageError"
        assert bad_set["code"] == "INVALID_WORKSPACE"

        combo = await call_error_payload(
            client, "workspace", {"path": "/ws/b", "reset": True}
        )
        assert combo["error"] == "InputError"
        assert combo["code"] == "INVALID_OPERATION"

        still_a = await call_ok(client, "workspace")
        assert still_a["workspace"] == "/ws/a"
        assert still_a["override_active"] is True

        cleared = await call_ok(client, "workspace", {"reset": True})
        assert cleared["workspace"] is None
        assert cleared["source"] == "unresolved"
        assert cleared["override_active"] is False


async def test_workspace_conversation_override_applies_independently() -> None:
    """Workspace overrides isolate cleanly by conversation_id and reset independently."""
    workspaces = {
        "/ws/default": {"d.md": "# D\n"},
        "/ws/a": {"a.md": "# A\n"},
        "/ws/b": {"b.md": "# B\n"},
    }
    deps, _ = _make_deps(workspaces, fallback_workspace="/ws/default")
    server = create_server(deps)
    meta_a = {"antigravity.google/conversation_id": "conv-a"}
    meta_b = {"antigravity.google/conversation_id": "conv-b"}

    async with Client(server) as client:
        await call_ok(client, "workspace", {"path": "/ws/a"}, meta=meta_a)
        await call_ok(client, "workspace", {"path": "/ws/b"}, meta=meta_b)

        assert (await call_ok(client, "workspace", meta=meta_a))["workspace"] == "/ws/a"
        assert (await call_ok(client, "workspace", meta=meta_b))["workspace"] == "/ws/b"
        assert (await call_ok(client, "workspace"))["workspace"] == "/ws/default"

        reset_a = await call_ok(client, "workspace", {"reset": True}, meta=meta_a)
        assert reset_a["workspace"] == "/ws/default"
        assert (await call_ok(client, "workspace", meta=meta_b))["workspace"] == "/ws/b"


async def test_workspace_per_call_override_does_not_mutate_session() -> None:
    """Per-call workspace routes query/edit calls to that root without mutating stored override."""
    workspaces = {
        "/ws/default": {"d.md": "# D\n"},
        "/ws/a": {"a.md": "# A\n\n[ok](a.md)\n"},
        "/ws/b": {"b.md": "# B\n\n[bad](missing.md) [ext](https://example.com)\n"},
    }
    deps, calls = _make_deps(workspaces, fallback_workspace="/ws/default")
    server = create_server(deps)
    meta_a = {"antigravity.google/conversation_id": "conv-a"}

    async with Client(server) as client:
        await call_ok(client, "workspace", {"path": "/ws/a"}, meta=meta_a)

        vfs_page = await call_ok(
            client,
            "query",
            {"heading_depth": 0, "select": ".path", "workspace": "/ws/b"},
            meta=meta_a,
        )
        assert vfs_page["items"] == ["b.md"]

        broken = await call_ok(
            client,
            "query",
            {"template": "broken_links", "workspace": "/ws/b"},
            meta=meta_a,
        )
        assert broken["meta"]["total"] == 1

        preview = await call_ok(
            client,
            "prepare_edit",
            {
                "operation": {
                    "op": "update",
                    "target": "b.md/# B",
                    "scope": "body",
                    "new": "New body.\n",
                },
                "workspace": "/ws/b",
            },
            meta=meta_a,
        )
        assert preview["summary"] == "preview:/ws/b"
        assert preview["mode"] == "preview"
        assert preview["warnings"] == ["warn-1"]

        repreview = await call_ok(
            client,
            "prepare_edit",
            {"edit_id": "abcdef01", "workspace": "/ws/b"},
            meta=meta_a,
        )
        assert repreview["mode"] == "undo_preview"

        applied = await call_ok(
            client,
            "apply_edit",
            {"edit_id": "abcdef01", "workspace": "/ws/b"},
            meta=meta_a,
        )
        assert applied["status"] == "applied"

        undone = await call_ok(
            client,
            "undo_edit",
            {"edit_id": "abcdef01", "workspace": "/ws/b"},
            meta=meta_a,
        )
        assert undone["status"] == "undone"
        assert (await call_ok(client, "workspace", meta=meta_a))["workspace"] == "/ws/a"

    recorded = {(op, label) for op, label, _ in calls}
    assert ("prepare", "/ws/b") in recorded
    assert ("preview_transaction", "/ws/b") in recorded
    assert ("apply", "/ws/b") in recorded
    assert ("undo", "/ws/b") in recorded
    by_op = {op: arg for op, label, arg in calls if label == "/ws/b"}
    assert by_op["apply"] == "abcdef01"
    assert by_op["undo"] == "abcdef01"
    preview_arg = cast(tuple[str, PreviewOptions], by_op["preview_transaction"])
    assert preview_arg[0] == "abcdef01"
    prep_ops = cast(
        tuple[tuple[Operation, ...], str | None, bool, PreviewOptions],
        by_op["prepare"],
    )[0]
    assert len(prep_ops) == 1


async def test_workspace_precedence_and_codex_roots() -> None:
    """Server pin beats Codex metadata, and discover_client_roots reads Codex metadata only."""
    workspaces = {"/ws/pin": {"p.md": "# P\n"}, "/ws/codex": {"c.md": "# C\n"}}
    deps, _ = _make_deps(workspaces, default_workspace="/ws/pin")
    server = create_server(deps)

    async with Client(server) as client:
        info = await call_ok(
            client,
            "workspace",
            meta={"x-codex-turn-metadata": {"workspaces": {"/ws/codex": {}}}},
        )
        assert info["workspace"] == "/ws/pin"
        assert info["source"] == "server"

        overridden = await call_ok(client, "workspace", {"path": "/ws/codex"})
        assert overridden["workspace"] == "/ws/codex"
        assert overridden["source"] == "override"

    empty_ctx = cast(Context, SimpleNamespace(request_context=None))
    assert discover_client_roots(empty_ctx) == ()

    codex_ctx = cast(
        Context,
        SimpleNamespace(
            request_context=SimpleNamespace(
                meta={"x-codex-turn-metadata": {"workspaces": {"/ws/codex": {}}}},
            )
        ),
    )
    assert discover_client_roots(codex_ctx) == ("/ws/codex",)

    uri_ctx = cast(
        Context,
        SimpleNamespace(
            request_context=SimpleNamespace(
                meta={
                    "x-codex-turn-metadata": {
                        "workspaces": {
                            "file://server/share/repo": {},
                            "FILE:///ws/codex": {},
                            "file://localhost/ws/local": {},
                        }
                    }
                }
            )
        ),
    )
    assert discover_client_roots(uri_ctx) == (
        "//server/share/repo",
        "/ws/codex",
        "/ws/local",
    )


async def test_mcp_tools_offload_blocking_work_to_worker_thread() -> None:
    """Read and edit tools execute synchronous backend/workspace work off the event loop."""
    loop_thread = threading.get_ident()
    observed_threads: list[int] = []

    def resolve(roots: WorkspaceRoots) -> WorkspaceInfo:
        del roots
        observed_threads.append(threading.get_ident())
        return WorkspaceInfo(root="/ws/a", source="explicit")

    def open_ws(roots: WorkspaceRoots) -> VirtualWorkspace:
        del roots
        observed_threads.append(threading.get_ident())
        return FakeWorkspace({"a.md": "# A\n\nBody.\n"})

    def open_be(roots: WorkspaceRoots) -> EditBackend:
        del roots
        observed_threads.append(threading.get_ident())
        return FakeBackend(
            FakeWorkspace({"a.md": "# A\n\nBody.\n"}),
            label="/ws/a",
            calls=[],
            edit_id="abcdef01",
            diff="",
            undo_diff="",
        )

    deps = McpDependencies(
        open_workspace=open_ws,
        open_backend=open_be,
        resolve_workspace=resolve,
        default_workspace="/ws/a",
    )
    server = create_server(deps)
    async with Client(server) as client:
        await call_ok(client, "workspace")
        await call_ok(client, "workspace", {"path": "/ws/a"})
        await call_ok(client, "query", {"heading_depth": 0})
        await call_ok(
            client,
            "prepare_edit",
            {
                "operation": {
                    "op": "update",
                    "target": "a.md/# A",
                    "scope": "body",
                    "old": "Body.",
                    "new": "Updated.",
                }
            },
        )
        await call_ok(client, "prepare_edit", {"edit_id": "abcdef01"})
        await call_ok(client, "apply_edit", {"edit_id": "abcdef01"})
        await call_ok(client, "undo_edit", {"edit_id": "abcdef01"})

    assert len(observed_threads) == 7
    assert all(tid != loop_thread for tid in observed_threads)


@pytest.mark.parametrize(
    ("error", "expected_type", "expected_code"),
    [
        (
            InputError(InputErrorCode.INVALID_QUERY, "bad jq"),
            "InputError",
            "INVALID_QUERY",
        ),
        (ConflictError(Reason.MISSING, "missing"), "ConflictError", "missing"),
        (
            TransactionError(
                TransactionCode.MANUAL_RECOVERY,
                "uncertain",
                reason=Reason.MODIFIED,
                uncertain_paths=("a.md",),
            ),
            "TransactionError",
            "MANUAL_RECOVERY",
        ),
        (
            CommitError("io fail", path="a.md", cleanup_warnings=("w",)),
            "CommitError",
            "WRITE_FAILED",
        ),
    ],
)
async def test_mcp_error_serialization_via_di_backend(
    error: MdrefitError, expected_type: str, expected_code: str
) -> None:
    """Typed MdrefitErrors raised by an injected EditBackend serialize cleanly as JSON."""
    deps, _ = _make_deps(
        {"/ws/a": {"a.md": "# A\n"}},
        fallback_workspace="/ws/a",
        error=error,
    )
    server = create_server(deps)
    async with Client(server) as client:
        payload = await call_error_payload(
            client, "apply_edit", {"edit_id": "abcdef01"}
        )
    assert payload["error"] == expected_type
    assert payload["code"] == expected_code
    if isinstance(error, TransactionError) and error.uncertain_paths:
        assert payload["uncertain_paths"] == ["a.md"]
    if isinstance(error, CommitError):
        assert payload["path"] == "a.md"
        assert payload["cleanup_warnings"] == ["w"]


async def test_workspace_override_survives_unentered_lifespan() -> None:
    """Fallback WorkspaceState persists overrides even if lifespan_context returns fresh {}."""
    deps, _ = _make_deps({"/ws/a": {"a.md": "# A\n"}}, fallback_workspace=None)
    fallback = WorkspaceState()
    fake_ctx = cast(Context, SimpleNamespace(request_context=None, lifespan_context={}))
    state = WorkspaceState.for_context(fake_ctx, fallback)
    updated = await state.set_override(deps, "default", "/ws/a")
    assert updated["workspace"] == "/ws/a"
    assert updated["override_active"] is True

    fake_ctx_fresh = cast(
        Context, SimpleNamespace(request_context=None, lifespan_context={})
    )
    state_fresh = WorkspaceState.for_context(fake_ctx_fresh, fallback)
    inspected = await state_fresh.inspect(fake_ctx_fresh, deps, "default")
    assert inspected["workspace"] == "/ws/a"
    assert inspected["override_active"] is True


@st.composite
def _mcp_op_payloads(draw: st.DrawFn) -> dict[str, object]:
    op = draw(st.sampled_from(("move", "copy", "insert", "remove", "update")))
    if draw(st.integers(min_value=0, max_value=10)) == 0:
        return {"op": op, "unexpected_extra": 1}
    if op == "move":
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
            return {"op": op, "items": items, "repair_links": draw(st.booleans())}
        return {
            "op": op,
            "source": draw(st.none() | _OP_TARGET),
            "destination": draw(st.none() | _OP_TEXT),
            "before": draw(st.none() | _OP_TEXT),
            "repair_links": draw(st.booleans()),
            "drop_donor_frontmatter": draw(st.booleans()),
        }
    if op == "copy":
        return {
            "op": op,
            "source": draw(_OP_TARGET),
            "destination": draw(_OP_TEXT),
            "before": draw(st.none() | _OP_TEXT),
            "repair_links": draw(st.booleans()),
        }
    if op == "insert":
        return {
            "op": op,
            "destination": draw(_OP_TEXT),
            "before": draw(st.none() | _OP_TEXT),
            "content": draw(_OP_TEXT),
            "repair_links": draw(st.booleans()),
        }
    if op == "remove":
        return {"op": op, "target": draw(_OP_TARGET)}
    return {
        "op": op,
        "target": draw(_OP_TARGET),
        "scope": draw(
            st.sampled_from(("all", "prose", "body", "heading", "file_link"))
        ),
        "old": draw(st.none() | _OP_TEXT),
        "new": draw(_OP_TEXT),
        "repair_links": draw(st.none() | st.booleans()),
    }


@example(
    payload={
        "op": "copy",
        "source": ["", ""],
        "destination": "",
        "before": None,
        "repair_links": False,
    }
)
@given(payload=_mcp_op_payloads())
def test_mcp_edit_operation_model_to_intents_typed(payload: dict[str, object]) -> None:
    """Validated MCP edit operations produce intents or raise typed validation/conflict errors."""
    intents: tuple[Operation, ...] | None = None
    conflict_reason: Reason | None = None
    failed_validation = False
    try:
        model = _MCP_OP_ADAPTER.validate_python(payload)
        intents = model.to_intents()
    except ValidationError, InputError:
        failed_validation = True
    except ConflictError as exc:
        conflict_reason = exc.reason
    if failed_validation:
        event("mcp_op:invalid")
        return
    if conflict_reason is not None:
        event("mcp_op:conflict")
        assert conflict_reason in (Reason.AMBIGUOUS, Reason.CONSTRAINT)
        return
    event("mcp_op:valid")
    assert intents is not None
    assert len(intents) >= 1
