"""In-memory collaborators for the real MCP adapter."""

from pathlib import Path

from mdrefit.backend import EditBackend, WorkspaceInfo
from mdrefit.domain.workspace import VirtualWorkspace
from mdrefit.errors import MdrefitError, StorageError, StorageErrorCode
from mdrefit.mcp import McpDependencies
from mdrefit.mcp.workspace import McpWorkspace
from tests.fakes import FakeBackend, snapshot_workspace

type Calls = list[tuple[str, str | None, object]]


def make_deps(
    workspaces: dict[str, dict[str, str]],
    *,
    default_workspace: str | None = None,
    fallback_workspace: str | None = None,
    error: MdrefitError | None = None,
) -> tuple[McpDependencies, Calls]:
    calls: Calls = []

    def resolve(inputs: McpWorkspace) -> WorkspaceInfo:
        if inputs.argument is not None:
            info = WorkspaceInfo(root=Path(inputs.argument), source="argument")
        elif inputs.override is not None:
            info = WorkspaceInfo(root=Path(inputs.override), source="override")
        elif inputs.server is not None:
            info = WorkspaceInfo(root=Path(inputs.server), source="server")
        elif fallback_workspace is not None:
            info = WorkspaceInfo(root=Path(fallback_workspace), source="cwd")
        else:
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE, "No workspace configured."
            )
        if info.root.as_posix() not in workspaces:
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                f"Unknown workspace: {info.root.as_posix()}",
            )
        return info

    def open_ws(info: WorkspaceInfo) -> VirtualWorkspace:
        key = info.root.as_posix()
        calls.append(("open_workspace", key, None))
        return snapshot_workspace(workspaces[key])

    def open_be(info: WorkspaceInfo) -> EditBackend:
        return FakeBackend(
            label=info.root.as_posix(),
            calls=calls,
            error=error,
            edit_id="abcdef01",
            preview_warnings=("warn-1",),
            undo_warnings=(),
        )

    return McpDependencies(
        open_workspace=open_ws,
        open_backend=open_be,
        resolve_workspace=resolve,
        default_workspace=default_workspace,
    ), calls
