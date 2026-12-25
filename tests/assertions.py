"""Shared assertion helpers and snapshot utilities for all test layers.

This module intentionally imports only stdlib, pytest, and mdrefit.errors so
domain, backend, CLI, and MCP tests can share it without violating layer rules.
"""

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest

from mdrefit.errors import (
    ConflictError,
    InputError,
    InputErrorCode,
    Reason,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)


@contextmanager
def raises_conflict(
    reason: Reason, *, match: str | None = None
) -> Generator[pytest.ExceptionInfo[ConflictError]]:
    """Assert ConflictError with the expected Reason."""
    __tracebackhide__ = True
    with pytest.raises(ConflictError, match=match) as excinfo:
        yield excinfo
    assert excinfo.value.reason is reason


@contextmanager
def raises_input(
    code: InputErrorCode, *, match: str | None = None
) -> Generator[pytest.ExceptionInfo[InputError]]:
    """Assert InputError with the expected InputErrorCode."""
    __tracebackhide__ = True
    with pytest.raises(InputError, match=match) as excinfo:
        yield excinfo
    assert excinfo.value.code is code


@contextmanager
def raises_storage(
    code: StorageErrorCode, *, match: str | None = None
) -> Generator[pytest.ExceptionInfo[StorageError]]:
    """Assert StorageError with the expected StorageErrorCode."""
    __tracebackhide__ = True
    with pytest.raises(StorageError, match=match) as excinfo:
        yield excinfo
    assert excinfo.value.code is code


@contextmanager
def raises_transaction(
    code: TransactionCode,
    *,
    reason: Reason | None = None,
    match: str | None = None,
) -> Generator[pytest.ExceptionInfo[TransactionError]]:
    """Assert TransactionError with the expected code and optional Reason."""
    __tracebackhide__ = True
    with pytest.raises(TransactionError, match=match) as excinfo:
        yield excinfo
    assert excinfo.value.code is code
    if reason is not None:
        assert excinfo.value.reason is reason


def snapshot_tree(root: Path) -> dict[str, bytes]:
    """Capture workspace files as {relative_posix_path: raw_bytes}, excluding .mdrefit."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and ".mdrefit" not in path.relative_to(root).parts
    }
