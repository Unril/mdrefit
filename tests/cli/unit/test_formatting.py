"""CLI unit tests for formatting."""

import pytest
from inline_snapshot import snapshot

from mdrefit.cli import ExitCode
from mdrefit.cli.context import (
    CliContext,
    CliDependencies,
    ColorMode,
)
from mdrefit.cli.rendering import (
    link_report_highlighter,
    render_vfs_tree,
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


def test_render_vfs_tree_formats_line_spans_without_body() -> None:
    """Tree labels show the full span even when no body was requested."""
    rendered = render_vfs_tree(
        [
            {
                "path": "a.md/# A",
                "kind": "section",
                "name": "# A",
                "parent": "a.md",
                "fs_depth": 1,
                "heading_depth": 1,
                "title": "A",
                "level": 1,
                "line": 1,
                "end_line": 3,
            }
        ]
    )
    assert rendered == snapshot("1:# A  L1-3\n")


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


def test_link_report_highlighter_styles_paths_lines_and_errors() -> None:
    """link_report_highlighter highlights file paths, line numbers, and broken link categories."""
    sample = (
        "docs/guide.md:4: missing.md (broken_file)\n"
        "docs/a.md:2: b.md#nope (broken_fragment in b.md)\n"
    )
    highlighted = link_report_highlighter()(sample)
    styled = {(sample[span.start : span.end], span.style) for span in highlighted.spans}
    assert ("broken_file", "mdrefit.error") in styled
    assert ("broken_fragment in b.md", "mdrefit.error") in styled
    assert ("docs/guide.md", "mdrefit.path") in styled
    assert ("4", "mdrefit.lineno") in styled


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
