"""Resolve workspace roots and locate global state and lock paths under ~/.mdrefit/."""

import hashlib
import os
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Literal

from ..errors import StorageError, StorageErrorCode

__all__ = [
    "DEFAULT_STATE_DB_NAME",
    "LOCKS_DIR_NAME",
    "STATE_DIR_ENV",
    "WORKSPACE_ROOT_ENV",
    "WorkspaceInfo",
    "WorkspaceSource",
    "canonical_workspace_key",
    "discover_workspace",
    "explicit_workspace",
    "global_state_dir",
    "lock_file_path",
    "lock_path_for_key",
    "resolve_cli_workspace",
    "safe_resolve_dir",
    "state_db_path",
    "workspace_key_for_resolved_root",
]

WORKSPACE_ROOT_ENV: str = "MCP_WORKSPACE_ROOT"
STATE_DIR_ENV: str = "MDREFIT_STATE_DIR"
DEFAULT_STATE_DB_NAME: str = "state.db"
LOCKS_DIR_NAME: str = "locks"

_WIN_ENCODED_DRIVE = re.compile(r"^file:///([A-Za-z])%3[Aa](?=/|$)", re.IGNORECASE)


class WorkspaceSource(StrEnum):
    """Selection rule that resolved the active workspace root."""

    ARGUMENT = "argument"
    OVERRIDE = "override"
    SERVER = "server"
    ENV = "env"
    CLIENT = "client"
    CLIENT_CWD = "client_cwd"
    CWD = "cwd"


type ExplicitWorkspaceSource = Literal[
    WorkspaceSource.ARGUMENT,
    WorkspaceSource.OVERRIDE,
    WorkspaceSource.SERVER,
]


def _checked_workspace_dir(resolved: Path, *, explicit: bool = False) -> Path:
    """Validate that a candidate workspace root exists, is a directory, and is not a filesystem root."""
    if resolved == resolved.parent:
        message = (
            "Workspace root cannot be a filesystem root."
            if explicit
            else (
                "Workspace root resolved to a filesystem root. Server cwd is misconfigured. "
                f"Open a project or set {WORKSPACE_ROOT_ENV}."
            )
        )
        raise StorageError(StorageErrorCode.INVALID_WORKSPACE, message)
    if not resolved.is_dir():
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            f"Workspace does not exist or is not a directory: {resolved}",
        )
    return resolved


def _normalize_client_root(raw: str) -> Path:
    """Convert a client root path or `file://` URI (decoding Windows drive colons) into a Path."""
    if "\0" in raw:
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            "Client workspace paths must be absolute directories.",
        )
    if raw[:7].lower() == "file://":
        normalized = _WIN_ENCODED_DRIVE.sub(r"file:///\1:", "file://" + raw[7:])
        try:
            return Path.from_uri(normalized)
        except ValueError as error:
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                f"Invalid client workspace URI: {raw!r}",
            ) from error
    return Path(raw)


def safe_resolve_dir(path: Path) -> Path:
    """Resolve a candidate workspace path, translating NUL/OS/ValueError to INVALID_WORKSPACE."""
    if "\0" in str(path):
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            "Workspace path must not contain NUL characters.",
        )
    try:
        return path.resolve()
    except (OSError, ValueError) as error:
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            f"Invalid workspace path: {path}",
        ) from error


def _resolve_explicit_dir(
    directory: Path | str,
    *,
    explicit: bool,
    label: str,
    require_absolute: bool = False,
) -> Path:
    """Expand and validate an explicit path or environment workspace override."""
    raw = str(directory)
    if not raw.strip():
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            "Workspace path must not be empty.",
        )
    try:
        expanded = Path(directory).expanduser()
    except (RuntimeError, ValueError) as error:
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            f"Cannot expand {label}. Set it to an absolute directory.",
        ) from error
    if require_absolute and not expanded.is_absolute():
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            f"Workspace path from {label} must be an absolute directory (or start with '~').",
        )
    return _checked_workspace_dir(safe_resolve_dir(expanded), explicit=explicit)


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkspaceInfo:
    """An existing canonical directory and the selection rule shown by MCP."""

    root: Path
    source: WorkspaceSource


def explicit_workspace(
    path: str,
    *,
    source: ExplicitWorkspaceSource,
    require_absolute: bool = False,
    label: str = "workspace",
) -> WorkspaceInfo:
    """Validate a selected root and retain its origin for workspace inspection."""
    root = _resolve_explicit_dir(
        path, explicit=True, label=label, require_absolute=require_absolute
    )
    return WorkspaceInfo(root=root, source=source)


def resolve_cli_workspace(argument: str | None) -> WorkspaceInfo:
    """Prefer --workspace, including relative paths, over the environment and cwd."""
    if argument is not None:
        return explicit_workspace(
            argument, source=WorkspaceSource.ARGUMENT, label="--workspace"
        )
    return discover_workspace()


def discover_workspace(client_roots: tuple[str, ...] = ()) -> WorkspaceInfo:
    """Prefer the environment, then resolve client hints or the working directory."""
    if override := os.environ.get(WORKSPACE_ROOT_ENV):
        return WorkspaceInfo(
            root=_resolve_explicit_dir(
                override, explicit=False, label=WORKSPACE_ROOT_ENV
            ),
            source=WorkspaceSource.ENV,
        )
    if not client_roots:
        return WorkspaceInfo(
            root=_checked_workspace_dir(safe_resolve_dir(Path.cwd())),
            source=WorkspaceSource.CWD,
        )
    paths = [_normalize_client_root(root) for root in client_roots]
    if any(not path.is_absolute() or "\0" in str(path) for path in paths):
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            "Client workspace paths must be absolute directories.",
        )
    resolved = {safe_resolve_dir(path) for path in paths}
    if len(resolved) == 1:
        return WorkspaceInfo(
            root=_checked_workspace_dir(resolved.pop()),
            source=WorkspaceSource.CLIENT,
        )
    cwd = safe_resolve_dir(Path.cwd())
    if cwd in resolved:
        return WorkspaceInfo(
            root=_checked_workspace_dir(cwd), source=WorkspaceSource.CLIENT_CWD
        )
    raise StorageError(
        StorageErrorCode.INVALID_WORKSPACE,
        f"Multiple client workspaces. Set {WORKSPACE_ROOT_ENV} to select one.",
    )


def canonical_workspace_key(root: Path) -> str:
    """Resolve a workspace alias before computing its shared lock and SQLite key."""
    return workspace_key_for_resolved_root(safe_resolve_dir(root))


def workspace_key_for_resolved_root(root: Path) -> str:
    """Normalize case on Windows without looking up an already resolved root again."""
    return os.path.normcase(str(root))


def global_state_dir() -> Path:
    """Return the global `~/.mdrefit` state directory (overridable via `MDREFIT_STATE_DIR`)."""
    override = os.environ.get(STATE_DIR_ENV)
    if override is not None and not override.strip():
        raise StorageError(
            StorageErrorCode.STORE_ERROR, f"{STATE_DIR_ENV} cannot be blank."
        )
    try:
        base = (
            Path(override).expanduser()
            if override is not None
            else Path.home() / ".mdrefit"
        )
        return base.resolve()
    except (OSError, RuntimeError, ValueError) as error:
        raise StorageError(
            StorageErrorCode.STORE_ERROR, f"Cannot resolve state directory: {error}"
        ) from error


def state_db_path() -> Path:
    """Return the global SQLite transaction database path (`~/.mdrefit/state.db`)."""
    return global_state_dir() / DEFAULT_STATE_DB_NAME


def lock_file_path(root: Path) -> Path:
    """Return the persistent 0-byte OS lock anchor path under `~/.mdrefit/locks/<sha256>.lock`."""
    return lock_path_for_key(canonical_workspace_key(root))


def lock_path_for_key(key: str) -> Path:
    """Hash the stored key without consulting a potentially changed workspace."""
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return global_state_dir() / LOCKS_DIR_NAME / f"{digest}.lock"
