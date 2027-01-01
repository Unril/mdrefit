"""Cooperate with worker cancellation and defer SIGINT through publication."""

__lazy_modules__ = ["anyio", "asyncio"]

import signal
from asyncio import CancelledError
from collections.abc import Generator
from contextlib import contextmanager, suppress
from threading import current_thread, main_thread

from anyio import NoEventLoopError, from_thread, get_cancelled_exc_class

__all__ = [
    "check_cancellation",
    "defer_sigint",
    "is_cancellation",
    "is_compensable",
]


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
