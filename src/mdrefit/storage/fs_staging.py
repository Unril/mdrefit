"""Atomic file staging, directory cleanup, TOCTOU guard checks, and write ordering."""

import errno
import os
import signal
import stat
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from graphlib import CycleError, TopologicalSorter
from heapq import heappop, heappush
from pathlib import Path
from threading import current_thread, main_thread
from typing import BinaryIO, Never
from uuid import uuid4

from .._compat import freeze
from ..errors import (
    CommitError,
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
    FileChange,
    FsEntry,
    FsMove,
    WriteDependency,
)
from .locks import is_compensable
from .workspace import (
    FileIdentity,
    FilePermissions,
    FileRevision,
    is_symlink_or_junction,
    lstat_rename_endpoint,
    matches_disk_casing,
    read_current,
    read_optional_current,
    read_revision,
    reject_symlink,
    resolve_rename_path,
)

__all__ = [
    "DirectoryTracker",
    "StagedFile",
    "check_windows_writable",
    "cleanup_directories",
    "create_directory",
    "defer_sigint",
    "exclusive_open",
    "matches_current_revision",
    "order_unmoved_files",
    "raise_compensated_or_manual",
    "remap_move_keys",
    "scan_live_tree",
    "stage_file",
    "verify_guards",
    "verify_publication",
    "write_contents",
]


_WIN_ERROR_DIR_NOT_EMPTY: int = 145


_WIN_LINK_UNSUPPORTED: tuple[int, ...] = (1, 5, 50)


@contextmanager
def defer_sigint() -> Generator[None]:
    """Defer SIGINT during publication on the main thread with the default handler."""
    if (
        current_thread() is not main_thread()
        or signal.getsignal(signal.SIGINT) is not signal.default_int_handler
    ):
        yield
        return
    interrupted = False

    def _capture(_signum: int, _frame: object) -> None:
        nonlocal interrupted
        interrupted = True

    signal.signal(signal.SIGINT, _capture)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, signal.default_int_handler)
    if interrupted:
        raise KeyboardInterrupt


def exclusive_open(path: Path, mode: FilePermissions | None) -> BinaryIO:
    """Create a file exclusively (0o600 when mode is explicit to avoid pre-chmod exposure), leaving closing to caller."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if os.name == "nt":
        flags |= os.O_BINARY
    fd = os.open(path, flags, 0o666 if mode is None else 0o600)
    return os.fdopen(fd, "wb")


def write_contents(
    stream: BinaryIO, path: Path, raw: bytes, mode: FilePermissions | None
) -> None:
    """Write and flush raw bytes and apply requested permissions when supplied."""
    stream.write(raw)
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
    """Keep staged bytes and the creation evidence needed even when write or close fails."""

    path: Path
    revision: FileRevision
    created_revision: FileRevision | None = field(init=False, default=None)

    def unchanged(self) -> bool:
        """Compare the current full revision of the staged file."""
        return read_revision(self.path) == self.revision

    def _try_link(self, root: Path, target: Path) -> bool:
        """Return False only when hard links are unavailable and the target is vacant."""
        try:
            os.link(self.path, target)
        except OSError as error:
            if not _can_fallback_to_exclusive_open(error):
                raise
            actual = read_optional_current(root, target)
            if actual is None:
                return False
            if actual.identity == self.revision.identity:
                raise
            raise FileExistsError(target) from error
        return True

    def create(
        self, root: Path, target: Path, mode: FilePermissions | None
    ) -> FileRevision:
        """Publish without clobbering and retain ownership evidence across stream cleanup."""
        self.created_revision = self.revision
        if self._try_link(root, target):
            return self.revision
        with exclusive_open(target, mode) as stream:
            info = os.fstat(stream.fileno())
            self.created_revision = replace(
                self.revision, identity=FileIdentity.from_stat(info)
            )
            raw = self.revision.raw
            try:
                write_contents(stream, target, raw, mode)
            except BaseException:
                # Another writer can change the length independently of our descriptor offset.
                written = os.lseek(stream.fileno(), 0, os.SEEK_CUR)
                self.created_revision = replace(
                    self.created_revision,
                    raw=raw[:written],
                    mode=FilePermissions(stat.S_IMODE(info.st_mode)),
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
    rel: Path,
    expected_identity: FileIdentity,
    warnings: list[str],
) -> None:
    """Remove one owned empty directory if still matching identity, recording unexpected errors."""
    name = rel.as_posix()
    ok, inspected = _warn_os_error(
        lambda: (
            (absolute := resolve_rename_path(root, str(rel))),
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


def create_directory(target: Path, relative: Path) -> FileIdentity:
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
        self._created: dict[Path, FileIdentity] = {}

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
        for folder in reversed(missing):
            rel = folder.relative_to(root)
            checked = resolve_rename_path(root, str(rel))
            if checked.parts != folder.parts:
                raise StorageError(
                    StorageErrorCode.INVALID_WORKSPACE,
                    "Destination directory changed.",
                )
            self._created[rel] = create_directory(folder, rel)

    def cleanup_below(self, root: Path, parent: Path) -> tuple[str, ...]:
        """Retire implicit children before rollback removes or renames their parent."""
        children = {
            path: identity
            for path, identity in self._created.items()
            if path.is_relative_to(parent)
        }
        for path in children:
            del self._created[path]
        return cleanup_directories(root, children)

    def snapshot(self) -> CreatedDirectories:
        """Freeze the recorded parent identities as CreatedDirectories."""
        return freeze(self._created)


def check_windows_writable(
    rel: Path,
    before: FileRevision,
    recovered_out: dict[tuple[str, ...], FileRevision | None] | None,
) -> None:
    """Reject read-only targets on Windows before mutating and record prior revision."""
    if os.name == "nt" and not before.mode & stat.S_IWRITE:
        if recovered_out is not None:
            recovered_out[rel.parts] = before
        raise CommitError(
            f"'{rel.as_posix()}' is read-only.",
            path=rel.as_posix(),
        )


def raise_compensated_or_manual(
    error: BaseException,
    rel: Path,
    *,
    recovered: bool,
    recovered_out: dict[tuple[str, ...], FileRevision | None] | None,
    recovered_revision: FileRevision | None,
    commit_message: str,
    manual_message: str,
) -> Never:
    """Re-raise non-compensable errors, else raise CommitError when recovered or EDIT_INCOMPLETE."""
    if not is_compensable(error):
        raise error
    posix = rel.as_posix()
    if recovered:
        if recovered_out is not None:
            recovered_out[rel.parts] = recovered_revision
        raise CommitError(commit_message, path=posix) from error
    raise TransactionError(
        TransactionCode.EDIT_INCOMPLETE,
        manual_message,
        uncertain_paths=(posix,),
    ) from error


def matches_current_revision(root: Path, target: Path, expected: FileRevision) -> bool:
    """Return True only if target still exists with exact casing and matches expected."""
    try:
        return read_current(root, target) == expected
    except OSError, StorageError:
        return False


def verify_guards(root: Path, batch: FileBatch) -> None:
    """Verify every recorded physical guard in batch before starting writes."""
    if root.resolve() != root:
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE, "Workspace root changed."
        )
    case_dests = {
        move.destination.parts: move.source
        for move in batch.relocations
        if move.changes_case_only
    }
    names: dict[tuple[str, ...], set[str]] = {}
    for rel, expected in batch.guards.items():
        _verify_single_guard(root, rel, expected, case_dests, names)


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
    rel: Path,
    absolute: Path,
    case_dests: Mapping[tuple[str, ...], Path],
) -> None:
    """Confirm a guarded absent path is still absent on disk."""
    source = case_dests.get(rel.parts)
    if lstat_rename_endpoint(absolute, root / source if source else None) is None:
        return
    raise TransactionError(
        TransactionCode.FILE_CHANGED,
        f"'{rel.as_posix()}' became occupied before publication.",
        reason=Reason.OCCUPIED,
    )


def _verify_revision_guard(
    root: Path,
    rel: Path,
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
    rel: Path,
    expected: FsEntry | FileRevision | None,
    case_dests: Mapping[tuple[str, ...], Path],
    names: dict[tuple[str, ...], set[str]],
) -> None:
    """Verify one live physical guard against disk before any mutation begins."""
    if not rel.parts:
        _verify_root_guard(root, expected)
        return
    absolute = resolve_rename_path(root, str(rel))
    if expected is None:
        _verify_absent_guard(root, rel, absolute, case_dests)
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
    if stat.S_ISDIR(info.st_mode) != expected.is_directory or (
        expected.identity != UNTRACKED
        and FileIdentity.from_stat(info) != expected.identity
    ):
        raise TransactionError(
            TransactionCode.FILE_CHANGED,
            f"'{rel.as_posix()}' changed before publication.",
            reason=Reason.MODIFIED,
        )


def order_unmoved_files(
    files: tuple[FileChange, ...], dependencies: tuple[WriteDependency, ...]
) -> tuple[FileChange, ...]:
    """Topologically order unmoved file writes so receivers precede referrers and donors."""
    by_parts = {change.path.parts: idx for idx, change in enumerate(files)}
    sorter: TopologicalSorter[int] = TopologicalSorter()
    for idx in range(len(files)):
        sorter.add(idx)
    receivers: set[int] = set()
    donors: set[int] = set()
    for dep in dependencies:
        r_idx = by_parts.get(dep.receiver.parts)
        d_idx = by_parts.get(dep.donor.parts)
        if r_idx is None or d_idx is None or r_idx == d_idx:
            continue
        sorter.add(d_idx, r_idx)
        receivers.add(r_idx)
        donors.add(d_idx)
    try:
        sorter.prepare()
    except CycleError as error:
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            "Cyclic WriteDependency in FileBatch.",
        ) from error
    ready: list[tuple[bool, bool, int]] = []
    ordered: list[FileChange] = []
    while sorter.is_active():
        for idx in sorter.get_ready():
            heappush(ready, (idx not in receivers, idx in donors, idx))
        _, _, current = heappop(ready)
        ordered.append(files[current])
        sorter.done(current)
    return tuple(ordered)


def scan_live_tree(
    root: Path, rel: Path
) -> dict[tuple[str, ...], tuple[FileIdentity, bool]]:
    """Collect live non-link entries under rel as `(identity, is_directory)` keyed by parts."""
    start = resolve_rename_path(root, str(rel))
    entries: dict[tuple[str, ...], tuple[FileIdentity, bool]] = {}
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
        entries[cur_rel.parts] = (FileIdentity.from_stat(info), is_dir)
        if is_dir:
            pending.extend((cur_rel / child.name, child) for child in cur_abs.iterdir())
    return entries


def remap_move_keys[T](
    mapping: dict[tuple[str, ...], T], move: FsMove
) -> dict[tuple[str, ...], T]:
    """Rekey path-tuple entries under move.source to their move.destination positions."""
    prefix = move.source.parts
    return {
        move.map_parts(parts) if parts[: len(prefix)] == prefix else parts: value
        for parts, value in mapping.items()
    }
