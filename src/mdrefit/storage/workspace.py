"""Map workspace paths, verify symlinks and disk casing, and read file revisions."""

import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath
from typing import NewType

from ..common import check_file_size
from ..domain.paths import (
    VfsPath,
    VfsPathPart,
    filename_key,
    has_drive_prefix,
    reserved_disk_part,
)
from ..errors import (
    ConflictError,
    Reason,
    StorageError,
    StorageErrorCode,
)

__all__ = [
    "FileIdentity",
    "FilePermissions",
    "FileRevision",
    "case_only_name_change",
    "directory_names",
    "disk_spelling",
    "ensure_real_directory",
    "is_symlink_or_junction",
    "lstat_rename_endpoint",
    "matches_disk_casing",
    "matches_read_spelling",
    "path_to_vfs",
    "read_current",
    "read_optional_current",
    "read_revision",
    "reject_reserved_component",
    "reject_symlink",
    "require_unchanged_root",
    "resolve_rename_path",
    "vfs_to_path",
]


def path_to_vfs(path: PurePosixPath) -> VfsPath:
    """Convert a workspace-relative PurePosixPath into a VfsPath."""
    if path.anchor or ".." in path.parts or has_drive_prefix(path.as_posix()):
        raise ConflictError(Reason.CONSTRAINT, f"Unsafe workspace path: {path}")
    return VfsPath(tuple(VfsPathPart(part) for part in path.parts if part != "."))


def vfs_to_path(vfs: VfsPath) -> PurePosixPath:
    """Convert a physical VfsPath into a workspace-relative PurePosixPath."""
    if vfs.is_external:
        raise StorageError(
            StorageErrorCode.PATH_OUTSIDE_WORKSPACE,
            f"Cannot modify outside the workspace: {vfs}",
        )
    return PurePosixPath(*vfs.physical_parts())


def reject_reserved_component(parts: Sequence[str], raw_path: str) -> None:
    """Reject Windows reserved device names and trailing dots/spaces on path components."""
    for part in parts:
        if part in ("", "."):
            continue
        if reserved_disk_part(part):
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
    try:
        reject_symlink(path, name)
        try:
            info = path.lstat()
        except FileNotFoundError:
            path.mkdir(parents=parents, exist_ok=True)
            reject_symlink(path, name)
            info = path.lstat()
    except (FileExistsError, NotADirectoryError) as error:
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            f"Directory path '{path}' is not a directory.",
        ) from error
    except OSError as error:
        raise StorageError(
            StorageErrorCode.IO_ERROR,
            f"Cannot access directory '{path}': {error}",
        ) from error
    if not stat.S_ISDIR(info.st_mode):
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            f"Directory path '{path}' is not a directory.",
        )


def resolve_rename_path(root: Path, path: PurePath | str) -> Path:
    """Check containment and links while retaining requested spelling for every component."""
    rel = path.as_posix() if isinstance(path, PurePath) else path
    candidate = root / rel
    if (
        not candidate.is_relative_to(root)
        or ".." in candidate.parts
        or candidate == root
    ):
        raise StorageError(
            StorageErrorCode.PATH_OUTSIDE_WORKSPACE,
            f"Invalid rename path '{rel}'.",
        )
    rel_parts = candidate.relative_to(root).parts
    reject_reserved_component(rel_parts, rel)
    current = root
    for part in rel_parts:
        current /= part
        if is_symlink_or_junction(current):
            raise StorageError(
                StorageErrorCode.SYMLINK_UNSUPPORTED,
                f"Cannot rename through '{current}'.",
            )
    parent_resolved = candidate.parent.resolve()
    if not parent_resolved.is_relative_to(root):
        raise StorageError(
            StorageErrorCode.PATH_OUTSIDE_WORKSPACE,
            f"Invalid rename path '{path}'.",
        )
    return root.joinpath(*rel_parts)


@dataclass(frozen=True, slots=True, kw_only=True)
class FileIdentity:
    """Use device and inode to guard ownership independently of a path or its bytes."""

    device: int
    inode: int

    @classmethod
    def from_stat(cls, info: os.stat_result) -> FileIdentity:
        """Extract device and inode identity from a stat result."""
        return cls(device=info.st_dev, inode=info.st_ino)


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
                f"Path '{path.name}' is not a regular file.",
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
                    f"Path '{path.name}' changed while reading.",
                )
            raw = source.read(info.st_size + 1)
        check_file_size(len(raw))
        if len(raw) != info.st_size:
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                f"Path '{path.name}' size changed while reading.",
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
            f"Path '{path.name}' does not exist.",
        ) from error
    except OSError as error:
        raise StorageError(
            StorageErrorCode.IO_ERROR,
            f"Cannot read '{path.name}': {error}",
        ) from error


def case_only_name_change(source: PurePath, destination: PurePath) -> bool:
    """Detect a spelling change within one parent, independently of aliasing."""
    return (
        source.parent.parts == destination.parent.parts
        and source.name != destination.name
        and filename_key(source.name) == filename_key(destination.name)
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
    directory: Path, names: dict[tuple[str, ...], set[str]] | None = None
) -> set[str]:
    """List actual names without statting siblings or following links."""
    if names is not None and directory.parts in names:
        return names[directory.parts]
    with os.scandir(directory) as entries:
        found = {entry.name for entry in entries}
    if names is not None:
        names[directory.parts] = found
    return found


def matches_read_spelling(
    root: Path, path: PurePath, names: dict[tuple[str, ...], set[str]] | None = None
) -> bool:
    """Check a known input's spelling wherever its parent permits enumeration."""
    parent = root
    for name in path.parts:
        if name == "..":
            parent = parent.parent
            continue
        if name != path.anchor:
            try:
                if name not in directory_names(parent, names):
                    return False
            except PermissionError:
                # Traversal can be permitted even when listing is denied.
                pass
        parent /= name
    return True


def disk_spelling(
    root: Path, path: PurePath, names: dict[tuple[str, ...], set[str]] | None = None
) -> PurePosixPath:
    """Recover the directory spelling of an existing, symlink-checked relative path."""
    parent = PurePosixPath()
    for part in path.parts:
        directory = root / parent
        siblings = directory_names(directory, names)
        parent /= part if part in siblings else _alias_name(directory, part, siblings)
    return parent


def _alias_name(parent: Path, name: str, siblings: set[str]) -> str:
    """A folded match is only a candidate. Confirm it names the entry observed on disk."""
    target = (parent / name).lstat()

    def same_entry(sibling: str) -> bool:
        try:
            return os.path.samestat(target, (parent / sibling).lstat())
        except FileNotFoundError:
            return False  # The directory listing can outlive a sibling.

    key = filename_key(name)
    for sibling in siblings:
        if filename_key(sibling) == key and same_entry(sibling):
            return sibling
    # Filesystem equivalence can differ from Unicode folding. Never guess between hard links.
    matches = [sibling for sibling in siblings if same_entry(sibling)]
    if len(matches) == 1:
        return matches[0]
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


def require_unchanged_root(root: Path) -> None:
    """Reject a workspace root whose canonical path has moved or been replaced."""
    try:
        resolved = root.resolve()
    except OSError as error:
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            f"Workspace root changed or inaccessible: {error}",
        ) from error
    if resolved != root:
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE, "Workspace root changed."
        )


def _check_current_path(root: Path, path: Path) -> None:
    """Verify the workspace root and absolute path still resolve safely with exact casing."""
    require_unchanged_root(root)
    # pathlib joins root / abs_path as abs_path, validating containment and links in one pass.
    resolved = resolve_rename_path(root, path)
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
            f"Path '{path.name}' casing does not match disk.",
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
