"""Serialize structured errors for the CLI and MCP adapters."""

import json

from .errors import (
    CommitError,
    ConflictError,
    InputError,
    MdrefitError,
    StorageError,
    TransactionError,
)


def _attach_transaction_error(
    payload: dict[str, object], error: TransactionError
) -> None:
    """Attach transaction code, reason, recovery paths, and CommitError diagnostics."""
    payload["code"] = error.code.value
    if error.reason is not None:
        payload["reason"] = error.reason.value
    if error.uncertain_paths:
        payload["uncertain_paths"] = list(error.uncertain_paths)
    if isinstance(error, CommitError):
        payload["error"] = "CommitError"
        if error.path is not None:
            payload["path"] = error.path
        if error.cleanup_warnings:
            payload["cleanup_warnings"] = list(error.cleanup_warnings)


def _error_payload(error: MdrefitError) -> dict[str, object]:
    """Serialize any MdrefitError into a structured dict shared by CLI and MCP adapters."""
    payload: dict[str, object] = {
        "error": type(error).__name__,
        "message": str(error),
    }
    if isinstance(error, InputError):
        payload["code"] = error.code.value
    elif isinstance(error, ConflictError):
        payload["code"] = error.reason.value
        payload["reason"] = error.reason.value
    elif isinstance(error, StorageError):
        payload["code"] = error.code.value
    elif isinstance(error, TransactionError):
        _attach_transaction_error(payload, error)
    return payload


def format_error_json(error: MdrefitError) -> str:
    """Serialize any MdrefitError into a UTF-8 JSON string shared by CLI and MCP adapters."""
    return json.dumps(_error_payload(error), ensure_ascii=False)
