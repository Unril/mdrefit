"""Generate Markdown from ordered draft inputs and replay the reviewed text."""

from pathlib import Path
from unittest.mock import patch

import pytest

from mdrefit.domain.intents import (
    Insert,
    QuerySource,
    Remove,
    Step,
)
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.engine import plan
from mdrefit.errors import InputErrorCode, Reason, StorageError, StorageErrorCode
from mdrefit.query import VfsQuery, query_vfs
from mdrefit.storage.filesystem import FileSystem, FsEntry, Snapshot, Workspace
from mdrefit.storage.projection import ProjectedWorkspace
from tests.assertions import raises_conflict, raises_input, raises_storage

from .support import commit, move_file, publish


def test_skipped_children_abort_reads_backlinks_and_generated_indexes() -> None:
    base = Snapshot({Path("a.md"): b"# A", Path("b.md"): b"[A](a.md)"})
    selection = "walk_nodes | documents | .path"
    insert = Insert(
        content=QuerySource(root=VfsPath(), select=selection),
        destination=VfsDestination(VfsPath.parse("index.md")),
    )
    fs = FileSystem(base)
    read = FileSystem.read_entry

    def denied(self: FileSystem, path: Path) -> FsEntry | None:
        if path == Path("b.md"):
            raise StorageError(StorageErrorCode.IO_ERROR, "unreadable child")
        return read(self, path)

    with patch.object(FileSystem, "read_entry", denied):
        with raises_storage(StorageErrorCode.IO_ERROR):
            query_vfs(fs.workspace, VfsQuery(select=selection))
        with raises_storage(StorageErrorCode.IO_ERROR):
            query_vfs(
                fs.workspace, VfsQuery(select=".backlinks"), root=VfsPath.parse("a.md")
            )
        with raises_storage(StorageErrorCode.IO_ERROR):
            plan(base, (Step(operation=insert),))
        page = query_vfs(fs.workspace, VfsQuery(select=".audit.scanned"))
        assert page.items == (1,)
        assert page.meta is not None
        assert len(page.meta.skipped) == 1
        assert page.meta.skipped[0].startswith("b.md:")


@pytest.mark.parametrize(
    ("expression", "message"),
    [
        (".audit.scanned | tostring", "Incomplete scan"),
        (r'"\ud800"', "invalid Unicode"),
    ],
)
def test_generated_strings_must_be_complete_and_writable(
    expression: str, message: str
) -> None:
    base = Snapshot({Path("bad.md"): b"\xff"})
    insert = Insert(
        content=QuerySource(root=VfsPath(), select=expression),
        destination=VfsDestination(VfsPath.parse("index.md")),
    )
    with raises_input(InputErrorCode.INVALID_QUERY, match=message):
        plan(base, (Step(operation=insert),))


def test_repaired_link_needs_encoding_for_size_but_not_discovery() -> None:
    base = Snapshot(
        {
            Path("a.md"): b"# Guide\n",
            Path("ref.md"): b"[Guide](a.md)\r\n",
        }
    )
    moves = (
        Step(operation=move_file(Path("a.md"), Path("temp.md"))),
        Step(operation=move_file(Path("temp.md"), Path("guide.md"))),
    )
    with patch.object(
        Workspace, "encode_text", side_effect=AssertionError("unexpected encoding")
    ):
        assert isinstance(plan(base, moves), tuple)

    report = Insert(
        content=QuerySource(root=VfsPath.parse("ref.md"), select=".size | tostring"),
        destination=VfsDestination(VfsPath.parse("size.md")),
    )
    planned = plan(base, (*moves, Step(operation=report)))
    assert isinstance(planned, tuple)
    _, applied = commit(base, planned[0])
    expected = b"[Guide](guide.md)\r\n"
    assert applied.files[Path("ref.md")] == expected
    assert applied.files[Path("size.md")] == str(len(expected)).encode()


@pytest.mark.parametrize(
    ("rules", "expected"),
    [
        pytest.param(
            {Path(".gitignore"): b"old/a.md\nnew/private.md\nnew/secret/\n"},
            {"new/a.md", "new/Z.md"},
            id="destination",
        ),
        pytest.param(
            {Path("old/.gitignore"): b"a.md\n"},
            {"new/Z.md", "new/private.md", "new/secret/x.md"},
            id="moved-rules",
        ),
        pytest.param(
            {Path(".gitignore"): b"new/\n", Path("old/.gitignore"): b"secret/\n"},
            {"new/a.md", "new/Z.md", "new/private.md"},
            id="explicit-ignored-root",
        ),
    ],
)
def test_generated_index_observes_destination_ignores_and_live_order(
    rules: dict[Path, bytes], expected: set[str]
) -> None:
    base = Snapshot(
        {
            **rules,
            Path("old/a.md"): b"A",
            Path("old/Z.md"): b"Z",
            Path("old/private.md"): b"private",
            Path("old/secret/x.md"): b"secret",
        }
    )
    source = QuerySource(
        root=VfsPath.parse("new"), select="walk_nodes | documents | .path"
    )
    planned = plan(
        base,
        (
            Step(operation=move_file(Path("old"), Path("new"))),
            Step(
                operation=Insert(
                    content=source,
                    destination=VfsDestination(VfsPath.parse("index.md")),
                )
            ),
        ),
    )
    assert isinstance(planned, tuple)
    review, candidate, _ = planned
    committed, applied = commit(base, review)
    query = VfsQuery(select=source.select)
    live = query_vfs(FileSystem(applied).workspace, query, root=source.root).items
    assert set(live) == expected
    assert applied.files[Path("index.md")] == "\n".join(map(str, live)).encode()
    projected = ProjectedWorkspace(FileSystem(base).workspace, candidate.batch)
    assert query_vfs(projected, query, root=source.root).items == live
    assert publish(applied, committed.prepare_undo(applied).inverse).files == base.files


@pytest.mark.parametrize("filename", [".gitignore", ".GITIGNORE"])
def test_moving_rules_alone_changes_visibility_of_existing_files(filename: str) -> None:
    base = Snapshot(
        {
            Path("old/.gitignore"): b"a.md\n",
            Path("new/a.md"): b"A",
            Path("new/b.md"): b"B",
        }
    )
    source = QuerySource(
        root=VfsPath.parse("new"), select="walk_nodes | documents | .path"
    )
    planned = plan(
        base,
        (
            Step(operation=move_file(Path("old/.gitignore"), Path("new") / filename)),
            Step(
                operation=Insert(
                    content=source,
                    destination=VfsDestination(VfsPath.parse("index.md")),
                )
            ),
        ),
    )
    assert isinstance(planned, tuple)
    review, candidate, _ = planned
    _, applied = commit(base, review)
    expected = ("new/b.md",) if filename == ".gitignore" else ("new/a.md", "new/b.md")
    assert applied.files[Path("index.md")] == "\n".join(expected).encode()
    projected = ProjectedWorkspace(FileSystem(base).workspace, candidate.batch)
    assert (
        query_vfs(projected, VfsQuery(select=source.select), root=source.root).items
        == expected
    )


@pytest.mark.parametrize(
    ("before", "after", "kind"),
    [("guide.md", "guide.txt", "file"), ("notes.txt", "notes.md", "document")],
)
def test_generated_query_uses_the_renamed_file_kind(
    before: str, after: str, kind: str
) -> None:
    base = Snapshot({Path(before): b"Guide\n"})
    source = QuerySource(root=VfsPath.parse(after), select=".kind")
    index = VfsDestination(VfsPath.parse("index.md"))
    steps = (
        Step(operation=move_file(Path(before), Path(after))),
        Step(operation=Insert(content=source, destination=index)),
    )

    planned = plan(base, steps)
    assert isinstance(planned, tuple)
    review, candidate, _ = planned
    projected = ProjectedWorkspace(FileSystem(base).workspace, candidate.batch)
    assert query_vfs(projected, VfsQuery(select=".kind"), root=source.root).items == (
        kind,
    )
    committed, applied = commit(base, review)
    assert applied.files[Path("index.md")] == kind.encode()
    assert publish(applied, committed.prepare_undo(applied).inverse).files == base.files


def test_repeated_selection_reads_current_entries_and_replays_each_step() -> None:
    base = Snapshot({Path("old/a.md"): b"# A\n", Path("old/b.md"): b"# B\n"})
    source = QuerySource(
        root=VfsPath.parse("new"),
        select='walk_nodes | documents | .path + " " + (.size | tostring)',
    )
    first = VfsDestination(VfsPath.parse("first.md"))
    second = VfsDestination(VfsPath.parse("second.md"))
    steps = (
        Step(operation=move_file(Path("old"), Path("new"))),
        Step(operation=Insert(content=source, destination=first)),
        Step(operation=Remove(target=VfsPath.parse("new/b.md"))),
        Step(
            operation=Insert(
                content="# More\n",
                destination=VfsDestination(VfsPath.parse("new/sub/c.md")),
            )
        ),
        Step(operation=Insert(content=source, destination=second)),
    )

    planned = plan(base, steps)
    assert isinstance(planned, tuple)
    review, _, _ = planned
    drift = Snapshot({**base.files, Path("old/b.md"): b"# Longer\n"})
    with raises_conflict(Reason.MODIFIED):
        review.revalidate(drift)
    committed, applied = commit(base, review)
    assert applied.files[Path("first.md")] == b"new/a.md 4\nnew/b.md 4"
    assert applied.files[Path("second.md")] == b"new/a.md 4\nnew/sub/c.md 7"
    assert publish(applied, committed.prepare_undo(applied).inverse).files == base.files
