"""Resolve workspace paths and capture file revisions for guarded edits."""

# PEP 810 lazy imports (__lazy_modules__ stays compatible with pyscn).
__lazy_modules__ = ["igittigitt"]

import hashlib
import os
import re
import stat
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from ntpath import isreserved
from pathlib import Path
from typing import NamedTuple, NewType

from igittigitt import IgnoreParser
from more_itertools import unique_everseen

from ..domain.paths import VfsPath, VfsPathPart
from ..errors import (
    MAX_FILE_BYTES,
    MAX_FILE_SIZE_MESSAGE,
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
    "canonical_workspace_key",
    "case_insensitive_fs",
    "case_only_name_change",
    "ensure_real_directory",
    "global_state_dir",
    "lock_file_path",
    "lstat_rename_endpoint",
    "matches_disk_casing",
    "path_to_vfs",
    "read_current",
    "read_optional_current",
    "read_revision",
    "reject_symlink",
    "resolve_path",
    "resolve_rename_path",
    "resolve_workspace_detail",
    "resolve_workspace_root",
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


def _resolve_client_roots(
    client: str | Sequence[str], *, client_source: str = "client"
) -> tuple[Path, str]:
    """Select one valid workspace directory and source tag from MCP client-reported roots."""
    raw_roots = (client,) if isinstance(client, str) else tuple(client)
    paths = [_normalize_client_root(root) for root in raw_roots]
    if any(not path.is_absolute() or "\0" in str(path) for path in paths):
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            "Client workspace paths must be absolute directories.",
        )
    if len(paths) == 1:
        return _checked_workspace_dir(_safe_resolve(paths[0])), client_source
    cwd = _safe_resolve(Path.cwd())
    if any(_safe_resolve(path) == cwd for path in paths):
        return _checked_workspace_dir(cwd), "client_cwd"
    raise StorageError(
        StorageErrorCode.INVALID_WORKSPACE,
        f"Multiple client workspaces. Set {WORKSPACE_ROOT_ENV} to select one.",
    )


def resolve_workspace_detail(
    client_roots: Sequence[str] = (),
    *,
    explicit: Path | str | None = None,
    explicit_source: str = "argument",
    client: str | Sequence[str] | None = None,
    client_source: str = "client",
    cwd: Path | str | None = None,
    require_absolute: bool = False,
) -> tuple[Path, str]:
    """Select an existing workspace directory and return `(resolved_path, source)`."""
    if explicit is not None:
        return (
            _resolve_explicit_dir(
                explicit, explicit=True, require_absolute=require_absolute
            ),
            explicit_source,
        )
    if override := os.environ.get(WORKSPACE_ROOT_ENV):
        return _resolve_explicit_dir(override, explicit=False), "env"
    effective_client = client if client is not None else client_roots
    if effective_client:
        return _resolve_client_roots(effective_client, client_source=client_source)
    fallback = (
        _safe_resolve(Path(cwd)) if cwd is not None else _safe_resolve(Path.cwd())
    )
    return _checked_workspace_dir(fallback), "cwd"


def resolve_workspace_root(
    client_roots: Sequence[str] = (),
    *,
    explicit: Path | str | None = None,
    explicit_source: str = "argument",
    client: str | Sequence[str] | None = None,
    client_source: str = "client",
    cwd: Path | str | None = None,
    require_absolute: bool = False,
) -> Path:
    """Select an existing workspace directory from explicit path, env var, client roots, or cwd."""
    return resolve_workspace_detail(
        client_roots,
        explicit=explicit,
        explicit_source=explicit_source,
        client=client,
        client_source=client_source,
        cwd=cwd,
        require_absolute=require_absolute,
    )[0]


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


def reject_symlink(path: Path, label: str) -> None:
    """Raise StorageError if path is a symlink or Windows junction."""
    if path.is_symlink() or path.is_junction():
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


def resolve_path(root: Path, path: str) -> Path:
    """Resolve within the canonical root, allowing absent entries and rejecting reserved names."""
    candidate = root / path
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise StorageError(
            StorageErrorCode.PATH_OUTSIDE_WORKSPACE,
            f"path '{path}' is outside workspace.",
        )
    raw_non_parent = tuple(p for p in Path(path).parts if p not in ("..", "."))
    _reject_reserved_component(raw_non_parent, path)
    _reject_reserved_component(resolved.relative_to(root).parts, path)
    return resolved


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
        if current.is_symlink() or current.is_junction():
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
    """Read and validate a non-symlink .gitignore file under base if present."""
    path = base / ".gitignore"
    if path.is_symlink() or not path.is_file():
        return ()
    try:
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

    def __init__(self, source: Path | Mapping[Path, bytes]) -> None:
        """Bind the cache to a canonical disk root or snapshot file mapping."""
        self._root = source if isinstance(source, Path) else None
        self._snapshot_files = None if isinstance(source, Path) else source
        self._root_state: (
            tuple[bool, tuple[tuple[Path, tuple[str, ...]], ...]] | None
        ) = None
        self._dir_rules: dict[tuple[str, ...], tuple[str, ...]] = {}
        self._parsers: dict[tuple[str, ...], IgnoreParser | None] = {}
        self._sub_parsers: dict[
            tuple[tuple[str, ...], tuple[str, ...]], IgnoreParser | None
        ] = {}

    def _ancestor_state(
        self,
    ) -> tuple[bool, tuple[tuple[Path, tuple[str, ...]], ...]]:
        """Evaluate and cache repository ancestor ignore rules above the workspace root."""
        if self._root is None:
            return False, ()
        if self._root_state is not None:
            return self._root_state
        ancestors: list[Path] = []
        current = self._root
        while current != current.parent and not (current / ".git").exists():
            current = current.parent
            ancestors.append(current)
        parser = IgnoreParser(fold_case=os.name == "nt")
        loaded: list[tuple[Path, tuple[str, ...]]] = []
        for parent in reversed(ancestors):
            if parser.match(parent, is_dir=True):
                self._root_state = (True, ())
                return self._root_state
            lines = _read_ignore_file(parent)
            if lines:
                _apply_ignore_rules(parser, lines, parent, parent / ".gitignore")
                loaded.append((parent, lines))
        self._root_state = (parser.match(self._root, is_dir=True), tuple(loaded))
        return self._root_state

    def _rules_for_dir(self, ancestor: Path, directory: Path) -> tuple[str, ...]:
        """Return cached validated .gitignore lines for one workspace directory."""
        key = ancestor.parts
        if key in self._dir_rules:
            return self._dir_rules[key]
        if self._root is not None:
            lines = _read_ignore_file(directory)
        elif (
            self._snapshot_files is not None
            and (raw := self._snapshot_files.get(ancestor / ".gitignore")) is not None
        ):
            lines = _parse_ignore_lines(raw, ancestor / ".gitignore")
        else:
            lines = ()
        self._dir_rules[key] = lines
        return lines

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
            lines = self._rules_for_dir(ancestor, directory)
            if lines:
                source_path = (
                    directory / ".gitignore"
                    if self._root is not None
                    else ancestor / ".gitignore"
                )
                _apply_ignore_rules(parser, lines, directory, source_path)
        return parser

    def _parser_for_parent(self, parent: Path) -> IgnoreParser | None:
        """Build or reuse the IgnoreParser covering rules up through parent, or None if ignored."""
        key = parent.parts
        if key in self._parsers:
            return self._parsers[key]
        root_ignored, ancestor_rules = self._ancestor_state()
        if root_ignored:
            self._parsers[key] = None
            return None
        ancestors = unique_everseen((*reversed(parent.parents), parent))
        parser = self._build_parser(ancestors, seed_rules=ancestor_rules)
        self._parsers[key] = parser
        return parser

    def is_ignored(self, path: Path, *, is_dir: bool) -> bool:
        """Report whether ancestor or workspace .gitignore rules exclude path."""
        parser = self._parser_for_parent(path.parent)
        if parser is None:
            return True
        base = self._root if self._root is not None else Path.cwd()
        return parser.match(base / path, is_dir=is_dir)

    def _parser_from(self, root: Path, parent: Path) -> IgnoreParser | None:
        """Build or reuse an IgnoreParser scoped strictly from `root` down through `parent`."""
        key = (root.parts, parent.parts)
        if key in self._sub_parsers:
            return self._sub_parsers[key]
        depth = len(root.parts)
        ancestors = (
            ancestor
            for ancestor in unique_everseen((*reversed(parent.parents), parent))
            if len(ancestor.parts) >= depth
        )
        parser = self._build_parser(ancestors, skip_match_on=root)
        self._sub_parsers[key] = parser
        return parser

    def is_ignored_from(self, path: Path, *, root: Path, is_dir: bool) -> bool:
        """Evaluate `.gitignore` rules starting at `root` downward (ignoring ancestors above `root`)."""
        parser = self._parser_from(root, path.parent)
        if parser is None:
            return True
        base = self._root if self._root is not None else Path.cwd()
        return parser.match(base / path, is_dir=is_dir)


class FileIdentity(NamedTuple):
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
        if info.st_size > MAX_FILE_BYTES:
            raise StorageError(StorageErrorCode.FILE_TOO_LARGE, MAX_FILE_SIZE_MESSAGE)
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
        if len(raw) > MAX_FILE_BYTES:
            raise StorageError(StorageErrorCode.FILE_TOO_LARGE, MAX_FILE_SIZE_MESSAGE)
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


def case_only_name_change(source: Path, destination: Path) -> bool:
    """Detect a spelling change within one parent, independently of aliasing."""
    return (
        source.parent == destination.parent
        and source.name != destination.name
        and source.name.casefold() == destination.name.casefold()
    )


def lstat_rename_endpoint(path: Path, other: Path) -> os.stat_result | None:
    """Return lstat info for path, or None if absent or case-aliased to other in a case-only rename."""
    try:
        info = path.lstat()
    except FileNotFoundError, NotADirectoryError:
        return None
    if not case_only_name_change(path, other) or any(
        entry.name == path.name for entry in path.parent.iterdir()
    ):
        return info
    return None


def case_insensitive_fs() -> bool:
    """Report whether host Path rules fold ASCII casing, without probing volumes."""
    return Path("A") == Path("a")


def matches_disk_casing(actual: Path, expected: Path | None = None) -> bool:
    """Return True when non-Windows or when actual resolves to expected's exact casing."""
    target = actual if expected is None else expected
    return os.name != "nt" or actual.resolve().parts == target.parts


def _check_current_path(root: Path, path: Path) -> None:
    """Verify the workspace root and absolute path still resolve safely with exact casing."""
    if root.resolve() != root:
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE, "Workspace root changed."
        )
    # pathlib joins root / abs_path as abs_path, validating containment and casing in one pass.
    resolved = resolve_rename_path(root, str(path))
    if resolved != path or (os.name == "nt" and resolved.parts != path.parts):
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE, "Workspace or file path changed."
        )


def read_current(root: Path, path: Path) -> FileRevision:
    """Read the revision of a path that still resolves safely within the workspace."""
    _check_current_path(root, path)
    revision = read_revision(path)
    if not matches_disk_casing(path):
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            f"path '{path.name}' casing does not match disk.",
        )
    return revision


def read_optional_current(
    root: Path, path: Path, *, check_casing: bool = False
) -> FileRevision | None:
    """Read a safe workspace path, returning None when absent; optionally enforce Windows casing."""
    _check_current_path(root, path)
    try:
        path.lstat()
    except FileNotFoundError, NotADirectoryError:
        return None
    revision = read_revision(path)
    if check_casing and not matches_disk_casing(path):
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            f"path '{path.name}' casing does not match disk.",
        )
    return revision
