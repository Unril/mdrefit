"""Isolated MCP unit tests using DI doubles with zero disk I/O and zero real Backend."""

import threading
from collections.abc import Awaitable, Callable
from datetime import timedelta
from types import SimpleNamespace
from typing import cast

import pytest
from fastmcp import Client, Context

from mdrefit.backend import (
    ApplyResult,
    ApplyStatus,
    EditBackend,
    EditResult,
    FileChangeStats,
    PreviewMode,
    WorkspaceInfo,
    WorkspaceRoots,
)
from mdrefit.domain.intents import Operation
from mdrefit.domain.paths import VfsEntry, VfsEntryKind, VfsPath, VirtualWorkspace
from mdrefit.domain.preview import PreviewOptions
from mdrefit.errors import (
    CommitError,
    ConflictError,
    EditId,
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
    create_server,
    discover_client_roots,
)
from mdrefit.persistence.store import TransactionSummary

from .helpers import call_error_payload, call_ok

_DEFAULT_PREVIEW = PreviewOptions()


class FakeWorkspace:
    """In-memory VirtualWorkspace double serving pre-canned Markdown documents."""

    def __init__(self, docs: dict[str, str]) -> None:
        self._docs = docs

    def resolve(
        self,
        path: VfsPath,
        *,
        on_skipped: Callable[[VfsPath, str], None] | None = None,
    ) -> VfsEntry | None:
        del on_skipped
        key = str(path)
        if not key:
            return VfsEntry(path, VfsEntryKind.DIRECTORY)
        if key in self._docs:
            return VfsEntry(path, VfsEntryKind.DOCUMENT, size=len(self._docs[key]))
        return None

    def list_children(
        self,
        path: VfsPath,
        *,
        include_ignored: bool = False,
        include_ignored_glob: str | None = None,
        exclude_globs: tuple[str, ...] = (),
        on_skipped: Callable[[VfsPath, str], None] | None = None,
        on_excluded: Callable[[VfsPath], None] | None = None,
    ) -> tuple[VfsEntry, ...]:
        del (
            include_ignored,
            include_ignored_glob,
            exclude_globs,
            on_skipped,
            on_excluded,
        )
        if str(path):
            return ()
        return tuple(
            VfsEntry(
                VfsPath.parse(name), VfsEntryKind.DOCUMENT, size=len(self._docs[name])
            )
            for name in sorted(self._docs)
        )

    def is_ignored(self, path: VfsPath) -> bool:
        del path
        return False

    def read_text(self, path: VfsPath) -> str:
        return self._docs[str(path)]

    def read_bytes(self, path: VfsPath) -> bytes:
        return self._docs[str(path)].encode("utf-8")


class FakeBackend:
    """In-memory EditBackend double recording invocations and returning stubbed results."""

    def __init__(
        self,
        workspace: VirtualWorkspace,
        *,
        label: str,
        calls: list[tuple[str, str, object]],
        error: MdrefitError | None = None,
    ) -> None:
        self._workspace = workspace
        self._label = label
        self._calls = calls
        self._error = error

    def open_workspace(self) -> VirtualWorkspace:
        return self._workspace

    def list_records(
        self, *, all_workspaces: bool = False
    ) -> tuple[TransactionSummary, ...]:
        del all_workspaces
        return ()

    def sweep_expired(
        self,
        *,
        older_than: timedelta | None = None,
        include_busy: bool = False,
        all_workspaces: bool = False,
        compact: bool = False,
    ) -> int:
        del older_than, include_busy, all_workspaces, compact
        return 0

    def prepare(
        self,
        *operations: Operation,
        include_ignored_glob: str | None = None,
        repair_links: bool = True,
        preview: PreviewOptions = _DEFAULT_PREVIEW,
    ) -> EditResult:
        self._calls.append(("prepare", self._label, (operations, preview.diff)))
        if self._error is not None:
            raise self._error
        del include_ignored_glob, repair_links
        return EditResult(
            edit_id=EditId("abcdef01"),
            mode=PreviewMode.PREVIEW,
            summary=f"preview:{self._label}",
            diff="",
            warnings=("warn-1",),
            stats=FileChangeStats(modified=1),
            replacements=1,
            diff_stats="+1 -1 lines",
        )

    def preview_transaction(
        self,
        edit_id: EditId,
        *,
        preview: PreviewOptions = _DEFAULT_PREVIEW,
    ) -> EditResult:
        self._calls.append(
            ("preview_transaction", self._label, (str(edit_id), preview.diff))
        )
        if self._error is not None:
            raise self._error
        return EditResult(
            edit_id=edit_id,
            mode=PreviewMode.UNDO_PREVIEW,
            summary=f"undo_preview:{self._label}",
            diff="",
            warnings=(),
            stats=FileChangeStats(modified=1),
            replacements=1,
            diff_stats="+1 -1 lines",
        )

    def apply(self, edit_id: EditId) -> ApplyResult:
        self._calls.append(("apply", self._label, str(edit_id)))
        if self._error is not None:
            raise self._error
        return ApplyResult(
            edit_id=edit_id,
            status=ApplyStatus.APPLIED,
            stats=FileChangeStats(modified=1),
            replacements=1,
            warnings=(),
        )

    def undo(self, edit_id: EditId) -> ApplyResult:
        self._calls.append(("undo", self._label, str(edit_id)))
        if self._error is not None:
            raise self._error
        return ApplyResult(
            edit_id=edit_id,
            status=ApplyStatus.UNDONE,
            stats=FileChangeStats(modified=1),
            warnings=(),
        )


def _make_deps(
    workspaces: dict[str, dict[str, str]],
    *,
    default_workspace: str | None = None,
    fallback_workspace: str | None = None,
    fallback_source: str = "cwd",
    error: MdrefitError | None = None,
) -> tuple[McpDependencies, list[tuple[str, str, object]]]:
    calls: list[tuple[str, str, object]] = []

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


async def test_workspace_conversation_scope_and_per_call_override() -> None:
    """Overrides isolate by conversation_id, and per-call workspace wins without mutating state."""
    workspaces = {
        "/ws/default": {"d.md": "# D\n"},
        "/ws/a": {"a.md": "# A\n\n[ok](a.md)\n"},
        "/ws/b": {"b.md": "# B\n\n[bad](missing.md) [ext](https://example.com)\n"},
    }
    deps, calls = _make_deps(workspaces, fallback_workspace="/ws/default")
    server = create_server(deps)
    meta_a = {"antigravity.google/conversation_id": "conv-a"}
    meta_b = {"antigravity.google/conversation_id": "conv-b"}

    async with Client(server) as client:
        await call_ok(client, "workspace", {"path": "/ws/a"}, meta=meta_a)
        await call_ok(client, "workspace", {"path": "/ws/b"}, meta=meta_b)

        assert (await call_ok(client, "workspace", meta=meta_a))["workspace"] == "/ws/a"
        assert (await call_ok(client, "workspace", meta=meta_b))["workspace"] == "/ws/b"
        assert (await call_ok(client, "workspace"))["workspace"] == "/ws/default"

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
        reset_a = await call_ok(client, "workspace", {"reset": True}, meta=meta_a)
        assert reset_a["workspace"] == "/ws/default"
        assert (await call_ok(client, "workspace", meta=meta_b))["workspace"] == "/ws/b"

    recorded = {(op, label) for op, label, _ in calls}
    assert ("prepare", "/ws/b") in recorded
    assert ("preview_transaction", "/ws/b") in recorded
    assert ("apply", "/ws/b") in recorded
    assert ("undo", "/ws/b") in recorded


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
    server = create_server(deps)
    workspace_tool = await server.get_tool("workspace")
    assert workspace_tool is not None

    fake_ctx = SimpleNamespace(request_context=None, lifespan_context={})
    fn = cast(
        Callable[..., Awaitable[dict[str, object]]],
        getattr(workspace_tool, "fn"),  # noqa: B009
    )
    updated = await fn(fake_ctx, path="/ws/a")
    assert updated["workspace"] == "/ws/a"
    assert updated["override_active"] is True
    fake_ctx_fresh = SimpleNamespace(request_context=None, lifespan_context={})
    inspected = await fn(fake_ctx_fresh)
    assert inspected["workspace"] == "/ws/a"
    assert inspected["override_active"] is True
