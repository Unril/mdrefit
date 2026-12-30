"""Cooperative cross-process workspace lock, SIGINT deferral, and cancellation helpers."""

# PEP 810 lazy imports (__lazy_modules__ stays compatible with pyscn).
__lazy_modules__ = [
    "anyio",
    "asyncio",
    "filelock",
]

import signal
import stat
from asyncio import CancelledError
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import current_thread, get_ident, main_thread
from types import TracebackType
from typing import Self

from anyio import NoEventLoopError, from_thread, get_cancelled_exc_class
from filelock import FileLock, Timeout

from ..errors import (
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from .roots import LOCKS_DIR_NAME, lock_path_for_key, workspace_key_for_resolved_root
from .workspace import (
    ensure_real_directory,
    is_symlink_or_junction,
    require_unchanged_root,
)

__all__ = [
    "WorkspaceLock",
    "check_cancellation",
    "defer_sigint",
    "is_cancellation",
    "is_compensable",
    "try_workspace_lock",
]


_DEFAULT_LOCK_TIMEOUT: float = 5.0


def _abort_if_cancelled() -> bool:
    """Check AnyIO cancellation during lock polling; filelock expects a bool."""
    check_cancellation()
    return False


def check_cancellation() -> None:
    """Check for cancellation in AnyIO workers and return silently outside them."""
    with suppress(NoEventLoopError):
        from_thread.check_cancelled()


def is_cancellation(error: BaseException) -> bool:
    """Report whether error is an asyncio or active AnyIO cancellation exception."""
    if isinstance(error, CancelledError):
        return True
    with suppress(NoEventLoopError):
        return isinstance(error, get_cancelled_exc_class())
    return False


def is_compensable(error: BaseException) -> bool:
    """Report whether publication should compensate this failure before re-raising."""
    return isinstance(error, (Exception, KeyboardInterrupt)) or is_cancellation(error)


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


def _validate_lock_entry(path: Path) -> None:
    """Reject symlinked, junctioned, directory, hard-linked, or non-empty lock files."""
    if is_symlink_or_junction(path):
        raise StorageError(
            StorageErrorCode.SYMLINK_UNSUPPORTED,
            "Unsafe workspace lock entry. Inspect the reserved lock path.",
        )
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != 0:
        raise StorageError(
            StorageErrorCode.INVALID_WORKSPACE,
            "Unsafe workspace lock entry. Inspect the reserved lock path.",
        )


def _acquire(path: Path, timeout: float) -> FileLock:
    ensure_real_directory(path.parent, parents=True, label=LOCKS_DIR_NAME)
    _validate_lock_entry(path)
    lock = FileLock(path, preserve_lock_file=True)
    lock.acquire(timeout=timeout, cancel_check=_abort_if_cancelled)
    try:
        check_cancellation()
    except BaseException:
        lock.release()
        raise
    return lock


class WorkspaceLock:
    """Reusable cooperative cross-process lock at `~/.mdrefit/locks/<sha256>.lock`."""

    def __init__(self, root: Path, *, timeout: float = _DEFAULT_LOCK_TIMEOUT) -> None:
        """Bind the lock to the canonical workspace root and acquisition timeout."""
        self._root = root.resolve()
        self._key = workspace_key_for_resolved_root(self._root)
        self._timeout = timeout
        self._active: FileLock | None = None
        self._owner: int | None = None

    @property
    def held_key(self) -> str | None:
        """Expose the acquired key only while the caller owns this lock."""
        return self._key if self._owner == get_ident() else None

    @property
    def path(self) -> Path:
        """Return the persistent 0-byte lock anchor path under `~/.mdrefit/locks/`."""
        return lock_path_for_key(self._key)

    def __enter__(self) -> Self:
        """Verify global locks dir and acquire the cross-process OS kernel lock."""
        require_unchanged_root(self._root)
        if self.held_key is not None:
            raise TransactionError(
                TransactionCode.WORKSPACE_BUSY,
                "Workspace lock already held by this thread.",
            )
        try:
            self._active = _acquire(self.path, self._timeout)
        except Timeout as error:
            raise TransactionError(
                TransactionCode.WORKSPACE_BUSY,
                "Another edit holds the workspace lock. Retry shortly.",
            ) from error
        self._owner = get_ident()
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc_val: BaseException | None,
        _exc_tb: TracebackType | None,
    ) -> None:
        """Release the active workspace lock."""
        active = self._active
        if active is not None:
            self._owner = None
            self._active = None
            active.release()


@contextmanager
def try_workspace_lock(key: str) -> Generator[bool]:
    """Probe a stored canonical key without accessing the historical workspace."""
    try:
        lock = _acquire(lock_path_for_key(key), timeout=0)
    except Timeout, OSError:
        yield False
    else:
        try:
            yield True
        finally:
            lock.release()
