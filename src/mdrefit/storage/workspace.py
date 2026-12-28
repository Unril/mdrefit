"""Resolve workspace paths and capture file revisions for guarded edits."""

# PEP 810 lazy imports (__lazy_modules__ stays compatible with pyscn).
__lazy_modules__ = ["igittigitt"]

import hashlib
import os
import re
import stat
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from ntpath import isreserved
from operator import attrgetter
from pathlib import Path
from typing import Literal, NewType

from cachetools import cachedmethod
from igittigitt import IgnoreParser
from more_itertools import unique_everseen

from ..common import check_file_size
from ..domain.paths import VfsPath, VfsPathPart
from ..domain.workspace import VfsEntryKind, VirtualWorkspace
from ..errors import (
    ConflictError,
    Reason,
    StorageError,
    StorageErrorCode,
)

__all__ = [
    "DEFAULT_STATE_DB_NAME",
    "LOCKS_DIR_NAME",
    "STATE_DIR_ENV",
    "WORKSPACE_ROOT_ENV",
    "FileIdentity",
    "FilePermissions",
    "FileRevision",
    "IgnoreCache",
    "McpWorkspace",
    "WorkspaceInfo",
    "canonical_workspace_key",
    "case_only_name_change",
    "directory_names",
    "disk_spelling",
    "ensure_real_directory",
    "global_state_dir",
    "has_exact_prefix",
    "is_symlink_or_junction",
    "lock_file_path",
    "lstat_rename_endpoint",
    "matches_disk_casing",
    "matches_read_spelling",
    "path_to_vfs",
    "read_current",
    "read_optional_current",
    "read_revision",
    "reject_symlink",
    "resolve_cli_workspace",
    "resolve_rename_path",
    "state_db_path",
    "vfs_to_path",
]

WORKSPACE_ROOT_ENV: str = "MCP_WORKSPACE_ROOT"
STATE_DIR_ENV: str = "MDREFIT_STATE_DIR"
DEFAULT_STATE_DB_NAME: str = "state.db"
LOCKS_DIR_NAME: str = "locks"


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


_WIN_ENCODED_DRIVE = re.compile(r"^file:///([A-Za-z])%3[Aa](?=/|$)", re.IGNORECASE)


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


def _safe_resolve(path: Path) -> Path:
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
    directory: Path | str, *, explicit: bool, require_absolute: bool = False
) -> Path:
    """Expand and validate an explicit path or environment workspace override."""
    raw = str(directory)
    if not raw.strip():
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            "Workspace path must not be empty.",
        )
    if "\0" in raw:
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            "Workspace path must not contain NUL characters.",
        )
    try:
        expanded = Path(directory).expanduser()
    except (RuntimeError, ValueError) as error:
        option = "--workspace" if explicit else WORKSPACE_ROOT_ENV
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            f"Cannot expand {option}. Set it to an absolute directory.",
        ) from error
    if require_absolute and not expanded.is_absolute():
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            "MCP workspace path must be an absolute directory (or start with '~').",
        )
    return _checked_workspace_dir(_safe_resolve(expanded), explicit=explicit)


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkspaceInfo:
    """An existing canonical directory and the selection rule shown by MCP."""

    root: Path
    source: Literal[
        "argument", "override", "server", "env", "client", "client_cwd", "cwd"
    ]


@dataclass(frozen=True, slots=True, kw_only=True)
class McpWorkspace:
    """Unvalidated workspace choices for one tool call, in priority order.

    The tool argument and scoped override must be absolute after expanding ~.
    The server startup option may be relative. Client roots are paths or file
    URIs from request metadata, used only when the environment has no override.
    """

    argument: str | None = None
    override: str | None = None
    server: str | None = None
    client_roots: tuple[str, ...] = ()

    def resolve(self) -> WorkspaceInfo:
        """Validate only the winning candidate. An invalid choice never falls through."""
        if self.argument is not None:
            return WorkspaceInfo(
                root=_resolve_explicit_dir(
                    self.argument, explicit=True, require_absolute=True
                ),
                source="argument",
            )
        if self.override is not None:
            return WorkspaceInfo(
                root=_resolve_explicit_dir(
                    self.override, explicit=True, require_absolute=True
                ),
                source="override",
            )
        if self.server is not None:
            return WorkspaceInfo(
                root=_resolve_explicit_dir(self.server, explicit=True), source="server"
            )
        return _default_workspace(self.client_roots)


def resolve_cli_workspace(argument: str | None) -> WorkspaceInfo:
    """Prefer --workspace, including relative paths, over the environment and cwd."""
    if argument is not None:
        return WorkspaceInfo(
            root=_resolve_explicit_dir(argument, explicit=True), source="argument"
        )
    return _default_workspace(())


def _default_workspace(client_roots: tuple[str, ...]) -> WorkspaceInfo:
    if override := os.environ.get(WORKSPACE_ROOT_ENV):
        return WorkspaceInfo(
            root=_resolve_explicit_dir(override, explicit=False), source="env"
        )
    if not client_roots:
        return WorkspaceInfo(
            root=_checked_workspace_dir(_safe_resolve(Path.cwd())), source="cwd"
        )
    paths = [_normalize_client_root(root) for root in client_roots]
    if any(not path.is_absolute() or "\0" in str(path) for path in paths):
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            "Client workspace paths must be absolute directories.",
        )
    if len(paths) == 1:
        return WorkspaceInfo(
            root=_checked_workspace_dir(_safe_resolve(paths[0])), source="client"
        )
    cwd = _safe_resolve(Path.cwd())
    if any(_safe_resolve(path) == cwd for path in paths):
        return WorkspaceInfo(root=_checked_workspace_dir(cwd), source="client_cwd")
    raise StorageError(
        StorageErrorCode.INVALID_WORKSPACE,
        f"Multiple client workspaces. Set {WORKSPACE_ROOT_ENV} to select one.",
    )


def canonical_workspace_key(root: Path) -> str:
    """Return the canonical workspace root string (case-folded on Windows) shared by locks and SQLite."""
    resolved = str(root.resolve())
    return os.path.normcase(resolved) if os.name == "nt" else resolved


def global_state_dir() -> Path:
    """Return the global `~/.mdrefit` state directory (overridable via `MDREFIT_STATE_DIR`)."""
    override = os.environ.get(STATE_DIR_ENV)
    base = Path(override).expanduser() if override else Path.home() / ".mdrefit"
    return base.resolve()


def state_db_path() -> Path:
    """Return the global SQLite transaction database path (`~/.mdrefit/state.db`)."""
    return global_state_dir() / DEFAULT_STATE_DB_NAME


def lock_file_path(root: Path) -> Path:
    """Return the persistent 0-byte OS lock anchor path under `~/.mdrefit/locks/<sha256>.lock`."""
    digest = hashlib.sha256(canonical_workspace_key(root).encode("utf-8")).hexdigest()
    return global_state_dir() / LOCKS_DIR_NAME / f"{digest}.lock"


def path_to_vfs(path: Path) -> VfsPath:
    """Convert a workspace-relative physical Path into a VfsPath."""
    if path.anchor or ".." in path.parts:
        raise ConflictError(Reason.CONSTRAINT, f"Unsafe workspace path: {path}")
    return VfsPath(tuple(VfsPathPart(part) for part in path.parts if part != "."))


def vfs_to_path(vfs: VfsPath) -> Path:
    """Convert a physical VfsPath into a workspace-relative Path."""
    if vfs.is_external:
        raise StorageError(
            StorageErrorCode.PATH_OUTSIDE_WORKSPACE,
            f"Cannot modify outside the workspace: {vfs}",
        )
    return Path(*vfs.physical_parts())


def _reject_reserved_component(parts: Sequence[str], raw_path: str) -> None:
    """Reject Windows reserved device names and trailing dots/spaces on path components."""
    for part in parts:
        if part in ("", "."):
            continue
        if part.endswith((".", " ")) or isreserved(part):
            raise StorageError(
                StorageErrorCode.PATH_RESERVED,
                f"Reserved path component in '{raw_path}'.",
            )


def is_symlink_or_junction(path: Path) -> bool:
    """Identify redirecting entries without treating hard links as redirects."""
    return path.is_symlink() or path.is_junction()


def reject_symlink(path: Path, label: str) -> None:
    """Raise StorageError if path is a symlink or Windows junction."""
    if is_symlink_or_junction(path):
        raise StorageError(
            StorageErrorCode.SYMLINK_UNSUPPORTED,
            f"'{label}' cannot be a symlink or junction.",
        )


def ensure_real_directory(
    path: Path, *, parents: bool = False, label: str | None = None
) -> None:
    """Ensure path exists as a real non-link directory."""
    name = str(path) if label is None else label
    reject_symlink(path, name)
    try:
        info = path.lstat()
    except FileNotFoundError:
        path.mkdir(parents=parents, exist_ok=True)
        reject_symlink(path, name)
        info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            f"Directory path '{path}' is not a directory.",
        )


def resolve_rename_path(root: Path, path: str) -> Path:
    """Check the named entry and retain the requested final component spelling."""
    candidate = root / path
    if (
        not candidate.is_relative_to(root)
        or ".." in candidate.parts
        or candidate == root
    ):
        raise StorageError(
            StorageErrorCode.PATH_OUTSIDE_WORKSPACE,
            f"invalid rename path '{path}'.",
        )
    rel_parts = candidate.relative_to(root).parts
    _reject_reserved_component(rel_parts, path)
    current = root
    for part in rel_parts:
        current /= part
        if is_symlink_or_junction(current):
            raise StorageError(
                StorageErrorCode.SYMLINK_UNSUPPORTED,
                f"cannot rename through '{current}'.",
            )
    parent_resolved = candidate.parent.resolve()
    if not parent_resolved.is_relative_to(root):
        raise StorageError(
            StorageErrorCode.PATH_OUTSIDE_WORKSPACE,
            f"invalid rename path '{path}'.",
        )
    return parent_resolved / candidate.name


def _parse_ignore_lines(raw: bytes, path: Path) -> tuple[str, ...]:
    """Decode UTF-8 .gitignore bytes into lines, rejecting malformed trailing escapes."""
    try:
        lines = tuple(raw.decode("utf-8-sig").splitlines())
        for line in lines:
            # igittigitt silently discards incomplete escapes. An edit scan
            # must report a broken exclusion before it can expose files.
            if not line.startswith("#") and (len(line) - len(line.rstrip("\\"))) % 2:
                raise ValueError("incomplete escape in ignore rule")
    except ValueError as error:
        raise StorageError(
            StorageErrorCode.IO_ERROR, f"cannot read {path}: {error}"
        ) from error
    return lines


def _read_ignore_file(base: Path) -> tuple[str, ...]:
    """Follow a readable .gitignore just as projected views do."""
    path = base / ".gitignore"
    if not path.is_file():
        return ()
    try:
        if not matches_read_spelling(base, Path(path.name)):
            return ()
        check_file_size(path.stat().st_size)
        raw = path.read_bytes()
    except OSError as error:
        raise StorageError(
            StorageErrorCode.IO_ERROR, f"cannot read {path}: {error}"
        ) from error
    return _parse_ignore_lines(raw, path)


def _apply_ignore_rules(
    parser: IgnoreParser, lines: tuple[str, ...], directory: Path, source_path: Path
) -> None:
    """Add validated .gitignore lines to parser, wrapping regex errors as StorageError."""
    try:
        for line in lines:
            parser.add_rule(line, directory)
    except (ValueError, re.error) as error:
        raise StorageError(
            StorageErrorCode.IO_ERROR, f"cannot read {source_path}: {error}"
        ) from error


class IgnoreCache:
    """Cache ancestor and per-directory .gitignore parsers for one storage session."""

    def __init__(
        self,
        source: Path | Mapping[Path, bytes],
        *,
        view: VirtualWorkspace | None = None,
    ) -> None:
        """Bind the cache to a canonical disk root or snapshot file mapping."""
        self._root = source if isinstance(source, Path) else None
        self._snapshot_files = None if isinstance(source, Path) else source
        self._view = view
        self._dir_rules: dict[tuple[str, ...], tuple[str, ...]] = {}
        self._parsers: dict[
            tuple[tuple[str, ...], tuple[str, ...] | None], IgnoreParser | None
        ] = {}

    @cached_property
    def _snapshot_rules(self) -> dict[tuple[str, ...], bytes]:
        assert self._snapshot_files is not None
        return {
            path.parts: raw
            for path, raw in self._snapshot_files.items()
            if path.name == ".gitignore"
        }

    @cached_property
    def _ancestor_state(
        self,
    ) -> tuple[bool, tuple[tuple[Path, tuple[str, ...]], ...]]:
        """Evaluate and cache repository ancestor ignore rules above the workspace root."""
        if self._root is None:
            return False, ()
        ancestors: list[Path] = []
        current = self._root
        while current != current.parent and not (current / ".git").exists():
            current = current.parent
            ancestors.append(current)
        parser = IgnoreParser(fold_case=os.name == "nt")
        loaded: list[tuple[Path, tuple[str, ...]]] = []
        for parent in reversed(ancestors):
            if parser.match(parent, is_dir=True):
                return True, ()
            lines = _read_ignore_file(parent)
            if lines:
                _apply_ignore_rules(parser, lines, parent, parent / ".gitignore")
                loaded.append((parent, lines))
        return parser.match(self._root, is_dir=True), tuple(loaded)

    @cachedmethod(attrgetter("_dir_rules"))
    def _rules_for_dir(self, *parts: str) -> tuple[str, ...]:
        """Return cached validated .gitignore lines for one workspace directory."""
        path = Path(*parts) / ".gitignore"
        if self._view is not None:
            target = path_to_vfs(path)
            entry = self._view.resolve(target, on_skipped=lambda _path, _reason: None)
            if (
                entry is None
                or entry.path != target
                or entry.kind is VfsEntryKind.DIRECTORY
            ):
                return ()
            return _parse_ignore_lines(self._view.read_bytes(entry.path), path)
        if self._root is not None:
            return _read_ignore_file(self._root.joinpath(*parts))
        raw = self._snapshot_rules.get(path.parts)
        return () if raw is None else _parse_ignore_lines(raw, path)

    def _build_parser(
        self,
        ancestors: Iterable[Path],
        *,
        seed_rules: tuple[tuple[Path, tuple[str, ...]], ...] = (),
        skip_match_on: Path | None = None,
    ) -> IgnoreParser | None:
        """Assemble an IgnoreParser over ancestors, returning None if an ancestor is ignored."""
        parser = IgnoreParser(fold_case=os.name == "nt")
        for directory, lines in seed_rules:
            _apply_ignore_rules(parser, lines, directory, directory / ".gitignore")
        base = self._root if self._root is not None else Path.cwd()
        for ancestor in ancestors:
            directory = base / ancestor
            if ancestor != skip_match_on and parser.match(directory, is_dir=True):
                return None
            lines = self._rules_for_dir(*ancestor.parts)
            if lines:
                source_path = (
                    directory / ".gitignore"
                    if self._root is not None
                    else ancestor / ".gitignore"
                )
                _apply_ignore_rules(parser, lines, directory, source_path)
        return parser

    @cachedmethod(attrgetter("_parsers"))
    def _parser_for_parent(
        self, parent: tuple[str, ...], opt_in: tuple[str, ...] | None
    ) -> IgnoreParser | None:
        """Cache by exact spelling even where Path equality folds case."""
        directory = Path(*parent)
        ancestors = unique_everseen((*reversed(directory.parents), directory))
        if opt_in is None:
            root_ignored, ancestor_rules = self._ancestor_state
            if root_ignored:
                return None
            return self._build_parser(ancestors, seed_rules=ancestor_rules)
        subtree = (
            ancestor for ancestor in ancestors if len(ancestor.parts) >= len(opt_in)
        )
        return self._build_parser(subtree, skip_match_on=Path(*opt_in))

    def is_ignored(
        self, path: Path, *, is_dir: bool, opt_in: Path | None = None
    ) -> bool:
        """Apply inherited ignore rules unless an explicit root limits them to its subtree."""
        parser = self._parser_for_parent(
            path.parent.parts, None if opt_in is None else opt_in.parts
        )
        if parser is None:
            return True
        base = self._root if self._root is not None else Path.cwd()
        return parser.match(base / path, is_dir=is_dir)


@dataclass(frozen=True, slots=True)
class FileIdentity:
    """Use device and inode to guard ownership independently of a path or its bytes."""

    device: int
    inode: int

    @classmethod
    def from_stat(cls, info: os.stat_result) -> FileIdentity:
        """Extract device and inode identity from a stat result."""
        return cls(info.st_dev, info.st_ino)


# Permission and special bits retained by stat.S_IMODE for chmod.
FilePermissions = NewType("FilePermissions", int)


@dataclass(frozen=True, slots=True, kw_only=True)
class FileRevision:
    """Captured bytes and metadata used to detect changes before publication."""

    identity: FileIdentity
    raw: bytes
    mode: FilePermissions
    mtime_ns: int
    ctime_ns: int

    def same_publication(self, other: FileRevision) -> bool:
        """Match identity, bytes and mode even when rename changes timestamps."""
        return (self.identity, self.raw, self.mode) == (
            other.identity,
            other.raw,
            other.mode,
        )


def read_revision(path: Path) -> FileRevision:
    """Capture a regular non-link file within MAX_FILE_BYTES, raising FILE_TOO_LARGE or INVALID_WORKSPACE."""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                f"path '{path.name}' is not a regular file.",
            )
        check_file_size(info.st_size)
        with path.open("rb") as source:
            opened = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or FileIdentity.from_stat(opened) != FileIdentity.from_stat(info)
                or opened.st_size != info.st_size
            ):
                raise StorageError(
                    StorageErrorCode.INVALID_WORKSPACE,
                    f"path '{path.name}' changed while reading.",
                )
            raw = source.read(info.st_size + 1)
        check_file_size(len(raw))
        if len(raw) != info.st_size:
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                f"path '{path.name}' size changed while reading.",
            )
        return FileRevision(
            identity=FileIdentity.from_stat(info),
            raw=raw,
            mode=FilePermissions(stat.S_IMODE(info.st_mode)),
            mtime_ns=info.st_mtime_ns,
            ctime_ns=info.st_ctime_ns,
        )
    except (FileNotFoundError, NotADirectoryError) as error:
        raise StorageError(
            StorageErrorCode.IO_ERROR,
            f"path '{path.name}' does not exist.",
        ) from error
    except OSError as error:
        raise StorageError(
            StorageErrorCode.IO_ERROR,
            f"cannot read '{path.name}': {error}",
        ) from error


def has_exact_prefix(path: Path, prefix: Path) -> bool:
    """Include the prefix itself and preserve spelling even on case-insensitive hosts."""
    return path.parts[: len(prefix.parts)] == prefix.parts


def case_only_name_change(source: Path, destination: Path) -> bool:
    """Detect a spelling change within one parent, independently of aliasing."""
    return (
        source.parent.parts == destination.parent.parts
        and source.name != destination.name
        and source.name.casefold() == destination.name.casefold()
    )


def lstat_rename_endpoint(
    path: Path, other: Path | None = None
) -> os.stat_result | None:
    """Return lstat info for path, or None if absent or case-aliased to other in a case-only rename."""
    try:
        info = path.lstat()
    except FileNotFoundError, NotADirectoryError:
        return None
    if (
        other is None
        or not case_only_name_change(path, other)
        or path.name in directory_names(path.parent)
    ):
        return info
    return None


def directory_names(
    directory: Path, cache: dict[tuple[str, ...], set[str]] | None = None
) -> set[str]:
    """List actual names without statting siblings or following links."""
    if cache is not None and directory.parts in cache:
        return cache[directory.parts]
    with os.scandir(directory) as entries:
        names = {entry.name for entry in entries}
    if cache is not None:
        cache[directory.parts] = names
    return names


def matches_read_spelling(
    root: Path, path: Path, cache: dict[tuple[str, ...], set[str]] | None = None
) -> bool:
    """Check a known input's spelling wherever its parent permits enumeration."""
    parent = root
    for name in path.parts:
        if name == "..":
            parent = parent.parent
            continue
        if name != path.anchor:
            try:
                if name not in directory_names(parent, cache):
                    return False
            except PermissionError:
                # Traversal can be permitted even when listing is denied.
                pass
        parent /= name
    return True


def disk_spelling(
    root: Path, path: Path, cache: dict[tuple[str, ...], set[str]] | None = None
) -> Path:
    """Recover the directory spelling of an existing, symlink-checked relative path."""
    parent = Path()
    for part in path.parts:
        directory = root / parent
        siblings = directory_names(directory, cache)
        parent /= part if part in siblings else _alias_name(directory, part, siblings)
    return parent


def _alias_name(parent: Path, name: str, siblings: set[str]) -> str:
    """A folded match is only a candidate. Confirm it names the entry observed on disk."""
    target = (parent / name).lstat()
    for sibling in siblings:
        if sibling.casefold() == name.casefold() and os.path.samestat(
            target, (parent / sibling).lstat()
        ):
            return sibling
    raise StorageError(
        StorageErrorCode.INVALID_WORKSPACE,
        f"Cannot determine the spelling of '{parent / name}'.",
    )


def matches_disk_casing(
    root: Path, path: Path, *, names: dict[tuple[str, ...], set[str]] | None = None
) -> bool:
    """Check disk spelling, optionally sharing names within one preflight."""
    relative = path.relative_to(root)
    return disk_spelling(root, relative, names).parts == relative.parts


def _check_current_path(root: Path, path: Path) -> None:
    """Verify the workspace root and absolute path still resolve safely with exact casing."""
    if root.resolve() != root:
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE, "Workspace root changed."
        )
    # pathlib joins root / abs_path as abs_path, validating containment and casing in one pass.
    resolved = resolve_rename_path(root, str(path))
    if resolved.parts != path.parts:
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE, "Workspace or file path changed."
        )


def _read_exact_revision(
    root: Path, path: Path, names: dict[tuple[str, ...], set[str]] | None = None
) -> FileRevision:
    """Verify spelling after reading so a case-only rename cannot pass unnoticed."""
    revision = read_revision(path)
    if not matches_disk_casing(root, path, names=names):
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            f"path '{path.name}' casing does not match disk.",
        )
    return revision


def read_current(
    root: Path, path: Path, *, names: dict[tuple[str, ...], set[str]] | None = None
) -> FileRevision:
    """Read the revision of a path that still resolves safely within the workspace."""
    _check_current_path(root, path)
    return _read_exact_revision(root, path, names)


def read_optional_current(
    root: Path, path: Path, *, check_casing: bool = False
) -> FileRevision | None:
    """Read a safe workspace path, optionally requiring exact spelling."""
    _check_current_path(root, path)
    try:
        path.lstat()
    except FileNotFoundError, NotADirectoryError:
        return None
    return _read_exact_revision(root, path) if check_casing else read_revision(path)
