"""Isolated CLI tests for prepare/apply/undo/status/gc/mcp, durations, and operation models."""

import json
from datetime import timedelta
from pathlib import Path

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from pydantic import TypeAdapter, ValidationError

from mdrefit.backend import Backend
from mdrefit.cli import ExitCode
from mdrefit.cli.context import parse_duration
from mdrefit.domain.intents import Insert, Move, Operation, Remove, Update, UpdateScope
from mdrefit.domain.paths import VfsPath
from mdrefit.errors import ConflictError, InputError, InputErrorCode, Reason
from mdrefit.operations import (
    CliCopyOp,
    CliEditOperation,
    CliMoveOp,
    CliRemoveOp,
    CliUpdateOp,
    TransferItem,
    prepare_operation,
)
from tests.assertions import raises_conflict, raises_input

from .helpers import MakeCli

_UNIT_SECONDS: dict[str, int] = {"s": 1, "m": 60, "h": 3600, "d": 86_400}
_CLI_OP_ADAPTER: TypeAdapter[CliEditOperation] = TypeAdapter(CliEditOperation)
_OP_TEXT = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789/_-# ", max_size=20)
_OP_TARGET = _OP_TEXT | st.lists(_OP_TEXT, max_size=3)


def test_prepare_move_positional_multi_source_and_dict_json(make_cli: MakeCli) -> None:
    """prepare move supports 2-arg positional, multi-source --to, and dict --from-json records."""
    cli = make_cli()
    code = cli.run(
        [
            "prepare",
            "move",
            "docs/guide.md",
            "archive/guide.md",
            "--no-repair-links",
            "--drop-donor-frontmatter",
            "-F",
            "json",
        ]
    )
    assert code is ExitCode.SUCCESS, cli.err.getvalue()
    assert json.loads(cli.out.getvalue())["edit_id"] == "0123abcd"
    ops, _glob, repair, _preview = cli.prepared_call()
    assert isinstance(ops[0], Move)
    assert ops[0].source == VfsPath.parse("docs/guide.md")
    assert ops[0].destination.path == VfsPath.parse("archive/guide.md")
    assert ops[0].drop_donor_frontmatter is True
    assert repair is False

    dict_cli = make_cli(stdin='[{"path":"docs/guide.md"}]')
    assert (
        dict_cli.run(["prepare", "move", "--from-json", "-", "--to", "archive"])
        == ExitCode.SUCCESS
    )
    dict_ops = dict_cli.prepared_ops()
    assert isinstance(dict_ops[0], Move)
    assert dict_ops[0].source == VfsPath.parse("docs/guide.md")
    assert dict_ops[0].destination.path == VfsPath.parse("archive")

    multi_cli = make_cli()
    assert (
        multi_cli.run(
            ["prepare", "move", "docs/guide.md", "docs/links.md", "--to", "archive"]
        )
        == ExitCode.SUCCESS
    )
    assert [
        (op.source, op.destination.path)
        for op in multi_cli.prepared_ops()
        if isinstance(op, Move)
    ] == [
        (VfsPath.parse("docs/guide.md"), VfsPath.parse("archive")),
        (VfsPath.parse("docs/links.md"), VfsPath.parse("archive")),
    ]


def test_prepare_copy_from_lines_and_remove_from_json_and_crlf_lines(
    make_cli: MakeCli,
) -> None:
    """copy/remove accept --from-lines (including CRLF) and --from-json path arrays."""
    copy_cli = make_cli(stdin="docs/guide.md/# Guide\n\n")
    assert (
        copy_cli.run(["prepare", "copy", "--from-lines", "-", "--to", "out.md"])
        == ExitCode.SUCCESS
    ), copy_cli.err.getvalue()
    copy_ops = copy_cli.prepared_ops()
    assert isinstance(copy_ops[0], Insert)
    assert copy_ops[0].content == VfsPath.parse("docs/guide.md/# Guide")
    assert copy_ops[0].destination.path == VfsPath.parse("out.md")

    rm_json = make_cli(stdin='["docs/guide.md", "docs/links.md"]')
    assert rm_json.run(["prepare", "remove", "--from-json", "-"]) == ExitCode.SUCCESS
    assert [op.target for op in rm_json.prepared_ops() if isinstance(op, Remove)] == [
        VfsPath.parse("docs/guide.md"),
        VfsPath.parse("docs/links.md"),
    ]

    rm_crlf = make_cli(stdin="docs/guide.md\r\ndocs/links.md\r\n")
    assert (
        rm_crlf.run(["prepare", "remove", "--from-lines", "-"]) == ExitCode.SUCCESS
    ), rm_crlf.err.getvalue()
    assert [
        str(op.target) for op in rm_crlf.prepared_ops() if isinstance(op, Remove)
    ] == ["docs/guide.md", "docs/links.md"]


def test_prepare_from_json_file_and_full_patch_op(
    make_cli: MakeCli, tmp_path: Path
) -> None:
    """prepare --from-json reads operation JSON from files and PatchOp payloads from stdin."""
    op_file = tmp_path / "op.json"
    op_file.write_text(
        json.dumps({"op": "remove", "target": "docs/guide.md"}), encoding="utf-8"
    )
    file_cli = make_cli()
    assert file_cli.run(["prepare", "--from-json", str(op_file)]) == ExitCode.SUCCESS
    assert file_cli.prepared_ops() == (Remove(target=VfsPath.parse("docs/guide.md")),)

    patch_json = json.dumps(
        {"op": "patch", "target": "docs/guide.md", "patch": "@@ ## Setup\n-uv\n+pip\n"}
    )
    patch_cli = make_cli(stdin=patch_json)
    assert patch_cli.run(["prepare", "--from-json", "-"]) == ExitCode.SUCCESS, (
        patch_cli.err.getvalue()
    )
    ops = patch_cli.prepared_ops()
    assert isinstance(ops[0], Update)
    assert ops[0].target == VfsPath.parse("docs/guide.md")
    assert ops[0].old == "uv\n"
    assert ops[0].new == "pip\n"


def test_prepare_update_new_file_from_disk_and_stdin(
    make_cli: MakeCli, tmp_path: Path
) -> None:
    """--new-file reads replacement text from a local file or from stdin."""
    new_file = tmp_path / "new.txt"
    new_file.write_text("replacement", encoding="utf-8")

    file_cli = make_cli()
    assert (
        file_cli.run(
            [
                "prepare",
                "update",
                "docs/guide.md",
                "--scope",
                "prose",
                "--old",
                "Intro",
                "--new-file",
                str(new_file),
            ]
        )
        == ExitCode.SUCCESS
    )
    file_op = file_cli.prepared_ops()[0]
    assert isinstance(file_op, Update)
    assert (file_op.target, file_op.scope, file_op.old, file_op.new) == (
        VfsPath.parse("docs/guide.md"),
        UpdateScope.PROSE,
        "Intro",
        "replacement",
    )

    stdin_cli = make_cli(stdin="from-stdin")
    assert (
        stdin_cli.run(
            [
                "prepare",
                "update",
                "docs/guide.md",
                "--scope",
                "prose",
                "--old",
                "Intro",
                "--new-file",
                "-",
            ]
        )
        == ExitCode.SUCCESS
    )
    stdin_op = stdin_cli.prepared_ops()[0]
    assert isinstance(stdin_op, Update)
    assert (stdin_op.target, stdin_op.scope, stdin_op.old, stdin_op.new) == (
        VfsPath.parse("docs/guide.md"),
        UpdateScope.PROSE,
        "Intro",
        "from-stdin",
    )


@pytest.mark.parametrize(
    "bad_cmd",
    [
        ["prepare", "update", "--from-json", "-", "--scope", "prose", "--old", "a"],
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
    ids=["implicit-new-with-json", "lines-with-old-file", "json-with-lines"],
)
def test_single_stdin_consumer_rejects_conflicts(
    make_cli: MakeCli, bad_cmd: list[str]
) -> None:
    """Only one CLI argument per invocation may consume stdin."""
    cli = make_cli(stdin="data")
    assert cli.run(bad_cmd) == ExitCode.INVALID_INPUT
    assert "stdin" in cli.err.getvalue().lower()


def test_status_gc_and_mcp_dispatch_and_formatting(make_cli: MakeCli) -> None:
    """status, gc, and mcp forward options properly and format TTY/JSON/text output."""
    status_json = make_cli()
    assert status_json.run(["status", "--all", "-F", "json"]) == ExitCode.SUCCESS
    assert json.loads(status_json.out.getvalue())[0]["edit_id"] == "0123abcd"
    assert status_json.calls[0] == ("status", None, True)

    status_tty = make_cli(is_tty=True)
    assert status_tty.run(["status"]) == ExitCode.SUCCESS
    assert "0123abcd" in status_tty.out.getvalue()

    gc_json = make_cli()
    assert gc_json.run(["gc", "--include-busy", "-F", "json"]) == ExitCode.SUCCESS
    assert json.loads(gc_json.out.getvalue()) == {"removed": 3}
    assert gc_json.calls[0] == ("gc", None, (None, True, False, True))

    gc_text = make_cli()
    assert gc_text.run(["gc"]) == ExitCode.SUCCESS
    assert gc_text.out.getvalue().strip() == "Removed 3 expired transaction(s)."

    assert parse_duration("0s") == timedelta(0)
    with raises_input(InputErrorCode.INVALID_OPERATION):
        parse_duration("-1h")

    mcp_cli = make_cli()
    assert mcp_cli.run(["-W", "/proj", "mcp"]) == ExitCode.SUCCESS
    assert mcp_cli.calls == [("mcp", "/proj", None)]


def test_colored_prepare_preview_and_apply_emit_ansi(
    make_cli: MakeCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--color always emits ANSI styling for edit previews and apply summaries."""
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
                "--diff",
                "trimmed",
            ]
        )
        == ExitCode.SUCCESS
    )
    assert "\x1b[" in preview_cli.out.getvalue()
    assert "0123abcd" in preview_cli.out.getvalue()
    assert "heads-up" in preview_cli.err.getvalue()

    apply_cli = make_cli()
    assert apply_cli.run(["--color", "always", "apply", "0123abcd"]) == ExitCode.SUCCESS
    assert "\x1b[" in apply_cli.out.getvalue()
    assert "Replacements: 1" in apply_cli.out.getvalue()


@pytest.mark.crosshair
@example(amount=0, unit="s")
@example(amount=1, unit="d")
@given(
    amount=st.integers(min_value=0, max_value=10_000),
    unit=st.sampled_from(("s", "m", "h", "d")),
)
def test_parse_duration_roundtrip_and_invalid(amount: int, unit: str) -> None:
    """Valid `<N><unit>` strings parse to exact timedeltas and negative inputs fail."""
    parsed = parse_duration(f"{amount}{unit}")
    assert parsed == timedelta(seconds=amount * _UNIT_SECONDS[unit])
    if amount > 0:
        with raises_input(InputErrorCode.INVALID_OPERATION):
            parse_duration(f"-{amount}{unit}")


@example(raw="9999999999999999999d")
@example(raw="-1s")
@example(raw="5w")
@given(raw=st.text(max_size=30))
def test_parse_duration_arbitrary_and_overflow_typed(raw: str) -> None:
    """Arbitrary or overflowing durations return a non-negative timedelta or INVALID_OPERATION."""
    parsed: timedelta | None = None
    error_code: InputErrorCode | None = None
    try:
        parsed = parse_duration(raw)
    except InputError as exc:
        error_code = exc.code
    if error_code is not None:
        assert error_code is InputErrorCode.INVALID_OPERATION
        return
    assert parsed is not None
    assert parsed >= timedelta(0)


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"op": "move"},
        {
            "op": "move",
            "source": "a.md",
            "items": [TransferItem(source="a.md", destination="b.md")],
        },
        {
            "op": "move",
            "items": [TransferItem(source="a.md", destination="b.md")],
            "destination": "c.md",
        },
        {"op": "move", "source": "a.md"},
    ],
    ids=[
        "empty-move",
        "source-with-items",
        "items-with-destination",
        "source-without-destination",
    ],
)
def test_cli_move_op_model_rejects_invalid_combinations(
    bad_kwargs: dict[str, object],
) -> None:
    """CliMoveOp Pydantic validation rejects incomplete or conflicting fields."""
    with pytest.raises(ValidationError):
        CliMoveOp.model_validate(bad_kwargs)


def test_prepare_operation_rejects_invalid_before_empty_and_duplicate_remove(
    tmp_path: Path,
) -> None:
    """prepare_operation rejects nested before, empty items, and duplicate remove targets."""
    ws = tmp_path / "ops_ws"
    ws.mkdir()
    (ws / "a.md").write_text("# A\n\nBody.\n", encoding="utf-8")
    backend = Backend.for_workspace(ws)

    with raises_input(InputErrorCode.INVALID_PATH):
        prepare_operation(
            backend,
            CliCopyOp(op="copy", source="a.md", destination="b.md", before="# A/## B"),
        )
    with raises_input(InputErrorCode.INVALID_OPERATION):
        prepare_operation(backend, CliMoveOp(op="move", items=[]))
    with raises_conflict(Reason.CONSTRAINT):
        prepare_operation(backend, CliRemoveOp(op="remove", target=["a.md", "a.md"]))


@pytest.mark.parametrize(
    "bad_update",
    [
        CliUpdateOp(
            op="update",
            target="a.md",
            scope=UpdateScope.FILE_LINK,
            old="x.md",
            new="y.md",
            unique=True,
        ),
        CliUpdateOp(
            op="update",
            target="a.md",
            scope=UpdateScope.FILE_LINK,
            old="",
            new="y.md",
        ),
        CliUpdateOp(
            op="update",
            target="a.md",
            scope=UpdateScope.PROSE,
            old="",
            new="y",
            before_context="",
            after_context="",
        ),
    ],
    ids=["file-link-unique", "file-link-empty-old", "prose-empty-old-and-context"],
)
def test_prepare_operation_rejects_invalid_updates(
    tmp_path: Path, bad_update: CliUpdateOp
) -> None:
    """prepare_operation rejects unsupported Update flag combinations."""
    ws = tmp_path / "ops_ws"
    ws.mkdir()
    (ws / "a.md").write_text("# A\n\nBody.\n", encoding="utf-8")
    backend = Backend.for_workspace(ws)
    with raises_input(InputErrorCode.INVALID_OPERATION):
        prepare_operation(backend, bad_update)


@st.composite
def _cli_op_payloads(draw: st.DrawFn) -> dict[str, object]:
    op = draw(st.sampled_from(("move", "copy", "insert", "remove", "update", "patch")))
    if draw(st.integers(min_value=0, max_value=10)) == 0:
        return {"op": op, "unexpected_extra": 1}
    if op == "patch":
        return {
            "op": "patch",
            "target": draw(_OP_TEXT),
            "patch": draw(st.text(max_size=60)),
        }
    if op == "move":
        if draw(st.booleans()):
            items = draw(
                st.lists(
                    st.fixed_dictionaries(
                        {
                            "source": _OP_TEXT,
                            "destination": _OP_TEXT,
                            "before": st.none() | _OP_TEXT,
                        }
                    ),
                    max_size=3,
                )
            )
            return {"op": op, "items": items, "repair_links": draw(st.booleans())}
        return {
            "op": op,
            "source": draw(st.none() | _OP_TARGET),
            "destination": draw(st.none() | _OP_TEXT),
            "before": draw(st.none() | _OP_TEXT),
            "repair_links": draw(st.booleans()),
            "drop_donor_frontmatter": draw(st.booleans()),
        }
    if op == "copy":
        return {
            "op": op,
            "source": draw(_OP_TARGET),
            "destination": draw(_OP_TEXT),
            "before": draw(st.none() | _OP_TEXT),
            "repair_links": draw(st.booleans()),
        }
    if op == "insert":
        return {
            "op": op,
            "destination": draw(_OP_TEXT),
            "before": draw(st.none() | _OP_TEXT),
            "content": draw(_OP_TEXT),
            "repair_links": draw(st.booleans()),
        }
    if op == "remove":
        return {"op": op, "target": draw(_OP_TARGET)}
    return {
        "op": op,
        "target": draw(_OP_TARGET),
        "scope": draw(
            st.sampled_from(("all", "prose", "body", "heading", "file_link"))
        ),
        "old": draw(st.none() | _OP_TEXT),
        "new": draw(_OP_TEXT),
        "repair_links": draw(st.none() | st.booleans()),
    }


@given(payload=_cli_op_payloads())
def test_cli_edit_operation_model_to_intents_typed(payload: dict[str, object]) -> None:
    """Validated CLI edit operations (including PatchOp) never raise untyped exceptions."""
    intents: tuple[Operation, ...] | None = None
    conflict_reason: Reason | None = None
    failed_validation = False
    try:
        model = _CLI_OP_ADAPTER.validate_python(payload)
        intents = model.to_intents()
    except ValidationError, InputError:
        failed_validation = True
    except ConflictError as exc:
        conflict_reason = exc.reason
    if failed_validation or conflict_reason is not None:
        if conflict_reason is not None:
            assert conflict_reason in (Reason.AMBIGUOUS, Reason.CONSTRAINT)
        return
    assert intents is not None
    assert len(intents) >= 1
