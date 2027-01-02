"""CLI history display, retention and edit references."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from inline_snapshot import snapshot

from mdrefit.backend import EditBackend
from mdrefit.cli import ExitCode, main
from mdrefit.common import EditId, EditRef
from mdrefit.domain.paths import VfsPath
from mdrefit.errors import ConflictError, Reason, TransactionCode, TransactionError
from mdrefit.persistence import TransactionStatus, TransactionSummary
from mdrefit.query import QueryRoot, VfsQuery
from tests.cli.helpers import make_cli


def test_status_all_forwards_workspace_flag() -> None:
    status_json = make_cli()
    assert status_json.run(["status", "--all", "-F", "json"]) == ExitCode.SUCCESS
    assert json.loads(status_json.out.getvalue()) == snapshot(
        [
            {
                "ref": None,
                "edit_id": "0123abcd",
                "workspace_root": "/ws",
                "status": "pending",
                "busy": False,
                "incomplete": False,
                "diff_stats": "+1 -1",
                "created_at": "2026-12-25T04:00:00+00:00",
                "updated_at": "2026-12-25T04:00:00+00:00",
                "uncertain_paths": [],
            }
        ]
    )
    assert status_json.calls[0] == ("status", None, True)


def test_status_colors_edit_ids_and_lifecycle_states() -> None:
    pending, committed, undone, busy, incomplete = _make_summaries(5, busy_index=4)
    rows = (
        pending,
        committed,
        replace(undone, status=TransactionStatus.UNDONE),
        busy,
        replace(incomplete, busy=True, incomplete=True),
    )
    cli = make_cli(is_tty=True, summaries=rows)
    assert cli.run(["--color", "always", "status"]) == ExitCode.SUCCESS
    output = cli.out.getvalue()
    for token, style in [
        ("00000001", "1;32"),
        ("pending", "33"),
        ("committed", "32"),
        ("undone", "2"),
        ("busy", "33"),
        ("incomplete", "1;31"),
        ("2026-12-25", "2"),
    ]:
        assert f"\x1b[{style}m{token}" in output


def test_gc_all_json() -> None:
    gc_json = make_cli()
    assert gc_json.run(["gc", "--all", "-F", "json"]) == ExitCode.SUCCESS
    assert json.loads(gc_json.out.getvalue()) == snapshot({"removed": 3})
    assert gc_json.calls[0] == ("gc", None, (None, True, True))


def test_gc_text() -> None:
    gc_text = make_cli(is_tty=True)
    assert gc_text.run(["gc"]) == ExitCode.SUCCESS
    assert gc_text.out.getvalue() == snapshot("Removed 3 transaction(s).\n")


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


def test_status_labels_incomplete_edits_without_changing_lifecycle() -> None:
    (summary,) = _make_summaries(1, busy_index=1)
    summaries = (replace(summary, incomplete=True),)
    cli = make_cli(summaries=summaries)
    assert cli.run(["status", "-F", "json"]) is ExitCode.SUCCESS
    (row,) = json.loads(cli.out.getvalue())
    assert row == snapshot(
        {
            "ref": "-1",
            "edit_id": "00000001",
            "workspace_root": "/ws",
            "status": "pending",
            "busy": True,
            "incomplete": True,
            "diff_stats": "+1 -1",
            "created_at": "2026-12-25T09:59:00+00:00",
            "updated_at": "2026-12-25T09:59:00+00:00",
            "uncertain_paths": ["guide.md"],
        }
    )

    tty = make_cli(is_tty=True, summaries=summaries)
    assert tty.run(["--color", "never", "status"]) is ExitCode.SUCCESS
    assert "incomplete" in tty.out.getvalue()
    assert "guide.md" in tty.out.getvalue()


@pytest.mark.parametrize("options", [[], ["-F", "text"], ["-F", "table"]])
def test_default_status_table_keeps_busy_rows(options: list[str]) -> None:
    summaries = _make_summaries(7, busy_index=7)

    # TTY default table: 5 recent + busy #7 kept, #6 omitted with stderr notice.
    tty = make_cli(is_tty=not options, summaries=summaries)
    assert tty.run(["--color", "never", "status", *options]) is ExitCode.SUCCESS
    table_lines = tty.out.getvalue().splitlines()
    first_row = next(line for line in table_lines if "00000001" in line)
    busy_row = next(line for line in table_lines if "00000007" in line)
    assert [cell.strip() for cell in first_row.split("│")][:2] == ["-1", "00000001"]
    assert [cell.strip() for cell in busy_row.split("│")][:3] == [
        "-7",
        "00000007",
        "busy",
    ]
    assert "00000005" in tty.out.getvalue()
    assert "00000006" not in tty.out.getvalue()
    assert "+7 -7" in tty.out.getvalue()
    assert "Showing 6 of 7 transaction(s). Use -n 0 to show all." in tty.err.getvalue()


def test_limited_table_keeps_busy_rows() -> None:
    summaries = _make_summaries(7, busy_index=7)
    limited = make_cli(is_tty=True, summaries=summaries)
    assert limited.run(["--color", "never", "status", "-n", "2"]) is ExitCode.SUCCESS
    assert "00000001" in limited.out.getvalue()
    assert "00000002" in limited.out.getvalue()
    assert "00000003" not in limited.out.getvalue()
    assert "00000007" in limited.out.getvalue()


def test_limited_json_preserves_busy_stack_reference() -> None:
    summaries = _make_summaries(7, busy_index=7)
    limited_json = make_cli(summaries=summaries)
    assert limited_json.run(["status", "-n", "2", "-F", "json"]) is ExitCode.SUCCESS
    limited_rows = json.loads(limited_json.out.getvalue())
    assert [
        (row["ref"], row["status"], row["busy"], row["incomplete"])
        for row in limited_rows
    ] == snapshot(
        [
            ("-1", "pending", False, False),
            ("-2", "committed", False, False),
            ("-7", "pending", True, False),
        ]
    )


def test_zero_limit_shows_all_without_notice() -> None:
    summaries = _make_summaries(7, busy_index=7)
    unlimited = make_cli(is_tty=True, summaries=summaries)
    assert unlimited.run(["status", "-n", "0"]) is ExitCode.SUCCESS
    assert "00000006" in unlimited.out.getvalue()
    assert "Showing " not in unlimited.err.getvalue()


@pytest.mark.parametrize("options", [[], ["-F", "ndjson"], ["-F", "json"]])
def test_structured_output_defaults_to_full_history(options: list[str]) -> None:
    summaries = _make_summaries(7, busy_index=7)
    json_cli = make_cli(summaries=summaries)
    assert json_cli.run(["status", *options]) is ExitCode.SUCCESS
    output = json_cli.out.getvalue()
    rows = (
        json.loads(output)
        if options and options[-1] == "json"
        else [json.loads(line) for line in output.splitlines()]
    )
    assert [(row["ref"], row["diff_stats"]) for row in rows] == snapshot(
        [
            ("-1", "+1 -1"),
            ("-2", "+2 -2"),
            ("-3", "+3 -3"),
            ("-4", "+4 -4"),
            ("-5", "+5 -5"),
            ("-6", "+6 -6"),
            ("-7", "+7 -7"),
        ]
    )


@pytest.mark.parametrize(
    ("fmt", "expected"),
    [("ndjson", ""), ("json", "[]\n")],
)
def test_empty_history_structured_output(fmt: str, expected: str) -> None:
    cli = make_cli(summaries=())
    assert cli.run(["status", "-F", fmt]) is ExitCode.SUCCESS
    assert cli.out.getvalue() == expected
    assert cli.err.getvalue() == ""


def test_all_workspaces_json_omits_local_references() -> None:
    summaries = _make_summaries(7, busy_index=7)
    all_json = make_cli(summaries=summaries)
    assert all_json.run(["status", "--all", "-F", "json"]) is ExitCode.SUCCESS
    all_rows = json.loads(all_json.out.getvalue())
    assert [(row["ref"], row["workspace_root"]) for row in all_rows] == snapshot(
        [
            (None, "/ws"),
            (None, "/other"),
            (None, "/ws"),
            (None, "/other"),
            (None, "/ws"),
            (None, "/other"),
            (None, "/ws"),
        ]
    )


def test_all_workspaces_table_shows_roots_instead_of_refs() -> None:
    summaries = _make_summaries(7, busy_index=7)
    all_table = make_cli(is_tty=True, summaries=summaries)
    assert (
        all_table.run(["--color", "never", "status", "--all", "-n", "2"])
        is ExitCode.SUCCESS
    )
    all_lines = all_table.out.getvalue().splitlines()
    first_row = next(line for line in all_lines if "00000001" in line)
    assert [cell.strip() for cell in first_row.split("│")][:2] == ["00000001", "/ws"]
    assert all("ref" not in line.split() for line in all_lines)


@pytest.mark.parametrize(
    ("argv", "ref"),
    [
        (["query", "-1", "-s", ".diff"], "-1"),
        (["query", "-s", ".diff", "-1"], "-1"),
        (["query", "-1", "-F", "patch"], "-1"),
        (["query", "-F", "patch", "-1"], "-1"),
        (["query", "abc", "-s", ".diff"], "abc"),
    ],
)
def test_query_forwards_reference_and_export_options(argv: list[str], ref: str) -> None:
    cli = make_cli()
    assert cli.run(argv) is ExitCode.SUCCESS, cli.err.getvalue()
    assert cli.calls == [
        (
            "query",
            None,
            (
                QueryRoot(ref=EditRef(ref)),
                VfsQuery(patch=True) if "patch" in argv else VfsQuery(select=".diff"),
            ),
        )
    ]


@pytest.mark.parametrize(
    "path", ["-1/docs/guide.md/# Guide", r"-1\docs\guide.md/# Guide"]
)
def test_query_forwards_reference_with_section_suffix(path: str) -> None:
    cli = make_cli()
    assert cli.run(["query", path, "-s", ".body"]) is ExitCode.SUCCESS, (
        cli.err.getvalue()
    )
    root = QueryRoot(ref=EditRef("-1"), path=VfsPath.parse("docs/guide.md/# Guide"))
    assert cli.calls == [("query", None, (root, VfsQuery(select=".body")))]


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["apply", "-1"], ("apply", None, "-1")),
        (["-W", "/proj", "apply", "-1"], ("apply", "/proj", "-1")),
        (["apply", "-2"], ("apply", None, "-2")),
        (["undo", "-1"], ("undo", None, "-1")),
        (["apply", "abc1"], ("apply", None, "abc1")),
        (["undo", "def"], ("undo", None, "def")),
        (["apply", "def2222"], ("apply", None, "def2222")),
    ],
)
def test_forward_short_reference_without_listing_history(
    argv: list[str], expected: tuple[str, str | None, str]
) -> None:
    cli = make_cli()
    assert cli.run(argv) is ExitCode.SUCCESS, cli.err.getvalue()
    assert cli.calls == [expected]
    assert "0123abcd" in cli.out.getvalue()


@pytest.mark.parametrize("action", ["apply", "undo"])
def test_direct_hex_id_prints_one_action_summary(action: str) -> None:
    cli = make_cli(is_tty=True)
    assert cli.run(["--color", "never", action, "0123abcd"]) is ExitCode.SUCCESS
    assert [c[0] for c in cli.calls] == [action]
    expected = (
        "Applied 0123abcd · 1 file · 1 replacement"
        if action == "apply"
        else "Undone 0123abcd · 1 file"
    )
    assert cli.out.getvalue().splitlines() == [expected]
    assert cli.err.getvalue() == ("warning: undo-warn\n" if action == "undo" else "")


@pytest.mark.parametrize("options", [[], ["-F", "ndjson"]])
@pytest.mark.parametrize("args", [["apply", "0123abcd"], ["undo", "0123abcd"], ["gc"]])
def test_action_record_includes_warnings_once(
    args: list[str], options: list[str]
) -> None:
    cli = make_cli()
    assert cli.run([*args, *options]) is ExitCode.SUCCESS
    [line] = cli.out.getvalue().splitlines()
    record = json.loads(line)
    if args[0] == "gc":
        assert record == {"removed": 3}
    else:
        assert record["edit_id"] == "0123abcd"
        assert record["warnings"] == (["undo-warn"] if args[0] == "undo" else [])
    assert cli.err.getvalue() == ""


@pytest.mark.parametrize("action", ["query", "apply", "undo"])
@pytest.mark.parametrize("ref", ["-1", "-5", "fff"])
def test_expired_reference_reports_conflict(action: str, ref: str) -> None:
    cli = make_cli(
        error=TransactionError(TransactionCode.EDIT_EXPIRED, "No retained edit.")
    )
    assert cli.run([action, ref]) is ExitCode.CONFLICT
    assert "EDIT_EXPIRED" in cli.err.getvalue()
    assert not cli.out.getvalue()


@pytest.mark.parametrize("argv", [["apply", "ab"], ["undo", "ABC"]])
def test_short_or_uppercase_hex_prefix_rejected_as_invalid_input(
    argv: list[str],
) -> None:
    """Prefixes shorter than 3 hex chars or uppercase hex fail with INVALID_INPUT without opening backend."""

    def unexpected_open(root: str | None) -> EditBackend:
        pytest.fail(f"Opened backend for {root!r} before validating {argv!r}")

    cli = make_cli()
    assert (
        main(argv, deps=replace(cli.deps, open_backend=unexpected_open))
        is ExitCode.INVALID_INPUT
    )
    assert "invalid_operation" in cli.err.getvalue().lower()
    assert cli.calls == []


@pytest.mark.parametrize("action", ["query", "apply", "undo"])
def test_ambiguous_prefix_reports_candidates(action: str) -> None:
    cli = make_cli(
        error=ConflictError(Reason.AMBIGUOUS, "Matches abc11111 and abc22222.")
    )
    assert cli.run([action, "abc"]) is ExitCode.CONFLICT
    assert "Matches abc11111 and abc22222." in cli.err.getvalue()
