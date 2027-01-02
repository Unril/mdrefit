"""CLI integration tests for edits."""

import json
from pathlib import Path

import pytest
from dirty_equals import IsPartialDict
from inline_snapshot import snapshot

from mdrefit.cli import ExitCode
from mdrefit.domain.intents import (
    Insert,
    Move,
    Remove,
    Step,
    Update,
    UpdateContext,
    UpdateScope,
)
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from tests.cli.helpers import make_cli


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["-F", "raw"], "Select a scalar"),
        (["-F", "plain"], "plain"),
        (["-F", "patch", "--max-lines", "2"], "clipping"),
        (["-F", "patch", "--result", ".diff"], "unfiltered"),
        (["--result", "[invalid"], "invalid_query"),
        (["-F", "text", "+", "remove", "y.md", "-F", "json"], "only once"),
    ],
)
def test_invalid_review_flags_fail_before_backend(
    options: list[str], message: str
) -> None:
    cli = make_cli()
    assert cli.run(["prepare", "remove", "x.md", *options]) is ExitCode.INVALID_INPUT
    assert message.lower() in cli.err.getvalue().lower()
    assert not cli.calls


def test_merged_review_options_reach_one_preparation() -> None:
    cli = make_cli()
    assert (
        cli.run(
            [
                "prepare",
                "remove",
                "x.md",
                "--result",
                ".diff",
                "+",
                "remove",
                "y.md",
                "--max-lines",
                "2",
                "-F",
                "text",
            ]
        )
        is ExitCode.SUCCESS
    )
    request = cli.prepared_call()
    assert request.query.select == ".diff"
    assert request.query.max_lines == 2
    assert cli.out.getvalue().endswith("-old\n+new\n")


def test_prepare_move_without_link_repair() -> None:
    cli = make_cli()
    assert (
        cli.run(
            [
                "prepare",
                "move",
                r".\docs\guide.md",
                r"archive\guide.md",
                "--no-repair-links",
                "-F",
                "json",
            ]
        )
        == ExitCode.SUCCESS
    ), cli.err.getvalue()
    assert json.loads(cli.out.getvalue())["edit_id"] == "0123abcd"
    assert cli.prepared_call().steps == (
        Step(
            operation=Move(
                source=VfsPath.parse("docs/guide.md"),
                destination=VfsDestination(VfsPath.parse("archive/guide.md")),
            ),
            repair_links=False,
        ),
    )


def test_prepare_json_shows_the_file_summary() -> None:
    cli = make_cli()
    assert (
        cli.run(
            [
                "prepare",
                "update",
                "docs/guide.md",
                "--scope",
                "prose",
                "--old",
                "old",
                "--new",
                "new",
                "-F",
                "json",
            ]
        )
        is ExitCode.SUCCESS
    )
    assert cli.out.getvalue().count("\n") == 1
    assert json.loads(cli.out.getvalue()) == snapshot(
        {
            "edit_id": "0123abcd",
            "mode": "preview",
            "items": [
                {
                    "path": "docs/guide.md",
                    "action": "modify",
                    "added": 1,
                    "removed": 1,
                    "derived": False,
                }
            ],
            "truncated": False,
            "next_skip": None,
            "meta": None,
            "warnings": ["heads-up"],
            "stats": {"modified": 1, "added": 0, "deleted": 0, "moved": 0},
            "replacements": 1,
            "diff_stats": "+1 -1",
        }
    )


def test_prepare_move_stream_shares_destination() -> None:
    stream = make_cli(stdin='"a.md"\n"b.md"\n')
    assert (
        stream.run(["prepare", "move", "--from-json", "-", "--to", "docs"])
        == ExitCode.SUCCESS
    )
    docs = VfsDestination(VfsPath.parse("docs"))
    assert stream.prepared_call().steps == (
        Step(operation=Move(source=VfsPath.parse("a.md"), destination=docs)),
        Step(operation=Move(source=VfsPath.parse("b.md"), destination=docs)),
    )


def test_prepare_copy_from_lines() -> None:
    copy_cli = make_cli(stdin="docs\\guide.md/# Guide\n\n")
    assert (
        copy_cli.run(["prepare", "copy", "--from-lines", "-", "--to", "out.md"])
        == ExitCode.SUCCESS
    ), copy_cli.err.getvalue()
    assert copy_cli.prepared_call().steps == (
        Step(
            operation=Insert(
                content=VfsPath.parse("docs/guide.md/# Guide"),
                destination=VfsDestination(VfsPath.parse("out.md")),
            )
        ),
    )


@pytest.mark.parametrize(
    ("scope", "old", "new"),
    [
        (UpdateScope.FILE_LINK, "docs/old.md", "docs/new.md"),
        (UpdateScope.BODY, r".\docs\old.md", r"docs\new.md"),
    ],
)
def test_only_file_link_treats_update_values_as_paths(
    scope: UpdateScope, old: str, new: str
) -> None:
    cli = make_cli()
    args = [
        "prepare",
        "update",
        r".\docs\guide.md",
        "--scope",
        scope.value,
        "--old",
        r".\docs\old.md",
        "--new",
        r"docs\new.md",
    ]
    assert cli.run(args) == ExitCode.SUCCESS, cli.err.getvalue()
    (step,) = cli.prepared_call().steps
    assert step.operation == Update(
        target=VfsPath.parse("docs/guide.md"), scope=scope, old=old, new=new
    )


def test_prepare_remove_preserves_unicode_line_separator_in_ndjson() -> None:
    cli = make_cli(stdin='"a\u2028b.md"\r\n"c.md"\n')
    assert cli.run(["prepare", "remove", "--from-json", "-"]) == ExitCode.SUCCESS
    assert cli.prepared_call().steps == (
        Step(operation=Remove(target=VfsPath.parse("a\u2028b.md"))),
        Step(operation=Remove(target=VfsPath.parse("c.md"))),
    )


def test_prepare_remove_json_array() -> None:
    rm_json = make_cli(stdin='["docs/guide.md", "docs/links.md"]')
    assert rm_json.run(["prepare", "remove", "--from-json", "-"]) == ExitCode.SUCCESS
    assert rm_json.prepared_call().steps == (
        Step(operation=Remove(target=VfsPath.parse("docs/guide.md"))),
        Step(operation=Remove(target=VfsPath.parse("docs/links.md"))),
    )


def test_prepare_remove_crlf_keeps_spaces() -> None:
    rm_crlf = make_cli(stdin=" guide.md\r\n\r\ndocs/links.md \nlast.md")
    assert (
        rm_crlf.run(["prepare", "remove", "--from-lines", "-"]) == ExitCode.SUCCESS
    ), rm_crlf.err.getvalue()
    assert rm_crlf.prepared_call().steps == (
        Step(operation=Remove(target=VfsPath.parse(" guide.md"))),
        Step(operation=Remove(target=VfsPath.parse("docs/links.md "))),
        Step(operation=Remove(target=VfsPath.parse("last.md"))),
    )


def test_prepare_from_json_file(tmp_path: Path) -> None:
    """prepare --from-json reads operation JSON from files."""
    op_file = tmp_path / "op.json"
    op_file.write_text(
        json.dumps([{"op": "remove", "paths": ["docs/guide.md"]}]), encoding="utf-8"
    )
    file_cli = make_cli()
    assert file_cli.run(["prepare", "--from-json", str(op_file)]) == ExitCode.SUCCESS
    assert file_cli.prepared_call().steps == (
        Step(operation=Remove(target=VfsPath.parse("docs/guide.md"))),
    )


@pytest.mark.parametrize(
    "args",
    [["prepare", "patch", "guide.md"], ["prepare", "--from-json", "-"]],
    ids=["subcommand", "json"],
)
def test_cli_rejects_patch_input(args: list[str]) -> None:
    cli = make_cli(
        stdin=json.dumps([{"op": "patch", "path": "guide.md", "patch": "@@\n-X\n+Y\n"}])
    )
    assert cli.run(args) == ExitCode.INVALID_INPUT
    assert "patch" in cli.err.getvalue().lower()
    assert cli.calls == []


@pytest.mark.parametrize(
    "tokens",
    [
        ["+", "remove", "a.md"],
        ["remove", "a.md", "+"],
        ["remove", "a.md", "+", "+", "remove", "b.md"],
    ],
)
def test_empty_chain_steps_fail_before_preparation(tokens: list[str]) -> None:
    cli = make_cli()
    assert cli.run(["prepare", *tokens]) == ExitCode.INVALID_INPUT
    assert "Every step around '+'" in cli.err.getvalue()
    assert cli.calls == []


def test_chained_edit_retains_path_order_and_step_options() -> None:
    cli = make_cli()
    assert (
        cli.run(
            [
                "prepare",
                "move",
                "b.md",
                "a.md",
                "--to",
                "docs",
                "--no-repair-links",
                "+",
                "remove",
                "docs/b.md",
                "--include-ignored",
                "*.md",
                "-F",
                "json",
            ]
        )
        is ExitCode.SUCCESS
    ), cli.err.getvalue()
    steps = cli.prepared_call().steps
    docs = VfsDestination(VfsPath.parse("docs"))
    assert steps == (
        Step(
            operation=Move(source=VfsPath.parse("b.md"), destination=docs),
            repair_links=False,
        ),
        Step(
            operation=Move(source=VfsPath.parse("a.md"), destination=docs),
            repair_links=False,
        ),
        Step(
            operation=Remove(target=VfsPath.parse("docs/b.md")),
            include_ignored_glob="*.md",
        ),
    )
    assert json.loads(cli.out.getvalue())["items"] == snapshot(
        [
            {
                "path": "docs/guide.md",
                "action": "modify",
                "added": 1,
                "removed": 1,
                "derived": False,
            }
        ]
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [("new.txt", "replacement"), ("-", "from-stdin")],
    ids=["disk", "stdin"],
)
def test_prepare_update_new_file_from_disk_and_stdin(
    tmp_path: Path, source: str, expected: str
) -> None:
    cli = make_cli(stdin="from-stdin")
    if source != "-":
        new_file = tmp_path / source
        new_file.write_text("replacement", encoding="utf-8")
        source = str(new_file)

    status = cli.run(
        [
            "prepare",
            "update",
            "docs/guide.md",
            "--scope",
            "prose",
            "--old",
            "Intro",
            "--new-file",
            source,
        ]
    )
    assert status == ExitCode.SUCCESS, cli.err.getvalue()
    assert cli.prepared_call().steps == (
        Step(
            operation=Update(
                target=VfsPath.parse("docs/guide.md"),
                scope=UpdateScope.PROSE,
                old="Intro",
                new=expected,
            )
        ),
    )


@pytest.mark.parametrize(
    "bad_cmd",
    [
        [
            "prepare",
            "update",
            "--from-json",
            "-",
            "--scope",
            "prose",
            "--new-file",
            "-",
        ],
        [
            "prepare",
            "update",
            "--from-lines",
            "-",
            "--scope",
            "prose",
            "--old-file",
            "-",
            "--new",
            "b",
        ],
        ["prepare", "move", "--from-json", "-", "--from-lines", "-", "--to", "x.md"],
    ],
    ids=["json-with-new-file", "lines-with-old-file", "json-with-lines"],
)
def test_single_stdin_consumer_rejects_conflicts(bad_cmd: list[str]) -> None:
    """Only one CLI argument per invocation may consume stdin."""
    cli = make_cli(stdin="data")
    assert cli.run(bad_cmd) == ExitCode.INVALID_INPUT
    assert "stdin" in cli.err.getvalue().lower()


@pytest.mark.parametrize(
    "content_args", [[], ["--content-file", "-"]], ids=["implicit", "explicit"]
)
def test_chain_rejects_repeated_stdin_before_review(content_args: list[str]) -> None:
    cli = make_cli(stdin="a.md\n")
    code = cli.run(
        [
            "prepare",
            "remove",
            "--from-lines",
            "-",
            "+",
            "insert",
            "b.md",
            *content_args,
        ]
    )
    assert code is ExitCode.INVALID_INPUT
    assert "stdin ('-'); got: --from-lines, --content" in cli.err.getvalue()
    assert not cli.calls


@pytest.mark.parametrize(
    ("args", "workspace_tool", "skill"),
    [
        ([], False, False),
        (["--workspace-tool"], True, False),
        (["--skill"], False, True),
        (["--workspace-tool", "--skill"], True, True),
    ],
)
def test_mcp_forwards_server_options(
    args: list[str], workspace_tool: bool, skill: bool
) -> None:
    mcp_cli = make_cli()
    assert mcp_cli.run(["-W", "/proj", "mcp", *args]) == ExitCode.SUCCESS
    assert mcp_cli.calls == [("mcp", "/proj", (workspace_tool, skill))]


@pytest.mark.parametrize(
    "args",
    [
        ["prepare", "remove", "docs/guide.md"],
        ["query", "0123abcd"],
    ],
)
def test_captured_review_keeps_warnings_in_one_record(args: list[str]) -> None:
    cli = make_cli()
    assert cli.run(args) is ExitCode.SUCCESS
    [line] = cli.out.getvalue().splitlines()
    review = json.loads(line)
    assert review == IsPartialDict(edit_id="0123abcd", warnings=["heads-up"])
    assert review["items"][0]["path"] == "docs/guide.md"
    assert cli.err.getvalue() == ""


def test_selected_preparation_keeps_id_and_warnings_in_json() -> None:
    cli = make_cli()
    args = ["prepare", "remove", "a.md", "--result", "42", "-F", "json"]
    assert cli.run(args) is ExitCode.SUCCESS
    [line] = cli.out.getvalue().splitlines()
    assert json.loads(line) == IsPartialDict(
        edit_id="0123abcd",
        items=[42],
        warnings=["heads-up", "Applying this edit changes 1 file."],
    )
    assert cli.err.getvalue() == ""


@pytest.mark.parametrize("options", [[], ["-F", "text"]])
@pytest.mark.parametrize("selection", ["empty", "42"])
def test_selected_preparation_reports_id_on_stderr(
    options: list[str], selection: str
) -> None:
    cli = make_cli()
    assert (
        cli.run(["prepare", "remove", "a.md", "--result", selection, *options])
        is ExitCode.SUCCESS
    )
    assert cli.out.getvalue() == ("42\n" if selection == "42" else "")
    assert "0123abcd" in cli.err.getvalue()
    assert "heads-up" in cli.err.getvalue()


@pytest.mark.parametrize("tty", [True, False])
def test_projected_file_routes_edit_identity_to_stderr(tty: bool) -> None:
    cli = make_cli(is_tty=tty)
    assert (
        cli.run(["--color", "never", "query", "0123abcd/guide.md"]) is ExitCode.SUCCESS
    )
    assert cli.out.getvalue() == ("new\n" if tty else '"new\\n"\n')
    assert "0123abcd" in cli.err.getvalue()
    assert "heads-up" in cli.err.getvalue()


def test_prepare_text_summarizes_the_review() -> None:
    cli = make_cli()
    assert (
        cli.run(["prepare", "remove", "docs/guide.md", "-F", "text"])
        == ExitCode.SUCCESS
    )
    assert cli.out.getvalue() == snapshot("""\
docs/guide.md (+1 -1)
Prepared 0123abcd · 1 file · +1 -1
""")


def test_query_text_keeps_identity_off_stdout() -> None:
    cli = make_cli()
    assert cli.run(["query", "0123abcd", "-F", "text"]) == ExitCode.SUCCESS
    assert cli.out.getvalue() == snapshot("""\
docs/guide.md (+1 -1)
Total · 1 file · +1 -1
""")
    assert cli.err.getvalue() == snapshot(
        "warning: heads-up\nApply preview · Edit ID: 0123abcd\n"
    )


def test_colored_prepare_preview_emits_ansi(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)

    preview_cli = make_cli(is_tty=True)
    assert (
        preview_cli.run(
            [
                "--color",
                "always",
                "prepare",
                "move",
                "docs/guide.md",
                "docs/other.md",
            ]
        )
        == ExitCode.SUCCESS
    )
    assert "\x1b[" in preview_cli.out.getvalue()
    assert "0123abcd" in preview_cli.out.getvalue()
    assert "heads-up" in preview_cli.err.getvalue()


def test_colored_apply_emits_ansi(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    apply_cli = make_cli(is_tty=True)
    assert apply_cli.run(["--color", "always", "apply", "0123abcd"]) == ExitCode.SUCCESS
    assert "\x1b[" in apply_cli.out.getvalue()
    assert "1 replacement" in apply_cli.out.getvalue()


def test_prepare_update_contextual_flags_and_include_ignored() -> None:
    """--include-ignored, --before-context, --after-context, and --result reach Backend."""
    cli = make_cli()
    code = cli.run(
        [
            "prepare",
            "update",
            "docs/guide.md",
            "--scope",
            "body",
            "--old",
            "old",
            "--new",
            "new",
            "--before-context",
            "pre",
            "--after-context",
            "post",
            "--include-ignored",
            "build/*.md",
            "--result",
            ".diff",
        ]
    )
    assert code is ExitCode.SUCCESS, cli.err.getvalue()
    call = cli.prepared_call()
    assert call.query.select == ".diff"
    assert call.query.patch is False
    assert call.steps == (
        Step(
            operation=Update(
                target=VfsPath.parse("docs/guide.md"),
                scope=UpdateScope.BODY,
                old="old",
                new="new",
                context=UpdateContext(before="pre", after="post"),
            ),
            include_ignored_glob="build/*.md",
        ),
    )


def test_unique_alone_creates_empty_context() -> None:
    unique_cli = make_cli()
    assert (
        unique_cli.run(
            [
                "prepare",
                "update",
                "docs/guide.md",
                "--scope",
                "body",
                "--old",
                "old",
                "--new",
                "new",
                "--unique",
            ]
        )
        is ExitCode.SUCCESS
    )
    assert unique_cli.prepared_call().steps == (
        Step(
            operation=Update(
                target=VfsPath.parse("docs/guide.md"),
                scope=UpdateScope.BODY,
                old="old",
                new="new",
                context=UpdateContext(),
            )
        ),
    )


@pytest.mark.parametrize(
    ("flag", "stdin_text"),
    [
        ("--from-json", '"docs/guide.md"\n'),
        ("--from-lines", "docs/guide.md\n"),
    ],
    ids=["from-json", "from-lines"],
)
def test_prepare_update_missing_new_takes_priority_over_stdin_conflict(
    flag: str, stdin_text: str
) -> None:
    """piped --from-json/-lines - without --new reports missing --new, not dual-stdin."""
    missing_new = make_cli(stdin=stdin_text)
    assert (
        missing_new.run(
            [
                "prepare",
                "update",
                flag,
                "-",
                "--scope",
                "prose",
                "--old",
                "a",
            ]
        )
        is ExitCode.INVALID_INPUT
    )
    err = missing_new.err.getvalue().lower()
    assert "--new" in err
    assert "only one input may read from stdin" not in err


def test_chained_updates_reject_competing_implicit_piped_stdin() -> None:
    """Two chained update steps cannot both claim implicit piped stdin for --new."""
    cli = make_cli(stdin="replacement")
    code = cli.run(
        [
            "prepare",
            "update",
            "docs/a.md",
            "--scope",
            "prose",
            "--old",
            "x",
            "+",
            "update",
            "docs/b.md",
            "--scope",
            "prose",
            "--old",
            "y",
        ]
    )
    assert code is ExitCode.INVALID_INPUT
    assert "stdin" in cli.err.getvalue().lower()
    assert not cli.calls


def test_piped_empty_text_is_an_explicit_deletion() -> None:
    cli = make_cli(stdin="")
    assert (
        cli.run(
            ["prepare", "update", "docs/guide.md", "--scope", "prose", "--old", "a"]
        )
        is ExitCode.SUCCESS
    ), cli.err.getvalue()
    assert cli.prepared_call().steps == (
        Step(
            operation=Update(
                target=VfsPath.parse("docs/guide.md"),
                scope=UpdateScope.PROSE,
                old="a",
                new="",
            )
        ),
    )


@pytest.mark.parametrize(
    "extra",
    [
        ["--from", "guide.md"],
        ["-s", ".title"],
        ["--from", "guide.md", "-s", ".title", "--content", "literal"],
    ],
)
def test_query_input_is_unambiguous(extra: list[str]) -> None:
    cli = make_cli()
    assert cli.run(["prepare", "insert", "out.md", *extra]) is ExitCode.INVALID_INPUT
    assert "--from" in cli.err.getvalue()


@pytest.mark.parametrize(
    ("before", "expected"),
    [
        (
            "## Setup",
            VfsDestination(VfsPath.parse("guide.md"), VfsPathPart.heading("Setup", 2)),
        ),
        (
            "## Setup[2]",
            VfsDestination(
                VfsPath.parse("guide.md"),
                VfsPathPart.heading("Setup", 2, occurrence=2),
            ),
        ),
        (
            r"## Setup\[2\]",
            VfsDestination(
                VfsPath.parse("guide.md"), VfsPathPart.heading("Setup[2]", 2)
            ),
        ),
        (
            r"## C:\Tools",
            VfsDestination(
                VfsPath.parse("guide.md"), VfsPathPart.heading(r"C:\Tools", 2)
            ),
        ),
        (
            r"## C:\\Tools",
            VfsDestination(
                VfsPath.parse("guide.md"), VfsPathPart.heading(r"C:\Tools", 2)
            ),
        ),
        (
            r"## C:\notes.md#tip",
            VfsDestination(
                VfsPath.parse("guide.md"), VfsPathPart.heading(r"C:\notes.md#tip", 2)
            ),
        ),
        (
            r"## API\/CLI",
            VfsDestination(
                VfsPath.parse("guide.md"), VfsPathPart.heading("API/CLI", 2)
            ),
        ),
        (
            r".\docs\guide.md#setup",
            VfsDestination(
                VfsPath.parse("guide.md"),
                before_fragment=VfsPath.parse("docs/guide.md#setup"),
            ),
        ),
        (
            "./docs/guide.md#setup",
            VfsDestination(
                VfsPath.parse("guide.md"),
                before_fragment=VfsPath.parse("docs/guide.md#setup"),
            ),
        ),
        (
            r"docs\guide.md#setup",
            VfsDestination(
                VfsPath.parse("guide.md"),
                before_fragment=VfsPath.parse("docs/guide.md#setup"),
            ),
        ),
        (
            r"#dir\guide.md#setup",
            VfsDestination(
                VfsPath.parse("guide.md"),
                before_fragment=VfsPath.parse("#dir/guide.md#setup"),
            ),
        ),
        (
            "# Notes/guide.md#setup",
            VfsDestination(
                VfsPath.parse("guide.md"),
                before_fragment=VfsPath.parse("# Notes/guide.md#setup"),
            ),
        ),
    ],
)
@pytest.mark.parametrize("verb", ["insert", "move"])
def test_cli_before_parses_siblings_and_fragments_consistently(
    verb: str, before: str, expected: VfsDestination
) -> None:
    cli = make_cli()
    argv = (
        ["prepare", "insert", "guide.md", "--before", before, "--content", "## X\n"]
        if verb == "insert"
        else ["prepare", "move", "other.md/## A", "guide.md", "--before", before]
    )
    assert cli.run(argv) is ExitCode.SUCCESS, cli.err.getvalue()
    (step,) = cli.prepared_call().steps
    assert isinstance(step.operation, (Insert, Move))
    assert step.operation.destination == expected


@pytest.mark.parametrize("verb", ["insert", "move"])
def test_cli_before_rejects_backslash_in_physical_sibling(verb: str) -> None:
    cli = make_cli()
    argv = (
        [
            "prepare",
            "insert",
            "docs",
            "--before",
            r"file\name.md",
            "--content",
            "# X\n",
        ]
        if verb == "insert"
        else ["prepare", "move", "other.md", "docs", "--before", r"file\name.md"]
    )
    assert cli.run(argv) is ExitCode.INVALID_INPUT
    assert not cli.calls


@pytest.mark.parametrize(
    "flags",
    [
        ["--result", "[invalid"],
        ["-F", "patch", "--result", ".diff"],
        ["-F", "patch", "--max-lines", "10"],
    ],
    ids=["invalid-result", "patch-with-result", "patch-with-max-lines"],
)
def test_cli_prepare_invalid_query_fails_before_opening_workspace_or_sqlite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
) -> None:
    from mdrefit.cli import main

    state_dir = tmp_path / "state"
    missing_ws = tmp_path / "does-not-exist"
    monkeypatch.setenv("MDREFIT_STATE_DIR", str(state_dir))
    code = main(["--workspace", str(missing_ws), "prepare", "remove", "a.md", *flags])
    assert code is ExitCode.INVALID_INPUT
    assert "INVALID_QUERY" in capsys.readouterr().err
    assert not state_dir.exists()


def test_cli_query_relative_ref_valid_still_dispatches() -> None:
    cli = make_cli()
    assert cli.run(["query", "-1"]) is ExitCode.SUCCESS, cli.err.getvalue()
    assert cli.calls
    assert cli.calls[0][0] == "query"
