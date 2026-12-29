"""CLI unit tests for formatting."""

import pytest

from mdrefit.cli import ExitCode
from mdrefit.cli.context import (
    CliContext,
    CliDependencies,
    ColorMode,
)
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


def test_direct_meta_invocation_resets_cli_context(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Direct app.meta calls do not leak CliContext on return or exception."""
    from cyclopts import CycloptsError

    from mdrefit.cli.commands import app
    from mdrefit.cli.context import CLI_CONTEXT

    assert CLI_CONTEXT.get() is None
    result = app.meta([], console=None, error_console=None)
    assert result is ExitCode.INVALID_INPUT
    assert CLI_CONTEXT.get() is None

    # Standalone error path through app.meta also resets CLI_CONTEXT.
    with pytest.raises(CycloptsError):
        app.meta(["--definitely-unknown-option"], console=None, error_console=None)
    assert CLI_CONTEXT.get() is None
    capsys.readouterr()


def test_export_patch_uses_invalid_query_code() -> None:
    """emit_page(..., 'patch') reports INVALID_QUERY consistently with query validation."""
    from io import StringIO

    from mdrefit.cli.output import emit_page
    from mdrefit.query import QueryPage
    from tests.assertions import raises_input

    ctx = CliContext(
        deps=CliDependencies(stdout=StringIO(), stderr=StringIO(), is_tty=False)
    )
    page = QueryPage[object](items=(), truncated=False, next_skip=None)
    with raises_input(InputErrorCode.INVALID_QUERY, match="Patch export"):
        emit_page(ctx, page, "patch")
