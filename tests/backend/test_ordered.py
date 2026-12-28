"""Ordered review, replay and reversal on a shared draft."""

from pathlib import Path

import pytest

from mdrefit.backend import Backend, PreparedEdit
from mdrefit.domain.intents import (
    Insert,
    QuerySource,
    Remove,
    Step,
    Update,
    UpdateScope,
)
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.engine import NoopResult, PendingTransaction, plan
from mdrefit.errors import Reason, TransactionCode
from mdrefit.persistence.store import SqliteTransactionStore
from mdrefit.query import VfsQuery
from mdrefit.storage.filesystem import Snapshot
from tests.assertions import raises_conflict, raises_transaction

from .support import commit, move_file, prepare, publish, section_update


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
            Step(operation=move_file(Path(source), Path(destination))),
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
    merge = move_file(Path("hidden"), Path("manual.md"))
    review = prepare(
        backend,
        move_file(Path("old/docs"), Path("hidden")),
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
    intermediate = Path("docs/temp/a.md")
    review = prepare(
        backend,
        move_file(Path("docs/a.md"), intermediate),
        move_file(intermediate, Path("docs/b.md")),
        Insert(
            content=QuerySource(
                root=VfsPath.parse("docs"), select="walk_nodes | .path"
            ),
            destination=VfsDestination(VfsPath.parse("listing.md")),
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
    rename = move_file(Path("docs"), Path("archive"))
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
        move_file(Path("docs"), Path("archive")),
        Insert(
            content="# Created\n",
            destination=VfsDestination(VfsPath.parse("archive/new/a.md")),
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
    original, interim, final = (Path(name) for name in ("a.md", "b.md", "c.md"))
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
    path = Path("guide.md")
    base = Snapshot({path: b"## Installation\n\nUse Python.\n"})
    first = Step(operation=section_update("Python", "Rust"))
    second = Step(operation=section_update("Rust", "Go"))
    missing = Step(operation=Remove(target=VfsPath.parse("gone.md")))
    result = plan(base, (first, missing, second))
    assert isinstance(result, tuple)
    review, preview, warnings = result
    assert tuple(item.step for item in review.steps) == (first, second)
    assert warnings == ("gone.md (noop)",)
    assert preview.effects.replacements == 2
    assert len(preview.batch.files) == 1
    committed, applied = commit(base, review)
    assert applied.files == {path: b"## Installation\n\nUse Go.\n"}
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse).files == base.files


def test_prose_update_protects_code_after_reinserting_identical_section() -> None:
    path = Path("guide.md")
    target = VfsPath.parse("guide.md")
    base = Snapshot({path: b"# Topic\n\nBefore and `needle`\n"})
    steps = (
        Step(
            operation=Update(
                target=target, scope=UpdateScope.PROSE, old="Before", new="needle"
            )
        ),
        Step(operation=Remove(target=VfsPath.parse("guide.md/# Topic"))),
        Step(
            operation=Insert(
                content="# Topic\n\nneedle and `needle`\n",
                destination=VfsDestination(target),
            )
        ),
        Step(
            operation=Update(
                target=target, scope=UpdateScope.PROSE, old="needle", new="Final"
            )
        ),
    )
    result = plan(base, steps)
    assert isinstance(result, tuple)
    committed, applied = commit(base, result[0])
    assert applied.files == {path: b"# Topic\n\nFinal and `needle`\n"}
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse).files == base.files


def test_edited_text_copy_renamed_to_markdown_keeps_its_format(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    source, copy, target = Path("a.txt"), Path("b.txt"), Path("guide.md")
    original = b"\xef\xbb\xbf## Installation\r\n\r\nUse Python.\r\n"
    (root / source).write_bytes(original)
    backend = Backend.for_workspace(root)
    review = prepare(
        backend,
        Insert(
            content=VfsPath.parse("a.txt"),
            destination=VfsDestination(VfsPath.parse("b.txt")),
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
    donor, receiver = Path("guide.md"), Path("manual.md")
    original = b"## Installation\n\nUse Python.\n"
    base = Snapshot({donor: original, receiver: b"# Manual\n"})
    steps = (
        Step(operation=section_update("Python", "Rust")),
        Step(operation=section_update("Rust", "Python")),
        Step(operation=move_file(donor, receiver)),
    )
    result = plan(base, steps)
    assert isinstance(result, tuple)
    committed, applied = commit(base, result[0])
    assert applied.files == {receiver: b"# Manual\n" + original}
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


def test_identical_replacement_still_requires_a_match_and_cancellation_fails() -> None:
    base = Snapshot({Path("guide.md"): b"## Installation\n\nUse Python.\n"})
    identical = Step(operation=section_update("Python", "Python"))
    assert plan(base, (identical,)) == NoopResult(
        warnings=("guide.md/## Installation (noop)",)
    )
    absent = Step(operation=section_update("Go", "Go"))
    with raises_conflict(Reason.MISSING):
        plan(base, (identical, absent))
    with raises_conflict(Reason.CONSTRAINT):
        plan(
            base,
            (
                Step(operation=section_update("Python", "Rust")),
                Step(operation=section_update("Rust", "Python")),
            ),
        )


def test_anchor_rebinding_keeps_earlier_edits_and_indexes_the_staged_backlink() -> None:
    guide, ref = Path("guide.md"), Path("ref.md")
    base = Snapshot(
        {
            guide: b"# [Shown][ref]\n\nOriginal.\n\n[ref]: other.md\n",
            Path("other.md"): b"# Shown\n",
        }
    )
    steps = (
        Step(
            operation=Update(
                target=VfsPath.parse("guide.md").child(
                    VfsPathPart.heading("[Shown][ref]", 1)
                ),
                scope=UpdateScope.BODY,
                old="Original.",
                new="Changed.",
            )
        ),
        Step(
            operation=Insert(
                content="[Topic](guide.md#shown)\n",
                destination=VfsDestination(VfsPath.parse("ref.md")),
            )
        ),
        Step(
            operation=Update(
                target=VfsPath.parse("guide.md/@references"),
                scope=UpdateScope.BODY,
                old="[ref]: other.md\n",
                new="",
            )
        ),
    )
    planned = plan(base, steps)
    assert isinstance(planned, tuple)
    review, candidate, _ = planned
    assert candidate.effects.replacements == 2
    committed, applied = commit(base, review)
    assert b"Changed." in applied.files[guide]
    assert applied.files[ref] == b"[Topic](guide.md#shownref)\n"
    assert publish(applied, committed.prepare_undo(applied).inverse).files == base.files
