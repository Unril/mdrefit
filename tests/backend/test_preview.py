"""Query the same net edit before and after publication."""

import os
import shutil
import subprocess
from difflib import SequenceMatcher, unified_diff
from pathlib import Path, PurePosixPath
from typing import cast
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from dirty_equals import IsPartialDict

from mdrefit._compat import freeze
from mdrefit.backend import Backend, EditResult
from mdrefit.common import MAX_FILE_BYTES, EditId, EditRef
from mdrefit.domain.changes import (
    BatchPreview,
    ChangeSet,
    DerivedKind,
    FileChangeStats,
    FilePreview,
    FragmentSource,
    ReplayMode,
    TextChange,
)
from mdrefit.domain.documents import Fragment
from mdrefit.domain.edits import CharOffset, Edit
from mdrefit.domain.intents import (
    Insert,
    Move,
    Patch,
    PatchHunk,
    Remove,
    Step,
    Update,
    UpdateScope,
)
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.domain.preview import EntryAction, PreviewMode, Review, diff_stats
from mdrefit.engine import NoopResult
from mdrefit.errors import InputErrorCode, StorageErrorCode
from mdrefit.jq.edits import EditView, changes
from mdrefit.query import QueryRoot, VfsQuery, query_vfs
from mdrefit.storage.batch import (
    UNTRACKED,
    BatchSpec,
    DirectoryAction,
    DirectoryChange,
    FileBatch,
    FileChange,
    FsEntry,
    FsMove,
)
from mdrefit.storage.filesystem import FileSystem, Snapshot
from mdrefit.storage.projection import ProjectedWorkspace
from tests.assertions import (
    raises_input,
    raises_storage,
    snapshot_tree,
)

from .support import inspect_edit, move_file, plan, prepare


def _review(batch: FileBatch) -> Review:
    return Review(
        batch=batch.to_preview(),
        effects=ChangeSet(write_set=()),
        workspace=FileSystem(Snapshot({})).workspace,
    )


@pytest.mark.parametrize("folder", ["# Notes", "@references"])
def test_ops_distinguish_physical_directories_from_selectors(
    tmp_path: Path, folder: str
) -> None:
    directory = tmp_path / "docs" / folder
    directory.mkdir(parents=True)
    (directory / "a.md").write_bytes(b"# Guide\nRead this.\n")
    (directory / "ref.md").write_bytes(b"See [Guide](a.md).\n")
    backend = Backend.for_workspace(tmp_path)
    source = PurePosixPath("docs", folder, "a.md")
    target = source.with_name("b.md")
    update = Update(
        target=VfsPath.parse(source.as_posix()),
        scope=UpdateScope.PROSE,
        old="Read",
        new="Check",
    )
    review = prepare(backend, update)
    page = inspect_edit(
        backend, review.edit_id, select=".changes[] | {path, operations}"
    )
    (row,) = cast(tuple[dict[str, object], ...], page.items)
    assert row["path"] == source.as_posix()
    assert row["operations"] == ["update (1)"]

    moved = prepare(backend, update, move_file(source, target))
    page = inspect_edit(
        backend, moved.edit_id, select=".changes[] | {path, operations, derived}"
    )
    rows = {
        item["path"]: item for item in cast(tuple[dict[str, object], ...], page.items)
    }
    assert rows[target.as_posix()]["operations"] == [
        "update (1)",
        f"move: {source.as_posix()} -> {target.as_posix()}",
    ]
    repair = rows[source.with_name("ref.md").as_posix()]
    assert repair["derived"] is True
    assert repair["operations"] == ["repair links (1)"]


@pytest.mark.parametrize("suffix", ["", "/guide.md"], ids=["file", "directory"])
def test_ops_follow_updates_through_intermediate_names(
    tmp_path: Path, suffix: str
) -> None:
    (tmp_path / "docs" / "# Notes").mkdir(parents=True)
    source, intermediate, target = (
        PurePosixPath("a.md"),
        PurePosixPath("docs/# Notes/temp.md"),
        PurePosixPath("b.md"),
    )

    def member(path: PurePosixPath) -> str:
        return path.as_posix() + suffix

    original = tmp_path / member(source)
    original.parent.mkdir(exist_ok=True)
    original.write_bytes(b"Read this.\n")
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        move_file(source, intermediate),
        Update(
            target=VfsPath.parse(member(intermediate)),
            scope=UpdateScope.PROSE,
            old="Read",
            new="Check",
        ),
        move_file(intermediate, target),
    )
    page = inspect_edit(
        backend, review.edit_id, select=".changes[] | {path, operations}"
    )
    rows = cast(tuple[dict[str, object], ...], page.items)
    row = next(item for item in rows if item["path"] == member(target))
    assert row["operations"] == [
        f"move: {member(source)} -> {member(intermediate)}",
        "update (1)",
        f"move: {member(intermediate)} -> {member(target)}",
    ]


def test_review_derived_tracks_non_root_selector_named_intermediate_dir() -> None:
    """Direct updates via non-root selector-named intermediate directories stay non-derived."""
    orig = PurePosixPath("dir/a.md")
    other = PurePosixPath("other.md")
    base = Snapshot(
        {orig: b"# Title\n\nOld [ref](../other.md).\n", other: b"# Other\n"},
        frozenset({PurePosixPath("p")}),
    )
    _, cand = plan(
        base,
        (
            move_file(PurePosixPath("dir"), PurePosixPath("p/# stage/sub")),
            Update(
                target=VfsPath.parse("p/# stage/sub/a.md"),
                scope=UpdateScope.PROSE,
                old="Old",
                new="New",
            ),
            move_file(PurePosixPath("p/# stage/sub"), PurePosixPath("dir")),
            move_file(other, PurePosixPath("moved.md")),
        ),
    )

    rev = cand.review(FileSystem(base).workspace)
    entry = next(e for e in rev.entries if e.path == VfsPath.parse("dir/a.md"))

    assert any(note.startswith("update (") for note in rev.notes[entry])
    assert VfsPath.parse("dir/a.md") not in rev.derived
    assert not rev.is_derived(entry)


@pytest.mark.parametrize("suffix", ["", "/guide.md"], ids=["file", "directory"])
def test_deletion_notes_follow_the_original_through_a_temporary_name(
    tmp_path: Path, suffix: str
) -> None:
    file = tmp_path / ("a.md" + suffix)
    file.parent.mkdir(exist_ok=True)
    file.write_bytes(b"Guide\n")
    review = prepare(
        Backend.for_workspace(tmp_path),
        move_file(PurePosixPath("a.md"), PurePosixPath("temp.md")),
        Remove(target=VfsPath.parse("temp.md")),
        select=".changes[] | [.path, .operations]",
    )
    assert [
        "a.md" + suffix,
        [f"move: a.md{suffix} -> temp.md{suffix}", f"remove: temp.md{suffix}"],
    ] in review.items


@pytest.mark.parametrize(
    ("vacate", "note"),
    [
        (Remove(target=VfsPath.parse("a.md")), "remove: a.md"),
        (move_file(PurePosixPath("a.md"), PurePosixPath("b.md")), "merge into: b.md"),
    ],
)
def test_reused_name_separates_deletion_from_the_replacement_move(
    tmp_path: Path, vacate: Remove | Move, note: str
) -> None:
    (tmp_path / "a.md").write_bytes(b"old\n")
    (tmp_path / "b.md").write_bytes(b"new\n")
    review = prepare(
        Backend.for_workspace(tmp_path),
        vacate,
        Insert(content=VfsPath.parse("b.md"), destination=VfsDestination.parse("a.md")),
        move_file(PurePosixPath("a.md"), PurePosixPath("c.md")),
        select=".changes[] | [.path, .operations]",
    )
    assert ["a.md", [note]] in review.items
    assert ["c.md", ["restore: a.md", "move: a.md -> c.md"]] in review.items


def test_removed_children_follow_only_the_moves_they_participate_in(
    tmp_path: Path,
) -> None:
    (tmp_path / "docs/sub/empty").mkdir(parents=True)
    (tmp_path / "docs/sub/drop.md").write_bytes(b"Drop\n")
    (tmp_path / "docs/keep.md").write_bytes(b"Keep\n")
    backend = Backend.for_workspace(tmp_path)
    docs, temp, archive = map(PurePosixPath, ("docs", "temp", "archive"))
    select = ".changes[] | [.path, .operations]"
    review = prepare(
        backend,
        move_file(docs, temp),
        Remove(target=VfsPath.parse("temp/sub")),
        move_file(temp, archive),
        select=select,
    )
    for child in ("sub/drop.md", "sub/empty/", "sub/"):
        path = child.rstrip("/")
        assert [
            f"docs/{child}",
            [f"move: docs/{path} -> temp/{path}", f"remove: temp/{path}"],
        ] in review.items
    backend.apply(review.edit_id)
    inverse = inspect_edit(backend, review.edit_id, select=select)
    for child in ("sub/drop.md", "sub/empty/"):
        path = child.rstrip("/")
        assert [
            f"docs/{child}",
            [f"restore: temp/{path}", f"move: temp/{path} -> docs/{path}"],
        ] in inverse.items


def test_moved_directory_child_shows_both_sides_of_replacement(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/x.md").write_bytes(b"Original\n")
    (tmp_path / "other.md").write_bytes(b"Replacement\n")
    review = prepare(
        Backend.for_workspace(tmp_path),
        move_file(PurePosixPath("docs"), PurePosixPath("archive")),
        Remove(target=VfsPath.parse("archive/x.md")),
        Insert(
            content=VfsPath.parse("other.md"),
            destination=VfsDestination.parse("archive/x.md"),
        ),
        select='.changes[] | select(.path == "archive/x.md") | .operations',
    )
    assert review.items == (
        [
            "move: docs/x.md -> archive/x.md",
            "remove: archive/x.md",
            "restore: archive/x.md",
        ],
    )


def test_directory_round_trip_keeps_direct_edits_and_repair_notes(
    tmp_path: Path,
) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "guide.md").write_bytes(b"Read [this](../x.md).\n")
    (tmp_path / "x.md").touch()
    review = prepare(
        Backend.for_workspace(tmp_path),
        move_file(PurePosixPath("docs"), PurePosixPath("temp")),
        Update(
            target=VfsPath.parse("temp/guide.md"),
            scope=UpdateScope.PROSE,
            old="Read",
            new="Check",
        ),
        move_file(PurePosixPath("temp"), PurePosixPath("docs")),
        move_file(PurePosixPath("x.md"), PurePosixPath("y.md")),
        select='.changes[] | select(.path == "docs/guide.md") | [.derived, .operations]',
    )
    assert review.items == (
        [
            False,
            [
                "move: docs/guide.md -> temp/guide.md",
                "update (1)",
                "move: temp/guide.md -> docs/guide.md",
                "repair links (1)",
            ],
        ],
    )


def test_merge_ops_describe_the_direction_under_review(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("---\nstatus: new\n---\nSource.\n")
    (tmp_path / "b.md").write_text("---\nstatus: old\n---\nReceiver.\n")
    backend = Backend.for_workspace(tmp_path)
    edit = prepare(
        backend,
        move_file(PurePosixPath("a.md"), PurePosixPath("b.md")),
    )
    assert "Overwrite frontmatter keys in b.md: status." in edit.warnings
    backend.apply(edit.edit_id)
    inverse = inspect_edit(
        backend, edit.edit_id, select=".changes[] | {path, operations}"
    )
    records = {
        row["path"]: row["operations"]
        for row in cast(tuple[dict[str, object], ...], inverse.items)
    }
    assert records["a.md"] == ["restore from: b.md"]
    assert "frontmatter keys: status" in cast(list[str], records["b.md"])


def test_trimmed_skips_empty_directory_entries() -> None:
    """Aggregate .trimmed omits empty directory-only entries without blank lines."""
    review = Review(
        effects=ChangeSet(write_set=()),
        workspace=FileSystem(Snapshot({})).workspace,
        batch=BatchPreview(
            files=(
                FilePreview(path=VfsPath.parse("a.md"), before="old\n", after="new\n"),
            ),
            created_directories=(VfsPath.parse("empty_dir"),),
        ),
    )
    edit = EditView(
        review=review,
        edit_id=EditId("0123abcd"),
        status="pending",
        mode=PreviewMode.PREVIEW,
        warnings=(),
        steps=lambda: iter(()),
        stats=FileChangeStats,
    )
    trimmed = str(edit.record(max_lines=None)["trimmed"])
    assert not trimmed.startswith("\n")
    assert not trimmed.endswith("\n")
    assert "--- a.md" in trimmed
    assert "empty_dir" not in trimmed


@pytest.mark.parametrize(
    ("select", "expected"),
    [
        (".changes[].path", "a.md"),
        (".changes[]", {"path": "a.md", "action": "add"}),
        ("describe | .fields.changes", "change[]"),
        (
            '.changes[] | describe | [.fields.diff, .fields.before, (.fields | has("old_path"))]',
            ["string", "string or null", False],
        ),
        (".operations[]", "insert: a.md"),
        ("1", 1),
        (".changes[].derived", False),
    ],
)
def test_summary_projection_skips_notes_and_rendering(
    tmp_path: Path, select: str, expected: object
) -> None:
    backend = Backend.for_workspace(tmp_path)
    edit = prepare(
        backend,
        Insert(content="# A\n", destination=VfsDestination.parse("a.md")),
    )
    with (
        patch.object(Review, "notes", new_callable=PropertyMock) as notes,
        patch.object(Review, "render") as render,
        patch.object(Review, "counts") as count,
    ):
        page = backend.query(edit.edit_id, query=VfsQuery(select=select))

    assert page.items == (expected,)
    assert isinstance(page, EditResult)
    assert "diff_stats" not in page.to_dict()
    count.assert_not_called()
    notes.assert_not_called()
    render.assert_not_called()


def test_jq_filters_before_rendering_and_reuses_the_selected_diff(
    tmp_path: Path,
) -> None:
    backend = Backend.for_workspace(tmp_path)
    edit = prepare(
        backend,
        *(
            Insert(
                content=f"# {name}\n", destination=VfsDestination(VfsPath.parse(name))
            )
            for name in ("a.md", "b.md", "c.md")
        ),
    )
    query = VfsQuery(
        select='.changes[] | select(.path == "b.md") | [.diff, .diff]',
    )
    from mdrefit.domain import preview as preview_mod
    from mdrefit.domain.diff import render_file

    with patch.object(preview_mod, "render_file", wraps=render_file) as render:
        page = backend.query(edit.edit_id, query=query)

    (pair,) = cast(tuple[list[str]], page.items)
    assert pair[0] == pair[1]
    assert "+# b.md" in pair[0]
    render.assert_called_once()


def test_jq_compares_whole_changes_and_returns_plain_nested_values(
    tmp_path: Path,
) -> None:
    backend = Backend.for_workspace(tmp_path)
    edit = prepare(
        backend,
        Insert(content="# A\n", destination=VfsDestination.parse("a.md")),
    )
    query = VfsQuery(
        select=".changes[] | select(. != {}) | [., .] | unique | {rows: sort | group_by(.)}",
    )
    page = backend.query(edit.edit_id, query=query)
    (output,) = cast(tuple[dict[str, list[list[dict[str, object]]]]], page.items)
    ((row,),) = output["rows"]
    assert type(row) is dict
    assert row == {"path": "a.md", "action": "add"}


def test_prepare_selection_retains_identity_and_describes_the_forward_request(
    tmp_path: Path,
) -> None:
    backend = Backend.for_workspace(tmp_path)
    edit = prepare(
        backend,
        Insert(content="A", destination=VfsDestination.parse("a.md")),
        select="[.edit_id,.status,.mode,.operations,.stats.added,.changes[0].after]",
    )
    assert edit.items == (
        [str(edit.edit_id), "pending", "preview", ["insert: a.md"], 1, "A"],
    )
    backend.apply(edit.edit_id)
    assert backend.query(
        edit.edit_id,
        query=VfsQuery(select="[.status,.mode,.operations,.changes[0].before]"),
    ).items == (["committed", "undo_preview", ["insert: a.md"], "A"],)
    backend.undo(edit.edit_id)
    assert backend.query(edit.edit_id, query=VfsQuery(select=".status")).items == (
        "undone",
    )


def test_invalid_selection_does_not_register_an_edit(tmp_path: Path) -> None:
    backend = Backend.for_workspace(tmp_path)
    insert = Insert(content="A", destination=VfsDestination.parse("a.md"))
    with raises_input(InputErrorCode.INVALID_QUERY):
        prepare(backend, insert, select="[")
    assert not backend.list_records()


@pytest.mark.parametrize("expression", ['error("runtime")', "def f: f; f", r'"\ud800"'])
def test_failed_selection_identifies_the_registered_review(
    tmp_path: Path, expression: str
) -> None:
    backend = Backend.for_workspace(tmp_path)
    insert = Insert(content="A", destination=VfsDestination.parse("a.md"))
    with raises_input(InputErrorCode.INVALID_QUERY) as error:
        prepare(backend, insert, select=expression)
    (saved,) = backend.list_records()
    assert str(saved.edit_id) in str(error.value)


def test_unreadable_review_side_keeps_the_move_available(tmp_path: Path) -> None:
    source = tmp_path / "large.bin"
    source.write_bytes(b"x" * (MAX_FILE_BYTES + 1))
    backend = Backend.for_workspace(tmp_path)
    with raises_storage(StorageErrorCode.FILE_TOO_LARGE) as error:
        prepare(
            backend,
            move_file(PurePosixPath("large.bin"), PurePosixPath("new.bin")),
            repair_links=False,
            select=".changes[].before",
        )
    (saved,) = backend.list_records()
    assert saved.edit_id in str(error.value)
    review = inspect_edit(backend, saved.edit_id, select=".changes[].path")
    assert review.items == ("new.bin",)
    assert any("large.bin" in message for message in review.warnings)
    assert source.exists()


@pytest.mark.parametrize(
    "selector", [".bom", ".raw", ".newline", ".final_newline", ".n_chars"]
)
def test_oversized_move_reports_the_projected_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selector: str
) -> None:
    monkeypatch.setattr("mdrefit.common.MAX_FILE_BYTES", 32)
    (tmp_path / "old.dat").write_bytes(b"x" * 33)
    backend = Backend.for_workspace(tmp_path)
    edit = prepare(
        backend,
        move_file(PurePosixPath("old.dat"), PurePosixPath("new.dat")),
        repair_links=False,
    )
    with raises_storage(StorageErrorCode.FILE_TOO_LARGE) as error:
        backend.query(
            edit.edit_id, path=VfsPath.parse("new.dat"), query=VfsQuery(select=selector)
        )
    assert error.value.path == "new.dat"


def test_cancelled_large_move_keeps_only_skipped_step_notices(tmp_path: Path) -> None:
    (tmp_path / "large.bin").write_bytes(b"x" * (MAX_FILE_BYTES + 1))
    backend = Backend.for_workspace(tmp_path)
    source, target = PurePosixPath("large.bin"), PurePosixPath("temp.bin")
    result = backend.prepare(
        (
            Step(operation=move_file(source, target)),
            Step(operation=Remove(target=VfsPath.parse("missing.md"))),
            Step(operation=move_file(target, source)),
        )
    )
    assert result == NoopResult(warnings=("missing.md (noop)",))
    assert not backend.list_records()


def test_explicit_projection_includes_automatic_repairs_and_counts(
    tmp_path: Path,
) -> None:
    (tmp_path / "guide.md").write_bytes(b"# Guide\n")
    (tmp_path / "ref.md").write_bytes(b"[guide](guide.md)\n")
    backend = Backend.for_workspace(tmp_path)
    edit = prepare(
        backend, move_file(PurePosixPath("guide.md"), PurePosixPath("new.md"))
    )
    page = backend.query(
        edit.edit_id,
        query=VfsQuery(
            select='.changes[] | select(.path == "ref.md") | {derived, added, removed, operations, diff, trimmed}'
        ),
    )

    (row,) = cast(tuple[dict[str, object], ...], page.items)
    assert row["derived"] is True
    assert row["added"] == row["removed"] == 1
    assert row["operations"] == ["repair links (1)"]
    assert "+[guide](new.md)" in str(row["diff"])
    assert "+[guide](new.md)" in str(row["trimmed"])


def test_diff_stats_count_signs_in_separate_hunks_and_skip_empty_files() -> None:
    batch = FileBatch(
        (
            FileChange(
                path=PurePosixPath("a.md"),
                before=b"-- old\nsame\n+end\n",
                after=b"++ new\nsame\n",
            ),
            FileChange(path=PurePosixPath("empty.md"), before=None, after=b""),
        )
    )
    assert diff_stats(batch.to_preview()) == "+1 -2"


@pytest.mark.parametrize(("ending", "markers"), [("\n", 0), ("", 2)])
def test_excerpt_limits_do_not_affect_line_counts_or_full_diff(
    ending: str, markers: int
) -> None:
    before = "\n".join(f"old line {i}" for i in range(1, 13)) + ending
    after = before.replace("old", "new")
    batch = FileBatch(
        (
            FileChange(
                path=PurePosixPath("big.md"),
                before=before.encode(),
                after=after.encode(),
            ),
        )
    )
    review = _review(batch)
    (row,) = changes(review, max_lines=40)
    assert "-... (6 removed lines omitted) ..." in str(row["trimmed"])
    assert "+... (6 added lines omitted) ..." in str(row["trimmed"])
    assert str(row["trimmed"]).count("\\ No newline at end of file") == markers
    assert str(row["diff"]).count("\\ No newline at end of file") == markers
    assert "-old line 7\n" in str(row["diff"])
    assert diff_stats(batch.to_preview()) == "+12 -12"
    (clipped,) = changes(review, max_lines=1)
    assert "more lines, use .diff" in str(clipped["trimmed"])
    assert len(str(clipped["trimmed"]).splitlines()) == 1


def test_excerpt_character_limit_still_applies_across_short_runs() -> None:
    before = "".join(f"{i}\n" + ("old" * 100 + "\n") * 7 for i in range(32))
    after = before.replace("old", "new")
    change = FileChange(
        path=PurePosixPath("many.md"), before=before.encode(), after=after.encode()
    )
    batch = FileBatch((change,))
    (row,) = changes(_review(batch), max_lines=500)
    assert len(str(row["trimmed"])) == 40000
    assert str(row["trimmed"]).endswith("... [truncated, use .diff]")


def test_long_line_clipped_only_in_trimmed() -> None:
    batch = FileBatch(
        (FileChange(path=PurePosixPath("long.md"), before=b"a", after=b"x" * 50000),)
    )
    (row,) = changes(_review(batch), max_lines=40)
    assert "+xxx" in str(row["trimmed"])
    assert len(str(row["trimmed"])) < 500
    assert str(row["trimmed"]).count("\\ No newline at end of file") == 2
    assert "x" * 50000 in str(row["diff"])


@pytest.mark.parametrize(
    ("prefix", "old", "new", "suffix"),
    [
        ("hello " * 5000, "here", "there", ""),
        ("", "there", "here", "hello " * 5000),
        ("🍀" * 400, "", "插入", "界" * 400),
        ("a" * 400, "remove", "", "b" * 400),
        ("a" * 400, "OLD" + "x" * 500 + "END", "NEW" + "x" * 500 + "FIN", "b" * 400),
    ],
)
def test_excerpt_shows_change_edges(
    prefix: str, old: str, new: str, suffix: str
) -> None:
    context = "context" * 100 + "\n"
    before = context + prefix + old + suffix
    after = context + prefix + new + suffix
    batch = FileBatch(
        (
            FileChange(
                path=PurePosixPath("long.md"),
                before=before.encode(),
                after=after.encode(),
            ),
        )
    )
    review = _review(batch)
    (row,) = changes(review, max_lines=None)
    (projected,) = changes(review, max_lines=40)
    assert row["trimmed"] == projected["trimmed"]
    _, _, hunk, shared, removed, marker, added, again = str(row["trimmed"]).splitlines()
    assert hunk == "@@ -1,2 +1,2 @@"
    assert shared.startswith(" context")
    assert shared.endswith("context")
    assert marker == again == "\\ No newline at end of file"
    assert removed.startswith("-")
    assert added.startswith("+")
    for line, change in ((removed, old), (added, new)):
        assert prefix[-6:] + change[:3] in line
        assert change[-3:] + suffix[:6] in line
    assert max(map(len, str(row["trimmed"]).splitlines())) <= 201
    assert f"-{prefix}{old}{suffix}\n" in str(projected["diff"])
    assert f"+{prefix}{new}{suffix}\n" in str(projected["diff"])
    assert review.line_totals() == "+1 -1"


def test_move_includes_repaired_links_and_both_endpoints() -> None:
    batch = FileBatch(
        files=(
            FileChange(
                path=PurePosixPath("new/a.md"),
                before=b"[X](x.md)\n",
                after=b"[X](../x.md)\n",
            ),
            FileChange(path=PurePosixPath("other.md"), before=b"old\n", after=b"new\n"),
        ),
        relocations=(
            FsMove(
                source=PurePosixPath("old"),
                destination=PurePosixPath("new"),
                members=(
                    FsEntry(PurePosixPath("old"), UNTRACKED, True),
                    FsEntry(PurePosixPath("old/b.md"), UNTRACKED, False),
                    FsEntry(PurePosixPath("old/a.md"), UNTRACKED, False),
                ),
            ),
        ),
    )
    review = _review(batch)
    rows = [row for row in changes(review, max_lines=None) if row["action"] == "move"]
    assert [r["path"] for r in rows] == ["new/a.md", "new/b.md"]
    assert rows[0]["old_path"] == "old/a.md"
    assert "+[X](../x.md)" in str(rows[0]["diff"])
    assert review.total == 3
    assert review.patch_error is None
    assert batch.file_change_counts().to_dict() == {
        "modified": 1,
        "moved": 2,
        "added": 0,
        "deleted": 0,
    }


def test_deleted_member_of_moved_folder_is_not_a_rename() -> None:
    batch = FileBatch(
        files=(
            FileChange(path=PurePosixPath("archive/a.md"), before=b"old\n", after=None),
        ),
        relocations=(
            FsMove(
                source=PurePosixPath("docs"),
                destination=PurePosixPath("archive"),
                members=(
                    FsEntry(PurePosixPath("docs"), UNTRACKED, True),
                    FsEntry(PurePosixPath("docs/a.md"), UNTRACKED, False),
                    FsEntry(PurePosixPath("docs/b.md"), UNTRACKED, False),
                ),
            ),
        ),
    )
    rows = list(changes(_review(batch), max_lines=None))
    assert [(r["path"], r["action"]) for r in rows] == [
        ("docs/a.md", "delete"),
        ("archive/b.md", "move"),
    ]
    assert "--- a/docs/a.md\n+++ /dev/null" in str(rows[0]["diff"])
    assert batch.file_change_counts().deleted == batch.file_change_counts().moved == 1
    workspace = ProjectedWorkspace(
        FileSystem(
            Snapshot(
                {
                    PurePosixPath("docs/a.md"): b"old\n",
                    PurePosixPath("docs/b.md"): b"keep\n",
                }
            )
        ).workspace,
        batch,
    )
    assert [
        str(entry.path) for entry in workspace.list_children(VfsPath.parse("archive"))
    ] == ["archive/b.md"]


@pytest.mark.parametrize("data", [b"\x00", b"\xff"])
def test_patch_refuses_binary(data: bytes) -> None:
    batch = FileBatch(
        (FileChange(path=PurePosixPath("asset.bin"), before=data, after=None),)
    )
    reason = _review(batch).patch_error
    assert reason is not None
    assert "binary" in reason
    assert "asset.bin" in reason
    assert "apply" not in reason.lower()


def test_patch_refuses_a_moved_directory_emptied_by_the_edit() -> None:
    batch = FileBatch(
        files=(FileChange(path=PurePosixPath("new/a.md"), before=b"a", after=None),),
        relocations=(
            FsMove(
                source=PurePosixPath("old"),
                destination=PurePosixPath("new"),
                members=(
                    FsEntry(PurePosixPath("old"), UNTRACKED, True),
                    FsEntry(PurePosixPath("old/a.md"), UNTRACKED, False),
                ),
            ),
        ),
    )
    assert "directory" in str(_review(batch).patch_error)


def test_parent_of_nested_creation_is_not_an_empty_directory(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        Insert(content=VfsPath.parse("empty"), destination=VfsDestination.parse("a")),
        Insert(content="# New\n", destination=VfsDestination.parse("a/b/c.md")),
        select=".changes[].path",
    )
    assert review.items == ("a/b/c.md",)
    patch_page = inspect_edit(backend, review.edit_id, patch=True)
    (row,) = cast(tuple[dict[str, str], ...], patch_page.items)
    assert row["diff"].startswith("diff --git a/a/b/c.md b/a/b/c.md\n")


def test_patch_refuses_empty_directories_even_with_files() -> None:
    batch = FileBatch(
        files=(FileChange(path=PurePosixPath("new/a.md"), before=None, after=b"a"),),
        directories=(
            DirectoryChange(path=PurePosixPath("new"), action=DirectoryAction.CREATE),
            DirectoryChange(path=PurePosixPath("empty"), action=DirectoryAction.CREATE),
        ),
        relocations=(
            FsMove(
                source=PurePosixPath("old"),
                destination=PurePosixPath("renamed"),
                members=(FsEntry(PurePosixPath("old"), UNTRACKED, True),),
            ),
        ),
    )
    review = _review(batch)
    assert review.patch_error == "Cannot export empty directory changes as a patch."
    rows = list(changes(review, max_lines=None))
    assert [r["path"] for r in rows] == ["new/a.md", "renamed/", "empty/"]
    assert rows[1]["old_path"] == "old/"
    assert batch.file_change_counts().added == 1


def test_directory_rows_include_empty_text_and_counts() -> None:
    batch = FileBatch(
        directories=(
            DirectoryChange(path=PurePosixPath("old"), action=DirectoryAction.REMOVE),
            DirectoryChange(path=PurePosixPath("new"), action=DirectoryAction.CREATE),
        ),
        relocations=(
            FsMove(
                source=PurePosixPath("src"),
                destination=PurePosixPath("dst"),
                members=(FsEntry(PurePosixPath("src"), UNTRACKED, True),),
            ),
        ),
    )
    review = _review(batch)
    ops = list(changes(review, max_lines=None))
    assert [(r["path"], r["action"], r["operations"]) for r in ops] == [
        ("dst/", "move", []),
        ("old/", "delete", []),
        ("new/", "add", []),
    ]
    for row in ops:
        assert row == IsPartialDict(diff="", trimmed="", added=0, removed=0)
        assert all(type(key) is str for key in row)
        assert row["before"] is row["after"] is None


def _apply_patch(directory: Path, page: EditResult) -> None:
    assert page.patch_error is None
    diff = "".join(str(cast(dict[str, object], row)["diff"]) for row in page.items)
    git = shutil.which("git")
    assert git
    subprocess.run(
        [git, "-c", "core.autocrlf=false", "apply", "--whitespace=nowarn", "-"],
        input=diff.encode(),
        cwd=directory,
        check=True,
        timeout=30,
    )


def test_pure_rename_excerpt_omits_git_header_but_full_patch_keeps_it(
    tmp_path: Path,
) -> None:
    (tmp_path / "old.md").write_bytes(b"hello\n")
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        move_file(PurePosixPath("old.md"), PurePosixPath("new.md")),
        select="[.trimmed, .diff]",
    )
    rename = "rename from old.md\nrename to new.md"
    assert review.items == ([rename, f"diff --git a/old.md b/new.md\n{rename}\n"],)


def test_patch_quotes_rename_and_rewrite_paths(tmp_path: Path) -> None:
    source = PurePosixPath('old "file".md')
    target = PurePosixPath("new\tfile.md")
    batch = FileBatch(
        files=(FileChange(path=target, before=b"old\n", after=b"new\n"),),
        relocations=(
            FsMove(
                source=source,
                destination=target,
                members=(FsEntry(source, UNTRACKED, False),),
            ),
        ),
    )
    (row,) = changes(_review(batch), max_lines=None)
    diff = str(row["diff"])
    assert diff.splitlines()[:5] == [
        r'diff --git "a/old \"file\".md" "b/new\tfile.md"',
        r'rename from "old \"file\".md"',
        r'rename to "new\tfile.md"',
        r'--- "a/old \"file\".md"',
        r'+++ "b/new\tfile.md"',
    ]
    git = shutil.which("git")
    assert git
    result = subprocess.run(
        [git, "apply", "--numstat", "-z", "-"],
        input=diff.encode(),
        cwd=tmp_path,
        check=True,
        capture_output=True,
        timeout=30,
    )
    assert result.stdout == b"1\t1\tnew\tfile.md\0"
    if os.name == "posix":
        (tmp_path / source).write_bytes(b"old\n")
        subprocess.run(
            [git, "apply", "-"],
            input=diff.encode(),
            cwd=tmp_path,
            check=True,
            timeout=30,
        )
        assert not (tmp_path / source).exists()
        assert (tmp_path / target).read_bytes() == b"new\n"


def test_inverse_patch_refuses_an_empty_replacement_directory(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/old.md").write_bytes(b"old")
    (tmp_path / "template/empty").mkdir(parents=True)
    backend = Backend.for_workspace(tmp_path)
    edit = prepare(
        backend,
        move_file(PurePosixPath("docs"), PurePosixPath("archive")),
        Insert(
            content=VfsPath.parse("template"),
            destination=VfsDestination.parse("docs"),
        ),
    )
    backend.apply(edit.edit_id)
    inverse = inspect_edit(backend, edit.edit_id, patch=True)
    rows = cast(tuple[dict[str, object], ...], inverse.items)
    assert ("docs/empty/", "delete") in [(r["path"], r["action"]) for r in rows]
    assert inverse.patch_error is not None
    assert "empty directory" in inverse.patch_error


@pytest.mark.parametrize("path", ["guide.md", "docs/sub/guide.md"])
def test_archive_replacement_patch_tracks_both_sides(tmp_path: Path, path: str) -> None:
    workspace, mirror = tmp_path / "workspace", tmp_path / "mirror"
    for folder in (workspace, mirror):
        (folder / path).parent.mkdir(parents=True)
        (folder / path).write_bytes(b"old\n")
    backend = Backend.for_workspace(workspace)
    edit = prepare(
        backend,
        move_file(
            PurePosixPath(PurePosixPath(path).parts[0]),
            PurePosixPath("archive.md" if path == "guide.md" else "archive"),
        ),
        Insert(content="new\n", destination=VfsDestination(VfsPath.parse(path))),
        patch=True,
    )
    assert edit.stats.added == edit.stats.moved == 1
    _apply_patch(mirror, edit)
    backend.apply(edit.edit_id)
    assert snapshot_tree(mirror) == snapshot_tree(workspace)
    inverse = inspect_edit(backend, edit.edit_id, patch=True)
    rows = cast(tuple[dict[str, object], ...], inverse.items)
    assert [(row["path"], row["action"]) for row in rows] == [
        (path, "delete"),
        (path, "move"),
    ]
    assert "-new" in str(rows[0]["diff"])
    assert "rename to " + path in str(rows[1]["diff"])
    ops = inspect_edit(
        backend, edit.edit_id, select=".changes[] | {old_path, operations}"
    )
    removed, moved = cast(tuple[dict[str, object], ...], ops.items)
    assert removed["operations"] == [f"remove: {path}"]
    assert moved["operations"] == [f"move: {moved['old_path']} -> {path}"]
    _apply_patch(mirror, inverse)
    backend.undo(edit.edit_id)
    assert snapshot_tree(mirror) == snapshot_tree(workspace) == {path: b"old\n"}


@pytest.mark.parametrize("mixed", [False, True])
def test_patch_and_raw_match_publication_in_both_directions(
    tmp_path: Path, mixed: bool
) -> None:
    ws = tmp_path / "workspace"
    mirror = tmp_path / "mirror"
    original = (
        b"\xef\xbb\xbf# Doc\r\n\nold" if mixed else b"\xef\xbb\xbf# Doc\r\n\r\nold"
    )
    restored = original.replace(b"\r\n", b"\n") if mixed else original
    source = "a file.md"
    target = "renamed file.md"
    for folder in (ws, mirror):
        folder.mkdir()
        (folder / source).write_bytes(original)
        (folder / "remove.md").write_bytes(b"bye")
    backend = Backend.for_workspace(ws)
    edit = prepare(
        backend,
        Update(
            target=VfsPath.parse(source),
            scope=UpdateScope.ALL,
            old="old",
            new="new",
        ),
        move_file(PurePosixPath(source), PurePosixPath(target)),
        Insert(content="# New\n", destination=VfsDestination.parse("added.md")),
        Remove(target=VfsPath.parse("remove.md")),
        patch=True,
    )
    if mixed:
        assert edit.warnings == (
            f"{target} has mixed line endings. Applying this edit converts them to LF. Undo keeps LF.",
        )
    else:
        assert not edit.warnings
    path = VfsPath.parse(target)
    raw = VfsQuery(select=".raw")
    assert backend.query(edit.edit_id, path=path, query=raw).items == (
        restored.decode().replace("old", "new"),
    )
    _apply_patch(mirror, edit)
    backend.apply(edit.edit_id)
    assert backend.query(edit.edit_id, path=path, query=raw).items == (
        (mirror / target).read_bytes().decode(),
    )
    inverse = inspect_edit(backend, edit.edit_id, patch=True)
    for folder in (ws, mirror):
        assert {file.name: file.read_bytes() for file in folder.iterdir()} == {
            target: restored.replace(b"old", b"new"),
            "added.md": b"# New\n",
        }
    _apply_patch(mirror, inverse)
    backend.undo(edit.edit_id)
    for folder in (ws, mirror):
        assert {file.name: file.read_bytes() for file in folder.iterdir()} == {
            source: restored,
            "remove.md": b"bye",
        }


def test_changes_follow_review_direction_across_apply_and_undo(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "asset.bin").write_bytes(b"\xff")
    (docs / "edit.md").write_bytes(b"original\n")
    (docs / "remove.md").write_bytes(b"obsolete\n")
    (docs / "untouched.md").write_bytes(b"unchanged\n")
    backend = Backend.for_workspace(tmp_path)
    edit = prepare(
        backend,
        move_file(PurePosixPath("docs"), PurePosixPath("archive")),
        Update(
            target=VfsPath.parse("archive/edit.md"),
            scope=UpdateScope.BODY,
            old="original",
            new="edited",
        ),
        Remove(target=VfsPath.parse("archive/remove.md")),
        Insert(
            content="added\n",
            destination=VfsDestination.parse("archive/new.md"),
        ),
        Insert(content="first\n", destination=VfsDestination.parse("a.md")),
        Insert(content="new\n", destination=VfsDestination.parse("docs/new.md")),
    )
    query = VfsQuery(select=".changes[].path")
    expected_forward = (
        "a.md",
        "archive/edit.md",
        "archive/new.md",
        "docs/remove.md",
        "docs/new.md",
        "archive/asset.bin",
        "archive/untouched.md",
    )
    expected_inverse = (
        "docs/new.md",
        "a.md",
        "docs/edit.md",
        "archive/new.md",
        "docs/remove.md",
        "docs/asset.bin",
        "docs/untouched.md",
    )
    assert backend.query(edit.edit_id, query=query).items == expected_forward
    backend.apply(edit.edit_id)
    assert backend.query(edit.edit_id, query=query).items == expected_inverse
    backend.undo(edit.edit_id)
    assert backend.query(edit.edit_id, query=query).items == expected_forward


def test_projected_workspace_includes_untouched_backlinks_and_skips_removed_files(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.md").write_bytes(b"# Guide\n")
    (tmp_path / "future.md").write_bytes(b"[future](docs/b.md)\n")
    (tmp_path / "ref.md").write_bytes(b"[now](a.md)\n")
    backend = Backend.for_workspace(tmp_path)
    edit = prepare(
        backend, move_file(PurePosixPath("a.md"), PurePosixPath("docs/b.md"))
    )
    ref = EditRef.parse("-1")
    path = VfsPath.parse("docs/b.md")
    links = VfsQuery(select=".backlinks[].document")
    assert backend.query(ref, path=path, query=links).items == (
        "future.md",
        "ref.md",
    )
    audit = backend.query(
        edit.edit_id, path=VfsPath(), query=VfsQuery(select=".audit.broken[]")
    )
    assert audit.items == ()
    assert not (tmp_path / "docs").exists()

    backend.apply(edit.edit_id)
    assert backend.query(ref, path=path, query=links).items == ("future.md", "ref.md")


def test_projected_audit_lists_each_exclusion_once_in_discovery_order() -> None:
    base = FileSystem(Snapshot({PurePosixPath("z.md"): b"old"}))
    batch = FileBatch(
        (
            FileChange(path=PurePosixPath("b.md"), before=None, after=b""),
            FileChange(path=PurePosixPath("a.md"), before=None, after=b"new"),
            FileChange(path=PurePosixPath("z.md"), before=b"old", after=b"changed"),
        )
    )
    projected = ProjectedWorkspace(base.workspace, batch)
    listing = projected.list_children(VfsPath())
    assert [(entry.path.name, entry.size) for entry in listing] == [
        ("a.md", 3),
        ("b.md", 0),
        ("z.md", 7),
    ]

    audit = query_vfs(projected, VfsQuery(select=".audit", exclude=("*.md",)))
    assert audit.meta is not None
    assert audit.meta.scanned == 0
    assert tuple(map(str, audit.meta.excluded)) == ("z.md", "a.md", "b.md")


def test_projected_reads_cannot_recover_deleted_content_from_the_live_tree() -> None:
    path = PurePosixPath("removed.md")
    base = FileSystem(Snapshot({path: b"secret"}))
    batch = FileBatch((FileChange(path=path, before=b"secret", after=None),))
    projected = ProjectedWorkspace(base.workspace, batch)
    removed = VfsPath.parse("removed.md")
    assert projected.resolve(removed) is None
    with raises_storage(StorageErrorCode.IO_ERROR):
        projected.read_bytes(removed)
    with raises_storage(StorageErrorCode.IO_ERROR):
        projected.read_text(removed)


def test_live_escaped_root() -> None:
    fs = FileSystem(Snapshot({PurePosixPath("abc/file.md"): b"# Hello\n"})).workspace
    assert QueryRoot.parse("abc").ref == "abc"
    assert QueryRoot.parse("./abc").path == VfsPath.parse("abc")
    assert query_vfs(fs, VfsQuery(select=".path"), root=VfsPath.parse("abc")).items == (
        "abc",
    )


@pytest.mark.parametrize("case_insensitive", [False, True])
def test_compiled_preview_orders_paths_deterministically_regardless_of_case_sensitivity(
    *, case_insensitive: bool
) -> None:
    fs = FileSystem(
        Snapshot(
            {
                PurePosixPath("README.md"): b"a\n",
                PurePosixPath("readme.md"): b"b\n",
                PurePosixPath("docs/setup.md"): b"c\n",
                PurePosixPath("docs/guide.md"): b"d\n",
            },
            case_insensitive=case_insensitive,
        )
    )
    spec = BatchSpec(
        writes=freeze(
            {
                VfsPath.parse("README.md"): "a!\n",
                VfsPath.parse("readme.md"): "b!\n",
                VfsPath.parse("docs/setup.md"): "c!\n",
                VfsPath.parse("docs/guide.md"): "d!\n",
            }
        ),
        format_sources=freeze({}),
        removals=freeze({}),
        restores=freeze({}),
    )
    from mdrefit.storage.compilation import compile_batch

    batch = compile_batch(fs, spec)
    assert [str(item.path) for item in batch.to_preview().files] == [
        "docs/guide.md",
        "docs/setup.md",
        "README.md",
        "readme.md",
    ]


def test_edit_operations_query_describes_move_remove_and_patch(tmp_path: Path) -> None:
    """jq `.operations` formats Move, Remove, and Patch intents cleanly."""
    (tmp_path / "a.md").write_text("# A\n\nold\n", encoding="utf-8")
    (tmp_path / "b.md").write_text("# B\n", encoding="utf-8")
    backend = Backend.for_workspace(tmp_path)
    edit = prepare(
        backend,
        move_file(PurePosixPath("a.md"), PurePosixPath("moved.md")),
        Remove(target=VfsPath.parse("b.md")),
        Patch(
            target=VfsPath.parse("moved.md"),
            hunks=(PatchHunk(old="old\n", new="new\n"),),
        ),
    )
    assert backend.query(edit.edit_id, query=VfsQuery(select=".operations")).items == (
        ["move: a.md -> moved.md", "remove: b.md", "patch: moved.md"],
    )


def test_review_line_totals_populates_counts_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Calling line_totals() caches per-file diff state so summaries, counts, and renders share one diff."""
    from mdrefit.domain import diff as diff_mod
    from mdrefit.domain import preview as preview_mod
    from mdrefit.jq.edits import summaries

    item = FilePreview(
        path=VfsPath.parse("guide.md"),
        before="# Guide\nold\n",
        after="# Guide\nnew\nline\n",
    )
    review = preview_mod.Review(
        effects=ChangeSet(write_set=()),
        workspace=FileSystem(Snapshot({})).workspace,
        batch=BatchPreview(files=(item,)),
    )
    spy = MagicMock(wraps=SequenceMatcher)
    monkeypatch.setattr(diff_mod, "SequenceMatcher", spy)

    assert review.line_totals() == "+2 -1"
    rows = list(summaries(review, patch=False))
    assert rows == [
        {
            "path": "guide.md",
            "action": "modify",
            "added": 2,
            "removed": 1,
            "derived": False,
        }
    ]
    assert review.counts(review.entries[0]) == (2, 1)
    assert "+new\n+line\n" in review.render(review.entries[0], full=True)
    assert "+new\n+line" in review.render(review.entries[0], full=False)
    assert spy.call_count == 1


@pytest.mark.parametrize(
    ("before", "after", "expected_counts", "trimmed_marker"),
    [
        (b"alpha", b"beta", (1, 1), "\\ No newline at end of file"),
        (b"alpha\n", b"alpha", (1, 1), "\\ No newline at end of file"),
        (b"a\nb\nc\nd", b"a\nb\nX\nd", (1, 1), "\\ No newline at end of file"),
        (
            b"prefix " + b"x" * 300 + b" old\n",
            b"prefix " + b"x" * 300 + b" new\n",
            (1, 1),
            "…[omitted]…",
        ),
        (
            "\n".join(f"old {i}" for i in range(12)).encode() + b"\n",
            "\n".join(f"new {i}" for i in range(12)).encode() + b"\n",
            (12, 12),
            "... (6 added lines omitted) ...",
        ),
    ],
    ids=[
        "no-trailing-lf-both",
        "no-trailing-lf-after",
        "no-trailing-lf-multiline",
        "long-clipped-line",
        "elided-run",
    ],
)
def test_shared_diff_matches_unified_diff_for_text_changes(
    before: bytes,
    after: bytes,
    expected_counts: tuple[int, int],
    trimmed_marker: str,
) -> None:
    """line_totals, counts, full Git patch, and trimmed preview agree with difflib.unified_diff."""
    from mdrefit.domain.text import split_lines_keepends

    path = PurePosixPath("sample.md")
    review = _review(FileBatch((FileChange(path=path, before=before, after=after),)))
    (entry,) = review.entries
    assert review.line_totals() == f"+{expected_counts[0]} -{expected_counts[1]}"
    assert review.counts(entry) == expected_counts

    full_patch = review.render(entry, full=True)
    trimmed = review.render(entry, full=False, max_lines=40)
    assert review.counts(entry) == expected_counts
    assert trimmed_marker in trimmed

    item = entry.edit
    assert item is not None
    expected_hunks = unified_diff(
        split_lines_keepends(item.before or ""),
        split_lines_keepends(item.after or ""),
        fromfile="a/sample.md",
        tofile="b/sample.md",
        n=3,
    )
    expected_body = [
        shown
        for raw in expected_hunks
        for shown in (
            [raw.removesuffix("\n")]
            if raw.endswith("\n")
            else [raw, "\\ No newline at end of file"]
        )
    ]
    patch_body = [
        line for line in full_patch.splitlines() if not line.startswith("diff --git ")
    ]
    assert patch_body == expected_body


@pytest.mark.parametrize(
    ("name", "before", "after", "full_marker", "trimmed_marker"),
    [
        ("empty.md", None, b"", "new file mode 100644", "(empty file created)"),
        ("empty.md", b"", None, "deleted file mode 100644", "(empty file removed)"),
        ("asset.bin", b"\x00\x01", b"\x00\x02", "Binary files", "Binary files"),
        ("asset.bin", None, b"\xff\xfe", "Binary files", "Binary files"),
    ],
    ids=["empty-create", "empty-delete", "binary-modify", "binary-create"],
)
def test_shared_diff_zero_counts_for_empty_and_binary_files(
    name: str,
    before: bytes | None,
    after: bytes | None,
    full_marker: str,
    trimmed_marker: str,
) -> None:
    """Empty and binary transitions keep zero counts and expected markers across renders."""
    review = _review(
        FileBatch((FileChange(path=PurePosixPath(name), before=before, after=after),))
    )
    (entry,) = review.entries
    assert review.line_totals() == "+0 -0"
    assert review.counts(entry) == (0, 0)
    assert full_marker in review.render(entry, full=True)
    assert trimmed_marker in review.render(entry, full=False, max_lines=40)
    assert review.counts(entry) == (0, 0)


def test_review_sides_treats_utf8_with_nul_byte_as_binary() -> None:
    """Valid UTF-8 containing a NUL byte is treated as binary on unchanged relocations."""
    from mdrefit.domain import preview as preview_mod
    from mdrefit.domain.changes import Relocation

    entry = preview_mod.Entry(
        path=VfsPath.parse("moved.txt"),
        source=VfsPath.parse("orig.txt"),
    )
    snap = Snapshot({PurePosixPath("orig.txt"): b"hello\x00world\n"})
    review = preview_mod.Review(
        effects=ChangeSet(write_set=()),
        workspace=FileSystem(snap).workspace,
        batch=BatchPreview(
            relocations=(
                Relocation(
                    source=VfsPath.parse("orig.txt"),
                    destination=VfsPath.parse("moved.txt"),
                ),
            )
        ),
    )
    assert review.sides(entry) == (None, None)


def test_preview_physical_change_files_are_direct_and_noted() -> None:
    """PhysicalChange.files entries stay non-derived and receive action notes."""
    from mdrefit.domain import preview as preview_mod
    from mdrefit.domain.changes import (
        BatchPreview,
        ChangeSet,
        DerivedKind,
        FilePreview,
        FragmentSource,
        PhysicalAction,
        PhysicalChange,
        RemovedFile,
        ReplayMode,
        TextChange,
    )
    from mdrefit.domain.documents import Fragment
    from mdrefit.domain.edits import CharOffset, Edit

    member = VfsPath.parse("sub/a.md")
    review = preview_mod.Review(
        effects=ChangeSet(
            write_set=(
                PhysicalChange(
                    action=PhysicalAction.REMOVE,
                    path=VfsPath.parse("sub"),
                    is_directory=True,
                    files=(RemovedFile(path=member, raw=b"x\n"),),
                ),
                TextChange(
                    owner=member,
                    final_owner=member,
                    fragment=Fragment.PREAMBLE,
                    source=FragmentSource("x\n"),
                    edits=(Edit(start=CharOffset(0), end=CharOffset(1), text="y"),),
                    derived_kind=DerivedKind.LINK_REPAIR,
                    replay_mode=ReplayMode.EXACT,
                ),
            )
        ),
        workspace=FileSystem(Snapshot({})).workspace,
        batch=BatchPreview(files=(FilePreview(path=member, before="x\n", after=None),)),
    )
    (entry,) = review.entries
    assert not review.is_derived(entry)
    assert "remove: sub/a.md" in review.notes[entry]


def test_review_is_derived_excludes_removed_directory_matching_repaired_heading() -> (
    None
):
    """A removed directory entry is never flagged automatic-only even if its path is in derived."""
    dir_path = VfsPath.parse("docs.md/# Notes")
    review = Review(
        effects=ChangeSet(
            write_set=(
                TextChange(
                    owner=dir_path,
                    final_owner=dir_path,
                    fragment=Fragment.BODY,
                    source=FragmentSource("See [Target](target.md).\n"),
                    edits=(
                        Edit(start=CharOffset(13), end=CharOffset(22), text="moved.md"),
                    ),
                    derived_kind=DerivedKind.LINK_REPAIR,
                    replay_mode=ReplayMode.EXACT,
                ),
            )
        ),
        workspace=FileSystem(Snapshot({})).workspace,
        batch=BatchPreview(
            files=(FilePreview(path=dir_path, before="x\n", after="y\n"),),
            removed_directories=(dir_path,),
        ),
    )

    file_entry, dir_entry = review.entries

    assert dir_entry.directory_action is EntryAction.DELETE
    assert dir_entry.path in review.derived
    assert review.is_derived(file_entry)
    assert not review.is_derived(dir_entry)
