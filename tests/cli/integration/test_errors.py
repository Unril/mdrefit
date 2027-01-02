"""CLI integration tests for errors."""

import json
from dataclasses import replace
from importlib.metadata import version
from io import StringIO
from pathlib import Path

import pytest
from inline_snapshot import snapshot

from mdrefit.backend import EditBackend
from mdrefit.cli import ExitCode, main
from mdrefit.domain.workspace import VirtualWorkspace
from mdrefit.errors import (
    STORAGE_WARNINGS,
    CommitError,
    ConflictError,
    MdrefitError,
    Reason,
    TransactionCode,
    TransactionError,
)
from mdrefit.query import QueryRoot, VfsQuery
from tests.cli.helpers import make_cli


@pytest.mark.parametrize(
    ("args", "data"),
    [
        (["remove"], [r".\docs\guide.md"]),
        ([], [{"op": "remove", "paths": [r".\docs\guide.md"]}]),
    ],
)
def test_json_paths_still_require_forward_slashes(
    args: list[str], data: list[object]
) -> None:
    cli = make_cli(stdin=json.dumps(data))
    assert cli.run(["prepare", *args, "--from-json", "-"]) == ExitCode.INVALID_INPUT
    assert "Use '/' between path segments" in cli.err.getvalue()
    assert not cli.calls


@pytest.mark.parametrize("target", [r"..\out.md", r"C:\out.md", r".\C:\out.md"])
def test_backslashes_do_not_allow_external_writes(target: str) -> None:
    cli = make_cli()
    assert cli.run(["prepare", "remove", target]) == ExitCode.INVALID_INPUT
    assert "INVALID_PATH" in cli.err.getvalue()
    assert not cli.calls


@pytest.mark.parametrize("fmt", ["raw", "table"])
def test_output_error_after_registration_preserves_id_as_one_json_error(
    fmt: str,
) -> None:
    cli = make_cli()
    assert (
        cli.run(
            [
                "--error-format",
                "json",
                "prepare",
                "remove",
                "a.md",
                "--result",
                "[1]",
                "-F",
                fmt,
            ]
        )
        is ExitCode.INVALID_INPUT
    )
    assert not cli.out.getvalue()
    error = json.loads(cli.err.getvalue())
    assert error["code"] == "INVALID_QUERY"
    assert "Prepared edit 0123abcd." in error["message"]


@pytest.mark.parametrize(
    ("error", "exit_code"),
    [
        (ConflictError(Reason.MISSING, "missing"), ExitCode.CONFLICT),
        (
            TransactionError(
                TransactionCode.FILE_CHANGED, "stale", reason=Reason.MODIFIED
            ),
            ExitCode.CONFLICT,
        ),
        (
            CommitError("failed", path="docs/file.md", cleanup_warnings=("busy",)),
            ExitCode.FAILURE,
        ),
    ],
)
def test_json_edit_errors_keep_their_public_fields(
    error: MdrefitError, exit_code: ExitCode
) -> None:
    cli = make_cli(error=error)
    assert cli.run(["--error-format", "json", "apply", "0123abcd"]) is exit_code
    assert json.loads(cli.err.getvalue()) == error.to_dict()
    assert not cli.out.getvalue()


def test_json_workspace_io_error_uses_storage_schema() -> None:
    def fail(_root: str | None) -> VirtualWorkspace:
        raise OSError("unavailable")

    cli = make_cli()
    assert (
        main(
            ["--error-format", "json", "query"],
            deps=replace(cli.deps, open_workspace=fail),
        )
        is ExitCode.FAILURE
    )
    assert json.loads(cli.err.getvalue()) == {
        "error": "StorageError",
        "code": "IO_ERROR",
        "message": "IO_ERROR: unavailable",
    }


def test_missing_command() -> None:
    cli = make_cli()
    assert cli.run([]) == ExitCode.INVALID_INPUT
    assert "missing command" in cli.err.getvalue()


def test_version() -> None:
    cli = make_cli()
    assert cli.run(["--version"]) == ExitCode.SUCCESS
    assert cli.out.getvalue().strip() == version("mdrefit")


def test_command_typo_suggests_query() -> None:
    cli = make_cli()
    assert cli.run(["qury"]) == ExitCode.INVALID_INPUT
    assert 'Did you mean "query"' in cli.err.getvalue()


@pytest.mark.parametrize(
    ("args", "option"),
    [
        (["--error-format", "json", "--color", "invalid", "query"], "--color"),
        (["--color", "invalid", "--error-format=json", "query"], "--color"),
        (["--error-format", "json", "--workspace"], "--workspace"),
    ],
)
def test_global_option_errors_respect_json(args: list[str], option: str) -> None:
    cli = make_cli()
    assert cli.run(args) == ExitCode.INVALID_INPUT
    assert not cli.out.getvalue()
    error = json.loads(cli.err.getvalue())
    assert error["code"] == "INVALID_OPERATION"
    assert option in error["message"]


def test_error_format_after_option_delimiter_is_literal() -> None:
    cli = make_cli()
    args = ["--color", "invalid", "query", "--", "--error-format", "json"]
    assert cli.run(args) == ExitCode.INVALID_INPUT
    assert cli.err.getvalue().startswith("mdrefit: ")


def test_command_typo_json() -> None:
    cli = make_cli()
    assert cli.run(["--error-format", "json", "qury"]) == ExitCode.INVALID_INPUT
    assert json.loads(cli.err.getvalue()) == snapshot(
        {
            "error": "InputError",
            "code": "INVALID_OPERATION",
            "message": 'Unknown command "qury". Did you mean "query"? Available commands: prepare, query, help, apply, undo, status, gc, mcp.',
        }
    )


def test_prepare_typo_lists_subcommands() -> None:
    cli = make_cli()
    assert cli.run(["prepare", "mov"]) == ExitCode.INVALID_INPUT
    assert "move, copy, insert, remove, update" in cli.err.getvalue()


def test_missing_update_scope_names_choices() -> None:
    cli = make_cli()
    assert (
        cli.run(["prepare", "update", "a.md", "--old", "a", "--new", "b"])
        == ExitCode.INVALID_INPUT
    )
    assert "--scope" in cli.err.getvalue()
    assert "all, prose, body, heading, file_link" in cli.err.getvalue()
    assert not cli.calls


def test_whole_section_update_requires_old_before_dispatch() -> None:
    cli = make_cli()
    assert (
        cli.run(["prepare", "update", "a.md/# A", "--scope", "all", "--new", "x"])
        == ExitCode.INVALID_INPUT
    )
    assert "old" in cli.err.getvalue()
    assert not cli.calls


@pytest.mark.parametrize(
    ("command", "guidance"),
    [
        ("", ("[GLOBAL OPTIONS] COMMAND", "DIR", "query", "help jq")),
        (
            "query",
            (
                "[ROOT] [OPTIONS]",
                "NAME VALUE",
                "NAME JSON",
                "workspace root",
                "mdrefit help jq",
            ),
        ),
        ("help", ("mdrefit help jq [TOPIC]", ".path", "traverse")),
        ("prepare", ("include_ignored_glob", "before_context", "after_context")),
        (
            "prepare move",
            ("mdrefit prepare move SOURCE DESTINATION", "--from-json", "--from-lines"),
        ),
        ("prepare copy", ("query each source in order", "current draft")),
        ("prepare insert", ("--from and --select", "piped text", "--content-file")),
        (
            "prepare update",
            (
                "--from and --select",
                "piped text",
                "--old-file",
                "replace the whole fragment",
            ),
        ),
    ],
)
def test_command_help_explains_inputs(command: str, guidance: tuple[str, ...]) -> None:
    cli = make_cli()
    assert cli.run([*command.split(), "--help"]) == ExitCode.SUCCESS
    help_text = " ".join(cli.out.getvalue().split())
    for phrase in guidance:
        assert phrase in help_text
    assert not cli.err.getvalue()


@pytest.mark.parametrize(
    ("error", "expected_exit", "message"),
    [
        pytest.param(
            KeyboardInterrupt(), ExitCode.INTERRUPTED, "interrupted", id="interrupt"
        ),
        pytest.param(
            OSError("unexpected boom"),
            ExitCode.FAILURE,
            "unexpected boom",
            id="os-error",
        ),
    ],
)
def test_workspace_open_failure(
    error: BaseException, expected_exit: ExitCode, message: str
) -> None:
    def fail(_root: str | None) -> VirtualWorkspace:
        raise error

    base = make_cli()
    deps = replace(base.deps, open_workspace=fail)
    assert main(["query"], deps=deps) == expected_exit
    assert message in base.err.getvalue()


def test_keyboard_interrupt_preserves_color_and_flushes_storage_warnings() -> None:
    """KeyboardInterrupt keeps parsed --color and flushes captured storage_warnings first."""

    def interrupt_with_warning(_root: str | None) -> VirtualWorkspace:
        warnings = STORAGE_WARNINGS.get()
        if warnings is not None:
            warnings.append("buffered storage warning")
        raise KeyboardInterrupt

    base = make_cli()
    deps = replace(base.deps, open_workspace=interrupt_with_warning)

    code = main(["--color", "always", "--error-format", "json", "query"], deps=deps)

    assert code is ExitCode.INTERRUPTED
    err = base.err.getvalue()
    assert "buffered storage warning" in err
    assert "interrupted" in err
    assert err.index("buffered storage warning") < err.index("interrupted")
    interrupted_line = next(line for line in err.splitlines() if "interrupted" in line)
    assert "\x1b[" in interrupted_line


def test_patch_keeps_color_and_warnings_off_stdout() -> None:
    # -F patch stays uncolored even under --color always, and warnings go strictly to stderr.
    cli = make_cli()
    code = cli.run(["--color", "always", "query", "0123abcd", "-F", "patch"])
    assert code is ExitCode.SUCCESS
    assert cli.out.getvalue() == snapshot("""\
diff --git a/docs/guide.md b/docs/guide.md
--- a/docs/guide.md
+++ b/docs/guide.md
@@ -1 +1 @@
-old
+new
""")
    assert cli.err.getvalue() == snapshot(
        "\x1b[1;33mwarning: heads-up\x1b[0m\nApply preview · Edit ID: 0123abcd\n"
    )
    assert cli.calls == [
        (
            "query",
            None,
            (
                QueryRoot.parse("0123abcd"),
                VfsQuery(patch=True),
            ),
        )
    ]


@pytest.mark.parametrize(
    "options", [["--select", ".diff"], ["--max-lines", "10"], ["--limit", "1"]]
)
def test_patch_rejects_partial_results(options: list[str]) -> None:
    cli = make_cli()
    assert (
        cli.run(["query", "0123abcd", *options, "-F", "patch"])
        == ExitCode.INVALID_INPUT
    )
    assert "patch" in cli.err.getvalue().lower()


def test_patch_rejects_path_filter_before_preparing() -> None:
    def unexpected_open(root: str | None) -> EditBackend:
        pytest.fail(f"Opened backend for {root!r} before validating path filter")

    cli = make_cli()
    code = main(
        ["query", "0123abcd/a.md", "-F", "patch"],
        deps=replace(cli.deps, open_backend=unexpected_open),
    )
    assert code is ExitCode.INVALID_INPUT
    assert "patch" in cli.err.getvalue().lower()
    assert cli.out.getvalue() == ""
    assert cli.calls == []


def test_broken_multiline_json_reports_whole_json_error() -> None:
    """Broken multi-line JSON array reports whole-JSON error instead of line-1 NDJSON error."""
    cli = make_cli(stdin="[\n  {\n")
    assert cli.run(["prepare", "remove", "--from-json", "-"]) == ExitCode.INVALID_INPUT
    assert "Invalid JSON in --from-json input:" in cli.err.getvalue()
    assert "line 1 of --from-json" not in cli.err.getvalue()


def test_invalid_ndjson_reports_physical_line_before_preparing() -> None:
    cli = make_cli(stdin='{"path":"gui\u2028de.md"}\r\n\n{bad}\n')
    assert cli.run(["prepare", "remove", "--from-json", "-"]) == ExitCode.INVALID_INPUT
    assert "line 3 of --from-json" in cli.err.getvalue()
    assert cli.calls == []


def test_missing_from_json_file(tmp_path: Path) -> None:
    cli = make_cli()
    missing = tmp_path / "missing.json"
    assert cli.run(["prepare", "--from-json", str(missing)]) == ExitCode.INVALID_INPUT
    assert "missing.json" in cli.err.getvalue()


def test_interactive_update_requires_new() -> None:
    class _TtyStringIO(StringIO):
        def isatty(self) -> bool:
            return True

    base = make_cli(is_tty=True)
    tty_deps = replace(base.deps, stdin=_TtyStringIO())
    assert (
        main(
            ["prepare", "update", "a.md", "--scope", "prose", "--old", "a"],
            deps=tty_deps,
        )
        == ExitCode.INVALID_INPUT
    )
    assert "Provide --new" in base.err.getvalue()


@pytest.mark.parametrize(
    ("argv", "stdin", "expected_exit", "expected_err"),
    [
        pytest.param(
            ["prepare"],
            "",
            ExitCode.INVALID_INPUT,
            "--from-json",
            id="prepare-missing-operation",
        ),
        pytest.param(
            ["query", "0123abcd", "--from-json", "-"],
            '{"op":"remove","target":"a.md"}',
            ExitCode.INVALID_INPUT,
            "from-json",
            id="query-edit-with-from-json",
        ),
        pytest.param(
            ["prepare", "--from-json", "-"],
            "",
            ExitCode.INVALID_INPUT,
            "json_invalid",
            id="prepare-json-empty-stdin",
        ),
        pytest.param(
            ["prepare", "--from-json", "-"],
            "{bad",
            ExitCode.INVALID_INPUT,
            "json_invalid",
            id="prepare-json-syntax",
        ),
        pytest.param(
            ["prepare", "--from-json", "-"],
            "[]",
            ExitCode.INVALID_INPUT,
            "at least one operation",
            id="prepare-json-empty-array",
        ),
        pytest.param(
            ["prepare", "--from-json", "-"],
            '{"op":"bogus"}',
            ExitCode.INVALID_INPUT,
            "list_type",
            id="prepare-json-bad-op",
        ),
        pytest.param(
            ["prepare", "move", "--from-json", "-", "--to", "dest"],
            "[123]",
            ExitCode.INVALID_INPUT,
            "path strings",
            id="move-json-non-string-item",
        ),
        pytest.param(
            ["prepare", "move", "--from-json", "-", "--to", "dest"],
            "[]",
            ExitCode.CONFLICT,
            "empty",
            id="move-json-empty-array",
        ),
        pytest.param(
            ["prepare", "remove", "--from-json", "-"],
            "[]",
            ExitCode.CONFLICT,
            "empty",
            id="remove-json-empty-array",
        ),
        pytest.param(
            ["prepare", "move", "--from-json", "-", "--to", "dest"],
            "",
            ExitCode.CONFLICT,
            "empty",
            id="move-json-empty-stdin",
        ),
        pytest.param(
            ["prepare", "move", "--from-json", "-"],
            '[{"bad":1}]',
            ExitCode.INVALID_INPUT,
            "--to",
            id="move-json-object-without-to",
        ),
        pytest.param(
            ["prepare", "move", "--from-json", "-", "--before", "## A"],
            '[{"source":"a.md","destination":"b.md"}]',
            ExitCode.INVALID_INPUT,
            "--to",
            id="move-json-before-without-to",
        ),
        pytest.param(
            ["prepare", "move", "--from-lines", "-", "--to", "dest"],
            "\r\n\n",
            ExitCode.CONFLICT,
            "empty",
            id="move-lines-empty",
        ),
        pytest.param(
            ["prepare", "move", "--from-lines", "-"],
            "a.md\n",
            ExitCode.INVALID_INPUT,
            "--to",
            id="move-lines-no-to",
        ),
        pytest.param(
            ["prepare", "move", "only-one.md"],
            "",
            ExitCode.INVALID_INPUT,
            "destination",
            id="move-single-positional",
        ),
        pytest.param(
            ["prepare", "move", "a.md", "b.md", "c.md"],
            "",
            ExitCode.INVALID_INPUT,
            "--to",
            id="move-three-positional-no-to",
        ),
        pytest.param(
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
            "cannot combine inline --new",
            id="update-new-and-new-file",
        ),
        pytest.param(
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
            id="update-two-stdin-consumers",
        ),
        pytest.param(
            ["prepare", "remove", "a.md", "--from-lines", "-"],
            "b.md\n",
            ExitCode.INVALID_INPUT,
            "from-lines",
            id="remove-positional-with-lines",
        ),
        pytest.param(
            ["gc", "--older-than", "bad"],
            "",
            ExitCode.INVALID_INPUT,
            "duration",
            id="gc-bad-duration",
        ),
        pytest.param(
            ["gc", "--older-than", "-1h"],
            "",
            ExitCode.INVALID_INPUT,
            "duration",
            id="gc-negative-duration",
        ),
        pytest.param(
            ["query", "docs", "--argjson", "x", "{bad"],
            "",
            ExitCode.INVALID_INPUT,
            "--argjson",
            id="query-bad-argjson",
        ),
        pytest.param(
            ["query", "docs", "--argjson", "x", "NaN"],
            "",
            ExitCode.INVALID_INPUT,
            "--argjson",
            id="query-nonfinite-argjson",
        ),
    ],
)
def test_cli_input_validation_errors(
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
        pytest.param(
            ["prepare", "--bogus"],
            "unknown option",
            "subcommand",
            id="prepare-unknown-flag",
        ),
        pytest.param(["query", "--unknown[1]"], "unknown option", "invalid_path"),
        pytest.param(["query", "--bogus"], "unknown option", "invalid_operation"),
        pytest.param(
            ["query", "-\u0661"],
            "unknown option",
            "invalid_operation",
            id="query-non-ascii-digit",
        ),
        pytest.param(["query", "-0"], "invalid_operation", "unknown option"),
        pytest.param(
            ["query", "-01"],
            "invalid_operation",
            "unknown option",
            id="query-leading-zero",
        ),
        pytest.param(["apply", "-0"], "invalid_operation", None, id="apply-zero"),
        pytest.param(
            ["undo", "-01"], "invalid_operation", None, id="undo-leading-zero"
        ),
        pytest.param(
            ["status", "-n", "-1"], "must be >= 0", None, id="status-negative-limit"
        ),
    ],
)
def test_invalid_stack_refs_and_negative_status_limit(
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


@pytest.mark.parametrize(
    ("prefix", "typo", "suggestion"),
    [
        ([], "cope", "copy"),
        ([], "rename", "move"),
        (["remove", "b.md", "+"], "rename", "move"),
    ],
)
def test_prepare_suggests_the_intended_operation(
    prefix: list[str], typo: str, suggestion: str
) -> None:
    """Mistyped `prepare` subcommand with flags like `--to` reports the typo instead of `Unknown option`."""
    cli = make_cli()
    assert (
        cli.run(
            [
                "prepare",
                *prefix,
                typo,
                "notes/decisions.md/# Decisions",
                "--to",
                "test.md",
            ]
        )
        is ExitCode.INVALID_INPUT
    )
    err = cli.err.getvalue()
    assert repr(typo) in err
    assert f"did you mean {suggestion!r}" in err
    assert "Unknown option" not in err


def test_workspace_named_prepare_does_not_trigger_prepare_typo_hint() -> None:
    """`-W prepare nonexistent_cmd` skips global option values when checking for `prepare`."""
    cli = make_cli()
    assert cli.run(["-W", "prepare", "nonexistent_cmd"]) is ExitCode.INVALID_INPUT
    err = cli.err.getvalue()
    assert "Invalid prepare subcommand" not in err
    assert "nonexistent_cmd" in err
