"""Unified mdrefit error hierarchy and typed error codes."""

__lazy_modules__ = ["mdrefit._json"]

import logging
from contextvars import ContextVar
from enum import StrEnum
from typing import override

from ._json import dumps

__all__ = [
    "STORAGE_WARNINGS",
    "CommitError",
    "ConflictError",
    "InputError",
    "InputErrorCode",
    "MdrefitError",
    "Reason",
    "StorageError",
    "StorageErrorCode",
    "TransactionCode",
    "TransactionError",
    "storage_warning",
]


STORAGE_WARNINGS: ContextVar[list[str] | None] = ContextVar(
    "storage_warnings", default=None
)


def storage_warning(logger: logging.Logger, message: str) -> None:
    """Keep warnings with a pending JSON diagnostic instead of logging to stderr."""
    warnings = STORAGE_WARNINGS.get()
    if warnings is None:
        logger.warning(message)
    else:
        warnings.append(message)


class MdrefitError(Exception):
    """Root exception for all expected mdrefit domain, storage, and transaction failures."""

    def to_dict(self) -> dict[str, object]:
        """Return the public diagnostic shared by the CLI and MCP."""
        return {"error": type(self).__name__, "message": str(self)}

    def to_json(self) -> str:
        """Encode the diagnostic without escaping non-ASCII text."""
        return dumps(self.to_dict())


class _CodedError[Code: StrEnum](MdrefitError):
    """Keep the original detail available separately from its prefixed message."""

    def __init__(self, code: Code, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.detail = message

    @override
    def to_dict(self) -> dict[str, object]:
        return {**super().to_dict(), "code": self.code.value}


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

    @classmethod
    def occupied(
        cls, path: str, occupant: str, *, role: str = "Destination"
    ) -> ConflictError:
        """Name both spellings when a different entry blocks the requested path."""
        detail = f"{role} occupied: {path}"
        if occupant != path:
            detail += f" (existing path: {occupant})"
        return cls(Reason.OCCUPIED, detail)

    @override
    def to_dict(self) -> dict[str, object]:
        return {
            **super().to_dict(),
            "code": self.reason.value,
            "reason": self.reason.value,
        }


class InputErrorCode(StrEnum):
    """Machine-readable codes for malformed caller inputs, invalid operations, and jq query errors."""

    INVALID_PATH = "INVALID_PATH"
    INVALID_GLOB = "INVALID_GLOB"
    INVALID_QUERY = "INVALID_QUERY"
    INVALID_OPERATION = "INVALID_OPERATION"


class InputError(_CodedError[InputErrorCode]):
    """Caller syntax or query validation failure (maps to CLI ExitCode.INVALID_INPUT)."""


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

    @property
    def is_invalid_path(self) -> bool:
        """A reserved or out-of-bounds name cannot match a physical lookup."""
        return self in (
            StorageErrorCode.PATH_RESERVED,
            StorageErrorCode.PATH_OUTSIDE_WORKSPACE,
        )


class StorageError(_CodedError[StorageErrorCode]):
    """Physical workspace, path-safety, size, or encoding failure."""

    def __init__(
        self, code: StorageErrorCode, message: str, *, path: str | None = None
    ) -> None:
        super().__init__(code, message)
        self.path = path

    @override
    def __str__(self) -> str:
        if self.path is None:
            return super().__str__()
        return f"{self.code}: {self.path}: {self.detail}"


class TransactionCode(StrEnum):
    """Stable transaction lifecycle and publication outcomes."""

    EDIT_EXPIRED = "EDIT_EXPIRED"
    FILE_CHANGED = "FILE_CHANGED"
    UNDO_FILE_CHANGED = "UNDO_FILE_CHANGED"
    WORKSPACE_BUSY = "WORKSPACE_BUSY"
    WRITE_FAILED = "WRITE_FAILED"
    EDIT_INCOMPLETE = "EDIT_INCOMPLETE"


class TransactionError(_CodedError[TransactionCode]):
    """Transaction lifecycle or publication failure with phase code and optional detail."""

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
        super().__init__(code, message)
        self.reason = reason
        self.uncertain_paths = uncertain_paths

    @override
    def to_dict(self) -> dict[str, object]:
        payload = super().to_dict()
        if self.reason is not None:
            payload["reason"] = self.reason.value
        if self.uncertain_paths:
            payload["uncertain_paths"] = list(self.uncertain_paths)
        return payload

    @staticmethod
    def incomplete(
        detail: str, *, uncertain_paths: tuple[str, ...]
    ) -> TransactionError:
        """Name the paths requiring inspection when recovery cannot be verified."""
        target = ", ".join(f"'{path}'" for path in uncertain_paths) or "workspace"
        return TransactionError(
            TransactionCode.EDIT_INCOMPLETE,
            f"Inspect {target} manually; {detail}",
            uncertain_paths=uncertain_paths,
        )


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

    @override
    def to_dict(self) -> dict[str, object]:
        payload = super().to_dict()
        # Rollback subclasses carry internal evidence, not separate wire errors.
        payload["error"] = "CommitError"
        if self.path is not None:
            payload["path"] = self.path
        if self.cleanup_warnings:
            payload["cleanup_warnings"] = list(self.cleanup_warnings)
        return payload
