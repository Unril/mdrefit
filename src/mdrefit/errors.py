"""Unified mdrefit error hierarchy, typed error codes, and EditId handle."""

import re
from enum import StrEnum
from typing import NewType

__all__ = [
    "MAX_FILE_BYTES",
    "MAX_FILE_SIZE_MESSAGE",
    "MAX_UNDO_PAYLOAD_BYTES",
    "CommitError",
    "ConflictError",
    "EditId",
    "InputError",
    "InputErrorCode",
    "MdrefitError",
    "Reason",
    "StorageError",
    "StorageErrorCode",
    "TransactionCode",
    "TransactionError",
    "is_valid_edit_id",
]

MAX_FILE_BYTES: int = 5 * 1024 * 1024
MAX_FILE_SIZE_MESSAGE: str = f"file exceeds {MAX_FILE_BYTES // (1024 * 1024)} MiB"
MAX_UNDO_PAYLOAD_BYTES: int = 20 * 1024 * 1024
EditId = NewType("EditId", str)
_EDIT_ID_RE = re.compile(r"^[0-9a-f]{8}$")


def is_valid_edit_id(raw: str) -> bool:
    """Return True when raw is a lowercase 8-hex transaction ID."""
    return _EDIT_ID_RE.fullmatch(raw) is not None


class MdrefitError(Exception):
    """Root exception for all expected mdrefit domain, storage, and transaction failures."""


class Reason(StrEnum):
    """Categorize why a virtual operation or validation check conflicted."""

    MISSING = "missing"
    OCCUPIED = "occupied"
    MODIFIED = "modified"
    AMBIGUOUS = "ambiguous"
    CONSTRAINT = "constraint"


class ConflictError(MdrefitError):
    """Logical or structural conflict carrying a typed Reason."""

    reason: Reason

    def __init__(self, reason: Reason, message: str) -> None:
        """Store the failure reason alongside the human-readable conflict message."""
        super().__init__(message)
        self.reason = reason


class InputErrorCode(StrEnum):
    """Machine-readable codes for malformed caller inputs, invalid operations, and jq query errors."""

    INVALID_PATH = "INVALID_PATH"
    INVALID_GLOB = "INVALID_GLOB"
    INVALID_QUERY = "INVALID_QUERY"
    INVALID_OPERATION = "INVALID_OPERATION"


class InputError(MdrefitError):
    """Caller syntax or query validation failure (maps to CLI ExitCode.INVALID_INPUT)."""

    code: InputErrorCode

    def __init__(self, code: InputErrorCode, message: str) -> None:
        """Attach a typed InputErrorCode alongside the diagnostic message."""
        super().__init__(f"{code}: {message}")
        self.code = code


class StorageErrorCode(StrEnum):
    """Machine-readable codes for workspace path, encoding, and size failures."""

    INVALID_WORKSPACE = "INVALID_WORKSPACE"
    STORE_ERROR = "STORE_ERROR"
    PATH_OUTSIDE_WORKSPACE = "PATH_OUTSIDE_WORKSPACE"
    PATH_RESERVED = "PATH_RESERVED"
    SYMLINK_UNSUPPORTED = "SYMLINK_UNSUPPORTED"
    DECODE_ERROR = "DECODE_ERROR"
    IO_ERROR = "IO_ERROR"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    UNSUPPORTED_LINE_ENDINGS = "UNSUPPORTED_LINE_ENDINGS"


class StorageError(MdrefitError):
    """Physical workspace, path-safety, size, or encoding failure."""

    code: StorageErrorCode

    def __init__(self, code: StorageErrorCode, message: str) -> None:
        """Attach a typed StorageErrorCode alongside the diagnostic message."""
        super().__init__(f"{code}: {message}")
        self.code = code


class TransactionCode(StrEnum):
    """Stable transaction lifecycle and publication outcomes."""

    EDIT_EXPIRED = "EDIT_EXPIRED"
    FILE_CHANGED = "FILE_CHANGED"
    UNDO_FILE_CHANGED = "UNDO_FILE_CHANGED"
    WORKSPACE_BUSY = "WORKSPACE_BUSY"
    WRITE_FAILED = "WRITE_FAILED"
    MANUAL_RECOVERY = "MANUAL_RECOVERY"


class TransactionError(MdrefitError):
    """Transaction lifecycle or publication failure with phase code and optional detail."""

    code: TransactionCode
    reason: Reason | None
    uncertain_paths: tuple[str, ...]

    def __init__(
        self,
        code: TransactionCode,
        message: str,
        *,
        reason: Reason | None = None,
        uncertain_paths: tuple[str, ...] = (),
    ) -> None:
        """Attach a TransactionCode, optional conflict Reason, and uncertain relative slash-separated paths."""
        super().__init__(f"{code}: {message}")
        self.code = code
        self.reason = reason
        self.uncertain_paths = uncertain_paths


class CommitError(TransactionError):
    """Publication failed after writes, and all completed writes were verified as compensated."""

    path: str | None
    cleanup_warnings: tuple[str, ...]

    def __init__(
        self,
        message: str,
        *,
        path: str | None = None,
        cleanup_warnings: tuple[str, ...] = (),
    ) -> None:
        """Initialize a compensated WRITE_FAILED error with failed path and cleanup warnings."""
        super().__init__(TransactionCode.WRITE_FAILED, message)
        self.path = path
        self.cleanup_warnings = cleanup_warnings
