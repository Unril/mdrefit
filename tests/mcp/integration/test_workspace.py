"""MCP integration tests for workspace."""

import threading
from pathlib import Path
from typing import override

from fastmcp import Client
from inline_snapshot import snapshot

from mdrefit.backend import EditBackend, WorkspaceInfo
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
from tests.fakes import FakeBackend, snapshot_workspace
from tests.mcp.helpers import call_error_payload, call_ok
from tests.mcp.integration.dependencies import make_deps


async def test_workspace_tool_get_set_reset_and_error_isolation() -> None:
    """workspace inspects unresolved/resolved roots, persists set, guards errors, and resets."""
    workspaces = {
        "/ws/a": {"a.md": "# A\n\n[ok](a.md)\n"},
        "/ws/b": {"b.md": "# B\n\n[miss](nope.md)\n"},
    }
    deps, _ = make_deps(workspaces, fallback_workspace=None)
    server = create_server(deps)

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
                "workspace": str(Path("/ws/a")),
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
    server = create_server(deps)
    meta_a = {"antigravity.google/conversation_id": "conv-a"}
    meta_b = {"antigravity.google/conversation_id": "conv-b"}

    async with Client(server) as client:
        active_a = await call_ok(client, "workspace", {"path": "/ws/a"}, meta=meta_a)
        active_b = await call_ok(client, "workspace", {"path": "/ws/b"}, meta=meta_b)
        assert active_a == snapshot(
            {
                "workspace": str(Path("/ws/a")),
                "source": "override",
                "override_active": True,
                "scope": "conv-a",
                "error": None,
            }
        )
        assert active_b == snapshot(
            {
                "workspace": str(Path("/ws/b")),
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
                "workspace": str(Path("/ws/default")),
                "source": "cwd",
                "override_active": False,
                "scope": "default",
                "error": None,
            }
        )

        reset_a = await call_ok(client, "workspace", {"reset": True}, meta=meta_a)
        assert reset_a == snapshot(
            {
                "workspace": str(Path("/ws/default")),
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
    server = create_server(deps)
    meta_a = {"antigravity.google/conversation_id": "conv-a"}

    async with Client(server) as client:
        stored = await call_ok(client, "workspace", {"path": "/ws/a"}, meta=meta_a)

        vfs_page = await call_ok(
            client,
            "query",
            {"heading_depth": 0, "select": ".children[].path", "workspace": "/ws/b"},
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
        assert await call_ok(client, "workspace", meta=meta_a) == stored

    step = Step(
        operation=Update(
            target=VfsPath.parse("b.md/# B"), scope=UpdateScope.BODY, new="New body.\n"
        )
    )
    assert calls == [
        ("open_workspace", "/ws/b", None),
        ("open_workspace", "/ws/b", None),
        ("prepare", "/ws/b", ((step,), None, False, None, 100)),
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


async def test_server_pin_beats_client_metadata_until_overridden() -> None:
    """A session override wins even when the server has pinned the workspace."""
    workspaces = {"/ws/pin": {"p.md": "# P\n"}, "/ws/codex": {"c.md": "# C\n"}}
    deps, _ = make_deps(workspaces, default_workspace="/ws/pin")
    server = create_server(deps)

    async with Client(server) as client:
        info = await call_ok(
            client,
            "workspace",
            meta={"x-codex-turn-metadata": {"workspaces": {"/ws/codex": {}}}},
        )
        assert info == snapshot(
            {
                "workspace": str(Path("/ws/pin")),
                "source": "server",
                "override_active": False,
                "scope": "default",
                "error": None,
            }
        )

        overridden = await call_ok(client, "workspace", {"path": "/ws/codex"})
        assert overridden == snapshot(
            {
                "workspace": str(Path("/ws/codex")),
                "source": "override",
                "override_active": True,
                "scope": "default",
                "error": None,
            }
        )


async def test_mcp_tools_offload_blocking_work_to_worker_thread() -> None:
    """Read and edit tools execute synchronous backend/workspace work off the event loop."""
    loop_thread = threading.get_ident()
    events: list[str] = []

    def observe(action: str) -> None:
        assert threading.get_ident() != loop_thread, action
        events.append(action)

    def resolve(roots: McpWorkspace) -> WorkspaceInfo:
        del roots
        observe("resolve")
        return WorkspaceInfo(root=Path("/ws/a"), source="server")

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
    server = create_server(deps)
    async with Client(server) as client:
        await call_ok(client, "workspace")
        await call_ok(client, "workspace", {"path": "/ws/a"})
        await call_ok(client, "query", {"heading_depth": 0})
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
