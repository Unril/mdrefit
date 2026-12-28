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
from mdrefit.errors import Reason
from mdrefit.query import VfsQuery, query_vfs
from mdrefit.storage.filesystem import FileSystem, Snapshot, Workspace
from mdrefit.storage.projection import ProjectedWorkspace
from tests.assertions import raises_conflict

from .support import commit, move_file, publish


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
        root=VfsPath.parse("new"), select='select(.kind == "document") | .path'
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
    live = query_vfs(FileSystem(applied).workspace, query, roots=(source.root,)).items
    assert set(live) == expected
    assert applied.files[Path("index.md")] == "\n".join(map(str, live)).encode()
    projected = ProjectedWorkspace(FileSystem(base).workspace, candidate.batch)
    assert query_vfs(projected, query, roots=(source.root,)).items == live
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
        root=VfsPath.parse("new"), select='select(.kind == "document") | .path'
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
        query_vfs(projected, VfsQuery(select=source.select), roots=(source.root,)).items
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
    assert query_vfs(
        projected, VfsQuery(select=".kind"), roots=(source.root,)
    ).items == (kind,)
    committed, applied = commit(base, review)
    assert applied.files[Path("index.md")] == kind.encode()
    assert publish(applied, committed.prepare_undo(applied).inverse).files == base.files


def test_repeated_selection_reads_current_entries_and_replays_each_step() -> None:
    base = Snapshot({Path("old/a.md"): b"# A\n", Path("old/b.md"): b"# B\n"})
    source = QuerySource(
        root=VfsPath.parse("new"),
        select='select(.kind == "document") | .path + " " + (.size | tostring)',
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
