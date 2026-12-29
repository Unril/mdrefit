"""CLI integration tests for edits."""

import json
from pathlib import Path

import pytest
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
from mdrefit.domain.paths import VfsDestination, VfsPath
from tests.cli.helpers import make_cli


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["-F", "raw"], "Select strings"),
        (["-F", "plain"], "Select strings"),
        (["-F", "patch", "--max-lines", "2"], "untrimmed"),
        (["-F", "text", "+", "remove", "y.md", "-F", "json"], "only once"),
    ],
)
def test_invalid_review_flags_fail_before_backend(
    options: list[str], message: str
) -> None:
    cli = make_cli()
    assert cli.run(["prepare", "remove", "x.md", *options]) is ExitCode.INVALID_INPUT
    assert message in cli.err.getvalue()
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
                "plain",
            ]
        )
        is ExitCode.SUCCESS
    )
    request = cli.prepared_call()
    assert request.select == ".diff"
    assert request.max_lines == 2
    assert cli.out.getvalue().endswith("-old\n+new\n\n")


def test_prepare_move_without_link_repair() -> None:
    cli = make_cli()
    assert (
        cli.run(
            [
                "prepare",
                "move",
                "docs/guide.md",
                "archive/guide.md",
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
    copy_cli = make_cli(stdin="docs/guide.md/# Guide\n\n")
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


def test_mcp_forwards_workspace() -> None:
    mcp_cli = make_cli()
    assert mcp_cli.run(["-W", "/proj", "mcp"]) == ExitCode.SUCCESS
    assert mcp_cli.calls == [("mcp", "/proj", None)]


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

    preview_cli = make_cli()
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
    apply_cli = make_cli()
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
    assert call.select == ".diff"
    assert call.patch is False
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
