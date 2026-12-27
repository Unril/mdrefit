"""Isolated CLI tests for prepare/apply/undo/status/gc/mcp, durations, and operation models."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from pydantic import TypeAdapter, ValidationError

from mdrefit.backend import Backend
from mdrefit.cli import ExitCode, main
from mdrefit.cli.context import parse_duration
from mdrefit.common import EditId
from mdrefit.domain.intents import Insert, Move, Operation, Remove, Update, UpdateScope
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.domain.preview import PreviewOptions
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
from mdrefit.persistence.store import TransactionStatus, TransactionSummary
from tests.assertions import raises_conflict, raises_input
from tests.op_strategies import cli_op_payloads

from .helpers import MakeCli

_UNIT_SECONDS: dict[str, int] = {"s": 1, "m": 60, "h": 3600, "d": 86_400}
_CLI_OP_ADAPTER: TypeAdapter[CliEditOperation] = TypeAdapter(CliEditOperation)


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

    rm_crlf = make_cli(stdin=" guide.md\r\n\r\ndocs/links.md \nlast.md")
    assert (
        rm_crlf.run(["prepare", "remove", "--from-lines", "-"]) == ExitCode.SUCCESS
    ), rm_crlf.err.getvalue()
    assert [
        str(op.target) for op in rm_crlf.prepared_ops() if isinstance(op, Remove)
    ] == [" guide.md", "docs/links.md ", "last.md"]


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


@pytest.mark.parametrize(
    ("args", "direction"),
    [(["remove", "docs/guide.md"], "Apply"), (["0123abcd"], "Undo")],
)
def test_text_preview_identifies_direction(
    make_cli: MakeCli, args: list[str], direction: str
) -> None:
    cli = make_cli()
    assert cli.run(["prepare", *args, "-F", "text"]) == ExitCode.SUCCESS
    assert f"{direction} preview · Edit ID: 0123abcd" in cli.out.getvalue()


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


def test_only_copies_can_reuse_a_source_at_distinct_destinations() -> None:
    first = TransferItem(source="a.md", destination="b.md")
    second = TransferItem(source="a.md", destination="c.md")
    copies = CliCopyOp(op="copy", items=[first, second]).to_intents()
    source = VfsPath.parse("a.md")
    assert copies == (
        Insert(content=source, destination=VfsDestination(VfsPath.parse("b.md"))),
        Insert(content=source, destination=VfsDestination(VfsPath.parse("c.md"))),
    )
    with raises_conflict(Reason.AMBIGUOUS):
        CliCopyOp(op="copy", items=[first, first]).to_intents()
    with raises_conflict(Reason.AMBIGUOUS):
        CliMoveOp(op="move", items=[first, second]).to_intents()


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


@given(payload=cli_op_payloads())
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


def _make_summaries(
    count: int, *, busy_index: int | None = None
) -> tuple[TransactionSummary, ...]:
    base = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)
    return tuple(
        TransactionSummary(
            edit_id=EditId(f"{i:08x}"),
            workspace_root="/ws" if i % 2 else "/other",
            status=TransactionStatus.PENDING if i % 2 else TransactionStatus.COMMITTED,
            busy=(i == busy_index),
            created_at=base - timedelta(minutes=i),
            updated_at=base - timedelta(minutes=i),
            uncertain_paths=("guide.md",) if i == busy_index else (),
            diff_stats=f"+{i} -{i}",
        )
        for i in range(1, count + 1)
    )


def test_status_limits_table_keeps_busy_and_json_defaults_all(
    make_cli: MakeCli,
) -> None:
    """Table mode defaults to -n 5 while keeping busy=1 rows; JSON defaults to all with ref & diff_stats."""
    summaries = _make_summaries(7, busy_index=7)

    # TTY default table: 5 recent + busy #7 kept, #6 omitted with stderr notice.
    tty = make_cli(is_tty=True, summaries=summaries)
    assert tty.run(["--color", "never", "status"]) is ExitCode.SUCCESS
    table_lines = tty.out.getvalue().splitlines()
    first_row = next(line for line in table_lines if "00000001" in line)
    busy_row = next(line for line in table_lines if "00000007" in line)
    assert first_row.split()[:2] == ["-1", "00000001"]
    assert busy_row.split()[:2] == ["-7", "00000007"]
    assert "00000005" in tty.out.getvalue()
    assert "00000006" not in tty.out.getvalue()
    assert "busy (pending)" in tty.out.getvalue()
    assert "+7 -7" in tty.out.getvalue()
    assert "Showing 6 of 7 transaction(s). Use -n 0 to show all." in tty.err.getvalue()

    # -n 2 table
    limited = make_cli(is_tty=True, summaries=summaries)
    assert limited.run(["--color", "never", "status", "-n", "2"]) is ExitCode.SUCCESS
    assert "00000001" in limited.out.getvalue()
    assert "00000002" in limited.out.getvalue()
    assert "00000003" not in limited.out.getvalue()
    assert "00000007" in limited.out.getvalue()

    # -n 2 JSON preserves stack ref "-7" on the kept busy row.
    limited_json = make_cli(summaries=summaries)
    assert limited_json.run(["status", "-n", "2", "-F", "json"]) is ExitCode.SUCCESS
    limited_rows = json.loads(limited_json.out.getvalue())
    assert [row["ref"] for row in limited_rows] == ["-1", "-2", "-7"]

    # -n 0 shows all with no truncation notice.
    unlimited = make_cli(is_tty=True, summaries=summaries)
    assert unlimited.run(["status", "-n", "0"]) is ExitCode.SUCCESS
    assert "00000006" in unlimited.out.getvalue()
    assert "Showing " not in unlimited.err.getvalue()

    # JSON default shows all rows with ref and diff_stats.
    json_cli = make_cli(summaries=summaries)
    assert json_cli.run(["status", "-F", "json"]) is ExitCode.SUCCESS
    rows = json.loads(json_cli.out.getvalue())
    assert len(rows) == 7
    assert rows[0]["ref"] == "-1"
    assert rows[0]["diff_stats"] == "+1 -1"
    assert rows[6]["ref"] == "-7"

    # --all omits ref in table and sets ref=None in JSON while including workspace_root.
    all_json = make_cli(summaries=summaries)
    assert all_json.run(["status", "--all", "-F", "json"]) is ExitCode.SUCCESS
    all_rows = json.loads(all_json.out.getvalue())
    assert all(row["ref"] is None for row in all_rows)
    assert all_rows[0]["workspace_root"] == "/ws"

    all_table = make_cli(is_tty=True, summaries=summaries)
    assert (
        all_table.run(["--color", "never", "status", "--all", "-n", "2"])
        is ExitCode.SUCCESS
    )
    all_lines = all_table.out.getvalue().splitlines()
    first_row = next(line for line in all_lines if "00000001" in line)
    assert first_row.split()[:2] == ["00000001", "/ws"]
    assert all("ref" not in line.split() for line in all_lines)


@pytest.mark.parametrize(
    ("argv", "expected_call"),
    [
        (
            ["prepare", "-1", "--diff", "full"],
            ("preview_transaction", None, "00000001"),
        ),
        (
            ["prepare", "--diff", "full", "-1"],
            ("preview_transaction", None, "00000001"),
        ),
        (["prepare", "-1", "-F", "patch"], ("preview_transaction", None, "00000001")),
        (["prepare", "-F", "patch", "-1"], ("preview_transaction", None, "00000001")),
        (["apply", "-1"], ("apply", None, "00000001")),
        (["apply", "-W", "/proj", "-1"], ("apply", "/proj", "00000001")),
        (["apply", "-2"], ("apply", None, "00000002")),
        (["undo", "-1"], ("undo", None, "00000001")),
    ],
    ids=[
        "prepare-1-diff",
        "prepare-diff-1",
        "prepare-1-patch",
        "prepare-patch-1",
        "apply-1",
        "apply-W-1",
        "apply-2",
        "undo-1",
    ],
)
def test_cli_stack_refs_resolve_to_edit_ids(
    make_cli: MakeCli, argv: list[str], expected_call: tuple[str, str | None, str]
) -> None:
    """CLI -1/-2 stack refs resolve via list_records() across prepare, apply, and undo."""
    cli = make_cli(summaries=_make_summaries(3))
    assert cli.run(argv) is ExitCode.SUCCESS, cli.err.getvalue()
    op, root, payload = cli.calls[-1]
    assert op == expected_call[0]
    assert root == expected_call[1]
    if op == "preview_transaction":
        assert isinstance(payload, tuple)
        assert payload[0] == expected_call[2]
    else:
        assert payload == expected_call[2]


@pytest.mark.parametrize("action", ["apply", "undo"])
def test_direct_hex_id_skips_list_records(make_cli: MakeCli, action: str) -> None:
    """Passing an explicit 8-hex edit_id bypasses list_records()."""
    cli = make_cli()
    assert cli.run([action, "0123abcd"]) is ExitCode.SUCCESS
    assert [c[0] for c in cli.calls] == [action]


@pytest.mark.parametrize(
    ("argv", "expected_op", "expected_id"),
    [
        (["prepare", "abc"], "preview_transaction", "abc11111"),
        (["apply", "abc1"], "apply", "abc11111"),
        (["undo", "def"], "undo", "def22222"),
        (["apply", "def2222"], "apply", "def22222"),
    ],
    ids=["prepare-3hex", "apply-4hex", "undo-3hex", "apply-7hex"],
)
def test_cli_hex_prefix_resolves_uniquely(
    make_cli: MakeCli, argv: list[str], expected_op: str, expected_id: str
) -> None:
    """Unique 3--7 lowercase hex prefixes resolve via list_records() across prepare, apply, and undo."""
    base = _make_summaries(2)
    summaries = (
        TransactionSummary(
            edit_id=EditId("abc11111"),
            workspace_root=base[0].workspace_root,
            status=base[0].status,
            busy=False,
            diff_stats=base[0].diff_stats,
            created_at=base[0].created_at,
            updated_at=base[0].updated_at,
        ),
        TransactionSummary(
            edit_id=EditId("def22222"),
            workspace_root=base[1].workspace_root,
            status=base[1].status,
            busy=False,
            diff_stats=base[1].diff_stats,
            created_at=base[1].created_at,
            updated_at=base[1].updated_at,
        ),
    )
    cli = make_cli(summaries=summaries)
    assert cli.run(argv) is ExitCode.SUCCESS, cli.err.getvalue()
    op, _, payload = cli.calls[-1]
    assert op == expected_op
    if op == "preview_transaction":
        assert isinstance(payload, tuple)
        assert payload[0] == expected_id
    else:
        assert payload == expected_id


def test_prepare_update_contextual_flags_and_include_ignored(
    make_cli: MakeCli,
) -> None:
    """--include-ignored, --before-context, --after-context, --unique, and --file reach Backend."""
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
            "--unique",
            "--include-ignored",
            "build/*.md",
            "--file",
            "docs/guide.md",
            "--diff",
            "full",
        ]
    )
    assert code is ExitCode.SUCCESS, cli.err.getvalue()
    op_name, _root, payload = cli.calls[-1]
    assert op_name == "prepare"
    ops, include_ignored, _repair, preview = cast(
        tuple[tuple[Operation, ...], str | None, bool, PreviewOptions], payload
    )
    assert include_ignored == "build/*.md"
    assert preview.files == (VfsPath.parse("docs/guide.md"),)
    update = ops[0]
    assert isinstance(update, Update)
    assert update.context is not None
    assert update.context.before == "pre"
    assert update.context.after == "post"

    # --unique alone also materializes UpdateContext(before="", after="").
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
    unique_ops, _, _, _ = cast(
        tuple[tuple[Operation, ...], str | None, bool, PreviewOptions],
        unique_cli.calls[-1][2],
    )
    unique_update = unique_ops[0]
    assert isinstance(unique_update, Update)
    assert unique_update.context is not None
    assert (unique_update.context.before, unique_update.context.after) == ("", "")


def test_prepare_update_piped_stdin_conflict_and_missing_new(
    make_cli: MakeCli,
) -> None:
    """R07: piped --from-json - without --new reports missing --new, not dual-stdin."""
    missing_new_with_json = make_cli(stdin='{"path":"docs/guide.md"}\n')
    assert (
        missing_new_with_json.run(
            [
                "prepare",
                "update",
                "--from-json",
                "-",
                "--scope",
                "prose",
                "--old",
                "a",
            ]
        )
        is ExitCode.INVALID_INPUT
    )
    err = missing_new_with_json.err.getvalue().lower()
    assert "--new" in err
    assert "only one input may read from stdin" not in err

    missing_new_cli = make_cli(stdin="")
    assert (
        missing_new_cli.run(["prepare", "update", "docs/guide.md", "--old", "a"])
        is ExitCode.INVALID_INPUT
    )


def test_prepare_invalid_ref_does_not_create_state_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R08: prepare mov / malformed ref fails with INVALID_INPUT before creating state.db."""
    state_dir = tmp_path / "isolated-state"
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "guide.md").write_text("# Guide\n", encoding="utf-8")
    monkeypatch.setenv("MDREFIT_STATE_DIR", str(state_dir))
    assert main(["-W", str(ws), "prepare", "mov"]) == ExitCode.INVALID_INPUT
    assert not (state_dir / "state.db").exists()
