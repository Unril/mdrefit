"""Ordered review, replay and reversal on a shared draft."""

from pathlib import Path, PurePosixPath

import pytest

from mdrefit import engine
from mdrefit.backend import Backend, PreparedEdit
from mdrefit.domain.intents import (
    Insert,
    Move,
    QuerySource,
    Remove,
    Step,
    Update,
    UpdateScope,
)
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.engine import NoopResult, PendingTransaction
from mdrefit.errors import Reason, TransactionCode
from mdrefit.persistence.store import SqliteTransactionStore
from mdrefit.query import VfsQuery
from mdrefit.storage.filesystem import FileSystem, Snapshot
from tests.assertions import raises_conflict, raises_transaction, snapshot_tree

from .pub_helpers import create_symlink_or_skip
from .support import (
    commit,
    move_file,
    plan,
    prepare,
    prepare_undo,
    publish,
    section_update,
)


@pytest.mark.parametrize(
    ("snapshot", "operations"),
    [
        pytest.param(
            Snapshot({}, directories=frozenset({PurePosixPath("d.md")})),
            (
                Remove(target=VfsPath.parse("d.md")),
                Insert(content="# new\n", destination=VfsDestination.parse("d.md")),
            ),
            id="remove-empty-dir-then-insert-file",
        ),
        pytest.param(
            Snapshot(
                {},
                directories=frozenset({PurePosixPath("D.md")}),
                case_insensitive=True,
            ),
            (
                Remove(target=VfsPath.parse("D.md")),
                Insert(content="# new\n", destination=VfsDestination.parse("d.md")),
            ),
            id="remove-alias-dir-then-insert-file",
        ),
        pytest.param(
            Snapshot(
                {PurePosixPath("a.md"): b"# a\n"},
                directories=frozenset({PurePosixPath("d.md")}),
            ),
            (
                Remove(target=VfsPath.parse("d.md")),
                Insert(
                    content=VfsPath.parse("a.md"),
                    destination=VfsDestination.parse("d.md"),
                ),
            ),
            id="remove-dir-then-copy-file",
        ),
        pytest.param(
            Snapshot({PurePosixPath("d"): b"raw"}),
            (
                Remove(target=VfsPath.parse("d")),
                Insert(content="# a\n", destination=VfsDestination.parse("d/a.md")),
            ),
            id="remove-file-then-insert-nested-file",
        ),
        pytest.param(
            Snapshot({PurePosixPath("d"): b"raw", PurePosixPath("a.md"): b"# a\n"}),
            (
                Remove(target=VfsPath.parse("d")),
                Move(
                    source=VfsPath.parse("a.md"),
                    destination=VfsDestination.parse("d/x.md"),
                ),
            ),
            id="remove-file-then-move-under-dir",
        ),
        pytest.param(
            Snapshot(
                {PurePosixPath("d"): b"raw", PurePosixPath("src/x.md"): b"# x\n"},
                directories=frozenset({PurePosixPath("src")}),
            ),
            (
                Remove(target=VfsPath.parse("d")),
                Insert(
                    content=VfsPath.parse("src"),
                    destination=VfsDestination.parse("d"),
                ),
            ),
            id="remove-file-then-copy-nonempty-dir",
        ),
        pytest.param(
            Snapshot(
                {PurePosixPath("d"): b"raw"},
                directories=frozenset({PurePosixPath("src")}),
            ),
            (
                Remove(target=VfsPath.parse("d")),
                Insert(
                    content=VfsPath.parse("src"),
                    destination=VfsDestination.parse("d"),
                ),
            ),
            id="remove-file-then-copy-empty-dir",
        ),
    ],
)
def test_replacing_entry_kind_in_one_edit_is_rejected(
    snapshot: Snapshot, operations: tuple[Remove | Insert | Move, ...]
) -> None:
    """Removing a dir and creating a file (or vice versa) at the same path requires separate edits."""
    with raises_conflict(Reason.CONSTRAINT, match="separate edits"):
        plan(snapshot, operations)


def test_removing_transient_opposite_kind_replacement_preserves_original_removal() -> (
    None
):
    """Remove(file d) + Copy(dir -> d) + Remove(d) yields a file deletion, not rmdir."""
    snap = Snapshot(
        {PurePosixPath("d"): b"raw"},
        directories=frozenset({PurePosixPath("src")}),
    )
    _, cand = plan(
        snap,
        (
            Remove(target=VfsPath.parse("d")),
            Insert(content=VfsPath.parse("src"), destination=VfsDestination.parse("d")),
            Remove(target=VfsPath.parse("d")),
        ),
    )
    assert [f.path for f in cand.batch.files] == [PurePosixPath("d")]
    assert cand.batch.files[0].after is None
    assert cand.batch.directories == ()

    dir_snap = Snapshot({}, directories=frozenset({PurePosixPath("d.md")}))
    _, dir_cand = plan(
        dir_snap,
        (
            Remove(target=VfsPath.parse("d.md")),
            Insert(content="# tmp\n", destination=VfsDestination.parse("d.md")),
            Remove(target=VfsPath.parse("d.md")),
        ),
    )
    assert dir_cand.batch.files == ()
    assert [d.path for d in dir_cand.batch.directories] == [PurePosixPath("d.md")]


def test_cancelled_move_over_removed_entry_restores_original_removal() -> None:
    """Remove(d) + Move(src -> d) + Remove(d) deletes both d and src instead of dropping d."""
    file_snap = Snapshot(
        {PurePosixPath("d"): b"raw", PurePosixPath("src/x.md"): b"# X\n"},
        directories=frozenset({PurePosixPath("src")}),
    )
    _, cand = plan(
        file_snap,
        (
            Remove(target=VfsPath.parse("d")),
            Move(source=VfsPath.parse("src"), destination=VfsDestination.parse("d")),
            Remove(target=VfsPath.parse("d")),
        ),
    )
    assert {f.path: f.after for f in cand.batch.files} == {
        PurePosixPath("d"): None,
        PurePosixPath("src/x.md"): None,
    }
    assert [d.path for d in cand.batch.directories] == [PurePosixPath("src")]
    assert cand.batch.relocations == ()

    dir_snap = Snapshot(
        {PurePosixPath("a.md"): b"# A\n"},
        directories=frozenset({PurePosixPath("d")}),
    )
    _, dir_cand = plan(
        dir_snap,
        (
            Remove(target=VfsPath.parse("d")),
            Move(source=VfsPath.parse("a.md"), destination=VfsDestination.parse("d")),
            Remove(target=VfsPath.parse("d")),
        ),
    )
    assert {f.path: f.after for f in dir_cand.batch.files} == {
        PurePosixPath("a.md"): None
    }
    assert [d.path for d in dir_cand.batch.directories] == [PurePosixPath("d")]
    assert dir_cand.batch.relocations == ()


def test_moving_transient_opposite_kind_entry_away_preserves_original_removal() -> None:
    """Moving a staged replacement away leaves the original removal pinned at its source path."""
    file_snap = Snapshot(
        {PurePosixPath("d"): b"raw", PurePosixPath("src/x.md"): b"# X\n"},
        directories=frozenset({PurePosixPath("src")}),
    )
    _, cand = plan(
        file_snap,
        (
            Remove(target=VfsPath.parse("d")),
            Insert(content=VfsPath.parse("src"), destination=VfsDestination.parse("d")),
            Move(source=VfsPath.parse("d"), destination=VfsDestination.parse("e")),
        ),
    )
    assert {f.path: f.after for f in cand.batch.files} == {
        PurePosixPath("d"): None,
        PurePosixPath("e/x.md"): b"# X\n",
    }
    assert [d.path for d in cand.batch.directories] == [PurePosixPath("e")]
    assert cand.batch.relocations == ()

    dir_snap = Snapshot({}, directories=frozenset({PurePosixPath("d.md")}))
    _, dir_cand = plan(
        dir_snap,
        (
            Remove(target=VfsPath.parse("d.md")),
            Insert(content="# E\n", destination=VfsDestination.parse("d.md")),
            Move(
                source=VfsPath.parse("d.md"), destination=VfsDestination.parse("e.md")
            ),
        ),
    )
    assert {f.path: f.after for f in dir_cand.batch.files} == {
        PurePosixPath("e.md"): b"# E\n"
    }
    assert [d.path for d in dir_cand.batch.directories] == [PurePosixPath("d.md")]
    assert dir_cand.batch.relocations == ()


def test_transient_case_aliased_dir_over_removed_file_does_not_block_file_copy() -> (
    None
):
    """Removing a transiently created dir at d over removed file D leaves no phantom dir removal."""
    snap = Snapshot(
        {PurePosixPath("D"): b"raw", PurePosixPath("src2.md"): b"# S2\n"},
        directories=frozenset({PurePosixPath("src")}),
        case_insensitive=True,
    )
    _, cand = plan(
        snap,
        (
            Remove(target=VfsPath.parse("D")),
            Insert(content=VfsPath.parse("src"), destination=VfsDestination.parse("d")),
            Remove(target=VfsPath.parse("d")),
            Insert(
                content=VfsPath.parse("src2.md"), destination=VfsDestination.parse("d")
            ),
        ),
    )
    assert {f.path: f.after for f in cand.batch.files} == {
        PurePosixPath("D"): None,
        PurePosixPath("d"): b"# S2\n",
    }
    assert cand.batch.directories == ()


def test_transient_file_creation_removal_allows_directory_copy() -> None:
    """Transiently creating and removing a file does not leave a phantom file removal."""
    base_snap = Snapshot(
        {PurePosixPath("src/x.md"): b"# X\n"},
        directories=frozenset({PurePosixPath("src")}),
    )
    _, cand = plan(
        base_snap,
        (
            Insert(content="# tmp\n", destination=VfsDestination.parse("new.md")),
            Remove(target=VfsPath.parse("new.md")),
            Insert(
                content=VfsPath.parse("src"), destination=VfsDestination.parse("new.md")
            ),
        ),
    )
    assert {f.path: f.after for f in cand.batch.files} == {
        PurePosixPath("new.md/x.md"): b"# X\n"
    }
    assert [d.path for d in cand.batch.directories] == [PurePosixPath("new.md")]

    folded_snap = Snapshot(
        {PurePosixPath("src/x.md"): b"# X\n"},
        directories=frozenset({PurePosixPath("D.md"), PurePosixPath("src")}),
        case_insensitive=True,
    )
    _, folded_cand = plan(
        folded_snap,
        (
            Remove(target=VfsPath.parse("D.md")),
            Insert(content="# tmp\n", destination=VfsDestination.parse("d.md")),
            Remove(target=VfsPath.parse("d.md")),
            Insert(
                content=VfsPath.parse("src"), destination=VfsDestination.parse("d.md")
            ),
        ),
    )
    assert {f.path: f.after for f in folded_cand.batch.files} == {
        PurePosixPath("d.md/x.md"): b"# X\n"
    }
    assert {d.path: d.action.value for d in folded_cand.batch.directories} == {
        PurePosixPath("D.md"): "remove",
        PurePosixPath("d.md"): "create",
    }


@pytest.mark.parametrize(
    ("source", "destination", "include", "expected"),
    [
        ("hidden", "visible", None, b"[link](../guide.md#setup)\n"),
        ("visible", "hidden", None, b"[link](../guide.md#install)\n"),
        ("visible", "hidden", "hidden/r.md", b"[link](../guide.md#setup)\n"),
    ],
)
def test_heading_repair_uses_visibility_after_directory_move(
    tmp_path: Path, source: str, destination: str, include: str | None, expected: bytes
) -> None:
    original = b"[link](../guide.md#install)\n"
    folder = tmp_path / source
    folder.mkdir()
    (tmp_path / ".gitignore").write_bytes(b"hidden/\n")
    (tmp_path / "guide.md").write_bytes(b"# Install\n")
    (folder / ".gitignore").write_bytes(b"private.md\n")
    (folder / "private.md").write_bytes(original)
    (folder / "r.md").write_bytes(original)
    backend = Backend.for_workspace(tmp_path)
    rename = Update(
        target=VfsPath.parse("guide.md/# Install"),
        scope=UpdateScope.HEADING,
        old="Install",
        new="Setup",
    )

    review = backend.prepare(
        (
            Step(
                operation=move_file(PurePosixPath(source), PurePosixPath(destination))
            ),
            Step(operation=rename, include_ignored_glob=include),
        )
    )
    assert isinstance(review, PreparedEdit)
    audit = backend.query(
        review.edit_id, path=VfsPath(), query=VfsQuery(select=".audit.broken[]")
    )
    assert not audit.items
    backend.apply(review.edit_id)
    assert (tmp_path / destination / "r.md").read_bytes() == expected
    assert (tmp_path / destination / "private.md").read_bytes() == original
    assert (tmp_path / "guide.md").read_bytes() == b"# Setup\n"

    backend.undo(review.edit_id)
    assert (folder / "r.md").read_bytes() == original
    assert (folder / "private.md").read_bytes() == original
    assert (tmp_path / "guide.md").read_bytes() == b"# Install\n"


@pytest.mark.parametrize("consume", [False, True], ids=["copy", "move"])
def test_folder_merge_honors_nested_ignore_after_moving_up_a_level(
    tmp_path: Path, *, consume: bool
) -> None:
    docs = tmp_path / "old/docs"
    docs.mkdir(parents=True)
    (tmp_path / ".gitignore").write_bytes(b"hidden/\n")
    (docs / ".gitignore").write_bytes(b"private.md\n")
    (docs / "private.md").write_bytes(b"Private.\n")
    (tmp_path / "guide.md").write_bytes(b"# Guide\n")
    public = b"Public [Guide](../../guide.md).\n"
    (docs / "public.md").write_bytes(public)
    manual = tmp_path / "manual.md"
    manual.write_bytes(b"# Manual\n")
    backend = Backend.for_workspace(tmp_path)
    merge = move_file(PurePosixPath("hidden"), PurePosixPath("manual.md"))
    review = prepare(
        backend,
        move_file(PurePosixPath("old/docs"), PurePosixPath("hidden")),
        merge
        if consume
        else Insert(content=merge.source, destination=merge.destination),
    )
    backend.apply(review.edit_id)
    assert manual.read_bytes() == b"# Manual\n\nPublic [Guide](guide.md).\n"
    assert (tmp_path / "hidden/private.md").read_bytes() == b"Private.\n"
    assert (tmp_path / "hidden/public.md").exists() is not consume
    backend.undo(review.edit_id)
    assert manual.read_bytes() == b"# Manual\n"
    assert (docs / "public.md").read_bytes() == public
    assert (docs / "private.md").read_bytes() == b"Private.\n"


def test_generated_listing_omits_transient_rename_parent(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.md").write_bytes(b"Hello.\n")
    backend = Backend.for_workspace(tmp_path)
    intermediate = PurePosixPath("docs/temp/a.md")
    review = prepare(
        backend,
        move_file(PurePosixPath("docs/a.md"), intermediate),
        move_file(intermediate, PurePosixPath("docs/b.md")),
        Insert(
            content=QuerySource(
                root=VfsPath.parse("docs"), select="traverse_fs | .path"
            ),
            destination=VfsDestination.parse("listing.md"),
        ),
    )
    backend.apply(review.edit_id)
    assert (tmp_path / "listing.md").read_bytes() == b"docs\ndocs/b.md"
    assert not (docs / "temp").exists()
    backend.undo(review.edit_id)
    assert (docs / "a.md").read_bytes() == b"Hello.\n"


@pytest.mark.parametrize("remove_first", [True, False], ids=["before", "after"])
def test_delete_member_and_move_directory_publish_and_undo(
    tmp_path: Path, *, remove_first: bool
) -> None:
    docs, archive = tmp_path / "docs", tmp_path / "archive"
    docs.mkdir()
    (docs / "old").mkdir()
    (docs / "old" / "a.md").write_bytes(b"# Removed\n")
    (docs / "keep.md").write_bytes(b"# Kept\n")
    backend = Backend.for_workspace(tmp_path)
    rename = move_file(PurePosixPath("docs"), PurePosixPath("archive"))
    remove = Remove(target=VfsPath.parse("docs/old" if remove_first else "archive/old"))
    ops = (remove, rename) if remove_first else (rename, remove)
    review = prepare(backend, *ops)
    backend.apply(review.edit_id)
    assert not docs.exists()
    assert {p.name for p in archive.iterdir()} == {"keep.md"}
    backend.apply(review.edit_id)
    backend.undo(review.edit_id)
    assert (docs / "old" / "a.md").read_bytes() == b"# Removed\n"
    assert (docs / "keep.md").read_bytes() == b"# Kept\n"
    assert not archive.exists()


@pytest.mark.parametrize("drift", [False, True], ids=["clean", "independent-member"])
def test_new_parent_inside_moved_tree_belongs_to_the_published_inventory(
    tmp_path: Path, *, drift: bool
) -> None:
    docs, archive = tmp_path / "docs", tmp_path / "archive"
    docs.mkdir()
    (docs / "keep.md").write_bytes(b"# Kept\n")
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        move_file(PurePosixPath("docs"), PurePosixPath("archive")),
        Insert(
            content="# Created\n",
            destination=VfsDestination.parse("archive/new/a.md"),
        ),
    )
    backend.apply(review.edit_id)
    backend.apply(review.edit_id)
    created = archive / "new" / "a.md"
    assert created.read_bytes() == b"# Created\n"
    if drift:
        other = created.with_name("independent.md")
        other.write_bytes(b"# External\n")
        with raises_transaction(TransactionCode.UNDO_FILE_CHANGED):
            backend.undo(review.edit_id)
        assert other.read_bytes() == b"# External\n"
        assert created.read_bytes() == b"# Created\n"
        assert not docs.exists()
    else:
        backend.undo(review.edit_id)
        assert not archive.exists()
        assert {p.name for p in docs.iterdir()} == {"keep.md"}
        assert (docs / "keep.md").read_bytes() == b"# Kept\n"


def test_collapsed_rename_reopens_with_only_effective_steps(tmp_path: Path) -> None:
    original, interim, final = (
        PurePosixPath(name) for name in ("a.md", "b.md", "c.md")
    )
    (tmp_path / original).write_bytes(b"# Guide\n")
    first = move_file(original, interim)
    last = move_file(interim, final)
    review = prepare(
        Backend.for_workspace(tmp_path),
        first,
        Remove(target=VfsPath.parse("gone.md")),
        last,
    )
    assert review.warnings == ("gone.md (noop)",)
    _, restored = SqliteTransactionStore(tmp_path).require(review.edit_id)
    assert isinstance(restored, PendingTransaction)
    assert tuple(item.step.operation for item in restored.steps) == (first, last)
    applied = Backend.for_workspace(tmp_path).apply(review.edit_id)
    assert applied.stats.moved == 1
    assert set(tmp_path.glob("*.md")) == {tmp_path / final}
    Backend.for_workspace(tmp_path).undo(review.edit_id)
    assert set(tmp_path.glob("*.md")) == {tmp_path / original}
    Backend.for_workspace(tmp_path).apply(review.edit_id)
    assert set(tmp_path.glob("*.md")) == {tmp_path / final}
    assert (tmp_path / final).read_bytes() == b"# Guide\n"


def test_updated_text_is_visible_to_the_next_step_and_undo() -> None:
    path = PurePosixPath("guide.md")
    base = Snapshot({path: b"## Installation\n\nUse Python.\n"})
    first = Step(operation=section_update("Python", "Rust"))
    second = Step(operation=section_update("Rust", "Go"))
    missing = Step(operation=Remove(target=VfsPath.parse("gone.md")))
    result = engine.plan(base, (first, missing, second))
    assert isinstance(result, tuple)
    review, preview, warnings = result
    assert tuple(item.step for item in review.steps) == (first, second)
    assert warnings == ("gone.md (noop)",)
    assert preview.effects.replacements == 2
    assert len(preview.batch.files) == 1
    committed, applied = commit(base, review)
    assert applied.files == {path: b"## Installation\n\nUse Go.\n"}
    committed.verify_applied(applied)
    assert (
        publish(applied, prepare_undo(committed, applied).inverse).files == base.files
    )


def test_prose_update_protects_code_after_reinserting_identical_section() -> None:
    path = PurePosixPath("guide.md")
    target = VfsPath.parse("guide.md")
    base = Snapshot({path: b"# Topic\n\nBefore and `needle`\n"})
    review, _ = plan(
        base,
        (
            Update(target=target, scope=UpdateScope.PROSE, old="Before", new="needle"),
            Remove(target=VfsPath.parse("guide.md/# Topic")),
            Insert(
                content="# Topic\n\nneedle and `needle`\n",
                destination=VfsDestination(target),
            ),
            Update(target=target, scope=UpdateScope.PROSE, old="needle", new="Final"),
        ),
    )
    committed, applied = commit(base, review)
    assert applied.files == {path: b"# Topic\n\nFinal and `needle`\n"}
    committed.verify_applied(applied)
    assert (
        publish(applied, prepare_undo(committed, applied).inverse).files == base.files
    )


def test_edited_text_copy_renamed_to_markdown_keeps_its_format(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    source, copy, target = (
        PurePosixPath("a.txt"),
        PurePosixPath("b.txt"),
        PurePosixPath("guide.md"),
    )
    original = b"\xef\xbb\xbf## Installation\r\n\r\nUse Python.\r\n"
    (root / source).write_bytes(original)
    backend = Backend.for_workspace(root)
    review = prepare(
        backend,
        Insert(
            content=VfsPath.parse("a.txt"),
            destination=VfsDestination.parse("b.txt"),
        ),
        move_file(copy, target),
        section_update("Python", "Rust"),
    )
    backend.apply(review.edit_id)
    assert (root / target).read_bytes() == original.replace(b"Python", b"Rust")
    assert not (root / copy).exists()
    backend.undo(review.edit_id)
    assert list(root.iterdir()) == [root / source]
    assert (root / source).read_bytes() == original


def test_merge_after_reverting_a_donor_uses_its_original_content() -> None:
    donor, receiver = PurePosixPath("guide.md"), PurePosixPath("manual.md")
    original = b"## Installation\n\nUse Python.\n"
    base = Snapshot({donor: original, receiver: b"# Manual\n"})
    review, _ = plan(
        base,
        (
            section_update("Python", "Rust"),
            section_update("Rust", "Python"),
            move_file(donor, receiver),
        ),
    )
    committed, applied = commit(base, review)
    assert applied.files == {receiver: b"# Manual\n" + original}
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


@pytest.mark.parametrize("heading_break", [b"\n", b"\r\n"])
def test_identical_replacement_still_requires_a_match_and_cancellation_is_noop(
    heading_break: bytes,
) -> None:
    base = Snapshot(
        {
            PurePosixPath("guide.md"): b"## Installation"
            + heading_break
            + b"\nUse Python.\n"
        }
    )
    identical = Step(operation=section_update("Python", "Python"))
    assert engine.plan(base, (identical,)) == NoopResult(
        warnings=("guide.md/## Installation (noop)",)
    )
    absent = Step(operation=section_update("Go", "Go"))
    with raises_conflict(Reason.MISSING):
        engine.plan(base, (identical, absent))
    assert engine.plan(
        base,
        (
            Step(operation=section_update("Python", "Rust")),
            Step(operation=section_update("Rust", "Python")),
        ),
    ) == NoopResult(warnings=())


@pytest.mark.parametrize("replace_file", [False, True])
def test_removing_an_edited_mixed_file_restores_original_bytes(
    tmp_path: Path, *, replace_file: bool
) -> None:
    guide = tmp_path / "guide.md"
    original = b"## Installation\r\n\nUse Python.\n"
    guide.write_bytes(original)
    backend = Backend.for_workspace(tmp_path)
    replacement = Insert(
        content="# New\n", destination=VfsDestination.parse("guide.md")
    )
    review = prepare(
        backend,
        section_update("Python", "Rust"),
        Remove(target=VfsPath.parse("guide.md")),
        *((replacement,) if replace_file else ()),
    )
    assert not review.warnings
    backend.apply(review.edit_id)
    assert guide.exists() == replace_file
    reopened = Backend.for_workspace(tmp_path)
    reopened.undo(review.edit_id)
    assert guide.read_bytes() == original
    reopened.apply(review.edit_id)
    if replace_file:
        assert guide.read_bytes() == b"# New\n"
    else:
        assert not guide.exists()


def test_replay_requires_approval_for_each_mixed_link_repair(tmp_path: Path) -> None:
    source = tmp_path / "guide.md"
    ref = tmp_path / "ref.md"
    source.write_bytes(b"# Guide\n")
    ref.write_bytes(b"See\n[Guide](guide.md)\n")
    move = move_file(PurePosixPath("guide.md"), PurePosixPath("new.md"))
    pending = prepare(Backend.for_workspace(tmp_path), move)

    mixed = b"See\r\n[Guide](guide.md)\n"
    ref.write_bytes(mixed)
    backend = Backend.for_workspace(tmp_path)
    with raises_transaction(TransactionCode.FILE_CHANGED, match="ref.md"):
        backend.apply(pending.edit_id)
    assert ref.read_bytes() == mixed
    assert source.exists()
    assert not (tmp_path / "new.md").exists()

    review = prepare(backend, move)
    assert len(review.warnings) == 1
    assert "ref.md has mixed line endings" in review.warnings[0]
    reopened = Backend.for_workspace(tmp_path)
    assert reopened.query(review.edit_id, query=VfsQuery()).warnings == review.warnings
    reopened.apply(review.edit_id)
    assert ref.read_bytes() == b"See\n[Guide](new.md)\n"
    reopened.apply(review.edit_id)
    reopened.undo(review.edit_id)
    assert ref.read_bytes() == b"See\n[Guide](guide.md)\n"
    assert not reopened.query(review.edit_id, query=VfsQuery()).warnings
    reopened.apply(review.edit_id)
    assert ref.read_bytes() == b"See\n[Guide](new.md)\n"


def test_undo_refuses_a_new_unreviewed_conversion(tmp_path: Path) -> None:
    guide = tmp_path / "guide.md"
    guide.write_bytes(b"## Installation\n\nUse Python.\n")
    backend = Backend.for_workspace(tmp_path)
    review = prepare(backend, section_update("Python", "Rust"))
    backend.apply(review.edit_id)
    mixed = b"## Installation\r\n\nUse Rust.\n"
    guide.write_bytes(mixed)
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED, match="guide.md"):
        backend.undo(review.edit_id)
    assert guide.read_bytes() == mixed


def test_round_trip_move_skips_history_but_each_source_must_exist(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.md").write_bytes(b"# A\n")
    backend = Backend.for_workspace(tmp_path)
    a, b = PurePosixPath("a.md"), PurePosixPath("b.md")
    first = Step(operation=move_file(a, b))
    assert backend.prepare((first, Step(operation=move_file(b, a)))) == NoopResult(
        warnings=()
    )
    with raises_conflict(Reason.MISSING):
        backend.prepare((first, Step(operation=move_file(a, PurePosixPath("c.md")))))
    assert not backend.list_records()
    assert (tmp_path / a).read_bytes() == b"# A\n"
    assert not (tmp_path / b).exists()


@pytest.mark.parametrize("source", ["docs", "docs/a.md", "docs/a.md/# A/## S"])
def test_undo_created_move_preserves_unrelated_siblings(
    tmp_path: Path, source: str
) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/a.md").write_bytes(b"# A\n\n## S\n")
    middle = "temp" if source == "docs" else "temp/new.md"
    operation = move_file(PurePosixPath("temp"), PurePosixPath("final"))
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        Insert(
            content=VfsPath.parse(source),
            destination=VfsDestination(VfsPath.parse(middle)),
        ),
        operation,
    )
    backend.apply(review.edit_id)
    if source != "docs":
        (tmp_path / "final/notes.txt").write_bytes(b"mine")
    backend.undo(review.edit_id)
    assert not (tmp_path / "temp").exists()
    assert (tmp_path / "docs/a.md").read_bytes() == b"# A\n\n## S\n"
    if source != "docs":
        assert (tmp_path / "final/notes.txt").read_bytes() == b"mine"
    else:
        assert not (tmp_path / "final").exists()


def test_undo_refuses_occupied_intermediate_without_touching_either_file(
    tmp_path: Path,
) -> None:
    (tmp_path / "source.md").write_bytes(b"# Original\n")
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        Insert(
            content=VfsPath.parse("source.md"),
            destination=VfsDestination.parse("temp.md"),
        ),
        move_file(PurePosixPath("temp.md"), PurePosixPath("final.md")),
    )
    backend.apply(review.edit_id)
    (tmp_path / "temp.md").write_bytes(b"# Independent\n")
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED, match=r"temp\.md"):
        backend.query(review.edit_id, query=VfsQuery())
    with raises_transaction(TransactionCode.FILE_CHANGED, match=r"temp\.md"):
        backend.apply(review.edit_id)
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED, match=r"temp\.md"):
        backend.undo(review.edit_id)
    assert (tmp_path / "temp.md").read_bytes() == b"# Independent\n"
    assert (tmp_path / "final.md").read_bytes() == b"# Original\n"


def test_extract_then_merge_back_only_rewrites_donor(tmp_path: Path) -> None:
    donor = tmp_path / "guide.md"
    original = b"# Guide\n\n## One\n\n## Two\n"
    donor.write_bytes(original)
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        Move(
            source=VfsPath.parse("guide.md/# Guide/## One"),
            destination=VfsDestination.parse("temp.md"),
        ),
        move_file(PurePosixPath("temp.md"), PurePosixPath("guide.md")),
    )
    backend.apply(review.edit_id)
    assert donor.read_bytes() == b"# Guide\n\n## Two\n## One\n\n"
    assert not (tmp_path / "temp.md").exists()
    backend.undo(review.edit_id)
    assert donor.read_bytes() == original


def test_directory_move_removed_with_implicit_parent_can_undo(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/a.md").write_bytes(b"# A\n")
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        move_file(PurePosixPath("docs"), PurePosixPath("sub/docs")),
        Remove(target=VfsPath.parse("sub")),
    )
    backend.apply(review.edit_id)
    assert not (tmp_path / "docs").exists()
    backend.undo(review.edit_id)
    assert (tmp_path / "docs/a.md").read_bytes() == b"# A\n"
    assert not (tmp_path / "sub").exists()


@pytest.mark.parametrize(
    ("moves", "remove", "expected"),
    [
        ("ac ba ad", True, {"d": b"B"}),
        ("ac ba ab", True, {"b": b"B"}),
        ("ac bd ca ac", False, {"c": b"A", "d": b"B"}),
        ("ac bd ce", False, {"e": b"A", "d": b"B"}),
    ],
)
def test_vacated_move_chain_round_trip(
    tmp_path: Path, moves: str, *, remove: bool, expected: dict[str, bytes]
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    initial = {"a.bin": b"A", "b.bin": b"B"}
    for name, content in initial.items():
        (root / name).write_bytes(content)
    backend = Backend.for_workspace(root)
    steps = [
        move_file(PurePosixPath(f"{src}.bin"), PurePosixPath(f"{dst}.bin"))
        for src, dst in moves.split()
    ]
    review = prepare(
        backend, *steps, *((Remove(target=VfsPath.parse("c.bin")),) if remove else ())
    )
    backend.apply(review.edit_id)
    assert snapshot_tree(root) == {
        f"{name}.bin": content for name, content in expected.items()
    }
    backend.undo(review.edit_id)
    assert snapshot_tree(root) == initial


@pytest.mark.parametrize("name", ["file.bin", "guide.md", "folder/item.bin"])
def test_moving_a_copy_staged_over_a_removal_preserves_undo(
    tmp_path: Path, name: str
) -> None:
    """The replacement at a vacated name has no physical rename source."""
    for prefix, data in (("a", b"Original\n"), ("b", b"Copied\n")):
        path = tmp_path / f"{prefix}-{name}"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
    original = snapshot_tree(tmp_path)
    root = name.partition("/")[0]
    removed, donor, final = (f"{prefix}-{root}" for prefix in "abc")
    backend = Backend.for_workspace(tmp_path)
    edit = prepare(
        backend,
        Remove(target=VfsPath.parse(removed)),
        Insert(content=VfsPath.parse(donor), destination=VfsDestination.parse(removed)),
        move_file(PurePosixPath(removed), PurePosixPath(final)),
    )
    backend.apply(edit.edit_id)
    assert not (tmp_path / removed).exists()
    assert snapshot_tree(tmp_path) == {f"{p}-{name}": b"Copied\n" for p in "bc"}
    backend.undo(edit.edit_id)
    assert not (tmp_path / final).exists()
    assert snapshot_tree(tmp_path) == original


@pytest.mark.parametrize("copy_target", ["c", "a"])
def test_staged_directory_move_does_not_revive_deleted_children(
    tmp_path: Path, copy_target: str
) -> None:
    for folder in ("a", "b"):
        (tmp_path / folder).mkdir()
    (tmp_path / "a/x.bin").write_bytes(b"A")
    (tmp_path / "a/y.bin").write_bytes(b"removed")
    (tmp_path / "b/x.bin").write_bytes(b"B")
    original = snapshot_tree(tmp_path)
    backend = Backend.for_workspace(tmp_path)
    steps: list[Remove | Insert | Move] = [
        Remove(target=VfsPath.parse("a")),
        Insert(
            content=VfsPath.parse("b"), destination=VfsDestination.parse(copy_target)
        ),
    ]
    if copy_target == "a":
        steps.append(move_file(PurePosixPath("a"), PurePosixPath("c")))
    steps.append(move_file(PurePosixPath("c"), PurePosixPath("a")))
    edit = prepare(backend, *steps)
    backend.apply(edit.edit_id)
    assert snapshot_tree(tmp_path) == {"a/x.bin": b"B", "b/x.bin": b"B"}
    backend.undo(edit.edit_id)
    assert snapshot_tree(tmp_path) == original


@pytest.mark.parametrize("replace_source", [False, True])
def test_undo_restores_removed_move_even_if_a_copy_reused_its_name(
    tmp_path: Path, *, replace_source: bool
) -> None:
    a, b, c = map(PurePosixPath, ("a.bin", "b.bin", "c.bin"))
    (tmp_path / a).write_bytes(b"A")
    (tmp_path / b).write_bytes(b"B")
    backend = Backend.for_workspace(tmp_path)
    if replace_source:
        edit = prepare(
            backend,
            move_file(a, c),
            move_file(b, a),
            Remove(target=VfsPath.parse("a.bin")),
            Insert(
                content=VfsPath.parse("c.bin"),
                destination=VfsDestination.parse("a.bin"),
            ),
        )
        expected = {"a.bin": b"A", "c.bin": b"A"}
    else:
        edit = prepare(
            backend,
            move_file(a, c),
            Remove(target=VfsPath.parse("c.bin")),
            Insert(
                content=VfsPath.parse("b.bin"),
                destination=VfsDestination.parse("a.bin"),
            ),
            Insert(
                content=VfsPath.parse("b.bin"),
                destination=VfsDestination.parse("c.bin"),
            ),
        )
        expected = {"a.bin": b"B", "b.bin": b"B", "c.bin": b"B"}
    backend.apply(edit.edit_id)
    assert snapshot_tree(tmp_path) == expected
    backend.undo(edit.edit_id)
    assert snapshot_tree(tmp_path) == {"a.bin": b"A", "b.bin": b"B"}


def _write_move_sources(
    root: Path, suffix: str, *sources: PurePosixPath
) -> dict[str, bytes]:
    for source in sources:
        file = root / (source.name + suffix)
        file.parent.mkdir(exist_ok=True)
        file.write_bytes(source.name.encode())
    return snapshot_tree(root)


@pytest.mark.parametrize("suffix", ["", "/child.md"], ids=["file", "directory"])
@pytest.mark.parametrize("swap", [False, True], ids=["chain", "swap"])
def test_removing_both_relocated_entries_deletes_both_originals(
    tmp_path: Path, suffix: str, *, swap: bool
) -> None:
    a, b, c, d = map(PurePosixPath, ("a.md", "b.md", "c.md", "d.md"))
    other = b if swap else d
    original = _write_move_sources(tmp_path, suffix, a, other)
    backend = Backend.for_workspace(tmp_path)
    moves = ((a, c), (b, a), (c, b)) if swap else ((a, b), (d, c), (c, a))
    review = prepare(
        backend,
        *(move_file(src, dst) for src, dst in moves),
        Remove(target=VfsPath.parse("a.md" if swap else "b.md")),
        Remove(target=VfsPath.parse("b.md" if swap else "a.md")),
        select='.changes[] | select(.action == "delete") | .path',
    )
    assert set(review.items) == set(original) | (
        {"a.md/", f"{other}/"} if suffix else set()
    )
    backend.apply(review.edit_id)
    assert not list(tmp_path.iterdir())
    backend.undo(review.edit_id)
    assert snapshot_tree(tmp_path) == original


@pytest.mark.parametrize("suffix", ["", "/child.md"], ids=["file", "directory"])
def test_removal_cancels_only_the_second_trip_through_a_reused_name(
    tmp_path: Path, suffix: str
) -> None:
    a, b, temp, c = map(PurePosixPath, ("a.md", "b.md", "temp.md", "c.md"))
    original = _write_move_sources(tmp_path, suffix, a, b)
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        move_file(a, temp),
        move_file(temp, c),
        move_file(b, a),
        move_file(a, temp),
        Remove(target=VfsPath.parse("temp.md")),
        select=".changes[].path",
    )
    assert set(review.items) == {"b.md" + suffix, "c.md" + suffix} | (
        {"b.md/"} if suffix else set()
    )
    backend.apply(review.edit_id)
    assert snapshot_tree(tmp_path) == {"c.md" + suffix: b"a.md"}
    backend.undo(review.edit_id)
    assert snapshot_tree(tmp_path) == original


def test_cancelled_removal_follows_donor_after_name_reuse(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_bytes(b"# A\n")
    (tmp_path / "b.md").write_bytes(b"# B\n")
    backend = Backend.for_workspace(tmp_path)
    a, b = PurePosixPath("a.md"), PurePosixPath("b.md")
    review = prepare(
        backend,
        move_file(a, PurePosixPath("temp.md")),
        move_file(b, a),
        Remove(target=VfsPath.parse("temp.md")),
        move_file(a, PurePosixPath("final.md")),
    )
    backend.apply(review.edit_id)
    assert (tmp_path / "final.md").read_bytes() == b"# B\n"
    assert not (tmp_path / a).exists()
    assert not (tmp_path / b).exists()
    backend.undo(review.edit_id)
    assert (tmp_path / a).read_bytes() == b"# A\n"
    assert (tmp_path / b).read_bytes() == b"# B\n"
    assert not (tmp_path / "final.md").exists()


def test_anchor_rebinding_keeps_earlier_edits_and_indexes_the_staged_backlink() -> None:
    guide, ref = PurePosixPath("guide.md"), PurePosixPath("ref.md")
    base = Snapshot(
        {
            guide: b"# [Shown][ref]\n\nOriginal.\n\n[ref]: other.md\n",
            PurePosixPath("other.md"): b"# Shown\n",
        }
    )
    review, candidate = plan(
        base,
        (
            Update(
                target=VfsPath.parse("guide.md").child(
                    VfsPathPart.heading("[Shown][ref]", 1)
                ),
                scope=UpdateScope.BODY,
                old="Original.",
                new="Changed.",
            ),
            Insert(
                content="[Topic](guide.md#shown)\n",
                destination=VfsDestination.parse("ref.md"),
            ),
            Update(
                target=VfsPath.parse("guide.md/@references"),
                scope=UpdateScope.BODY,
                old="[ref]: other.md\n",
                new="",
            ),
        ),
    )
    assert candidate.effects.replacements == 2
    committed, applied = commit(base, review)
    assert b"Changed." in applied.files[guide]
    assert applied.files[ref] == b"[Topic](guide.md#shownref)\n"
    assert (
        publish(applied, prepare_undo(committed, applied).inverse).files == base.files
    )


def test_copy_then_move_rejects_independent_edits_on_retry_and_undo(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.md").write_bytes(b"# A\n\nhello\n")
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        Insert(
            content=VfsPath.parse("a.md"),
            destination=VfsDestination.parse("b.md"),
        ),
        move_file(PurePosixPath("b.md"), PurePosixPath("c.md")),
    )
    backend.apply(review.edit_id)
    edited = b"# A\n\nUSER IMPORTANT EDITS\n"
    (tmp_path / "c.md").write_bytes(edited)

    with raises_transaction(TransactionCode.FILE_CHANGED):
        backend.apply(review.edit_id)
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED):
        backend.undo(review.edit_id)
    assert (tmp_path / "c.md").read_bytes() == edited


@pytest.mark.parametrize("source", ["relative", "absolute", "parent"])
def test_copy_before_editing_mixed_donor_reapplies_from_lf(
    tmp_path: Path, source: str
) -> None:
    guide = tmp_path / "guide.md"
    copy = tmp_path / "copy.md"
    raw = b"## Installation\r\n\nUse Python.\n"
    lf = b"## Installation\n\nUse Python.\n"
    guide.write_bytes(raw)
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        Insert(
            content=VfsPath.parse_read(
                {
                    "relative": "guide.md",
                    "absolute": guide.as_posix(),
                    "parent": f"../{tmp_path.name}/guide.md",
                }[source]
            ),
            destination=VfsDestination.parse("copy.md"),
        ),
        section_update("Python", "Rust"),
    )
    guide.write_bytes(lf)
    with raises_transaction(TransactionCode.FILE_CHANGED):
        backend.apply(review.edit_id)
    assert not copy.exists()
    guide.write_bytes(raw)
    backend.apply(review.edit_id)
    assert copy.read_bytes() == raw
    backend.undo(review.edit_id)
    assert guide.read_bytes() == lf
    assert not copy.exists()
    Backend.for_workspace(tmp_path).apply(review.edit_id)
    assert copy.read_bytes() == lf
    assert guide.read_bytes() == b"## Installation\n\nUse Rust.\n"


@pytest.mark.parametrize("copy", [False, True], ids=["literal", "mixed-donor"])
def test_recreated_file_uses_new_format(tmp_path: Path, copy: bool) -> None:
    target = tmp_path / "target.md"
    original = b"\xef\xbb\xbfOld\r\n"
    target.write_bytes(original)
    text = "## Installation\n\nUse Python.\n"
    if copy:
        (tmp_path / "source.md").write_bytes(b"## Installation\r\n\nUse Python.\n")
    backend = Backend.for_workspace(tmp_path)
    path = VfsPath.parse("target.md")
    review = prepare(
        backend,
        Remove(target=path),
        Insert(
            content=VfsPath.parse("source.md") if copy else text,
            destination=VfsDestination.parse("target.md"),
        ),
        section_update("Python", "Rust", path="target.md"),
    )
    expected = "## Installation\n\nUse Rust.\n"
    projected = backend.query(review.edit_id, path=path, query=VfsQuery(select=".raw"))
    assert projected.items == (expected,)
    backend.apply(review.edit_id)
    assert target.read_bytes() == expected.encode()
    backend.undo(review.edit_id)
    assert target.read_bytes() == original
    backend.apply(review.edit_id)
    assert target.read_bytes() == expected.encode()


@pytest.mark.parametrize(
    "next_step",
    [
        Insert(content=VfsPath.parse("b.md"), destination=VfsDestination.parse("c.md")),
        Remove(target=VfsPath.parse("b.md")),
        Update(
            target=VfsPath.parse("b.md/## Dup[1]"),
            scope=UpdateScope.BODY,
            old="hello",
            new="edited",
        ),
        move_file(PurePosixPath("b.md"), PurePosixPath("other.md")),
    ],
    ids=["copy", "remove", "indexed-update", "merge"],
)
def test_reapply_tracks_mixed_donor_through_copy_steps(
    next_step: Insert | Remove | Update | Move,
) -> None:
    source = PurePosixPath("a.md")
    raw = b"## Dup\r\n\nhello\n\n## Dup\n\nOther\n"
    donor = PurePosixPath("donor.md")
    donor_bytes = b"# Unrelated\r\n\r\nDonor\r\n"
    copy = PurePosixPath("donor-copy.md")
    literal = PurePosixPath("literal.md")
    base = Snapshot(
        {source: raw, PurePosixPath("other.md"): b"# Other\n", donor: donor_bytes}
    )
    pending, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("a.md"), destination=VfsDestination.parse("b.md")
            ),
            next_step,
            Insert(
                content=VfsPath.parse("donor.md"),
                destination=VfsDestination.parse("donor-copy.md"),
            ),
            Insert(content="Literal\n", destination=VfsDestination.parse("literal.md")),
            Update(
                target=VfsPath.parse("a.md"),
                scope=UpdateScope.PROSE,
                old="hello",
                new="world",
            ),
        ),
    )
    committed, applied = commit(base, pending)
    assert applied.files[copy] == donor_bytes
    assert applied.files[literal] == b"Literal\n"
    restored = publish(applied, prepare_undo(committed, applied).inverse)
    assert restored.files == dict(base.files) | {source: raw.replace(b"\r\n", b"\n")}
    _, reapplied = commit(restored, committed.as_pending())
    assert reapplied.files == {
        path: content.replace(b"\r\n", b"\n") if path not in {donor, copy} else content
        for path, content in applied.files.items()
    }


def test_cancelled_edits_to_a_copy_keep_its_mixed_bytes(tmp_path: Path) -> None:
    raw = b"## Installation\r\n\nUse Python.\n"
    (tmp_path / "guide.md").write_bytes(raw)
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        Insert(
            content=VfsPath.parse("guide.md"),
            destination=VfsDestination.parse("copy.md"),
        ),
        section_update("Python", "Rust", path="copy.md"),
        section_update("Rust", "Python", path="copy.md"),
    )
    assert not review.warnings
    backend.apply(review.edit_id)
    assert (tmp_path / "copy.md").read_bytes() == raw


def test_copy_update_then_move_round_trips_untouched_and_rejects_drift(
    tmp_path: Path,
) -> None:
    source = b"# A\r\n\nhello\n"
    (tmp_path / "a.md").write_bytes(source)
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        Insert(
            content=VfsPath.parse("a.md"),
            destination=VfsDestination.parse("b.md"),
        ),
        Update(
            target=VfsPath.parse("b.md"),
            scope=UpdateScope.PROSE,
            old="hello",
            new="world",
        ),
        move_file(PurePosixPath("b.md"), PurePosixPath("c.md")),
    )
    assert len(review.warnings) == 1
    assert "c.md" in review.warnings[0]
    backend.apply(review.edit_id)
    assert (tmp_path / "c.md").read_bytes() == b"# A\n\nworld\n"
    assert backend.apply(review.edit_id).status.value == "verified"

    (tmp_path / "c.md").write_bytes(b"# A\n\nworld\n\nEXTRA\n")
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED):
        backend.undo(review.edit_id)

    (tmp_path / "c.md").write_bytes(b"# A\n\nworld\n")
    backend.undo(review.edit_id)
    assert not (tmp_path / "c.md").exists()
    assert not (tmp_path / "b.md").exists()
    assert (tmp_path / "a.md").read_bytes() == source


def test_section_extraction_with_independent_preamble_keeps_file_on_undo(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.md").write_bytes(b"# Top\n\n## Intro\n\nHello.\n")
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        move_file(PurePosixPath("a.md/# Top/## Intro"), PurePosixPath("new.md")),
    )
    backend.apply(review.edit_id)
    (tmp_path / "new.md").write_bytes(b"Note.\n\n## Intro\n\nHello.\n")

    backend.undo(review.edit_id)
    assert (tmp_path / "new.md").read_bytes() == b"Note.\n\n"
    assert (tmp_path / "a.md").read_bytes() == b"# Top\n\n## Intro\n\nHello.\n"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("docs/a.md", "Docs/b.md"),
        ("readme.md", "README.md"),
    ],
    ids=["parent-alias", "sibling-alias"],
)
def test_staged_case_aliased_creations_rejected_during_prepare(
    folding_workspace: Path, first: str, second: str
) -> None:
    backend = Backend.for_workspace(folding_workspace)
    with raises_conflict(Reason.OCCUPIED) as error:
        prepare(
            backend,
            Insert(content="a\n", destination=VfsDestination(VfsPath.parse(first))),
            Insert(content="b\n", destination=VfsDestination(VfsPath.parse(second))),
        )
    assert first.split("/", maxsplit=1)[0] in str(error.value)
    assert second.split("/", maxsplit=1)[0] in str(error.value)


@pytest.mark.parametrize("move", [False, True], ids=["remove", "move"])
def test_vacate_then_insert_case_alias(folding_workspace: Path, *, move: bool) -> None:
    (folding_workspace / "readme.md").write_bytes(b"old\n")
    backend = Backend.for_workspace(folding_workspace)
    vacate = (
        move_file(PurePosixPath("readme.md"), PurePosixPath("other.md"))
        if move
        else Remove(target=VfsPath.parse("readme.md"))
    )
    review = prepare(
        backend,
        vacate,
        Insert(content="new\n", destination=VfsDestination.parse("README.md")),
    )
    backend.apply(review.edit_id)
    expected = {"README.md": b"new\n"}
    if move:
        expected["other.md"] = b"old\n"
    assert snapshot_tree(folding_workspace) == expected
    backend.undo(review.edit_id)
    assert snapshot_tree(folding_workspace) == {"readme.md": b"old\n"}


def test_case_only_rename_allows_self_and_blocks_recreating_old_case(
    folding_workspace: Path,
) -> None:
    (folding_workspace / "readme.md").write_bytes(b"old\n")
    backend = Backend.for_workspace(folding_workspace)
    with raises_conflict(Reason.OCCUPIED):
        prepare(
            backend,
            move_file(PurePosixPath("readme.md"), PurePosixPath("README.md")),
            Insert(content="dup\n", destination=VfsDestination.parse("readme.md")),
        )
    review = prepare(
        backend, move_file(PurePosixPath("readme.md"), PurePosixPath("README.md"))
    )
    backend.apply(review.edit_id)
    assert snapshot_tree(folding_workspace) == {"README.md": b"old\n"}
    backend.undo(review.edit_id)
    assert snapshot_tree(folding_workspace) == {"readme.md": b"old\n"}


def test_query_discovers_documents_using_the_replaced_gitignore(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_bytes(b"ignored.md\n")
    (tmp_path / "new_ignore.txt").write_bytes(b"keep.md\n")
    (tmp_path / "keep.md").write_bytes(b"# Keep\n")
    (tmp_path / "ignored.md").write_bytes(b"# Ignored\n")
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        Remove(target=VfsPath.parse(".gitignore")),
        Insert(
            content=VfsPath.parse("new_ignore.txt"),
            destination=VfsDestination.parse(".gitignore"),
        ),
        Insert(
            content=QuerySource(
                root=VfsPath(),
                select='[traverse_fs | documents | .path] | join(",")',
            ),
            destination=VfsDestination.parse("out.md"),
        ),
    )
    backend.apply(review.edit_id)
    written = (tmp_path / "out.md").read_text(encoding="utf-8")
    assert "ignored.md" in written
    assert "keep.md" not in written


@pytest.mark.parametrize(
    ("copied_bytes", "extra_step"),
    [
        (b"# Copied\n", False),
        (b"# Original\n", True),
    ],
    ids=["different-bytes", "identical-bytes-with-extra-step"],
)
def test_remove_and_copy_to_same_path_rejects_post_commit_drift_on_undo(
    tmp_path: Path, copied_bytes: bytes, extra_step: bool
) -> None:
    """Remove + copy to the same path checks committed digest even when net action is MODIFIED/unchanged."""
    (tmp_path / "a.md").write_bytes(b"# Original\n")
    (tmp_path / "b.md").write_bytes(copied_bytes)
    (tmp_path / "c.md").write_bytes(b"# Note\n\nOld.\n")
    backend = Backend.for_workspace(tmp_path)
    ops: list[Remove | Insert | Update] = [
        Remove(target=VfsPath.parse("a.md")),
        Insert(
            content=VfsPath.parse("b.md"),
            destination=VfsDestination.parse("a.md"),
        ),
    ]
    if extra_step:
        ops.append(
            Update(
                target=VfsPath.parse("c.md"),
                scope=UpdateScope.PROSE,
                old="Old.",
                new="New.",
            )
        )
    review = prepare(backend, *ops)
    backend.apply(review.edit_id)
    (tmp_path / "a.md").write_bytes(copied_bytes + b"\nIndependent user edit.\n")

    with raises_transaction(TransactionCode.FILE_CHANGED):
        backend.apply(review.edit_id)
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED):
        backend.undo(review.edit_id)
    assert b"Independent user edit." in (tmp_path / "a.md").read_bytes()


def test_extract_then_remove_and_copy_same_path_rejects_post_commit_drift_on_undo(
    tmp_path: Path,
) -> None:
    """Later remove + physical copy supersedes an earlier created subtree receiver."""
    (tmp_path / "a.md").write_bytes(b"# Top\n\n## Sec\n\nBody.\n")
    (tmp_path / "x.md").write_bytes(b"# Replacement\n")
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        Move(
            source=VfsPath.parse("a.md/# Top/## Sec"),
            destination=VfsDestination.parse("b.md"),
        ),
        Remove(target=VfsPath.parse("b.md")),
        Insert(
            content=VfsPath.parse("x.md"),
            destination=VfsDestination.parse("b.md"),
        ),
    )
    backend.apply(review.edit_id)
    (tmp_path / "b.md").write_bytes(b"# Replacement\n\nUser notes.\n")

    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED):
        backend.undo(review.edit_id)
    assert b"User notes." in (tmp_path / "b.md").read_bytes()


@pytest.mark.parametrize(
    ("destination", "foreign_name"),
    [("docs/b.md", "foreign.md"), ("docs/sub/b.md", ".git")],
)
def test_undo_moves_child_out_before_restoring_parent_spelling(
    tmp_path: Path, destination: str, foreign_name: str
) -> None:
    root = tmp_path / "workspace"
    (root / "Docs").mkdir(parents=True)
    folds_case = (root / "docs").exists()
    (root / "Docs/a.md").write_bytes(b"# Original\r\n")
    (root / "b.md").write_bytes(b"# Moved\n")
    before = snapshot_tree(root)
    backend = Backend.for_workspace(root)
    review = prepare(
        backend,
        Remove(target=VfsPath.parse("Docs")),
        move_file(PurePosixPath("b.md"), PurePosixPath(destination)),
    )
    backend.apply(review.edit_id)
    assert (root / destination).read_bytes() == b"# Moved\n"
    assert {child.name for child in root.iterdir()} == {"docs"}
    if folds_case:
        foreign = root / "docs" / foreign_name
        if foreign_name == ".git":
            outside = tmp_path / "outside"
            outside.mkdir()
            create_symlink_or_skip(foreign, outside, is_dir=True)
        else:
            foreign.write_bytes(b"Unrelated\n")
        published = snapshot_tree(root)
        with raises_transaction(
            TransactionCode.UNDO_FILE_CHANGED, reason=Reason.OCCUPIED
        ):
            backend.undo(review.edit_id)
        assert snapshot_tree(root) == published
        if foreign.is_junction():
            foreign.rmdir()
        else:
            foreign.unlink()

    backend.undo(review.edit_id)
    assert snapshot_tree(root) == before
    assert {child.name for child in root.iterdir()} == {"Docs", "b.md"}


@pytest.mark.parametrize(
    ("first", "second"), [("Straße.md", "STRASSE.md"), ("ﬂow.md", "flow.md")]
)
def test_distinct_unicode_creations_share_one_edit(first: str, second: str) -> None:
    base = Snapshot({}, case_insensitive=True)
    transaction, _ = plan(
        base,
        tuple(
            Insert(content=name, destination=VfsDestination.parse(name))
            for name in (first, second)
        ),
    )
    committed, live = commit(base, transaction)
    assert live.files == {
        PurePosixPath(name): name.encode() for name in (first, second)
    }
    assert not publish(live, prepare_undo(committed, live).inverse).files


def test_directory_replacement_does_not_pair_every_deleted_and_created_file() -> None:
    count = 30
    base = Snapshot(
        {
            PurePosixPath(folder) / f"{index}.md": b"# Item\n"
            for folder in ("Docs", "donor")
            for index in range(count)
        },
        case_insensitive=True,
    )
    transaction, candidate = plan(
        base,
        (
            Remove(target=VfsPath.parse("Docs")),
            Insert(
                content=VfsPath.parse("donor"), destination=VfsDestination.parse("docs")
            ),
        ),
    )
    assert len(candidate.batch.files) == 2 * count
    assert not candidate.batch.dependencies
    committed, live = commit(base, transaction)
    assert live.files.keys() == {
        PurePosixPath(folder) / f"{i}.md"
        for folder in ("docs", "donor")
        for i in range(count)
    }
    assert publish(live, prepare_undo(committed, live).inverse).files == base.files


@pytest.mark.parametrize(
    ("source", "source_file", "destination", "copied"),
    [
        ("a.md", "a.md", "DIR/x.md", "DIR/x.md"),
        ("src_dir", "src_dir/item.md", "DIR", "DIR/item.md"),
    ],
    ids=["copy-file", "copy-directory"],
)
def test_move_then_copy_into_case_aliased_directory(
    folding_workspace: Path,
    source: str,
    source_file: str,
    destination: str,
    copied: str,
) -> None:
    workspace = folding_workspace
    (workspace / "dir").mkdir()
    (workspace / "dir/orig.md").write_bytes(b"# Orig\n")
    donor = workspace / source_file
    donor.parent.mkdir(exist_ok=True)
    donor.write_bytes(b"# Item\n")
    before = snapshot_tree(workspace)
    backend = Backend.for_workspace(workspace)
    review = prepare(
        backend,
        move_file(PurePosixPath("dir"), PurePosixPath("other")),
        Insert(
            content=VfsPath.parse(source),
            destination=VfsDestination(VfsPath.parse(destination)),
        ),
    )
    backend.apply(review.edit_id)
    applied = {
        source_file: b"# Item\n",
        "other/orig.md": b"# Orig\n",
        copied: b"# Item\n",
    }
    assert snapshot_tree(workspace) == applied

    _check_foreign_file_blocks_undo(workspace, backend, review, applied)
    backend.undo(review.edit_id)
    assert snapshot_tree(workspace) == before


@pytest.mark.parametrize("destination", ["DIR/b.md", "DIR/sub/b.md"])
def test_remove_then_insert_into_case_aliased_directory(
    folding_workspace: Path, destination: str
) -> None:
    workspace = folding_workspace
    (workspace / "dir").mkdir()
    (workspace / "dir/old.md").write_bytes(b"# Old\n")
    before = snapshot_tree(workspace)
    backend = Backend.for_workspace(workspace)
    review = prepare(
        backend,
        Remove(target=VfsPath.parse("dir")),
        Insert(content="# B\n", destination=VfsDestination(VfsPath.parse(destination))),
    )
    backend.apply(review.edit_id)
    applied = {destination: b"# B\n"}
    assert snapshot_tree(workspace) == applied

    _check_foreign_file_blocks_undo(workspace, backend, review, applied)
    backend.undo(review.edit_id)
    assert snapshot_tree(workspace) == before


def _check_foreign_file_blocks_undo(
    root: Path, backend: Backend, review: PreparedEdit, applied: dict[str, bytes]
) -> None:
    foreign = root / "DIR/extra.md"
    foreign.write_bytes(b"foreign\n")
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED):
        backend.undo(review.edit_id)
    assert snapshot_tree(root) == applied | {"DIR/extra.md": b"foreign\n"}
    foreign.unlink()


@pytest.mark.parametrize("copy", [False, True], ids=["insert", "copy"])
def test_recreate_case_aliased_child_inside_moved_directory(
    folding_workspace: Path, *, copy: bool
) -> None:
    workspace = folding_workspace
    (workspace / "dir/sub").mkdir(parents=True)
    (workspace / "dir/sub/f.md").write_bytes(b"# F\n")
    if copy:
        (workspace / "src").mkdir()
        (workspace / "src/g.md").write_bytes(b"# G\n")
    before = snapshot_tree(workspace)
    backend = Backend.for_workspace(workspace)
    review = prepare(
        backend,
        move_file(PurePosixPath("dir"), PurePosixPath("other")),
        Remove(target=VfsPath.parse("other/sub")),
        Insert(
            content=VfsPath.parse("src") if copy else "# G\n",
            destination=VfsDestination(
                VfsPath.parse("other/SUB" if copy else "other/SUB/g.md")
            ),
        ),
    )
    backend.apply(review.edit_id)
    assert not (workspace / "dir").exists()
    assert snapshot_tree(workspace / "other") == {"SUB/g.md": b"# G\n"}
    if copy:
        assert (workspace / "src/g.md").read_bytes() == b"# G\n"

    backend.undo(review.edit_id)
    assert snapshot_tree(workspace) == before
    assert not (workspace / "other").exists()


@pytest.mark.parametrize("case_insensitive", [True, False])
def test_merge_and_case_alias_cycle_fails_at_plan_only_when_case_folding(
    case_insensitive: bool,
) -> None:
    """Merge A.md -> b.md + extract b.md#Sec -> a.md fails at plan() when case-folding, passes otherwise."""
    snap = Snapshot(
        {
            PurePosixPath("A.md"): b"# A\n\nFrom A.\n",
            PurePosixPath("b.md"): b"# Top\n\n## Sec\n\nBody.\n",
        },
        case_insensitive=case_insensitive,
    )
    operations = (
        Move(source=VfsPath.parse("A.md"), destination=VfsDestination.parse("b.md")),
        Move(
            source=VfsPath.parse("b.md/# Top/## Sec"),
            destination=VfsDestination.parse("a.md"),
        ),
    )
    if case_insensitive:
        with raises_conflict(Reason.CONSTRAINT, match="Circular"):
            plan(snap, operations)
    else:
        _, candidate = plan(snap, operations)
        published = publish(snap, candidate)
        assert PurePosixPath("a.md") in published.files
        assert PurePosixPath("A.md") not in published.files


def test_move_into_subdir_then_remove_subdir_cancels_move_for_undo_and_reuse() -> None:
    """`move a.md sub/a.md + remove sub` cancels the move before dir retention."""
    base = Snapshot({PurePosixPath("a.md"): b"# A\n", PurePosixPath("c.md"): b"# C\n"})
    destination = VfsDestination.parse("sub/a.md")
    move_and_remove = (
        Move(source=VfsPath.parse("a.md"), destination=destination),
        Remove(target=VfsPath.parse("sub")),
    )
    tx, _ = plan(base, move_and_remove)
    committed, applied = commit(base, tx)
    assert PurePosixPath("a.md") not in applied.files
    assert PurePosixPath("sub/a.md") not in applied.files
    undo_candidate = prepare_undo(committed, applied)
    assert not undo_candidate.inverse.batch.directories
    assert publish(applied, undo_candidate.inverse) == base

    reused, _ = plan(
        base,
        (*move_and_remove, Move(source=VfsPath.parse("c.md"), destination=destination)),
    )
    _, reused_live = commit(base, reused)
    assert reused_live.files[PurePosixPath("sub/a.md")] == b"# C\n"


def test_no_repair_links_undo_cleans_empty_parent_without_scanning_bad_utf8() -> None:
    """`--no-repair-links` undo cleans empty created dirs without scanning unrelated files."""
    base = Snapshot(
        {
            PurePosixPath("a.md"): b"# A\n",
            PurePosixPath("broken.md"): b"\xff\xfe",
        }
    )
    tx, _ = plan(
        base,
        (
            Move(
                source=VfsPath.parse("a.md"),
                destination=VfsDestination.parse("nested/a.md"),
            ),
        ),
        repair_links=False,
    )
    committed, applied = commit(base, tx)
    assert FileSystem(applied).is_dir_no_follow(PurePosixPath("nested"))
    assert applied.files[PurePosixPath("nested/a.md")] == b"# A\n"
    assert PurePosixPath("a.md") not in applied.files
    undone = publish(applied, prepare_undo(committed, applied).inverse)
    assert undone == base


def test_verify_evidence_detects_deleted_case_aliased_replacement() -> None:
    """Case-folding verify_evidence detects a deleted case-aliased replacement at move.source."""
    base = Snapshot({PurePosixPath("readme.md"): b"old\n"}, case_insensitive=True)
    tx, _ = plan(
        base,
        (
            move_file(PurePosixPath("readme.md"), PurePosixPath("other.md")),
            Insert(content="new\n", destination=VfsDestination.parse("README.md")),
        ),
    )
    committed, applied = commit(base, tx)
    removed_alias = Snapshot(
        {k: v for k, v in applied.files.items() if k != PurePosixPath("README.md")},
        case_insensitive=True,
    )
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, removed_alias)


@pytest.mark.parametrize(
    ("base_files", "op", "occupied_bytes", "target"),
    [
        pytest.param(
            {},
            Insert(
                content="# New\n\nBody.\n", destination=VfsDestination.parse("new.md")
            ),
            b"# Existing\n",
            PurePosixPath("new.md"),
            id="single-section-created-receiver",
        ),
        pytest.param(
            {},
            Insert(
                content="---\ntitle: New\n---\n\nBody.\n",
                destination=VfsDestination.parse("new.md"),
            ),
            b"# Existing\n",
            PurePosixPath("new.md"),
            id="full-document-insert",
        ),
        pytest.param(
            {PurePosixPath("src.bin"): b"\x00\x01"},
            Insert(
                content=VfsPath.parse("src.bin"),
                destination=VfsDestination.parse("dst.bin"),
            ),
            b"\xff\xfe",
            PurePosixPath("dst.bin"),
            id="binary-copy-restore-only",
        ),
    ],
)
def test_replay_rejects_occupied_literal_insert_and_restore_destinations(
    base_files: dict[PurePosixPath, bytes],
    op: Insert,
    occupied_bytes: bytes,
    target: PurePosixPath,
) -> None:
    """Occupied insert, created-receiver, and restore-only copy destinations fail replay as OCCUPIED."""
    base = Snapshot(base_files)
    tx, _ = plan(base, (op,))
    occupied = Snapshot(dict(base_files) | {target: occupied_bytes})

    with raises_conflict(Reason.OCCUPIED):
        tx.revalidate(occupied)


@pytest.mark.parametrize(
    ("first_op", "expected_files"),
    [
        pytest.param(
            Remove(target=VfsPath.parse("a.md")),
            {PurePosixPath("a.md"): b"# New\n"},
            id="remove-then-insert",
        ),
        pytest.param(
            Move(
                source=VfsPath.parse("a.md"),
                destination=VfsDestination.parse("b.md"),
            ),
            {PurePosixPath("b.md"): b"# Old\n", PurePosixPath("a.md"): b"# New\n"},
            id="move-then-insert",
        ),
    ],
)
def test_replay_preserves_ordered_name_reuse(
    first_op: Remove | Move, expected_files: dict[PurePosixPath, bytes]
) -> None:
    """Step-draft vacancy checks preserve planned reuse and round-trip through apply and undo."""
    base = Snapshot({PurePosixPath("a.md"): b"# Old\n"})
    tx, _ = plan(
        base,
        (
            first_op,
            Insert(content="# New\n", destination=VfsDestination.parse("a.md")),
        ),
    )

    tx.revalidate(base)
    committed, applied = commit(base, tx)

    assert applied.files == expected_files
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_replay_preserves_case_only_move_on_case_insensitive_workspace() -> None:
    """Step-draft vacancy checks allow revalidating and undoing a case-only rename."""
    source = PurePosixPath("a.md")
    dest = PurePosixPath("A.md")
    base = Snapshot({source: b"# A\n"}, case_insensitive=True)
    tx, _ = plan(base, (move_file(source, dest),))

    tx.revalidate(base)
    committed, applied = commit(base, tx)

    assert applied.files == {dest: b"# A\n"}
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_plan_rejects_cyclic_three_way_swap() -> None:
    """A three-way swap through a temporary path remains rejected by physical relocation rules."""
    a, b, tmp = PurePosixPath("a.md"), PurePosixPath("b.md"), PurePosixPath("tmp.md")
    base = Snapshot({a: b"# A\n", b: b"# B\n"})

    with raises_conflict(Reason.CONSTRAINT, match="occupied before publication"):
        plan(base, (move_file(a, tmp), move_file(b, a), move_file(tmp, b)))
