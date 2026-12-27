"""Shared edit references and workspace size limits."""

import re

from .errors import InputError, InputErrorCode

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_FILE_SIZE_MESSAGE = f"file exceeds {MAX_FILE_BYTES // (1024 * 1024)} MiB"
MAX_UNDO_PAYLOAD_BYTES = 20 * 1024 * 1024


class EditRef(str):
    """Workspace-local edit reference, including a prefix or recent position."""

    __slots__ = ()


class EditId(EditRef):
    """Full eight-character ID. No history search is required."""

    __slots__ = ()


def is_valid_edit_id(raw: str) -> bool:
    """Return whether raw is a full lowercase edit ID."""
    return re.fullmatch(r"[0-9a-f]{8}", raw) is not None


def is_valid_edit_ref(text: str) -> bool:
    """Recognize a full ID, prefix or position before opening the workspace."""
    return re.fullmatch(r"[0-9a-f]{3,8}|-[1-9][0-9]*", text) is not None


def parse_edit_ref(text: str) -> EditRef:
    """Validate a reference without resolving it against a changing history."""
    if is_valid_edit_id(text):
        return EditId(text)
    if is_valid_edit_ref(text):
        return EditRef(text)
    raise InputError(
        InputErrorCode.INVALID_OPERATION,
        f"Invalid edit ID {text!r}. Expected an 8-hex EDIT_ID (or 3+ hex prefix) or recent index (e.g. -1).",
    )
