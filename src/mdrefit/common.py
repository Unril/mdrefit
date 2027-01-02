"""Shared edit references and workspace size limits."""

import re
from collections.abc import Sequence
from typing import Self

from .errors import (
    ConflictError,
    InputError,
    InputErrorCode,
    Reason,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)

__all__ = [
    "MAX_FILE_BYTES",
    "MAX_TRIMMED_LINES",
    "MAX_UNDO_PAYLOAD_BYTES",
    "EditId",
    "EditRef",
    "check_file_size",
    "check_undo_budget",
]

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_UNDO_PAYLOAD_BYTES = 20 * 1024 * 1024
MAX_TRIMMED_LINES = 500
_RELATIVE_REF_RE = re.compile(r"-[0-9]+")


def check_file_size(size_bytes: int) -> None:
    """Apply the same per-file limit to observed and staged workspace content."""
    if size_bytes > MAX_FILE_BYTES:
        raise StorageError(
            StorageErrorCode.FILE_TOO_LARGE,
            f"file exceeds {MAX_FILE_BYTES // (1024 * 1024)} MiB",
        )


def check_undo_budget(size_bytes: int, detail: str) -> None:
    """Enforce the shared per-transaction undo payload budget."""
    if size_bytes > MAX_UNDO_PAYLOAD_BYTES:
        raise StorageError(
            StorageErrorCode.FILE_TOO_LARGE,
            f"{detail} exceeds {MAX_UNDO_PAYLOAD_BYTES // (1024 * 1024)} MiB undo limit",
        )


class EditRef(str):
    """Workspace-local edit reference, including a prefix or recent position."""

    __slots__ = ()

    def __new__(cls, text: str) -> Self:
        if not cls.is_valid(text):
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                f"Invalid edit ID {text!r}. Expected an 8-hex EDIT_ID (or 3+ hex prefix) or recent index (e.g. -1).",
            )
        return super().__new__(cls, text)

    @staticmethod
    def is_valid(text: str) -> bool:
        """Recognize full IDs, prefixes and recent positions without reading history."""
        return re.fullmatch(r"[0-9a-f]{3,8}|-[1-9][0-9]*", text) is not None

    @staticmethod
    def is_relative_spelling(text: str) -> bool:
        """Recognize ASCII relative-index spellings such as `-0`, `-01` or `-1`."""
        return _RELATIVE_REF_RE.fullmatch(text) is not None

    @classmethod
    def parse(cls, text: str) -> EditRef:
        """Preserve full IDs so only short references need a locked history lookup."""
        if EditId.is_valid(text):
            return EditId(text)
        return cls(text)

    def resolve(self, ids: Sequence[EditId]) -> EditId:
        """Resolve a full ID, prefix or recent position against newest-first history."""
        if self.startswith("-"):
            count = len(ids)
            digits = self[1:]
            if (
                len(digits) <= len(str(count))
                and 1 <= (position := int(digits)) <= count
            ):
                return ids[position - 1]
            raise TransactionError(
                TransactionCode.EDIT_EXPIRED,
                f"No transaction at index {self} (workspace has {count} transaction(s)).",
            )
        matches = [edit_id for edit_id in ids if edit_id.startswith(self)]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise TransactionError(
                TransactionCode.EDIT_EXPIRED,
                f"No retained edit matching prefix '{self}'.",
            )
        preview = ", ".join(matches[:5])
        suffix = f" (+{len(matches) - 5} more)" if len(matches) > 5 else ""
        raise ConflictError(
            Reason.AMBIGUOUS,
            f"Ambiguous edit ID prefix '{self}' matches {preview}{suffix}. Pass more characters.",
        )


class EditId(EditRef):
    """Full eight-character ID. No history search is required."""

    __slots__ = ()

    def __new__(cls, text: str) -> Self:
        if not cls.is_valid(text):
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                f"Malformed edit ID '{text}'. Expected 8 lowercase hexadecimal characters.",
            )
        return str.__new__(cls, text)

    @staticmethod
    def is_valid(text: str) -> bool:
        """Accept only the lowercase hexadecimal spelling used by the store."""
        return re.fullmatch(r"[0-9a-f]{8}", text) is not None
