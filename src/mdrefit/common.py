"""Shared edit references and workspace size limits."""

import re
from enum import StrEnum

from .errors import InputError, InputErrorCode, StorageError, StorageErrorCode

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_UNDO_PAYLOAD_BYTES = 20 * 1024 * 1024
UNRESOLVED_REFERENCE_PREFIX = "Unresolved reference "


def check_file_size(size_bytes: int) -> None:
    """Apply the same per-file limit to observed and staged workspace content."""
    if size_bytes > MAX_FILE_BYTES:
        raise StorageError(
            StorageErrorCode.FILE_TOO_LARGE,
            f"file exceeds {MAX_FILE_BYTES // (1024 * 1024)} MiB",
        )


class ContentView(StrEnum):
    """Select records from live or projected workspace content."""

    OUTLINE = "outline"
    LINKS = "links"
    BACKLINKS = "backlinks"
    BROKEN_LINKS = "broken_links"
    FRONTMATTER = "frontmatter"
    RAW = "raw"


class ChangeView(StrEnum):
    """Select file inventory or reviewed changes before CLI serialization."""

    STATS = "stats"
    FILES = "files"
    OPS = "ops"
    DIFF = "diff"
    TRIMMED = "trimmed"


type View = ContentView | ChangeView


class EditRef(str):
    """Workspace-local edit reference, including a prefix or recent position."""

    __slots__ = ()

    @staticmethod
    def is_valid(text: str) -> bool:
        """Recognize full IDs, prefixes and recent positions without reading history."""
        return re.fullmatch(r"[0-9a-f]{3,8}|-[1-9][0-9]*", text) is not None

    @classmethod
    def parse(cls, text: str) -> EditRef:
        """Preserve full IDs so only short references need a locked history lookup."""
        if EditId.is_valid(text):
            return EditId(text)
        if cls is EditRef and cls.is_valid(text):
            return cls(text)
        expected = "an 8-hex EDIT_ID"
        if cls is EditRef:
            expected += " (or 3+ hex prefix) or recent index (e.g. -1)"
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"Invalid edit ID {text!r}. Expected {expected}.",
        )


class EditId(EditRef):
    """Full eight-character ID. No history search is required."""

    __slots__ = ()

    @staticmethod
    def is_valid(text: str) -> bool:
        """Accept only the lowercase hexadecimal spelling used by the store."""
        return re.fullmatch(r"[0-9a-f]{8}", text) is not None
