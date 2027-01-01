"""CLI unit tests for formatting."""

from collections.abc import Iterator
from io import StringIO

import pytest
from rich.text import Text

from mdrefit.cli import ExitCode
from mdrefit.cli.context import (
    CliContext,
    CliDependencies,
    ColorMode,
)
from mdrefit.cli.rendering import highlight_source
from mdrefit.errors import (
    CommitError,
    ConflictError,
    InputError,
    InputErrorCode,
    MdrefitError,
    Reason,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from mdrefit.source import SourceString


@pytest.mark.parametrize(
    ("slashes", "styled"),
    [
        (0, True),
        (1, False),
        (2, True),
        (3, False),
        (4, True),
    ],
    ids=["zero", "one-odd", "two-even", "three-odd", "four-even"],
)
def test_highlight_source_tree_occurrence_handles_backslash_runs(
    slashes: int, styled: bool
) -> None:
    """Only an occurrence suffix [N] after an even backslash run is dimmed/yellow."""
    prefix = "├── # Title " + ("\\" * slashes)

    text = highlight_source(SourceString(f"{prefix}[2]", "tree"))

    occ_spans = [s for s in text.spans if s.style == "dim yellow not bold"]
    if styled:
        assert [(s.start, s.end) for s in occ_spans] == [(len(prefix), len(prefix) + 3)]
    else:
        assert occ_spans == []


@pytest.mark.parametrize(
    ("mode", "tty", "no_color", "expected"),
    [
        (ColorMode.AUTO, True, False, True),
        (ColorMode.AUTO, False, False, False),
        (ColorMode.NEVER, True, False, False),
        (ColorMode.ALWAYS, False, False, True),
        (ColorMode.AUTO, True, True, False),
        (ColorMode.ALWAYS, True, True, True),
    ],
)
def test_color_policy(
    monkeypatch: pytest.MonkeyPatch,
    mode: ColorMode,
    tty: bool,
    no_color: bool,
    expected: bool,
) -> None:
    if no_color:
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    assert (
        CliContext(color=mode, deps=CliDependencies(is_tty=tty)).use_color() is expected
    )


@pytest.mark.parametrize("tty", [True, False], ids=["terminal", "pipe"])
def test_colored_ndjson_streams_each_record_once(tty: bool) -> None:
    output = StringIO()
    ctx = CliContext(
        color=ColorMode.ALWAYS, deps=CliDependencies(stdout=output, is_tty=tty)
    )

    def records() -> Iterator[str]:
        yield "Café"
        assert output.getvalue().endswith("\n")
        yield "日本語"

    ctx.write_values(records(), fmt="ndjson")
    lines = output.getvalue().splitlines()
    assert [Text.from_ansi(line).plain for line in lines] == ['"Café"', '"日本語"']
    assert all("\x1b[" in line for line in lines)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (InputError(InputErrorCode.INVALID_PATH, "path"), ExitCode.INVALID_INPUT),
        (InputError(InputErrorCode.INVALID_GLOB, "glob"), ExitCode.INVALID_INPUT),
        (InputError(InputErrorCode.INVALID_QUERY, "jq"), ExitCode.INVALID_INPUT),
        (InputError(InputErrorCode.INVALID_OPERATION, "bad"), ExitCode.INVALID_INPUT),
        (ConflictError(Reason.MISSING, "missing"), ExitCode.CONFLICT),
        (StorageError(StorageErrorCode.SYMLINK_UNSUPPORTED, "sym"), ExitCode.FAILURE),
        (StorageError(StorageErrorCode.STORE_ERROR, "corrupt"), ExitCode.FAILURE),
        (StorageError(StorageErrorCode.IO_ERROR, "io"), ExitCode.FAILURE),
        (StorageError(StorageErrorCode.DECODE_ERROR, "utf8"), ExitCode.FAILURE),
        (StorageError(StorageErrorCode.FILE_TOO_LARGE, "big"), ExitCode.FAILURE),
        (
            StorageError(StorageErrorCode.UNSUPPORTED_LINE_ENDINGS, "cr"),
            ExitCode.FAILURE,
        ),
        (
            StorageError(StorageErrorCode.PATH_OUTSIDE_WORKSPACE, ".."),
            ExitCode.INVALID_INPUT,
        ),
        (StorageError(StorageErrorCode.PATH_RESERVED, "CON"), ExitCode.INVALID_INPUT),
        (
            StorageError(StorageErrorCode.INVALID_WORKSPACE, "ws"),
            ExitCode.INVALID_INPUT,
        ),
        (CommitError("write failed"), ExitCode.FAILURE),
        (TransactionError(TransactionCode.WRITE_FAILED, "wf"), ExitCode.FAILURE),
        (TransactionError(TransactionCode.EDIT_INCOMPLETE, "busy"), ExitCode.FAILURE),
        (TransactionError(TransactionCode.FILE_CHANGED, "drift"), ExitCode.CONFLICT),
        (
            TransactionError(TransactionCode.UNDO_FILE_CHANGED, "udrift"),
            ExitCode.CONFLICT,
        ),
        (TransactionError(TransactionCode.WORKSPACE_BUSY, "lock"), ExitCode.CONFLICT),
        (TransactionError(TransactionCode.EDIT_EXPIRED, "old"), ExitCode.CONFLICT),
    ],
)
def test_exit_code_mapping(error: MdrefitError, expected: ExitCode) -> None:
    """ExitCode.from_error maps every error class and code per CLI contract."""
    assert ExitCode.from_error(error) is expected


def test_export_patch_uses_invalid_query_code() -> None:
    """emit_page(..., 'patch') reports INVALID_QUERY consistently with query validation."""
    from mdrefit.cli.output import emit_page
    from mdrefit.query import QueryPage
    from tests.assertions import raises_input

    ctx = CliContext(
        deps=CliDependencies(stdout=StringIO(), stderr=StringIO(), is_tty=False)
    )
    page = QueryPage[object](items=(), truncated=False, next_skip=None)
    with raises_input(InputErrorCode.INVALID_QUERY, match="Patch export"):
        emit_page(ctx, page, "patch", view="review")
