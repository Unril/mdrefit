"""Single and grouped physical file/directory relocation tests."""

from pathlib import Path, PurePosixPath

import pytest

from mdrefit._compat import freeze
from mdrefit.backend import ApplyStatus, Backend
from mdrefit.domain.draft import VfsDraft
from mdrefit.domain.intents import Insert, Remove
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.domain.workspace import LinkPolicy, VfsEntry
from mdrefit.errors import CommitError, Reason, TransactionCode
from mdrefit.query import VfsQuery
from mdrefit.storage import publication
from mdrefit.storage.batch import (
    BatchSpec,
    DirectoryAction,
    DirectoryChange,
    FileBatch,
    FileChange,
    FsEntry,
    FsMove,
    PhysicalEvidence,
    WriteDependency,
    WriteOrderSpec,
)
from mdrefit.storage.compilation import compile_batch
from mdrefit.storage.filesystem import FileSystem, Snapshot
from mdrefit.storage.workspace import FileIdentity
from tests.assertions import raises_conflict, raises_transaction, snapshot_tree

from .store_helpers import write_text
from .support import CountingReader, commit, move_file, plan, prepare, publish


@pytest.mark.parametrize("staged", [False, True], ids=["live", "edited-first"])
def test_relocation_with_duplicate_link_owners_replays_on_reviewed_input(
    *, staged: bool
) -> None:
    notes = PurePosixPath("notes.md")
    moved = PurePosixPath("docs/notes.md")
    base = Snapshot(
        {
            notes: b"\xef\xbb\xbf# Notes\r\n\r\n"
            + b"## Ref\r\n\r\n[Setup](guide.md#setup)\r\n\r\n" * 2,
            PurePosixPath("guide.md"): b"# Guide\n\n## Setup\n",
        }
    )
    insert = Insert(
        content="## Added\n",
        destination=VfsDestination(VfsPath.parse("notes.md/# Notes")),
    )
    move = move_file(notes, moved)
    review, _ = plan(base, (insert, move) if staged else (move,))
    committed, live = commit(base, review)
    assert live.files[moved].count(b"../guide.md#setup") == 2
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files
    changed = Snapshot({**base.files, notes: base.files[notes] + b"Independent edit\n"})
    with raises_conflict(Reason.AMBIGUOUS):
        review.replay(changed)


def test_s09_grouped_physical_relocations_repair_mutual_and_shared_links() -> None:
    setup = PurePosixPath("docs/setup.md")
    usage = PurePosixPath("docs/usage.md")
    logo = PurePosixPath("docs/assets/logo.png")
    readme = PurePosixPath("README.md")
    base = Snapshot(
        {
            setup: b"# Setup\n\nSee [Usage](usage.md) and ![Logo](assets/logo.png).\n",
            usage: b"# Usage\n\nSee [Setup](setup.md) and ![Logo](assets/logo.png).\n",
            logo: b"\x89PNG",
            readme: b"[Setup](docs/setup.md) and [Usage](docs/usage.md)\n",
        },
        frozenset({PurePosixPath("learning")}),
    )
    moves = (
        move_file(setup, PurePosixPath("learning")),
        move_file(usage, PurePosixPath("learning")),
    )
    tx, tx_cand = plan(base, moves, repair_links=True)
    assert len(tx_cand.batch.relocations) == 2
    committed, live = commit(base, tx)
    assert (
        live.files[PurePosixPath("learning/setup.md")]
        == b"# Setup\n\nSee [Usage](usage.md) and ![Logo](../docs/assets/logo.png).\n"
    )
    assert (
        live.files[PurePosixPath("learning/usage.md")]
        == b"# Usage\n\nSee [Setup](setup.md) and ![Logo](../docs/assets/logo.png).\n"
    )
    assert (
        live.files[readme]
        == b"[Setup](learning/setup.md) and [Usage](learning/usage.md)\n"
    )
    committed.verify_applied(live)
    restored = publish(live, committed.prepare_undo(live).inverse)
    assert restored.files == base.files


def test_s09_grouped_physical_relocations_without_link_repair_are_metadata_only() -> (
    None
):
    base = Snapshot(
        {
            PurePosixPath("docs/a.md"): b"# A\n\n[B](b.md)\n",
            PurePosixPath("docs/b.md"): b"# B\n\n[A](a.md)\n",
            PurePosixPath("index.md"): b"[A](docs/a.md)\n",
        },
        frozenset({PurePosixPath("out")}),
    )
    moves = (
        move_file(PurePosixPath("docs/a.md"), PurePosixPath("out")),
        move_file(PurePosixPath("docs/b.md"), PurePosixPath("out")),
    )
    reader = CountingReader(base)
    tx, tx_cand = plan(reader, moves, repair_links=False)
    assert reader.read == []
    assert not tx_cand.batch.files
    committed, live = commit(base, tx)
    assert (
        live.files[PurePosixPath("out/a.md")] == base.files[PurePosixPath("docs/a.md")]
    )
    assert (
        live.files[PurePosixPath("out/b.md")] == base.files[PurePosixPath("docs/b.md")]
    )
    undo_reader = CountingReader(live)
    assert publish(live, committed.prepare_undo(undo_reader).inverse) == base
    assert undo_reader.read == []


@pytest.mark.parametrize("fresh", [False, True], ids=["rename", "create"])
def test_transient_merge_donor_is_never_published(
    tmp_path: Path, *, fresh: bool
) -> None:
    source = tmp_path / "a.md"
    temporary = tmp_path / "temp.md"
    destination = tmp_path / "final.md"
    destination.write_bytes(b"# Original\n")
    if not fresh:
        source.write_bytes(b"# Appended\n")
    start = (
        Insert(
            content="# Appended\n", destination=VfsDestination(VfsPath.parse("temp.md"))
        )
        if fresh
        else move_file(PurePosixPath("a.md"), PurePosixPath("temp.md"))
    )
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend, start, move_file(PurePosixPath("temp.md"), PurePosixPath("final.md"))
    )
    backend.apply(review.edit_id)
    assert not temporary.exists()
    assert not source.exists()
    assert destination.read_bytes() == b"# Original\n# Appended\n"
    backend.undo(review.edit_id)
    assert not temporary.exists()
    assert destination.read_bytes() == b"# Original\n"
    assert source.exists() != fresh
    if not fresh:
        assert source.read_bytes() == b"# Appended\n"


@pytest.mark.parametrize("suffix", [".md", ""], ids=["file", "directory"])
def test_reusing_a_removed_move_target_preserves_both_origins(
    tmp_path: Path, suffix: str
) -> None:
    first, target, second = (PurePosixPath(name + suffix) for name in "abc")
    child = "" if suffix else "sub/note.md"
    root = tmp_path / "workspace"
    write_text(root / first / child, "first")
    write_text(root / second / child, "second")
    backend = Backend.for_workspace(root)
    before = snapshot_tree(root)
    edit = prepare(
        backend,
        move_file(first, target),
        Remove(target=VfsPath.parse(str(target))),
        move_file(second, target),
    )
    assert (edit.stats.deleted, edit.stats.moved) == (1, 1)
    backend.apply(edit.edit_id)
    assert snapshot_tree(root) == {(target / child).as_posix(): b"second"}
    assert not (root / first).exists()
    assert not (root / second).exists()
    backend.undo(edit.edit_id)
    assert snapshot_tree(root) == before
    assert not (root / target).exists()


@pytest.mark.parametrize("copy_folder", [False, True], ids=["implicit", "explicit"])
def test_removing_a_moved_tree_discards_staged_parents(
    tmp_path: Path, *, copy_folder: bool
) -> None:
    root = tmp_path / "workspace"
    write_text(root / "d/old.md", "old")
    write_text(root / "q/source.md", "source")
    write_text(root / "c/next.md", "next")
    backend = Backend.for_workspace(root)
    addition = Insert(
        content=VfsPath.parse("q") if copy_folder else "new",
        destination=VfsDestination(
            VfsPath.parse("e/extra" if copy_folder else "e/extra/new.md")
        ),
    )
    edit = prepare(
        backend,
        move_file(PurePosixPath("d"), PurePosixPath("e")),
        addition,
        Remove(target=VfsPath.parse("e")),
        move_file(PurePosixPath("c"), PurePosixPath("e")),
    )
    backend.apply(edit.edit_id)
    assert snapshot_tree(root / "e") == {"next.md": b"next"}
    assert not (root / "e/extra").exists()
    assert not (root / "d").exists()
    backend.undo(edit.edit_id)
    assert (root / "d/old.md").read_bytes() == b"old"
    assert (root / "c/next.md").read_bytes() == b"next"
    assert not (root / "d/extra").exists()
    assert not (root / "e").exists()


@pytest.mark.parametrize(
    ("first", "second", "removed"),
    [
        (("d", "e"), ("e/a.md", "top.md"), "e"),
        (("d", "e"), ("out.md", "e/b.md"), "e"),
        (("d/a.md", "top.md"), ("d", "e"), "top.md"),
        (("out.md", "d/b.md"), ("d", "e"), "e"),
    ],
)
def test_removal_cannot_hide_overlapping_moves(
    first: tuple[str, str], second: tuple[str, str], removed: str
) -> None:
    base = Snapshot(
        {
            PurePosixPath("d/a.md"): b"A",
            PurePosixPath("d/keep.md"): b"K",
            PurePosixPath("out.md"): b"B",
        }
    )
    with raises_conflict(Reason.CONSTRAINT):
        plan(
            base,
            (
                move_file(PurePosixPath(first[0]), PurePosixPath(first[1])),
                move_file(PurePosixPath(second[0]), PurePosixPath(second[1])),
                Remove(target=VfsPath.parse(removed)),
            ),
        )


def test_cancelled_move_cannot_replace_the_original_with_another_move(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    write_text(root / "a.md", "first")
    write_text(root / "c.md", "second")
    backend = Backend.for_workspace(root)
    with raises_conflict(Reason.CONSTRAINT, match=r"a\.md"):
        prepare(
            backend,
            move_file(PurePosixPath("a.md"), PurePosixPath("b.md")),
            move_file(PurePosixPath("c.md"), PurePosixPath("a.md")),
            Remove(target=VfsPath.parse("b.md")),
        )
    assert not backend.list_records()
    assert snapshot_tree(root) == {"a.md": b"first", "c.md": b"second"}


@pytest.mark.parametrize("archive", [False, True], ids=["remove", "archive"])
@pytest.mark.parametrize("child", ["", "old.md", "sub/old.md", "sub/new.md"])
def test_rebuild_tree_after_removal_or_archive(
    tmp_path: Path, child: str, *, archive: bool
) -> None:
    root = tmp_path / "workspace"
    (root / "d").mkdir(parents=True)
    if child:
        write_text(root / "d" / child, "old")
    before = snapshot_tree(root)
    backend = Backend.for_workspace(root)
    first = (
        move_file(PurePosixPath("d"), PurePosixPath("e"))
        if archive
        else Remove(target=VfsPath.parse("d"))
    )
    replacement = VfsPath.parse("d/sub/new.md")
    edit = prepare(
        backend, first, Insert(content="new", destination=VfsDestination(replacement))
    )
    query = VfsQuery(select=".content")
    assert backend.query(edit.edit_id, path=replacement, query=query).items == ("new",)
    assert snapshot_tree(root) == before
    backend.apply(edit.edit_id)
    assert snapshot_tree(root / "d") == {"sub/new.md": b"new"}
    assert (root / "e").exists() == archive
    if archive:
        assert snapshot_tree(root / "e") == ({child: b"old"} if child else {})
    assert backend.apply(edit.edit_id).status is ApplyStatus.VERIFIED
    backend.undo(edit.edit_id)
    assert snapshot_tree(root) == before
    assert (root / "d").is_dir()
    assert not (root / "e").exists()
    assert (root / "d/sub").exists() == child.startswith("sub/")


def test_snapshot_tracks_implicit_replacement_of_a_moved_directory() -> None:
    base = Snapshot({PurePosixPath("docs/keep.md"): b"# Keep\n"})
    archive = move_file(PurePosixPath("docs"), PurePosixPath("archive"))
    replace = Insert(
        content="# New\n", destination=VfsDestination(VfsPath.parse("docs/sub/new.md"))
    )
    pending, _ = plan(base, (archive, replace))
    committed, applied = commit(base, pending)
    assert applied.files == {
        PurePosixPath("archive/keep.md"): b"# Keep\n",
        PurePosixPath("docs/sub/new.md"): b"# New\n",
    }
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


def test_archive_and_replace_file_round_trips_on_disk_and_snapshot(
    tmp_path: Path,
) -> None:
    source, archive = PurePosixPath("a.md"), PurePosixPath("b.md")
    original = Snapshot({source: b"old"})
    operations = (
        move_file(source, archive),
        Insert(content="new", destination=VfsDestination(VfsPath.parse("a.md"))),
    )
    root = tmp_path / "workspace"
    write_text(root / source, "old")
    backend = Backend.for_workspace(root)
    edit = prepare(backend, *operations)
    backend.apply(edit.edit_id)
    assert snapshot_tree(root) == {"a.md": b"new", "b.md": b"old"}
    assert backend.apply(edit.edit_id).status is ApplyStatus.VERIFIED
    backend.undo(edit.edit_id)
    assert snapshot_tree(root) == {"a.md": b"old"}

    pending, _ = plan(original, operations)
    committed, applied = commit(original, pending)
    assert applied.files == {source: b"new", archive: b"old"}
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == original


@pytest.mark.parametrize("nested", [False, True])
def test_archive_and_copy_empty_replacement(tmp_path: Path, *, nested: bool) -> None:
    root = tmp_path / "workspace"
    leaf = PurePosixPath("sub") if nested else PurePosixPath()
    (root / "q" / leaf).mkdir(parents=True)
    (root / "d" / leaf).mkdir(parents=True)
    write_text(root / "d/original.md", "old")
    backend = Backend.for_workspace(root)
    edit = prepare(
        backend,
        move_file(PurePosixPath("d"), PurePosixPath("e")),
        Insert(
            content=VfsPath.parse("q"), destination=VfsDestination(VfsPath.parse("d"))
        ),
    )
    page = backend.query(
        edit.edit_id,
        path=VfsPath.parse("d"),
        query=VfsQuery(select="walk_nodes | .path"),
    )
    assert page.items == (("d", "d/sub") if nested else ("d",))
    backend.apply(edit.edit_id)
    assert (root / "d" / leaf).is_dir()
    assert snapshot_tree(root) == {"e/original.md": b"old"}
    assert backend.apply(edit.edit_id).status is ApplyStatus.VERIFIED
    backend.undo(edit.edit_id)
    assert snapshot_tree(root) == {"d/original.md": b"old"}
    assert (root / "d" / leaf).is_dir()
    assert not (root / "e").exists()


@pytest.mark.parametrize("undo", [False, True])
@pytest.mark.parametrize(
    ("source", "archive", "replacement"),
    [
        ("d/old.md", "e/old.md", "d/sub/new.md"),
        ("a.md", "b.md", "a.md"),
        ("a.md", "b.md", "A.md"),
        ("readme.md", None, "README.md"),
    ],
)
def test_replacement_rollback_restores_exact_spelling_and_allows_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    archive: str | None,
    replacement: str,
    *,
    undo: bool,
) -> None:
    root = tmp_path / "workspace"
    write_text(root / source, "old")
    backend = Backend.for_workspace(root)
    edit = prepare(
        backend,
        move_file(
            PurePosixPath(PurePosixPath(source).parts[0]),
            PurePosixPath(PurePosixPath(archive).parts[0]),
        )
        if archive is not None
        else Remove(target=VfsPath.parse(source)),
        Insert(content="new", destination=VfsDestination(VfsPath.parse(replacement))),
    )
    if undo:
        backend.apply(edit.edit_id)
    before = snapshot_tree(root)

    def fail_assembly(_publisher: publication.BatchPublisher) -> None:
        raise OSError("assembly failed")

    with monkeypatch.context() as patch:
        patch.setattr(publication.BatchPublisher, "_assemble_revisions", fail_assembly)
        with pytest.raises(CommitError, match="verified rollback"):
            (backend.undo if undo else backend.apply)(edit.edit_id)
    assert snapshot_tree(root) == before
    assert (root / "d/sub").exists() == (undo and replacement == "d/sub/new.md")
    assert not backend.list_records()[0].busy
    backend = Backend.for_workspace(root)
    if undo:
        backend.undo(edit.edit_id)
        assert snapshot_tree(root) == {source: b"old"}
    else:
        backend.apply(edit.edit_id)
        expected = {replacement: b"new"}
        if archive is not None:
            expected[archive] = b"old"
        assert snapshot_tree(root) == expected


@pytest.mark.parametrize(
    ("source", "archive", "original", "replacement", "extra"),
    [
        (
            "a.md",
            "archive/a.md",
            {"a.md": "[See](b.md)\n", "b.md": "[See](a.md)\n"},
            "a.md",
            (),
        ),
        ("d", "e", {"d/old.md": "old"}, "d/new.md", ("e/new.md",)),
    ],
    ids=["repaired-links", "restored-member"],
)
def test_retry_undo_after_recreating_an_archive_member(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    archive: str,
    original: dict[str, str],
    replacement: str,
    extra: tuple[str, ...],
) -> None:
    root = tmp_path / "workspace"
    for path, content in original.items():
        write_text(root / path, content)
    before = snapshot_tree(root)
    backend = Backend.for_workspace(root)
    edit = prepare(
        backend,
        move_file(PurePosixPath(source), PurePosixPath(archive)),
        *(
            Insert(content="new", destination=VfsDestination(VfsPath.parse(path)))
            for path in (*extra, replacement)
        ),
    )
    backend.apply(edit.edit_id)
    applied = snapshot_tree(root)

    def fail_assembly(_publisher: publication.BatchPublisher) -> None:
        raise OSError("assembly failed")

    with monkeypatch.context() as patch:
        patch.setattr(publication.BatchPublisher, "_assemble_revisions", fail_assembly)
        with pytest.raises(CommitError, match="verified rollback"):
            backend.undo(edit.edit_id)
    assert snapshot_tree(root) == applied
    reopened = Backend.for_workspace(root)
    assert reopened.apply(edit.edit_id).status is ApplyStatus.VERIFIED
    reopened.undo(edit.edit_id)
    assert snapshot_tree(root) == before


@pytest.mark.parametrize("foreign", ["d/sub/new.md", "d/other.md", "e/other.md"])
def test_archive_replacement_undo_preserves_foreign_content(
    tmp_path: Path, foreign: str
) -> None:
    root = tmp_path / "workspace"
    write_text(root / "d/old.md", "old")
    backend = Backend.for_workspace(root)
    edit = prepare(
        backend,
        move_file(PurePosixPath("d"), PurePosixPath("e")),
        Insert(
            content="new", destination=VfsDestination(VfsPath.parse("d/sub/new.md"))
        ),
    )
    backend.apply(edit.edit_id)
    write_text(root / foreign, "foreign")
    before = snapshot_tree(root)
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED):
        backend.undo(edit.edit_id)
    assert snapshot_tree(root) == before


def test_move_then_remove_publishes_only_a_deletion(tmp_path: Path) -> None:
    original = tmp_path / "a.md"
    original.write_bytes(b"# Original\n")
    backend = Backend.for_workspace(tmp_path)
    edit = prepare(
        backend,
        move_file(PurePosixPath("a.md"), PurePosixPath("temp.md")),
        Remove(target=VfsPath.parse("temp.md")),
    )
    assert edit.stats.deleted == 1
    assert edit.stats.moved == 0
    backend.apply(edit.edit_id)
    assert not original.exists()
    assert not (tmp_path / "temp.md").exists()
    backend.undo(edit.edit_id)
    assert original.read_bytes() == b"# Original\n"


@pytest.mark.parametrize("repair_links", [True, False])
def test_moving_a_member_of_a_relocated_folder_cannot_silently_copy_it(
    repair_links: bool,
) -> None:
    base = Snapshot(
        {PurePosixPath("docs/a.md"): b"a", PurePosixPath("docs/b.md"): b"b"}
    )
    moves = (
        move_file(PurePosixPath("docs"), PurePosixPath("archive")),
        move_file(PurePosixPath("archive/a.md"), PurePosixPath("top.md")),
    )
    with raises_conflict(Reason.CONSTRAINT):
        plan(base, moves, repair_links=repair_links)


def test_directory_move_inventories_once_per_draft_and_detects_new_ignored_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = VfsPath.parse("docs")
    base = Snapshot(
        {PurePosixPath("docs/a.md"): b"A", PurePosixPath(".gitignore"): b"*.bin\n"}
    )
    walks: list[VfsPath] = []
    original = VfsDraft.physical_entries

    def counted(
        draft: VfsDraft,
        root: VfsPath,
        *,
        include_ignored: bool = True,
        links: LinkPolicy = "reject",
    ) -> tuple[VfsEntry, ...]:
        if include_ignored:
            walks.append(root)
        return original(draft, root, include_ignored=include_ignored, links=links)

    monkeypatch.setattr(VfsDraft, "physical_entries", counted)
    tx, _ = plan(
        base,
        (move_file(PurePosixPath("docs"), PurePosixPath("archive")),),
        repair_links=False,
    )
    assert walks == [source]
    tx.revalidate(base)
    assert walks == [source, source]
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(Snapshot(dict(base.files) | {PurePosixPath("docs/new.bin"): b""}))


def test_ordered_renames_only_publish_final_destination() -> None:
    a, b, c = map(PurePosixPath, ("a.md", "b.md", "c.md"))
    base = Snapshot({a: b"# First\n"})
    first, second = move_file(a, b), move_file(b, c)
    tx, candidate = plan(base, (first, second))
    (move,) = candidate.batch.relocations
    assert (move.source, move.destination) == (a, c)
    committed, live = commit(base, tx)
    assert live.files == {c: b"# First\n"}
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files
    with raises_conflict(Reason.MISSING):
        plan(base, (second, first))


def test_ordered_rename_and_merge_restore_both_donors() -> None:
    a, b, c = map(PurePosixPath, ("a.md", "b.md", "c.md"))
    base = Snapshot({a: b"# First\n", b: b"# Second\n"})
    tx, _ = plan(base, (move_file(a, c), move_file(b, c)))
    committed, live = commit(base, tx)
    assert live.files == {c: b"# First\n# Second\n"}
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files


@pytest.mark.parametrize("reverse", [False, True], ids=["exact-first", "alias-first"])
def test_s09_grouped_relocation_rejects_case_folded_aliases_in_both_orders(
    reverse: bool,
) -> None:
    base = Snapshot({PurePosixPath("docs/Guide.md"): b"# Guide\n"})
    moves = (
        move_file(PurePosixPath("docs/Guide.md"), PurePosixPath("out/a.md")),
        move_file(PurePosixPath("docs/guide.md"), PurePosixPath("out/b.md")),
    )
    with raises_conflict(Reason.MISSING):
        plan(base, moves[::-1] if reverse else moves)


def test_s09_relocation_preserves_distinct_paths_sharing_one_inode() -> None:
    shared_id = FileIdentity(1, 42)
    base = Snapshot(
        {PurePosixPath("a.md"): b"# A\n", PurePosixPath("b.md"): b"# A\n"},
        identities={PurePosixPath("a.md"): shared_id, PurePosixPath("b.md"): shared_id},
    )
    # Distinct paths sharing one inode (hard links) are allowed.
    tx, _ = plan(
        base,
        (
            move_file(PurePosixPath("a.md"), PurePosixPath("out/a.md")),
            move_file(PurePosixPath("b.md"), PurePosixPath("out/b.md")),
        ),
    )
    committed, live = commit(base, tx)
    assert set(live.files) == {PurePosixPath("out/a.md"), PurePosixPath("out/b.md")}
    for path in live.files:
        assert live.identities[path] == shared_id
    restored = publish(live, committed.prepare_undo(live).inverse)
    assert restored.files == base.files
    for path in base.files:
        assert restored.identities[path] == shared_id


def test_s09_ordered_case_only_renames_round_trip() -> None:
    case_base = Snapshot(
        {PurePosixPath("Readme.md"): b"# R\n", PurePosixPath("Guide.md"): b"# G\n"}
    )
    case_tx, _ = plan(
        case_base,
        (
            move_file(PurePosixPath("Readme.md"), PurePosixPath("readme.md")),
            move_file(PurePosixPath("Guide.md"), PurePosixPath("guide.md")),
        ),
    )
    case_committed, case_live = commit(case_base, case_tx)
    assert {p.as_posix() for p in case_live.files} == {"readme.md", "guide.md"}
    assert {
        p.as_posix()
        for p in publish(
            case_live, case_committed.prepare_undo(case_live).inverse
        ).files
    } == {"Readme.md", "Guide.md"}


def test_created_directories_projected_on_relocation_undo() -> None:
    dir_id = FileIdentity(1, 77)
    rel_base = Snapshot(
        {PurePosixPath("a.md"): b"# A\n"},
        identities={PurePosixPath("a.md"): FileIdentity(1, 5)},
    )
    rel_tx, _ = plan(
        rel_base, (move_file(PurePosixPath("a.md"), PurePosixPath("new_dir/a.md")),)
    )
    rel_cand = rel_tx.revalidate(rel_base)
    rel_applied = Snapshot(
        {PurePosixPath("new_dir/a.md"): b"# A\n"},
        frozenset({PurePosixPath("new_dir")}),
        identities={
            PurePosixPath("new_dir/a.md"): FileIdentity(1, 5),
            PurePosixPath("new_dir"): dir_id,
        },
    )
    rel_committed = rel_cand.commit(
        PhysicalEvidence(
            revisions={
                PurePosixPath("a.md"): None,
                PurePosixPath("new_dir/a.md"): FsEntry(
                    PurePosixPath("new_dir/a.md"), FileIdentity(1, 5), False
                ),
            },
            created={PurePosixPath("new_dir"): dir_id},
            relocations=rel_cand.candidate.batch.relocations,
        ),
    )
    rel_inv = rel_committed.prepare_undo(FileSystem(rel_applied)).inverse
    assert rel_inv.batch.cleanup == {PurePosixPath("new_dir"): dir_id}
    # Adding a link to new_dir/ warns on relocation undo rather than blocking it.
    rel_linked = Snapshot(
        dict(rel_applied.files) | {PurePosixPath("index.md"): b"[Dir](new_dir/)\n"},
        rel_applied.directories,
        identities=rel_applied.identities,
    )
    rel_linked_inv = rel_committed.prepare_undo(FileSystem(rel_linked)).inverse
    assert any("Unresolved reference" in w for w in rel_linked_inv.effects.warnings)


def test_s09_ancestor_descendant_case_alias_uses_directory_identity() -> None:
    dir_id = FileIdentity(1, 10)
    distinct_dir_id = FileIdentity(1, 99)
    file_id = FileIdentity(1, 20)

    class _PosixVolumeReader(FileSystem):
        def __init__(self, *, same_dir: bool) -> None:
            super().__init__(
                Snapshot(
                    {
                        PurePosixPath("docs/Dir/b.md"): b"# B\n",
                        PurePosixPath("docs/dir/a.md"): b"# A\n",
                    },
                    identities={
                        PurePosixPath("docs/Dir/b.md"): FileIdentity(1, 21),
                        PurePosixPath("docs/dir/a.md"): file_id,
                    },
                )
            )
            self._same_dir = same_dir

        def resolve_physical(self, path: PurePosixPath) -> FsEntry | None:
            if path.parts == ("docs", "Dir"):
                return FsEntry(path, dir_id, True)
            if path.parts == ("docs", "dir"):
                return FsEntry(
                    path, dir_id if self._same_dir else distinct_dir_id, True
                )
            if path.parts == ("docs", "dir", "a.md"):
                return FsEntry(path, file_id, False)
            return super().resolve_physical(path)

    moves = (
        move_file(PurePosixPath("docs/Dir"), PurePosixPath("out1")),
        move_file(PurePosixPath("docs/dir/a.md"), PurePosixPath("out2/a.md")),
    )
    # Case-insensitive POSIX volume (same dir inode): rejected as ancestor/descendant alias.
    with raises_conflict(Reason.CONSTRAINT):
        plan(_PosixVolumeReader(same_dir=True), moves)
    # Case-sensitive POSIX volume (distinct dir inodes): allowed.
    plan(_PosixVolumeReader(same_dir=False), moves)


def test_move_directory_into_itself_is_rejected() -> None:
    base = Snapshot({PurePosixPath("docs/a/file.md"): b"# A\n"})
    with raises_conflict(Reason.CONSTRAINT):
        plan(base, (move_file(PurePosixPath("docs/a"), PurePosixPath("docs/a/sub")),))


def test_relocate_directory_with_opaque_asset_and_empty_directory() -> None:
    source = PurePosixPath("docs/tutorials")
    destination = PurePosixPath("learning")
    base = Snapshot(
        {source / "guide.md": b"# Guide\n", source / "image.png": b"\x00\xff"},
        frozenset({source, source / "empty"}),
    )
    tx, _ = plan(base, (move_file(source, destination),), repair_links=True)
    newer = Snapshot(
        dict(base.files) | {source / "guide.md": b"# Guide\n\nIndependent body.\n"},
        base.directories,
    )
    committed, live = commit(newer, tx)
    assert live.files == {
        destination / "guide.md": b"# Guide\n\nIndependent body.\n",
        destination / "image.png": b"\x00\xff",
    }
    assert live.directories == frozenset({destination, destination / "empty"})
    committed.verify_applied(live)
    with raises_conflict(Reason.MODIFIED):
        committed.verify_applied(Snapshot(live.files, frozenset({destination})))
    assert publish(live, committed.prepare_undo(live).inverse) == newer
    with raises_conflict(Reason.OCCUPIED):
        committed.prepare_undo(
            Snapshot(
                dict(live.files) | {source / "new.md": b"occupied"}, live.directories
            )
        )


@pytest.mark.parametrize(
    ("name", "files", "directories"),
    [
        (
            "guide.md",
            {PurePosixPath("guide.md"): b"# Guide\n"},
            frozenset[PurePosixPath](),
        ),
        ("docs", dict[PurePosixPath, bytes](), frozenset({PurePosixPath("docs")})),
        (
            "docs",
            {PurePosixPath("docs/guide.md"): b"# Guide\n"},
            frozenset[PurePosixPath](),
        ),
    ],
    ids=["file", "empty-directory", "implicit-directory"],
)
def test_exact_physical_self_move_requires_existing_source(
    name: str, files: dict[PurePosixPath, bytes], directories: frozenset[PurePosixPath]
) -> None:
    path = PurePosixPath(name)
    base = Snapshot(files, directories)
    missing = Snapshot({})
    operation = move_file(path, path)
    from mdrefit import engine
    from mdrefit.domain.intents import Step

    if name == "guide.md":
        assert engine.plan(base, (Step(operation=operation),)) == engine.NoopResult(
            warnings=(f"{name} (noop)",)
        )
    else:
        with raises_conflict(Reason.CONSTRAINT):
            plan(base, (operation,))
    with raises_conflict(Reason.MISSING):
        plan(missing, (operation,))


def test_round_trip_move_repairs_backlinks_before_noop() -> None:
    from mdrefit import engine
    from mdrefit.domain.intents import Step

    old, new, index = (
        PurePosixPath("guide.md"),
        PurePosixPath("moved.md"),
        PurePosixPath("index.md"),
    )
    base = Snapshot({old: b"# Guide\n", index: b"[Guide](guide.md)\n"})
    moves = (move_file(old, new), move_file(new, old))
    assert engine.plan(
        base, tuple(Step(operation=move) for move in moves)
    ) == engine.NoopResult(warnings=())


@pytest.mark.parametrize(
    ("destination", "repair_links", "original", "expected"),
    [
        ("readme.md", True, b"[Docs](Readme.md)\n", b"[Docs](readme.md)\n"),
        (
            "readme.md",
            True,
            b"[Docs](Readme.md#docs)\n[Other](readme.md)\n",
            b"[Docs](readme.md#docs)\n[Other](readme.md)\n",
        ),
        ("readme.md", False, b"[Docs](Readme.md)\n", b"[Docs](Readme.md)\n"),
        ("notes.md", False, b"[Docs](Readme.md)\n", b"[Docs](Readme.md)\n"),
    ],
    ids=[
        "case-only",
        "fragment-and-correct-link",
        "case-only-no-reads",
        "rename-no-reads",
    ],
)
def test_single_rename_preserves_spelling_and_reads_only_for_link_repair(
    destination: str, repair_links: bool, original: bytes, expected: bytes
) -> None:
    old, new = PurePosixPath("Readme.md"), PurePosixPath(destination)
    base = Snapshot({old: b"# Docs\n", PurePosixPath("index.md"): original})
    reader = CountingReader(base)
    tx, _ = plan(reader, (move_file(old, new),), repair_links=repair_links)
    if not repair_links:
        assert reader.read == []
    committed, live = commit(base, tx)
    assert {path.as_posix() for path in live.files} == {destination, "index.md"}
    assert live.files[PurePosixPath("index.md")] == expected
    restored = publish(live, committed.prepare_undo(live).inverse)
    assert {path.as_posix() for path in restored.files} == {"Readme.md", "index.md"}
    assert restored.files == base.files


def test_same_depth_sibling_directory_move_rebases_redundant_parent_prefixes() -> None:
    """Moving to a same-depth sibling dir rebases redundant ../../docs/ links and preserves unchanged relatives."""
    base = Snapshot(
        {
            PurePosixPath("guides/tutorials/index.md"): (
                b"# Tutorials\n\n"
                b"[Guide](../../docs/guide.md) "
                b"[Organize](./organize.md) "
                b"[Review](../../notes/review.txt)\n"
            ),
            PurePosixPath("guides/tutorials/organize.md"): b"# Organize\n",
            PurePosixPath("docs/guide.md"): b"# Guide\n",
            PurePosixPath("notes/review.txt"): b"review",
        }
    )
    tx, _ = plan(
        base,
        (
            move_file(
                PurePosixPath("guides/tutorials"), PurePosixPath("docs/tutorials")
            ),
        ),
        repair_links=True,
    )
    committed, live = commit(base, tx)
    assert live.files[PurePosixPath("docs/tutorials/index.md")] == (
        b"# Tutorials\n\n"
        b"[Guide](../guide.md) "
        b"[Organize](./organize.md) "
        b"[Review](../../notes/review.txt)\n"
    )
    restored = publish(live, committed.prepare_undo(live).inverse)
    assert restored.files == base.files


def test_posix_case_colliding_external_creation_refuses_relocation() -> None:
    """R09: revalidate rejects when a distinct entry exists at the target casing."""

    class _CollidingFs(FileSystem):
        def occupied_path(self, path: PurePosixPath) -> FsEntry | None:
            if path.parts == ("README.md",):
                return FsEntry(path, FileIdentity(1, 99), False)
            return super().occupied_path(path)

    base = Snapshot({PurePosixPath("readme.md"): b"# A\n"})
    tx, _ = plan(
        base, (move_file(PurePosixPath("readme.md"), PurePosixPath("README.md")),)
    )
    with raises_conflict(Reason.OCCUPIED):
        tx.revalidate(_CollidingFs(base))


def test_directory_replacement_precedes_receiver_and_then_donor() -> None:
    """Receiver-before-donor ordering holds across directory removal barriers."""
    batch = FileBatch(
        files=(
            FileChange(path=PurePosixPath("other.md"), before=b"old", after=b"trimmed"),
            FileChange(path=PurePosixPath("DOCS/new.md"), before=None, after=b"new"),
            FileChange(path=PurePosixPath("docs/old.md"), before=b"old", after=None),
        ),
        relocations=(),
        dependencies=(
            WriteDependency(
                donor=PurePosixPath("other.md"),
                receiver=PurePosixPath("DOCS/new.md"),
            ),
        ),
        guards={},
        directories=(
            DirectoryChange(path=PurePosixPath("docs"), action=DirectoryAction.REMOVE),
        ),
        path_key=FileSystem(Snapshot({}, case_insensitive=True)).path_key,
    )
    donor, receiver, old = batch.files
    assert batch.order == (old, *batch.directories, receiver, donor)


def test_redirected_removal_preserves_write_dependency_edge() -> None:
    """Deleting a moved file redirects both removal and donor WriteDependency edge."""
    from mdrefit.domain.changes import Relocation

    base = Snapshot(
        {
            PurePosixPath("donor.md"): b"# Donor\n",
            PurePosixPath("recv.md"): b"# Recv\n",
        }
    )
    spec = BatchSpec(
        writes=freeze({VfsPath.parse("recv.md"): "# Recv\n\n# Donor\n"}),
        format_sources=freeze({}),
        removals=freeze({VfsPath.parse("moved.md"): None}),
        restores=freeze({}),
        relocations=(
            Relocation(
                source=VfsPath.parse("donor.md"),
                destination=VfsPath.parse("moved.md"),
            ),
        ),
        write_dependencies=(
            WriteOrderSpec(
                donor=VfsPath.parse("moved.md"),
                receiver=VfsPath.parse("recv.md"),
            ),
        ),
    )
    batch = compile_batch(FileSystem(base), spec)
    assert (
        WriteDependency(
            donor=PurePosixPath("donor.md"), receiver=PurePosixPath("recv.md")
        )
        in batch.dependencies
    )


def test_reusing_move_source_cannot_bypass_a_donor_cycle() -> None:
    """The receiver needs A vacated, but moving A to B needs the donor gone first."""
    donor = PurePosixPath("b/old.md")
    receiver = PurePosixPath("a/new.md")
    with raises_conflict(Reason.CONSTRAINT, match="Circular"):
        FileBatch(
            files=(
                FileChange(path=donor, before=b"old", after=None),
                FileChange(path=receiver, before=None, after=b"new"),
            ),
            directories=(
                DirectoryChange(path=donor.parent, action=DirectoryAction.REMOVE),
            ),
            relocations=(
                FsMove(
                    source=PurePosixPath("A"),
                    destination=PurePosixPath("B"),
                    members=(),
                ),
            ),
            dependencies=(WriteDependency(donor=donor, receiver=receiver),),
            path_key=FileSystem(Snapshot({}, case_insensitive=True)).path_key,
        )


def test_probe_case_folding_false_when_ascii_case_pair_coexists(
    tmp_path: Path,
) -> None:
    """Coexisting `readme.md` and `README.md` prove the directory is case-sensitive."""
    (tmp_path / "readme.md").write_bytes(b"a")
    if (tmp_path / "README.md").exists():
        pytest.skip("Temporary directory aliases ASCII case variants")
    (tmp_path / "README.md").write_bytes(b"b")
    assert {path.name for path in tmp_path.iterdir()} == {"readme.md", "README.md"}
    assert FileSystem(tmp_path).folds_case_at(PurePosixPath()) is False


def test_compile_batch_rejects_circular_directory_removal_and_write_dependency() -> (
    None
):
    """Deleting donor inside removed dir while creating receiver under its case alias fails only when folding."""
    spec = BatchSpec(
        writes=freeze({VfsPath.parse("DOCS/receiver.md"): "# Donor\n"}),
        format_sources=freeze({}),
        removals=freeze({VfsPath.parse("docs/donor.md"): None}),
        restores=freeze({}),
        removed_directories=(VfsPath.parse("docs"),),
        write_dependencies=(
            WriteOrderSpec(
                donor=VfsPath.parse("docs/donor.md"),
                receiver=VfsPath.parse("DOCS/receiver.md"),
            ),
        ),
    )
    folding_fs = FileSystem(
        Snapshot(
            {PurePosixPath("docs/donor.md"): b"# Donor\n"},
            directories=frozenset({PurePosixPath("docs")}),
            case_insensitive=True,
        )
    )
    with raises_conflict(Reason.CONSTRAINT, match="Circular file write"):
        compile_batch(folding_fs, spec, prior=None)

    exact_fs = FileSystem(
        Snapshot(
            {PurePosixPath("docs/donor.md"): b"# Donor\n"},
            directories=frozenset({PurePosixPath("docs")}),
            case_insensitive=False,
        )
    )
    batch = compile_batch(exact_fs, spec, prior=None)
    assert [
        action.path for action in batch.order if not isinstance(action, FsMove)
    ] == [
        PurePosixPath("DOCS/receiver.md"),
        PurePosixPath("docs/donor.md"),
        PurePosixPath("docs"),
    ]


def test_relocate_child_merge_sibling_and_remove_parent_apply_and_undo(
    tmp_path: Path,
) -> None:
    """Removing a parent whose child moved out and whose sibling merged into dst succeeds cleanly."""
    ws = tmp_path / "ws"
    write_text(ws / "parent/sub/x.md", "# X\n")
    write_text(ws / "parent/other.md", "# Other\n\nBody.\n")
    before = snapshot_tree(ws)
    backend = Backend.for_workspace(ws)
    edit = prepare(
        backend,
        move_file(PurePosixPath("parent/sub"), PurePosixPath("dst")),
        move_file(PurePosixPath("parent/other.md"), PurePosixPath("dst/x.md")),
        Remove(target=VfsPath.parse("parent")),
    )
    backend.apply(edit.edit_id)
    assert not (ws / "parent").exists()
    assert (ws / "dst/x.md").read_text(encoding="utf-8") == "# X\n# Other\n\nBody.\n"
    backend.undo(edit.edit_id)
    assert snapshot_tree(ws) == before


def test_compile_batch_does_not_promote_same_case_cleanup_directory() -> None:
    """Same-case creation under an owned cleanup directory is not treated as a case alias."""
    dir_id = FileIdentity(1, 55)
    fs = FileSystem(
        Snapshot(
            {PurePosixPath("docs/other.md"): b"# Keep\n"},
            directories=frozenset({PurePosixPath("docs")}),
            identities={PurePosixPath("docs"): dir_id},
            case_insensitive=True,
        )
    )
    prior = PhysicalEvidence(
        files=(),
        relocations=(),
        created=freeze({PurePosixPath("docs"): dir_id}),
    )
    spec = BatchSpec(
        writes=freeze({VfsPath.parse("docs/new.md"): "# New\n"}),
        format_sources=freeze({}),
        removals=freeze({}),
        restores=freeze({}),
        cleanup_dirs=(VfsPath.parse("docs"),),
    )
    batch = compile_batch(fs, spec, prior=prior)
    assert batch.directories == ()
    assert batch.cleanup == {PurePosixPath("docs"): dir_id}


def test_moved_receiver_precedes_transitive_donors_and_parent_removal() -> None:
    """A differently spelled parent on a sensitive volume does not force a cycle."""
    from mdrefit.domain.changes import Relocation

    two_hop_snap = Snapshot(
        {
            PurePosixPath("src/x.md"): b"# X\n",
            PurePosixPath("mid.md"): b"# Mid\n",
            PurePosixPath("DST/old.md"): b"# Old\n",
        },
        directories=frozenset(
            {PurePosixPath("src"), PurePosixPath("dst"), PurePosixPath("DST")}
        ),
        case_insensitive=False,
    )
    two_hop_spec = BatchSpec(
        writes=freeze(
            {
                VfsPath.parse("dst/sub/x.md"): "# X\n\n# Mid\n",
                VfsPath.parse("mid.md"): "# Mid\n\n# Old\n",
            }
        ),
        format_sources=freeze({}),
        removals=freeze({VfsPath.parse("DST/old.md"): None}),
        restores=freeze({}),
        relocations=(
            Relocation(
                source=VfsPath.parse("src"), destination=VfsPath.parse("dst/sub")
            ),
        ),
        removed_directories=(VfsPath.parse("DST"),),
        write_dependencies=(
            WriteOrderSpec(
                donor=VfsPath.parse("mid.md"), receiver=VfsPath.parse("dst/sub/x.md")
            ),
            WriteOrderSpec(
                donor=VfsPath.parse("DST/old.md"), receiver=VfsPath.parse("mid.md")
            ),
        ),
    )
    batch = compile_batch(FileSystem(two_hop_snap), two_hop_spec)
    assert batch.order[0] == batch.relocations[0]
    assert [
        action.path for action in batch.order if not isinstance(action, FsMove)
    ] == [
        PurePosixPath("dst/sub/x.md"),
        PurePosixPath("mid.md"),
        PurePosixPath("DST/old.md"),
        PurePosixPath("DST"),
    ]


def test_redirected_removal_redirects_receiver_write_dependency() -> None:
    """Redirecting an intermediate moved receiver preserves the donor -> origin edge."""
    from mdrefit.domain.changes import Relocation

    base = Snapshot(
        {
            PurePosixPath("0_donor.md"): b"# D\n\n## Sec\n\nBody.\n",
            PurePosixPath("a.md"): b"# A\n",
            PurePosixPath("z_final.md"): b"# Z\n",
        }
    )
    spec = BatchSpec(
        writes=freeze(
            {
                VfsPath.parse("0_donor.md"): "# D\n",
                VfsPath.parse("z_final.md"): "# Z\n\n## Sec\n\nBody.\n",
            }
        ),
        format_sources=freeze({}),
        removals=freeze({VfsPath.parse("b.md"): None}),
        restores=freeze({}),
        relocations=(
            Relocation(source=VfsPath.parse("a.md"), destination=VfsPath.parse("b.md")),
        ),
        write_dependencies=(
            WriteOrderSpec(
                donor=VfsPath.parse("0_donor.md"), receiver=VfsPath.parse("b.md")
            ),
            WriteOrderSpec(
                donor=VfsPath.parse("a.md"), receiver=VfsPath.parse("z_final.md")
            ),
        ),
    )
    batch = compile_batch(FileSystem(base), spec)
    assert (
        WriteDependency(
            donor=PurePosixPath("0_donor.md"), receiver=PurePosixPath("a.md")
        )
        in batch.dependencies
    )
