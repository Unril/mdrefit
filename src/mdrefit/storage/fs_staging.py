"""Atomic file staging, directory cleanup and TOCTOU guard checks."""

import errno
import os
import stat
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import BinaryIO
from uuid import uuid4

from .._compat import freeze
from ..errors import (
    Reason,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from .batch import (
    UNTRACKED,
    CreatedDirectories,
    FileBatch,
    FsEntry,
    FsMove,
    index_path_changes,
)
from .signals import is_compensable
from .workspace import (
    FileIdentity,
    FilePermissions,
    FileRevision,
    disk_spelling,
    is_symlink_or_junction,
    lstat_rename_endpoint,
    matches_disk_casing,
    read_current,
    read_revision,
    reject_symlink,
    require_unchanged_root,
    resolve_rename_path,
)

__all__ = [
    "DirectoryTracker",
    "StagedFile",
    "cleanup_directories",
    "create_directory",
    "exclusive_open",
    "matches_current_revision",
    "remap_move_keys",
    "scan_live_tree",
    "stage_file",
    "verify_guards",
    "verify_publication",
    "write_contents",
]


_WIN_ERROR_DIR_NOT_EMPTY: int = 145


_WIN_LINK_UNSUPPORTED: tuple[int, ...] = (1, 5, 50)


def exclusive_open(path: Path, mode: FilePermissions | None) -> BinaryIO:
    """Create a file exclusively (0o600 when mode is explicit to avoid pre-chmod exposure), leaving closing to caller."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if os.name == "nt":
        flags |= os.O_BINARY
    fd = os.open(path, flags, 0o666 if mode is None else 0o600)
    return os.fdopen(fd, "wb", buffering=0)


def write_contents(
    stream: BinaryIO, path: Path, raw: bytes, mode: FilePermissions | None
) -> None:
    """Write and flush raw bytes and apply requested permissions when supplied."""
    view = memoryview(raw)
    written = 0
    while written < len(view):
        chunk = stream.write(view[written:])
        written += chunk
    stream.flush()
    if mode is not None:
        if os.name == "posix":
            os.fchmod(stream.fileno(), mode)
        else:
            os.chmod(path, mode)


def verify_publication(
    root: Path, path: Path, expected: FileRevision, error_message: str
) -> FileRevision:
    """Re-read a published file and verify identity, raw bytes, and mode."""
    actual = read_current(root, path)
    if not actual.same_publication(expected):
        raise StorageError(StorageErrorCode.INVALID_WORKSPACE, error_message)
    return actual


@dataclass(slots=True)
class StagedFile:
    """Keep staged bytes, creation provenance, and ownership evidence across link, write, or close failures."""

    path: Path
    revision: FileRevision
    created_revision: FileRevision | None = field(init=False, default=None)
    created: bool = field(init=False, default=False)

    def unchanged(self) -> bool:
        """Compare the current full revision of the staged file."""
        return read_revision(self.path) == self.revision

    def _try_link(self, target: Path) -> bool:
        """Return False only when hard links are unavailable and the target is vacant."""
        try:
            os.link(self.path, target)
        except OSError as error:
            if not _can_fallback_to_exclusive_open(error):
                raise
            info = lstat_rename_endpoint(target)
            if info is None:
                self.created_revision = None
                return False
            if (
                not stat.S_ISREG(info.st_mode)
                or is_symlink_or_junction(target)
                or FileIdentity.from_stat(info) != self.revision.identity
            ):
                self.created_revision = None
                raise FileExistsError(target) from error
            # Target matches staged identity, so the link succeeded before the error.
            self.created = True
            raise
        self.created = True
        return True

    def create(self, target: Path, mode: FilePermissions | None) -> FileRevision:
        """Publish without clobbering, tracking creation provenance and ownership evidence across failures."""
        self.created = False
        self.created_revision = self.revision
        if self._try_link(target):
            return self.revision
        with exclusive_open(target, mode) as stream:
            self.created = True
            self.created_revision = None
            info = os.fstat(stream.fileno())
            self.created_revision = replace(
                self.revision, identity=FileIdentity.from_stat(info)
            )
            raw = self.revision.raw
            try:
                write_contents(stream, target, raw, mode)
            except BaseException as write_error:
                # Another writer can change the length independently of our descriptor offset.
                try:
                    written = os.lseek(stream.fileno(), 0, os.SEEK_CUR)
                except OSError:
                    self.created_revision = None
                    raise write_error from None
                try:
                    current_info = os.fstat(stream.fileno())
                except OSError:
                    current_info = info
                self.created_revision = replace(
                    self.created_revision,
                    raw=raw[:written],
                    mode=FilePermissions(stat.S_IMODE(current_info.st_mode)),
                )
                raise
        return self.created_revision

    def replace_and_verify(self, root: Path, target: Path) -> FileRevision:
        """Atomically replace target with the staged file and verify the result."""
        os.replace(self.path, target)
        return verify_publication(
            root, target, self.revision, "Published file could not be verified."
        )


def _warn_os_error[T](
    action: Callable[[], T],
    warnings: list[str] | None,
    label: str,
    *,
    ignore_error: Callable[[OSError], bool] | None = None,
    caught: tuple[type[BaseException], ...] = (OSError,),
) -> tuple[bool, T | None]:
    """Run an optional cleanup action, treating missing paths as done and warning on failure."""
    try:
        return True, action()
    except FileNotFoundError, NotADirectoryError:
        return False, None
    except caught as error:
        if warnings is not None and (
            ignore_error is None
            or not isinstance(error, OSError)
            or not ignore_error(error)
        ):
            warnings.append(f"{label}: {error}")
        return False, None


def _discard_owned_stage(
    staged: Path,
    identity: FileIdentity | None,
    cleanup_warnings: list[str] | None,
) -> None:
    """Remove a staging temp file only if its identity still matches our creation."""
    if identity is None:
        return
    ok, info = _warn_os_error(
        staged.lstat, cleanup_warnings, f"Could not inspect staging '{staged.name}'"
    )
    if not ok or info is None or FileIdentity.from_stat(info) != identity:
        return
    _warn_os_error(
        staged.unlink, cleanup_warnings, f"Could not remove staging '{staged.name}'"
    )


@contextmanager
def stage_file(
    target: Path,
    raw: bytes,
    mode: FilePermissions | None,
    *,
    cleanup_warnings: list[str] | None = None,
) -> Generator[StagedFile]:
    """Stage verified bytes beside target and clean up only the owned staging entry."""
    staged = target.with_name(f".mdrefit.tmp-{uuid4().hex}")
    identity: FileIdentity | None = None
    try:
        with exclusive_open(staged, mode) as stream:
            info = os.fstat(stream.fileno())
            identity = FileIdentity.from_stat(info)
            expected_mode = stat.S_IMODE(info.st_mode) if mode is None else mode
            write_contents(stream, staged, raw, mode)
        revision = read_revision(staged)
        if (
            revision.identity != identity
            or revision.raw != raw
            or revision.mode != expected_mode
        ):
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE, "Staged file changed."
            )
        yield StagedFile(staged, revision)
    finally:
        _discard_owned_stage(staged, identity, cleanup_warnings)


def _can_fallback_to_exclusive_open(error: OSError) -> bool:
    """Allow exclusive-open fallback only when hard links are unsupported or forbidden."""
    return (
        error.errno in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EPERM)
        or getattr(error, "winerror", None) in _WIN_LINK_UNSUPPORTED
    )


def _is_dir_not_empty(error: OSError) -> bool:
    """Report whether an rmdir OSError indicates a populated directory."""
    return (
        error.errno in (errno.ENOTEMPTY, errno.EEXIST)
        or getattr(error, "winerror", None) == _WIN_ERROR_DIR_NOT_EMPTY
    )


def cleanup_directories(root: Path, created: CreatedDirectories) -> tuple[str, ...]:
    """Remove still-owned empty directories deepest-first, returning non-fatal warnings."""
    warnings: list[str] = []
    ordered = sorted(
        created.items(),
        key=lambda item: (-len(item[0].parts), item[0].as_posix()),
    )
    for rel, expected_identity in ordered:
        _cleanup_one_directory(root, rel, expected_identity, warnings)
    return tuple(warnings)


def _cleanup_one_directory(
    root: Path,
    rel: PurePosixPath,
    expected_identity: FileIdentity,
    warnings: list[str],
) -> None:
    """Remove one owned empty directory if still matching identity, recording unexpected errors."""
    name = rel.as_posix()
    ok, inspected = _warn_os_error(
        lambda: (
            (absolute := resolve_rename_path(root, rel)),
            absolute.lstat(),
        ),
        warnings,
        f"Could not inspect directory '{name}'",
        caught=(OSError, StorageError),
    )
    if not ok or inspected is None:
        return
    absolute, info = inspected
    if (
        is_symlink_or_junction(absolute)
        or not stat.S_ISDIR(info.st_mode)
        or (
            expected_identity != UNTRACKED
            and FileIdentity.from_stat(info) != expected_identity
        )
    ):
        return
    removed, _ = _warn_os_error(
        absolute.rmdir,
        warnings,
        f"Could not remove directory '{name}'",
        ignore_error=_is_dir_not_empty,
    )
    if not removed:
        return
    still_there, _ = _warn_os_error(
        absolute.lstat, warnings, f"Could not verify directory removal '{name}'"
    )
    if still_there:
        warnings.append(f"Directory '{name}' remained present after cleanup.")


def create_directory(target: Path, relative: PurePosixPath) -> FileIdentity:
    """Create a directory and require verified ownership before allowing rollback."""
    target.mkdir()
    try:
        info = target.lstat()
        if not stat.S_ISDIR(info.st_mode) or target.is_junction():
            raise NotADirectoryError(relative.as_posix())
        return FileIdentity.from_stat(info)
    except BaseException as error:
        if not is_compensable(error):
            raise
        raise TransactionError.incomplete(
            f"Cannot verify the identity of created directory '{relative.as_posix()}'.",
            uncertain_paths=(relative.as_posix(),),
        ) from error


class DirectoryTracker:
    """Record newly created implicit parent identities for cleanup on rollback or undo."""

    def __init__(self) -> None:
        """Initialize an empty parent-creation ledger."""
        self._created: dict[PurePosixPath, FileIdentity] = {}

    def ensure_parents(self, root: Path, absolute: Path) -> None:
        """Create missing workspace parents for absolute and record their identities."""
        missing: list[Path] = []
        parent = absolute.parent
        while not parent.exists():
            if not parent.is_relative_to(root) or parent == root:
                raise StorageError(
                    StorageErrorCode.PATH_OUTSIDE_WORKSPACE,
                    f"Parent outside workspace: {parent}",
                )
            missing.append(parent)
            parent = parent.parent
        if parent != root and not matches_disk_casing(root, parent):
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                "Destination directory changed.",
            )
        for folder in reversed(missing):
            rel = PurePosixPath(*folder.relative_to(root).parts)
            resolve_rename_path(root, rel)
            if folder.parent != root and not matches_disk_casing(root, folder.parent):
                raise StorageError(
                    StorageErrorCode.INVALID_WORKSPACE,
                    "Destination directory changed.",
                )
            self._created[rel] = create_directory(folder, rel)

    def cleanup_below(self, root: Path, parent: PurePosixPath) -> tuple[str, ...]:
        """Retire implicit children before rollback removes or renames their parent."""
        children = {
            path: identity
            for path, identity in self._created.items()
            if path.is_relative_to(parent)
        }
        warnings = cleanup_directories(root, children)
        for path, identity in children.items():
            try:
                still_ours = FileIdentity.from_stat((root / path).lstat()) == identity
            except OSError:
                still_ours = False
            if not still_ours:
                self._created.pop(path, None)
        return warnings

    def snapshot(self) -> CreatedDirectories:
        """Freeze the recorded parent identities as CreatedDirectories."""
        return freeze(self._created)


def matches_current_revision(root: Path, target: Path, expected: FileRevision) -> bool:
    """Return True only if target still exists with exact casing and matches expected."""
    try:
        return read_current(root, target) == expected
    except OSError, StorageError:
        return False


def verify_guards(root: Path, batch: FileBatch) -> None:
    """Verify every recorded physical guard in batch before starting writes."""
    require_unchanged_root(root)
    _, removes = index_path_changes(batch.order)
    vacated = removes.keys() | set(batch.vacate)
    for move in batch.relocations:
        vacated.update(member.path for member in move.members)
    names: dict[tuple[str, ...], set[str]] = {}
    for rel, expected in batch.guards.items():
        _verify_single_guard(root, rel, expected, vacated, names)


def _verify_root_guard(root: Path, expected: FsEntry | FileRevision | None) -> None:
    """Verify the workspace root guard entry."""
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise TransactionError(
            TransactionCode.FILE_CHANGED,
            "Workspace root is no longer a directory.",
            reason=Reason.MODIFIED,
        )
    if (
        isinstance(expected, FsEntry)
        and expected.identity != UNTRACKED
        and FileIdentity.from_stat(info) != expected.identity
    ):
        raise TransactionError(
            TransactionCode.FILE_CHANGED,
            "Workspace root identity changed.",
            reason=Reason.MODIFIED,
        )


def _verify_absent_guard(
    root: Path,
    rel: PurePosixPath,
    absolute: Path,
    vacated: set[PurePosixPath],
    names: dict[tuple[str, ...], set[str]],
) -> None:
    """Confirm a guarded absent path is still absent on disk or only held by a vacated alias."""
    if lstat_rename_endpoint(absolute) is None:
        return
    actual = disk_spelling(root, rel, names)
    if actual != rel and actual in vacated:
        return
    raise TransactionError(
        TransactionCode.FILE_CHANGED,
        f"'{rel.as_posix()}' became occupied before publication.",
        reason=Reason.OCCUPIED,
    )


def _verify_revision_guard(
    root: Path,
    rel: PurePosixPath,
    absolute: Path,
    expected: FileRevision,
    names: dict[tuple[str, ...], set[str]],
) -> None:
    """Confirm a guarded regular file still matches its captured revision."""
    try:
        actual = read_current(root, absolute, names=names)
    except (OSError, StorageError) as error:
        if isinstance(error, StorageError) and error.code in (
            StorageErrorCode.SYMLINK_UNSUPPORTED,
            StorageErrorCode.FILE_TOO_LARGE,
        ):
            raise
        missing = isinstance(error, FileNotFoundError) or (
            isinstance(error, StorageError)
            and isinstance(error.__cause__, (FileNotFoundError, NotADirectoryError))
        )
        raise TransactionError(
            TransactionCode.FILE_CHANGED,
            f"'{rel.as_posix()}' changed before publication: {error}",
            reason=Reason.MISSING if missing else Reason.MODIFIED,
        ) from error
    if actual != expected:
        raise TransactionError(
            TransactionCode.FILE_CHANGED,
            f"'{rel.as_posix()}' changed before publication.",
            reason=Reason.MODIFIED,
        )


def _verify_single_guard(
    root: Path,
    rel: PurePosixPath,
    expected: FsEntry | FileRevision | None,
    vacated: set[PurePosixPath],
    names: dict[tuple[str, ...], set[str]],
) -> None:
    """Verify one live physical guard against disk before any mutation begins."""
    if not rel.parts:
        _verify_root_guard(root, expected)
        return
    absolute = resolve_rename_path(root, rel)
    if expected is None:
        _verify_absent_guard(root, rel, absolute, vacated, names)
        return
    if isinstance(expected, FileRevision):
        _verify_revision_guard(root, rel, absolute, expected, names)
        return
    try:
        info = absolute.lstat()
    except (FileNotFoundError, NotADirectoryError) as error:
        raise TransactionError(
            TransactionCode.FILE_CHANGED,
            f"'{rel.as_posix()}' disappeared before publication.",
            reason=Reason.MISSING,
        ) from error
    if not matches_disk_casing(root, root / rel, names=names):
        raise TransactionError(
            TransactionCode.FILE_CHANGED,
            f"'{rel.as_posix()}' casing changed before publication.",
            reason=Reason.MODIFIED,
        )
    actual = FsEntry(rel, FileIdentity.from_stat(info), stat.S_ISDIR(info.st_mode))
    if not expected.matches_observed(actual):
        raise TransactionError(
            TransactionCode.FILE_CHANGED,
            f"'{rel.as_posix()}' changed before publication.",
            reason=Reason.MODIFIED,
        )


def scan_live_tree(
    root: Path, rel: PurePosixPath
) -> dict[PurePosixPath, tuple[FileIdentity, bool]]:
    """Collect live non-link entries under rel as `(identity, is_directory)` keyed by path."""
    start = resolve_rename_path(root, rel)
    entries: dict[PurePosixPath, tuple[FileIdentity, bool]] = {}
    pending = [(rel, start)]
    while pending:
        cur_rel, cur_abs = pending.pop()
        info = cur_abs.lstat()
        reject_symlink(cur_abs, cur_rel.as_posix())
        is_dir = stat.S_ISDIR(info.st_mode)
        if not (is_dir or stat.S_ISREG(info.st_mode)):
            raise StorageError(
                StorageErrorCode.INVALID_WORKSPACE,
                f"Unsupported physical entry: {cur_rel}",
            )
        entries[cur_rel] = (FileIdentity.from_stat(info), is_dir)
        if is_dir:
            pending.extend((cur_rel / child.name, child) for child in cur_abs.iterdir())
    return entries


def remap_move_keys[T](
    mapping: dict[PurePosixPath, T], move: FsMove
) -> dict[PurePosixPath, T]:
    """Rekey path entries under move.source to their move.destination positions."""
    return {
        move.map_path(path) if path.is_relative_to(move.source) else path: value
        for path, value in mapping.items()
    }
