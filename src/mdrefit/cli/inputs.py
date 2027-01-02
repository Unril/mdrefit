"""Parse CLI flag values and decoded input without opening files or streams."""

__lazy_modules__ = ["mdrefit._json", "mdrefit.cli.operations", "pydantic"]

import re
from collections.abc import Sequence
from datetime import timedelta
from functools import cache
from typing import cast

from pydantic import ConfigDict, TypeAdapter, ValidationError

from .._json import DECODE_ERRORS, loads
from ..domain.paths import VfsDestination
from ..errors import ConflictError, InputError, InputErrorCode, Reason
from .operations import CliEditOperation

__all__ = [
    "normalize_cli_before",
    "normalize_cli_path",
    "parse_duration",
    "parse_from_lines",
    "parse_jq_vars",
    "parse_operations",
    "parse_paths_json",
]

_DURATION_RE = re.compile(r"^(-?\d+)([smhd])$")
_DURATION_SECONDS: dict[str, int] = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_HEADING_PREFIX_RE = re.compile(r"#{1,6} ")


def normalize_cli_path(text: str) -> str:
    """Keep virtual escapes intact and translate backslashes between path segments."""
    if "\\" not in text:
        return text
    # Consume escape pairs first. A leading backslash is not a POSIX root.
    return re.sub(r"(\\[/\\\[\]])|(?<=.)\\", lambda match: match[1] or "/", text)


def normalize_cli_before(text: str) -> str:
    """Normalize CLI backslashes on `--before` only when not heading-prefixed and a fragment anchor."""
    if "\\" not in text or _HEADING_PREFIX_RE.match(text) is not None:
        return text
    normalized = normalize_cli_path(text)
    if VfsDestination.parse_fragment_anchor(normalized) is not None:
        return normalized
    return text


@cache
def _cli_edit_op_adapter() -> TypeAdapter[list[CliEditOperation]]:
    """Construct the CLI list schema once on first use."""
    return TypeAdapter(list[CliEditOperation], config=ConfigDict(defer_build=True))


def parse_operations(raw: str) -> list[CliEditOperation]:
    """Validate an ordered JSON request without accepting path-stream syntax."""
    try:
        return _cli_edit_op_adapter().validate_json(raw)
    except ValidationError as err:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"Expected a nonempty JSON array of operations: {err}",
        ) from err


def parse_paths_json(raw: str) -> list[str]:
    """Decode path strings from a JSON value, array or NDJSON stream."""
    if not raw.strip():
        raise ConflictError(Reason.MISSING, "Empty --from-json input.")
    try:
        parsed: object = loads(raw)
    except DECODE_ERRORS as whole_err:
        records = _parse_ndjson_lines(raw, fallback_error=whole_err)
    else:
        records = cast(list[object], parsed) if isinstance(parsed, list) else [parsed]
    if not records:
        raise ConflictError(Reason.MISSING, "Empty --from-json input.")
    if not all(isinstance(record, str) for record in records):
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            "Expected path strings in --from-json. Select .path or use a top-level operation array.",
        )
    return cast(list[str], records)


def parse_from_lines(raw: str) -> list[str]:
    """Split nonempty paths, removing only LF and CRLF line endings."""
    lines = [line for line in raw.replace("\r\n", "\n").split("\n") if line]
    if not lines:
        raise ConflictError(Reason.MISSING, "Empty --from-lines input.")
    return lines


def parse_duration(raw: str) -> timedelta:
    """Parse `<N>s`, `<N>m`, `<N>h`, or `<N>d` into a non-negative timedelta."""
    match = _DURATION_RE.match(raw.strip())
    if match is None:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"Invalid duration {raw!r}. Use <N>s, <N>m, <N>h, or <N>d (e.g. 1d, 12h, 30m, 0s).",
        )
    try:
        duration = timedelta(
            seconds=int(match.group(1)) * _DURATION_SECONDS[match.group(2)]
        )
    except (ValueError, OverflowError) as exc:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"Duration out of range: {raw!r}.",
        ) from exc
    if duration < timedelta(0):
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"Duration must be non-negative, got {raw!r}.",
        )
    return duration


def parse_jq_vars(
    args: Sequence[tuple[str, str]],
    argjsons: Sequence[tuple[str, str]],
) -> dict[str, object] | None:
    """Combine repeatable `--arg` and `--argjson` pairs into a jq variable map."""
    if not args and not argjsons:
        return None
    result: dict[str, object] = dict(args)
    for key, raw_json in argjsons:
        try:
            result[key] = loads(raw_json)
        except DECODE_ERRORS as err:
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                f"Invalid JSON for --argjson {key!r}: {err}",
            ) from err
    return result


def _parse_ndjson_lines(raw: str, *, fallback_error: Exception) -> list[object]:
    """Decode non-blank NDJSON lines into a list of JSON values."""
    records: list[object] = []
    multiline = "\n" in raw.strip()
    for line_no, line in enumerate(raw.split("\n"), 1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            records.append(cast(object, loads(stripped)))
        except DECODE_ERRORS as err:
            if not records and multiline and stripped[:1] in ("[", "{"):
                raise InputError(
                    InputErrorCode.INVALID_OPERATION,
                    f"Invalid JSON in --from-json input: {fallback_error}",
                ) from fallback_error
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                f"Invalid JSON on line {line_no} of --from-json input: {err}",
            ) from err
    return records
