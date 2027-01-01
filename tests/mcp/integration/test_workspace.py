"""MCP integration tests for workspace."""

import threading
from pathlib import Path
from typing import override

import purejq
import pytest
from fastmcp import Client
from inline_snapshot import Is, snapshot

from mdrefit.backend import EditBackend, WorkspaceInfo, WorkspaceSource
from mdrefit.common import EditRef
from mdrefit.domain.intents import Step, Update, UpdateScope
from mdrefit.domain.paths import VfsPath
from mdrefit.domain.workspace import VirtualWorkspace
from mdrefit.mcp import (
    McpDependencies,
    create_server,
)
from mdrefit.mcp.workspace import McpWorkspace
from mdrefit.query import QueryRoot, VfsQuery
from tests.fakes import FakeBackend, PrepareCall, snapshot_workspace
from tests.mcp.helpers import call_error_payload, call_ok
from tests.mcp.integration.dependencies import make_deps


async def test_workspace_override_lasts_until_server_lifespan_ends() -> None:
    deps, _ = make_deps({"/ws/a": {}, "/ws/b": {}}, fallback_workspace="/ws/a")
    server = create_server(deps, workspace_tool=True)
    async with server.lifespan_context():
        async with Client(server) as client:
            selected = await call_ok(
                client,
                "workspace",
                {"path": "/ws/b"},
                meta={"antigravity.google/conversation_id": "   "},
            )
            assert selected["scope"] == "default"
            assert selected["override_active"]
        async with Client(server) as next_client:
            assert await call_ok(next_client, "workspace") == selected
    async with Client(server) as restarted:
        reset = await call_ok(restarted, "workspace")
        assert reset["workspace"] == str(Path("/ws/a"))
        assert reset["override_active"] is False


async def test_workspace_tool_get_set_reset_and_error_isolation() -> None:
    """workspace inspects unresolved/resolved roots, persists set, guards errors, and resets."""
    workspaces = {
        "/ws/a": {"a.md": "# A\n\n[ok](a.md)\n"},
        "/ws/b": {"b.md": "# B\n\n[miss](nope.md)\n"},
    }
    deps, _ = make_deps(workspaces, fallback_workspace=None)
    server = create_server(deps, workspace_tool=True)

    async with Client(server) as client:
        unresolved = await call_ok(client, "workspace")
        assert unresolved == snapshot(
            {
                "workspace": None,
                "source": "unresolved",
                "override_active": False,
                "scope": "default",
                "error": "INVALID_WORKSPACE: No workspace configured.",
            }
        )

        updated = await call_ok(client, "workspace", {"path": "/ws/a"})
        assert updated == snapshot(
            {
                "workspace": Is(str(Path("/ws/a"))),
                "source": "override",
                "override_active": True,
                "scope": "default",
                "error": None,
            }
        )

        bad_set = await call_error_payload(client, "workspace", {"path": "/ws/missing"})
        assert bad_set == snapshot(
            {
                "error": "StorageError",
                "code": "INVALID_WORKSPACE",
                "message": "INVALID_WORKSPACE: Unknown workspace: /ws/missing",
            }
        )

        combo = await call_error_payload(
            client, "workspace", {"path": "/ws/b", "reset": True}
        )
        assert combo == snapshot(
            {
                "error": "InputError",
                "code": "INVALID_OPERATION",
                "message": "INVALID_OPERATION: Cannot combine 'path' and 'reset=True'.",
            }
        )

        still_a = await call_ok(client, "workspace")
        assert still_a == updated

        cleared = await call_ok(client, "workspace", {"reset": True})
        assert cleared == unresolved


async def test_workspace_conversation_override_applies_independently() -> None:
    """Workspace overrides isolate cleanly by conversation_id and reset independently."""
    workspaces = {
        "/ws/default": {"d.md": "# D\n"},
        "/ws/a": {"a.md": "# A\n"},
        "/ws/b": {"b.md": "# B\n"},
    }
    deps, _ = make_deps(workspaces, fallback_workspace="/ws/default")
    server = create_server(deps, workspace_tool=True)
    meta_a = {"antigravity.google/conversation_id": "conv-a"}
    meta_b = {"antigravity.google/conversation_id": "conv-b"}

    async with Client(server) as client:
        active_a = await call_ok(client, "workspace", {"path": "/ws/a"}, meta=meta_a)
        active_b = await call_ok(client, "workspace", {"path": "/ws/b"}, meta=meta_b)
        default = await call_ok(
            client, "workspace", meta={"antigravity.google/conversation_id": "  "}
        )
        assert default["scope"] == "default"
        assert not default["override_active"]
        assert active_a == snapshot(
            {
                "workspace": Is(str(Path("/ws/a"))),
                "source": "override",
                "override_active": True,
                "scope": "conv-a",
                "error": None,
            }
        )
        assert active_b == snapshot(
            {
                "workspace": Is(str(Path("/ws/b"))),
                "source": "override",
                "override_active": True,
                "scope": "conv-b",
                "error": None,
            }
        )
        assert await call_ok(client, "workspace", meta=meta_a) == active_a
        assert await call_ok(client, "workspace", meta=meta_b) == active_b
        assert await call_ok(client, "workspace") == snapshot(
            {
                "workspace": Is(str(Path("/ws/default"))),
                "source": "cwd",
                "override_active": False,
                "scope": "default",
                "error": None,
            }
        )

        reset_a = await call_ok(client, "workspace", {"reset": True}, meta=meta_a)
        assert reset_a == snapshot(
            {
                "workspace": Is(str(Path("/ws/default"))),
                "source": "cwd",
                "override_active": False,
                "scope": "conv-a",
                "error": None,
            }
        )
        assert await call_ok(client, "workspace", meta=meta_b) == active_b


async def test_workspace_per_call_override_does_not_mutate_session() -> None:
    """Per-call workspace routes query/edit calls to that root without mutating stored override."""
    workspaces = {
        "/ws/default": {"d.md": "# D\n"},
        "/ws/a": {"a.md": "# A\n\n[ok](a.md)\n"},
        "/ws/b": {"b.md": "# B\n\n[bad](missing.md) [ext](https://example.com)\n"},
    }
    deps, calls = make_deps(workspaces, fallback_workspace="/ws/default")
    server = create_server(deps, workspace_tool=True)
    meta_a = {"antigravity.google/conversation_id": "conv-a"}

    async with Client(server) as client:
        stored = await call_ok(client, "workspace", {"path": "/ws/a"}, meta=meta_a)

        vfs_page = await call_ok(
            client,
            "query",
            {"select": ".children[].path", "workspace": "/ws/b"},
            meta=meta_a,
        )
        assert vfs_page["items"] == ["b.md"]

        broken = await call_ok(
            client,
            "query",
            {"select": ".audit.broken[]", "workspace": "/ws/b"},
            meta=meta_a,
        )
        assert broken["meta"]["total"] == 1

        preview = await call_ok(
            client,
            "prepare_edit",
            {
                "operations": [
                    {
                        "op": "update",
                        "paths": ["b.md/# B"],
                        "scope": "body",
                        "new": "New body.\n",
                    }
                ],
                "workspace": str(Path("/ws/b")),
            },
            meta=meta_a,
        )
        assert preview["mode"] == "preview"

        repreview = await call_ok(
            client,
            "query",
            {"root": "abcdef01", "workspace": "/ws/b"},
            meta=meta_a,
        )
        assert repreview["mode"] == "preview"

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
        assert await call_ok(client, "workspace", meta=meta_a) == stored

    step = Step(
        operation=Update(
            target=VfsPath.parse("b.md/# B"), scope=UpdateScope.BODY, new="New body.\n"
        )
    )
    assert calls == [
        ("open_workspace", "/ws/b", None),
        ("open_workspace", "/ws/b", None),
        (
            "prepare",
            "/ws/b",
            PrepareCall(
                steps=(step,),
                select=None,
                patch=False,
                max_lines=None,
                limit=100,
                max_page_bytes=32_768,
                max_noop_examples=5,
            ),
        ),
        (
            "query",
            "/ws/b",
            (
                QueryRoot(ref=EditRef("abcdef01")),
                VfsQuery(limit=100, max_page_bytes=32768),
            ),
        ),
        ("apply", "/ws/b", "abcdef01"),
        ("undo", "/ws/b", "abcdef01"),
    ]


async def test_mcp_tools_offload_blocking_work_to_worker_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Workspace access, jq compilation and backend calls run off the event loop."""
    loop_thread = threading.get_ident()
    events: list[str] = []

    def observe(action: str) -> None:
        assert threading.get_ident() != loop_thread, action
        events.append(action)

    compile_jq = purejq.compile

    def observe_compile(source: str) -> purejq.Program:
        observe("compile")
        return compile_jq(source)

    monkeypatch.setattr(purejq, "compile", observe_compile)

    def resolve(roots: McpWorkspace) -> WorkspaceInfo:
        del roots
        observe("resolve")
        return WorkspaceInfo(root=Path("/ws/a"), source=WorkspaceSource.SERVER)

    def open_ws(roots: WorkspaceInfo) -> VirtualWorkspace:
        del roots
        observe("open_workspace")
        return snapshot_workspace({"a.md": "# A\n\nBody.\n"})

    class WorkerCalls(list[tuple[str, str | None, object]]):
        @override
        def append(self, item: tuple[str, str | None, object], /) -> None:
            observe(item[0])
            super().append(item)

    backend_calls = WorkerCalls()

    def open_be(roots: WorkspaceInfo) -> EditBackend:
        del roots
        observe("open_backend")
        return FakeBackend(
            label="/ws/a",
            calls=backend_calls,
            edit_id="abcdef01",
        )

    deps = McpDependencies(
        open_workspace=open_ws,
        open_backend=open_be,
        resolve_workspace=resolve,
        default_workspace="/ws/a",
    )
    server = create_server(deps, workspace_tool=True)
    async with Client(server) as client:
        await call_ok(client, "workspace")
        await call_ok(client, "workspace", {"path": "/ws/a"})
        await call_ok(client, "query", {"select": ".children[].path"})
        await call_ok(
            client,
            "prepare_edit",
            {
                "operations": [
                    {
                        "op": "update",
                        "paths": ["a.md/# A"],
                        "scope": "body",
                        "old": "Body.",
                        "new": "Updated.",
                    }
                ]
            },
        )
        await call_ok(client, "query", {"root": "abcdef01"})
        await call_ok(client, "apply_edit", {"edit_id": "abcdef01"})
        await call_ok(client, "undo_edit", {"edit_id": "abcdef01"})

    assert events == [
        "resolve",
        "resolve",
        "compile",
        "resolve",
        "open_workspace",
        "resolve",
        "open_backend",
        "prepare",
        "resolve",
        "open_backend",
        "query",
        "resolve",
        "open_backend",
        "apply",
        "resolve",
        "open_backend",
        "undo",
    ]
