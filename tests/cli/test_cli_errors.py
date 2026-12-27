"""Isolated CLI tests for exit codes, help, color policy, validation matrix, and errors."""

import json
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from typing import cast

import pytest

from mdrefit.cli import ExitCode, main
from mdrefit.cli.context import CliContext, CliDependencies, ColorMode
from mdrefit.common import EditId
from mdrefit.domain.paths import VirtualWorkspace
from mdrefit.domain.preview import DiffMode, PreviewOptions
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
from mdrefit.persistence.store import TransactionStatus, TransactionSummary

from .helpers import MakeCli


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


def test_help_version_missing_unknown_interrupt_and_prepare_typo(
    make_cli: MakeCli,
) -> None:
    cli = make_cli()
    assert cli.run([]) == ExitCode.INVALID_INPUT
    assert "missing command" in cli.err.getvalue()

    cli = make_cli()
    assert cli.run(["--version"]) == ExitCode.SUCCESS
    assert cli.out.getvalue().strip()

    cli = make_cli()
    assert cli.run(["qury"]) == ExitCode.INVALID_INPUT
    assert 'Did you mean "query"' in cli.err.getvalue()

    cli = make_cli()
    assert cli.run(["--error-format", "json", "qury"]) == ExitCode.INVALID_INPUT
    assert json.loads(cli.err.getvalue())["code"] == "INVALID_OPERATION"

    # Typo under prepare hits @prepare_app.default and prints valid subcommands.
    cli = make_cli()
    assert cli.run(["prepare", "mov"]) == ExitCode.INVALID_INPUT
    assert "move, copy, insert, remove, update, patch" in cli.err.getvalue()

    cli = make_cli()
    assert cli.run(["prepare", "move", "--help"]) == ExitCode.SUCCESS
    assert "--to" in cli.out.getvalue()
    assert "--from-json" in cli.out.getvalue()
    assert "--from-lines" in cli.out.getvalue()
    assert not cli.err.getvalue()

    def interrupt(_root: str | None) -> VirtualWorkspace:
        raise KeyboardInterrupt

    base = make_cli()
    int_deps = CliDependencies(
        open_workspace=interrupt,
        open_backend=base.deps.open_backend,
        serve_mcp=base.deps.serve_mcp,
        stdin=base.deps.stdin,
        stdout=base.out,
        stderr=base.err,
        is_tty=False,
    )
    assert main(["query"], deps=int_deps) == ExitCode.INTERRUPTED
    assert "interrupted" in base.err.getvalue()


def test_color_policy_and_uncolored_patch_output(
    make_cli: MakeCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli_tty = make_cli(is_tty=True)
    cli_pipe = make_cli(is_tty=False)

    monkeypatch.delenv("NO_COLOR", raising=False)
    assert CliContext(color=ColorMode.AUTO, deps=cli_tty.deps).use_color() is True
    assert CliContext(color=ColorMode.AUTO, deps=cli_pipe.deps).use_color() is False
    assert CliContext(color=ColorMode.NEVER, deps=cli_tty.deps).use_color() is False
    assert CliContext(color=ColorMode.ALWAYS, deps=cli_pipe.deps).use_color() is True

    monkeypatch.setenv("NO_COLOR", "1")
    assert CliContext(color=ColorMode.AUTO, deps=cli_tty.deps).use_color() is False
    assert CliContext(color=ColorMode.ALWAYS, deps=cli_tty.deps).use_color() is True

    # -F patch stays uncolored even under --color always, and warnings go strictly to stderr.
    cli = make_cli()
    code = cli.run(["--color", "always", "prepare", "0123abcd", "-F", "patch"])
    assert code is ExitCode.SUCCESS
    assert "\x1b[" not in cli.out.getvalue()
    assert cli.out.getvalue().startswith("diff --git a/a.md b/a.md\n")
    assert "undo-warn" in cli.err.getvalue()
    assert "Undo preview · Edit ID: 0123abcd" in cli.err.getvalue()
    assert "Edit ID:" not in cli.out.getvalue()
    _, preview_opts = cast(tuple[str, PreviewOptions], cli.calls[0][2])
    assert preview_opts.diff is DiffMode.FULL
    assert preview_opts.untruncated is True

    # -F patch rejects --diff files and --max-lines.
    assert (
        make_cli().run(["prepare", "0123abcd", "--diff", "files", "-F", "patch"])
        == ExitCode.INVALID_INPUT
    )
    assert (
        make_cli().run(["prepare", "0123abcd", "--max-lines", "10", "-F", "patch"])
        == ExitCode.INVALID_INPUT
    )


def test_patch_rejects_file_filters_before_preparing(make_cli: MakeCli) -> None:
    cli = make_cli()
    code = cli.run(["prepare", "0123abcd", "--file", "a.md", "-F", "patch"])
    assert code is ExitCode.INVALID_INPUT
    assert "--file" in cli.err.getvalue()
    assert cli.out.getvalue() == ""
    assert cli.calls == []


def test_broken_multiline_json_reports_whole_json_error(make_cli: MakeCli) -> None:
    """Broken multi-line JSON array reports whole-JSON error instead of line-1 NDJSON error."""
    cli = make_cli(stdin="[\n  {\n")
    assert cli.run(["prepare", "remove", "--from-json", "-"]) == ExitCode.INVALID_INPUT
    assert "Invalid JSON in --from-json input:" in cli.err.getvalue()
    assert "line 1 of --from-json" not in cli.err.getvalue()


def test_invalid_ndjson_reports_physical_line_before_preparing(
    make_cli: MakeCli,
) -> None:
    cli = make_cli(stdin='{"path":"guide.md"}\n\n{bad}\n')
    assert cli.run(["prepare", "remove", "--from-json", "-"]) == ExitCode.INVALID_INPUT
    assert "line 3 of --from-json" in cli.err.getvalue()
    assert cli.calls == []


def test_missing_from_json_file_and_interactive_tty_missing_new(
    make_cli: MakeCli, tmp_path: Path
) -> None:
    """Missing --from-json file and omitted --new on a TTY both return INVALID_INPUT."""
    assert (
        make_cli().run(["prepare", "--from-json", str(tmp_path / "missing.json")])
        == ExitCode.INVALID_INPUT
    )

    class _TtyStringIO(StringIO):
        def isatty(self) -> bool:
            return True

    base = make_cli(is_tty=True)
    tty_deps = CliDependencies(
        open_workspace=base.deps.open_workspace,
        open_backend=base.deps.open_backend,
        serve_mcp=base.deps.serve_mcp,
        stdin=_TtyStringIO(),
        stdout=base.out,
        stderr=base.err,
        is_tty=True,
    )
    assert (
        main(
            ["prepare", "update", "a.md", "--scope", "prose", "--old", "a"],
            deps=tty_deps,
        )
        == ExitCode.INVALID_INPUT
    )


def test_default_serve_mcp_delegates_and_unexpected_oserror_maps_to_failure(
    make_cli: MakeCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default CliDependencies.serve_mcp calls mdrefit.mcp.run_server; OSError maps to FAILURE."""
    import mdrefit.mcp as mcp_mod

    served: list[str | None] = []

    def _fake_serve(*, workspace: str | None = None) -> None:
        served.append(workspace)

    monkeypatch.setattr(mcp_mod, "run_server", _fake_serve)
    CliDependencies().serve_mcp("/proj")
    assert served == ["/proj"]

    def boom(_root: str | None) -> VirtualWorkspace:
        raise OSError("unexpected boom")

    base = make_cli()
    boom_deps = CliDependencies(
        open_workspace=boom,
        open_backend=base.deps.open_backend,
        serve_mcp=base.deps.serve_mcp,
        stdin=base.deps.stdin,
        stdout=base.out,
        stderr=base.err,
        is_tty=False,
    )
    assert main(["query"], deps=boom_deps) == ExitCode.FAILURE
    assert "unexpected boom" in base.err.getvalue()


@pytest.mark.parametrize(
    ("argv", "stdin", "expected_exit", "expected_err"),
    [
        (["prepare"], "", ExitCode.INVALID_INPUT, "pass either"),
        (
            ["prepare", "0123abcd", "--from-json", "-"],
            '{"op":"remove","target":"a.md"}',
            ExitCode.INVALID_INPUT,
            "pass either",
        ),
        (["prepare", "--from-json", "-"], "", ExitCode.INVALID_INPUT, "empty"),
        (["prepare", "--from-json", "-"], "{bad", ExitCode.INVALID_INPUT, "json"),
        (["prepare", "--from-json", "-"], "[]", ExitCode.INVALID_INPUT, "object"),
        (
            ["prepare", "--from-json", "-"],
            '{"op":"bogus"}',
            ExitCode.INVALID_INPUT,
            "op",
        ),
        (
            ["prepare", "move", "--from-json", "-", "--to", "dest"],
            "[123]",
            ExitCode.INVALID_INPUT,
            "json",
        ),
        (
            ["prepare", "move", "--from-json", "-", "--to", "dest"],
            "[]",
            ExitCode.INVALID_INPUT,
            "empty",
        ),
        (
            ["prepare", "move", "--from-json", "-", "--to", "dest"],
            "",
            ExitCode.CONFLICT,
            "empty",
        ),
        (
            ["prepare", "move", "--from-json", "-"],
            '[{"bad":1}]',
            ExitCode.INVALID_INPUT,
            "json",
        ),
        (
            ["prepare", "move", "--from-json", "-", "--before", "## A"],
            '[{"source":"a.md","destination":"b.md"}]',
            ExitCode.INVALID_INPUT,
            "before",
        ),
        (
            ["prepare", "move", "--from-lines", "-", "--to", "dest"],
            "\r\n\n",
            ExitCode.CONFLICT,
            "empty",
        ),
        (
            ["prepare", "move", "--from-lines", "-"],
            "a.md\n",
            ExitCode.INVALID_INPUT,
            "--to",
        ),
        (["prepare", "move", "only-one.md"], "", ExitCode.INVALID_INPUT, "destination"),
        (
            ["prepare", "move", "a.md", "b.md", "c.md"],
            "",
            ExitCode.INVALID_INPUT,
            "--to",
        ),
        (
            [
                "prepare",
                "update",
                "a.md",
                "--scope",
                "prose",
                "--old",
                "a",
                "--new",
                "b",
                "--new-file",
                "-",
            ],
            "c",
            ExitCode.INVALID_INPUT,
            "new",
        ),
        (
            [
                "prepare",
                "update",
                "--from-lines",
                "-",
                "--new-file",
                "-",
                "--scope",
                "prose",
                "--old",
                "a",
            ],
            "x",
            ExitCode.INVALID_INPUT,
            "stdin",
        ),
        (
            ["prepare", "remove", "a.md", "--from-lines", "-"],
            "b.md\n",
            ExitCode.INVALID_INPUT,
            "from-lines",
        ),
        (["gc", "--older-than", "bad"], "", ExitCode.INVALID_INPUT, "duration"),
        (["gc", "--older-than", "-1h"], "", ExitCode.INVALID_INPUT, "duration"),
        (
            ["query", "docs", "--argjson", "x", "{bad"],
            "",
            ExitCode.INVALID_INPUT,
            "json",
        ),
    ],
    ids=[
        "prepare-missing-arg",
        "prepare-id-with-from-json",
        "prepare-json-empty",
        "prepare-json-syntax",
        "prepare-json-array",
        "prepare-json-bad-op",
        "move-json-non-string-item",
        "move-json-empty-array",
        "move-json-empty-stdin",
        "move-json-bad-object",
        "move-json-before-conflict",
        "move-lines-empty",
        "move-lines-no-to",
        "move-single-positional",
        "move-three-positional-no-to",
        "update-new-and-new-file",
        "update-two-stdin-consumers",
        "remove-positional-with-lines",
        "gc-bad-duration",
        "gc-negative-duration",
        "query-bad-argjson",
    ],
)
def test_cli_input_validation_errors(
    make_cli: MakeCli,
    argv: list[str],
    stdin: str,
    expected_exit: ExitCode,
    expected_err: str,
) -> None:
    """Reject malformed CLI combinations, JSON payloads, durations, and jq vars."""
    cli = make_cli(stdin=stdin)
    assert cli.run(argv) is expected_exit
    assert expected_err in cli.err.getvalue().lower()


@pytest.mark.parametrize(
    ("argv", "expected_err", "unexpected_err"),
    [
        (["prepare", "-0"], "invalid_operation", None),
        (["prepare", "-01"], "invalid_operation", None),
        (["prepare", "-1.5"], "invalid_operation", None),
        (["prepare", "--bogus"], "unknown option", "subcommand"),
        (["apply", "-0"], "invalid_operation", None),
        (["undo", "-01"], "invalid_operation", None),
        (["status", "-n", "-1"], "must be >= 0", None),
    ],
    ids=[
        "prepare-zero",
        "prepare-leading-zero",
        "prepare-float",
        "prepare-unknown-flag",
        "apply-zero",
        "undo-leading-zero",
        "status-negative-limit",
    ],
)
def test_invalid_stack_refs_and_negative_status_limit(
    make_cli: MakeCli,
    argv: list[str],
    expected_err: str,
    unexpected_err: str | None,
) -> None:
    """Malformed stack references, unknown options, and negative status limits emit exact errors."""
    cli = make_cli()
    assert cli.run(argv) is ExitCode.INVALID_INPUT
    err = cli.err.getvalue().lower()
    assert expected_err in err
    if unexpected_err is not None:
        assert unexpected_err not in err
    if argv[0] == "prepare" and unexpected_err is None:
        assert "subcommand" in err


@pytest.mark.parametrize(
    ("summaries", "argv"),
    [
        ((), ["apply", "-1"]),
        ((), ["undo", "-1"]),
        ((), ["prepare", "-1"]),
        (None, ["apply", "-5"]),
        (None, ["undo", "-5"]),
    ],
    ids=[
        "empty-apply",
        "empty-undo",
        "empty-prepare",
        "out-of-range-apply",
        "out-of-range-undo",
    ],
)
def test_out_of_range_stack_refs_return_conflict(
    make_cli: MakeCli, summaries: tuple[TransactionSummary, ...] | None, argv: list[str]
) -> None:
    """Out-of-range or empty-stack -N references exit with CONFLICT (EDIT_EXPIRED)."""
    cli = make_cli(summaries=summaries)
    assert cli.run(argv) is ExitCode.CONFLICT
    assert "EDIT_EXPIRED" in cli.err.getvalue()


@pytest.mark.parametrize("argv", [["prepare", "ab"], ["apply", "ab"], ["undo", "ABC"]])
def test_short_or_uppercase_hex_prefix_rejected_as_invalid_input(
    make_cli: MakeCli, argv: list[str]
) -> None:
    """Prefixes shorter than 3 hex chars or uppercase hex fail with INVALID_INPUT without opening backend."""
    cli = make_cli(summaries=())
    assert cli.run(argv) is ExitCode.INVALID_INPUT
    assert "invalid_operation" in cli.err.getvalue().lower()
    assert cli.calls == []


@pytest.mark.parametrize(
    "argv", [["prepare", "fff"], ["apply", "fff"], ["undo", "fff"]]
)
def test_unmatched_hex_prefix_returns_edit_expired(
    make_cli: MakeCli, argv: list[str]
) -> None:
    """Unmatched 3--7 hex prefixes exit with CONFLICT (EDIT_EXPIRED), including on undo."""
    cli = make_cli(summaries=())
    assert cli.run(argv) is ExitCode.CONFLICT
    assert "EDIT_EXPIRED" in cli.err.getvalue()


@pytest.mark.parametrize(
    "argv", [["prepare", "abc"], ["apply", "abc"], ["undo", "abc"]]
)
def test_ambiguous_hex_prefix_returns_conflict_with_candidates(
    make_cli: MakeCli, argv: list[str]
) -> None:
    """Ambiguous 3--7 hex prefixes fail with CONFLICT (ambiguous) listing matching full IDs."""
    now = datetime(2026, 12, 25, 19, 0, tzinfo=UTC)
    summaries = (
        TransactionSummary(
            edit_id=EditId("abc11111"),
            workspace_root="/ws",
            status=TransactionStatus.PENDING,
            busy=False,
            diff_stats="+1 -1",
            created_at=now,
            updated_at=now,
        ),
        TransactionSummary(
            edit_id=EditId("abc22222"),
            workspace_root="/ws",
            status=TransactionStatus.COMMITTED,
            busy=False,
            diff_stats="+2 -2",
            created_at=now,
            updated_at=now,
        ),
    )
    cli = make_cli(summaries=summaries)
    assert cli.run(argv) is ExitCode.CONFLICT
    err = cli.err.getvalue()
    assert "abc11111" in err
    assert "abc22222" in err


def test_mistyped_prepare_subcommand_with_subcommand_flags_suggests_command(
    make_cli: MakeCli,
) -> None:
    """Mistyped `prepare` subcommand with flags like `--to` reports the typo instead of `Unknown option`."""
    cli = make_cli()
    assert (
        cli.run(
            ["prepare", "cope", "notes/decisions.md/# Decisions", "--to", "test.md"]
        )
        is ExitCode.INVALID_INPUT
    )
    err = cli.err.getvalue()
    assert "'cope'" in err
    assert "did you mean 'copy'" in err
    assert "Unknown option" not in err


@pytest.mark.parametrize(
    ("argv", "expected_suggestion"),
    [
        (["show"], "status"),
        (["revert", "-1"], "undo"),
        (["prepare", "rm", "docs/a.md"], "remove"),
        (["prepare", "cp", "docs/a.md", "docs/b.md"], "copy"),
        (["prepare", "add", "docs/a.md/# Intro", "--content", "hi"], "insert"),
    ],
    ids=[
        "show-status",
        "revert-undo",
        "prepare-rm",
        "prepare-cp",
        "prepare-add-insert",
    ],
)
def test_command_synonyms_steer_did_you_mean_suggestions(
    make_cli: MakeCli, argv: list[str], expected_suggestion: str
) -> None:
    """Common command synonyms remain non-executable and suggest the canonical command."""
    cli = make_cli()
    assert cli.run(argv) is ExitCode.INVALID_INPUT
    err = cli.err.getvalue().lower()
    assert "did you mean" in err
    assert expected_suggestion in err


def test_workspace_named_prepare_does_not_trigger_prepare_typo_hint(
    make_cli: MakeCli,
) -> None:
    """F05: `-W prepare nonexistent_cmd` skips global option values when checking for `prepare`."""
    cli = make_cli()
    assert cli.run(["-W", "prepare", "nonexistent_cmd"]) is ExitCode.INVALID_INPUT
    err = cli.err.getvalue()
    assert "Invalid prepare subcommand" not in err
    assert "nonexistent_cmd" in err
