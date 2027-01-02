"""Generate Markdown from ordered draft inputs and replay the reviewed text."""

from pathlib import Path, PurePosixPath
from unittest.mock import patch

import pytest

from mdrefit.backend import Backend
from mdrefit.domain.intents import (
    Insert,
    QuerySource,
    Remove,
    Step,
    Update,
    UpdateScope,
)
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.engine import plan
from mdrefit.errors import InputErrorCode, Reason, StorageError, StorageErrorCode
from mdrefit.query import QueryRoot, VfsQuery, query_vfs
from mdrefit.storage.batch import FsEntry
from mdrefit.storage.filesystem import FileSystem, Snapshot, Workspace
from mdrefit.storage.projection import ProjectedWorkspace
from tests.assertions import raises_conflict, raises_input, raises_storage

from .support import commit, move_file, prepare, prepare_undo, publish


def test_skipped_children_abort_reads_backlinks_and_generated_indexes() -> None:
    base = Snapshot(
        {PurePosixPath("a.md"): b"# A", PurePosixPath("b.md"): b"[A](a.md)"}
    )
    selection = "traverse_fs | documents | .path"
    insert = Insert(
        content=QuerySource(root=VfsPath(), select=selection),
        destination=VfsDestination.parse("index.md"),
    )
    fs = FileSystem(base)
    read = FileSystem.read_entry

    def denied(self: FileSystem, path: PurePosixPath) -> FsEntry | None:
        if path == PurePosixPath("b.md"):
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
    base = Snapshot({PurePosixPath("bad.md"): b"\xff"})
    insert = Insert(
        content=QuerySource(root=VfsPath(), select=expression),
        destination=VfsDestination.parse("index.md"),
    )
    with raises_input(InputErrorCode.INVALID_QUERY, match=message):
        plan(base, (Step(operation=insert),))


def test_generated_index_includes_explicitly_requested_ignored_entries() -> None:
    base = Snapshot(
        {
            PurePosixPath(".gitignore"): b"old.md\nother.md\n",
            PurePosixPath("old.md"): b"old",
            PurePosixPath("other.md"): b"other",
        }
    )
    source = QuerySource(root=VfsPath(), select="traverse_fs | documents | .path")
    steps = (
        Step(
            operation=Insert(
                content=source, destination=VfsDestination.parse("index.md")
            ),
            include_ignored_glob="old.md",
        ),
        Step(
            operation=Insert(
                content=source, destination=VfsDestination.parse("next.md")
            ),
            include_ignored_glob="other.md",
        ),
    )
    planned = plan(base, steps)
    assert isinstance(planned, tuple)
    _, applied = commit(base, planned[0])
    assert applied.files[PurePosixPath("index.md")] == b"old.md"
    assert applied.files[PurePosixPath("next.md")] == b"index.md\nother.md"


def test_generated_tree_uses_canonical_section_segments_on_replay() -> None:
    guide = PurePosixPath("guide.md")
    base = Snapshot({guide: b"# Top\n### FAQ [x]/y\n### FAQ [x]/y\n"})
    insert = Insert(
        content=QuerySource(root=VfsPath.parse("guide.md/# Top"), select="tree(1)"),
        destination=VfsDestination.parse("index.md"),
    )
    planned = plan(base, (Step(operation=insert),))
    assert isinstance(planned, tuple)
    _, applied = commit(base, planned[0])
    assert applied.files[PurePosixPath("index.md")].decode() == (
        "# Top\n"
        r"├── ### FAQ \[x\]\/y[1]"
        "\n"
        r"└── ### FAQ \[x\]\/y[2]"
    )


def test_generated_index_needs_only_paths_even_on_replay() -> None:
    base = Snapshot({PurePosixPath("docs/legacy.md"): b"\xff"})
    index = Insert(
        content=QuerySource(
            root=VfsPath.parse("docs"),
            select="traverse_fs | documents | md_link",
        ),
        destination=VfsDestination.parse("index.md"),
    )
    planned = plan(base, (Step(operation=index, repair_links=False),))
    assert isinstance(planned, tuple)
    _, applied = commit(base, planned[0])
    assert applied.files[PurePosixPath("index.md")] == b"[legacy.md](docs/legacy.md)"


def test_reused_filter_binds_the_receiving_document_for_each_step_and_replay() -> None:
    guide = PurePosixPath("docs/guide.md")
    base = Snapshot({guide: b"# Guide\n## Index\nOld\n## Start\n"})
    source = QuerySource(
        root=VfsPath.parse("docs/guide.md"),
        select='traverse | sections | select(.title == "Start") | md_link, md_link_from("/")',
    )
    steps = (
        Step(
            operation=Insert(
                content=source,
                destination=VfsDestination.parse("out/index.md"),
            )
        ),
        Step(
            operation=Update(
                target=VfsPath.parse("docs/guide.md/# Guide/## Index"),
                scope=UpdateScope.BODY,
                old=None,
                new=source,
            )
        ),
    )
    planned = plan(base, steps)
    assert isinstance(planned, tuple)
    committed, applied = commit(base, planned[0])
    assert applied.files[PurePosixPath("out/index.md")] == (
        b"[Start](../docs/guide.md#start)\n[Start](/docs/guide.md#start)"
    )
    assert applied.files[guide] == (
        b"# Guide\n## Index\n[Start](#start)\n[Start](/docs/guide.md#start)\n## Start\n"
    )
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_generated_toc_from_an_absolute_input_uses_the_receiving_page(
    tmp_path: Path,
) -> None:
    guide = tmp_path / "docs" / "guide.md"
    guide.parent.mkdir()
    guide.write_bytes(b"# Start\n")
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        Update(
            target=VfsPath.parse("docs/guide.md"),
            scope=UpdateScope.ALL,
            old="Start",
            new="Install",
        ),
        Insert(
            content=QuerySource(
                root=VfsPath.parse_read(guide.as_posix()), select="toc"
            ),
            destination=VfsDestination.parse("lists/index.md"),
        ),
    )
    root = QueryRoot.parse(f"{review.edit_id}/{guide.parent.as_posix()}")
    assert root.ref == review.edit_id
    projected = backend.query(
        review.edit_id,
        path=root.path,
        query=VfsQuery(select="traverse | sections | [.document, .title]"),
    )
    assert projected.items == ([guide.as_posix(), "Install"],)
    assert guide.read_bytes() == b"# Start\n"
    backend.apply(review.edit_id)
    assert (
        tmp_path / "lists/index.md"
    ).read_bytes() == b"- [Install](../docs/guide.md#install)"


def test_repaired_link_needs_encoding_for_size_but_not_discovery() -> None:
    base = Snapshot(
        {
            PurePosixPath("a.md"): b"# Guide\n",
            PurePosixPath("ref.md"): b"[Guide](a.md)\r\n",
        }
    )
    moves = (
        Step(operation=move_file(PurePosixPath("a.md"), PurePosixPath("temp.md"))),
        Step(operation=move_file(PurePosixPath("temp.md"), PurePosixPath("guide.md"))),
    )
    with patch.object(
        Workspace, "encode_text", side_effect=AssertionError("unexpected encoding")
    ):
        assert isinstance(plan(base, moves), tuple)

    report = Insert(
        content=QuerySource(
            root=VfsPath.parse("ref.md"),
            select=r'"\(.n_bytes) \(.newline) \(.final_newline)"',
        ),
        destination=VfsDestination.parse("size.md"),
    )
    planned = plan(base, (*moves, Step(operation=report)))
    assert isinstance(planned, tuple)
    _, applied = commit(base, planned[0])
    expected = b"[Guide](guide.md)\r\n"
    assert applied.files[PurePosixPath("ref.md")] == expected
    assert (
        applied.files[PurePosixPath("size.md")] == f"{len(expected)} crlf true".encode()
    )


@pytest.mark.parametrize(
    ("rules", "expected"),
    [
        pytest.param(
            {PurePosixPath(".gitignore"): b"old/a.md\nnew/private.md\nnew/secret/\n"},
            {"new/a.md", "new/Z.md"},
            id="destination",
        ),
        pytest.param(
            {PurePosixPath("old/.gitignore"): b"a.md\n"},
            {"new/Z.md", "new/private.md", "new/secret/x.md"},
            id="moved-rules",
        ),
        pytest.param(
            {
                PurePosixPath(".gitignore"): b"new/\n",
                PurePosixPath("old/.gitignore"): b"secret/\n",
            },
            {"new/a.md", "new/Z.md", "new/private.md"},
            id="explicit-ignored-root",
        ),
    ],
)
def test_generated_index_observes_destination_ignores_and_live_order(
    rules: dict[PurePosixPath, bytes], expected: set[str]
) -> None:
    base = Snapshot(
        {
            **rules,
            PurePosixPath("old/a.md"): b"A",
            PurePosixPath("old/Z.md"): b"Z",
            PurePosixPath("old/private.md"): b"private",
            PurePosixPath("old/secret/x.md"): b"secret",
        }
    )
    source = QuerySource(
        root=VfsPath.parse("new"), select="traverse_fs | documents | .path"
    )
    planned = plan(
        base,
        (
            Step(operation=move_file(PurePosixPath("old"), PurePosixPath("new"))),
            Step(
                operation=Insert(
                    content=source,
                    destination=VfsDestination.parse("index.md"),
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
    assert (
        applied.files[PurePosixPath("index.md")] == "\n".join(map(str, live)).encode()
    )
    projected = ProjectedWorkspace(FileSystem(base).workspace, candidate.batch)
    assert query_vfs(projected, query, root=source.root).items == live
    assert (
        publish(applied, prepare_undo(committed, applied).inverse).files == base.files
    )


@pytest.mark.parametrize("filename", [".gitignore", ".GITIGNORE"])
def test_moving_rules_alone_changes_visibility_of_existing_files(filename: str) -> None:
    base = Snapshot(
        {
            PurePosixPath("old/.gitignore"): b"a.md\n",
            PurePosixPath("new/a.md"): b"A",
            PurePosixPath("new/b.md"): b"B",
        }
    )
    source = QuerySource(
        root=VfsPath.parse("new"), select="traverse_fs | documents | .path"
    )
    planned = plan(
        base,
        (
            Step(
                operation=move_file(
                    PurePosixPath("old/.gitignore"), PurePosixPath("new") / filename
                )
            ),
            Step(
                operation=Insert(
                    content=source,
                    destination=VfsDestination.parse("index.md"),
                )
            ),
        ),
    )
    assert isinstance(planned, tuple)
    review, candidate, _ = planned
    _, applied = commit(base, review)
    expected = ("new/b.md",) if filename == ".gitignore" else ("new/a.md", "new/b.md")
    assert applied.files[PurePosixPath("index.md")] == "\n".join(expected).encode()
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
    base = Snapshot({PurePosixPath(before): b"Guide\n"})
    source = QuerySource(root=VfsPath.parse(after), select=".kind")
    index = VfsDestination.parse("index.md")
    steps = (
        Step(operation=move_file(PurePosixPath(before), PurePosixPath(after))),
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
    assert applied.files[PurePosixPath("index.md")] == kind.encode()
    assert (
        publish(applied, prepare_undo(committed, applied).inverse).files == base.files
    )


def test_repeated_selection_reads_current_entries_and_replays_each_step() -> None:
    base = Snapshot(
        {PurePosixPath("old/a.md"): b"# A\n", PurePosixPath("old/b.md"): b"# B\n"}
    )
    source = QuerySource(
        root=VfsPath.parse("new"),
        select='traverse_fs | documents | .path + " " + (.n_bytes | tostring)',
    )
    first = VfsDestination.parse("first.md")
    second = VfsDestination.parse("second.md")
    steps = (
        Step(operation=move_file(PurePosixPath("old"), PurePosixPath("new"))),
        Step(operation=Insert(content=source, destination=first)),
        Step(operation=Remove(target=VfsPath.parse("new/b.md"))),
        Step(
            operation=Insert(
                content="# More\n",
                destination=VfsDestination.parse("new/sub/c.md"),
            )
        ),
        Step(operation=Insert(content=source, destination=second)),
    )

    planned = plan(base, steps)
    assert isinstance(planned, tuple)
    review, _, _ = planned
    drift = Snapshot({**base.files, PurePosixPath("old/b.md"): b"# Longer\n"})
    with raises_conflict(Reason.MODIFIED):
        review.revalidate(drift)
    committed, applied = commit(base, review)
    assert applied.files[PurePosixPath("first.md")] == b"new/a.md 4\nnew/b.md 4"
    assert applied.files[PurePosixPath("second.md")] == b"new/a.md 4\nnew/sub/c.md 7"
    assert (
        publish(applied, prepare_undo(committed, applied).inverse).files == base.files
    )


@pytest.mark.parametrize(
    "op_kind", ["insert", "copy_select", "update"], ids=["insert", "copy", "update"]
)
def test_generated_empty_stream_fails_consistently_while_explicit_empty_string_succeeds(
    op_kind: str,
) -> None:
    """Empty generated selector streams raise INVALID_QUERY for insert, copy -s, and update; explicit '' succeeds."""
    from mdrefit.operations import (
        ContentQuery,
        CopyOp,
        InsertOp,
        UpdateOp,
        expand_steps,
    )

    base = Snapshot({PurePosixPath("guide.md"): b"# Guide\nKeep\n"})

    def make_steps(expr: str) -> tuple[Step, ...]:
        if op_kind == "insert":
            return expand_steps(
                [
                    InsertOp(
                        op="insert",
                        destination="out.md",
                        content=ContentQuery(root="guide.md", select=expr),
                    )
                ]
            )
        if op_kind == "copy_select":
            return expand_steps(
                [
                    CopyOp(
                        op="copy",
                        paths=("guide.md",),
                        destination="out.md",
                        select=expr,
                    )
                ]
            )
        return expand_steps(
            [
                UpdateOp(
                    op="update",
                    paths=("guide.md/# Guide",),
                    scope=UpdateScope.BODY,
                    new=ContentQuery(root="guide.md", select=expr),
                )
            ]
        )

    with raises_input(InputErrorCode.INVALID_QUERY, match="no results"):
        plan(base, make_steps("empty"))

    with raises_input(InputErrorCode.INVALID_QUERY):
        plan(base, make_steps("123"))

    planned_empty = plan(base, make_steps('""'))
    assert isinstance(planned_empty, tuple)
    _, applied_empty = commit(base, planned_empty[0])
    if op_kind == "update":
        assert applied_empty.files[PurePosixPath("guide.md")] == b"# Guide\n"
    else:
        assert applied_empty.files[PurePosixPath("out.md")] == b""

    planned_single = plan(base, make_steps('"Solo"'))
    assert isinstance(planned_single, tuple)
    _, applied_single = commit(base, planned_single[0])
    if op_kind == "update":
        assert applied_single.files[PurePosixPath("guide.md")] == b"# Guide\nSolo"
    else:
        assert applied_single.files[PurePosixPath("out.md")] == b"Solo"

    planned_multi = plan(base, make_steps('"One", "Two"'))
    assert isinstance(planned_multi, tuple)
    _, applied_multi = commit(base, planned_multi[0])
    if op_kind == "update":
        assert applied_multi.files[PurePosixPath("guide.md")] == b"# Guide\nOne\nTwo"
    else:
        assert applied_multi.files[PurePosixPath("out.md")] == b"One\nTwo"
