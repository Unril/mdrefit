"""Backend lifecycle tests for metadata leaves, destination pinning, and grouped moves."""

from dataclasses import replace
from pathlib import PurePosixPath

import pytest

from mdrefit.domain.draft import VfsDraft
from mdrefit.domain.intents import (
    Insert,
    Move,
    MoveKind,
    Remove,
    ResolvedMove,
    Update,
    UpdateScope,
)
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.domain.workspace import VacantDestination
from mdrefit.engine import CommittedTransaction
from mdrefit.errors import Reason
from mdrefit.query import VfsQuery, query_vfs
from mdrefit.storage.filesystem import FileSystem, Snapshot
from mdrefit.storage.workspace import path_to_vfs
from tests.assertions import raises_conflict
from tests.backend.support import plan

from .support import commit, commit_validated, move_file, publish

_REPEATED = b"# Start\n\n## Next\n\nbody\n\n## Next\n\nbody\n"


def _edit_second(path: PurePosixPath) -> Update:
    return Update(
        target=path_to_vfs(path)
        .child("# Start")
        .child(VfsPathPart.heading("Next", 2, occurrence=2)),
        scope=UpdateScope.PROSE,
        old="body",
        new="edited",
    )


def _assert_indexed_postimage(
    committed: CommittedTransaction, applied: Snapshot, path: PurePosixPath
) -> None:
    committed.verify_applied(applied)
    edited = b"## Next\n\nedited"
    changed = applied.files[path].replace(edited, edited + b"\n\n" + edited)
    drift = replace(applied, files={**applied.files, path: changed})
    with raises_conflict(Reason.AMBIGUOUS):
        committed.verify_applied(drift)
    with raises_conflict(Reason.AMBIGUOUS):
        committed.prepare_undo(drift)


@pytest.mark.parametrize("folder", ["# Notes", "@references", "docs/# Notes"])
def test_indexed_review_uses_the_file_inside_a_selector_named_directory(
    folder: str,
) -> None:
    path = PurePosixPath(folder, "guide.md")
    base = Snapshot({path: _REPEATED})
    tx, _ = plan(base, (_edit_second(path),))
    committed, applied = commit(base, tx)
    _assert_indexed_postimage(committed, applied, path)
    assert publish(applied, committed.prepare_undo(applied).inverse).files == base.files

    with raises_conflict(Reason.AMBIGUOUS):
        tx.revalidate(Snapshot({path: _REPEATED + b"\n## Next\n\nbody\n"}))


@pytest.mark.parametrize(
    ("source", "middle", "final"),
    [
        (PurePosixPath("a.md"), PurePosixPath("b.md"), PurePosixPath("c.md")),
        (PurePosixPath("a"), PurePosixPath("b"), PurePosixPath("c")),
    ],
    ids=["file", "directory"],
)
def test_indexed_postimage_follows_chained_renames(
    source: PurePosixPath, middle: PurePosixPath, final: PurePosixPath
) -> None:
    child = "" if source.suffix else "guide.md"
    original, target = source / child, final / child
    base = Snapshot({original: _REPEATED})
    tx, _ = plan(
        base,
        (_edit_second(original), move_file(source, middle), move_file(middle, final)),
    )
    committed, applied = commit(base, tx)
    _assert_indexed_postimage(committed, applied, target)
    assert publish(applied, committed.prepare_undo(applied).inverse).files == base.files


@pytest.mark.parametrize("renamed", [True, False], ids=["renamed", "stationary"])
def test_cancelling_indexed_writes_preserve_the_sibling_guard(renamed: bool) -> None:
    source, target = PurePosixPath("a.md"), PurePosixPath("b.md")
    base = Snapshot({source: _REPEATED})
    edit = _edit_second(source)
    revert = replace(edit, old="edited", new="body")
    last = (
        move_file(source, target)
        if renamed
        else Insert(
            content="Independent.\n", destination=VfsDestination(path_to_vfs(target))
        )
    )
    tx, _ = plan(base, (edit, revert, last))
    committed, applied = commit(base, tx)
    path = target if renamed else source
    assert applied.files[path] == _REPEATED
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse).files == base.files

    changed = _REPEATED.replace(b"# Start\n", b"# Start\n\n## Next\n\nbody\n")
    drift = replace(applied, files={**applied.files, path: changed})
    with raises_conflict(Reason.AMBIGUOUS):
        committed.verify_applied(drift)
    with raises_conflict(Reason.AMBIGUOUS):
        committed.prepare_undo(drift)


def test_reusing_the_vacated_path_keeps_the_index_guard_on_the_renamed_file() -> None:
    source, target = PurePosixPath("a.md"), PurePosixPath("b.md")
    base = Snapshot({source: _REPEATED})
    replacement = Insert(
        destination=VfsDestination(path_to_vfs(source)),
        content="# New\n\nIndependent.\n",
    )
    tx, _ = plan(base, (_edit_second(source), move_file(source, target), replacement))
    committed, applied = commit(base, tx)
    _assert_indexed_postimage(committed, applied, target)
    assert publish(applied, committed.prepare_undo(applied).inverse).files == base.files


def test_unindexed_edit_survives_independent_body_changes_after_rename() -> None:
    source, target = PurePosixPath("# Notes/a.md"), PurePosixPath("b.md")
    base = Snapshot({source: b"# Start\n\nbody\n\n# Other\n\nOriginal.\n"})
    update = Update(
        target=path_to_vfs(source).child("# Start"),
        scope=UpdateScope.PROSE,
        old="body",
        new="edited",
    )
    tx, _ = plan(base, (update, move_file(source, target)))
    committed, applied = commit(base, tx)
    drift = replace(
        applied, files={target: applied.files[target].replace(b"Original", b"Changed")}
    )
    committed.verify_applied(drift)
    restored = publish(drift, committed.prepare_undo(drift).inverse)
    assert restored.files[source] == base.files[source].replace(b"Original", b"Changed")


def _assert_undo_preserves_body_edit(
    base: Snapshot, committed: CommittedTransaction, live: Snapshot
) -> None:
    physical = PurePosixPath("guide.md")
    independent = Snapshot(
        {physical: live.files[physical].replace(b"Original", b"Changed")}
    )
    restored = publish(independent, committed.prepare_undo(independent).inverse)
    assert restored.files[physical] == base.files[physical].replace(
        b"Original", b"Changed"
    )


frontmatter_formats = pytest.mark.parametrize(
    ("format_name", "delimiter"),
    [("yaml", b"---"), ("toml", b"+++")],
    ids=["yaml", "toml"],
)


@frontmatter_formats
def test_metadata_leaf_insert_owns_only_its_block(
    format_name: str, delimiter: bytes
) -> None:
    physical = PurePosixPath("guide.md")
    document = VfsPath.parse("guide.md")
    metadata = VfsPath.parse(f"guide.md/@frontmatter.{format_name}")
    base = Snapshot({physical: b"# Guide\n\nOriginal body.\n"})
    draft = VfsDraft(FileSystem(base).workspace)
    vacancy = draft.bindings.resolve_destination(metadata)
    assert isinstance(vacancy, VacantDestination)
    assert vacancy.ancestor == draft.bindings.resolve(document)
    insert = Insert(content="key = 'Before'", destination=VfsDestination(metadata))
    expected_block = delimiter + b"\nkey = 'Before'\n" + delimiter + b"\n"

    tx, _ = plan(base, (insert,))
    committed, live = commit(base, tx)
    assert live.files[physical] == expected_block + b"# Guide\n\nOriginal body.\n"
    committed.verify_applied(live)

    after_draft = VfsDraft(FileSystem(live).workspace)
    children = query_vfs(
        after_draft.view, VfsQuery(select=".children[].path"), root=document
    )
    assert children.items == (str(metadata), "guide.md/# Guide")
    assert after_draft.bindings.read_text(metadata) == "key = 'Before'\n"
    with raises_conflict(Reason.OCCUPIED):
        plan(live, (insert,))

    _assert_undo_preserves_body_edit(base, committed, live)


@frontmatter_formats
def test_metadata_leaf_update_owns_only_its_block(
    format_name: str, delimiter: bytes
) -> None:
    physical = PurePosixPath("guide.md")
    metadata = VfsPath.parse(f"guide.md/@frontmatter.{format_name}")
    before_block = delimiter + b"\nkey = 'Before'\n" + delimiter + b"\n"
    after_block = delimiter + b"\nkey = 'After'\n" + delimiter + b"\n"
    base = Snapshot({physical: before_block + b"# Guide\n\nOriginal body.\n"})
    update = Update(target=metadata, scope=UpdateScope.ALL, old="Before", new="After")

    tx, _ = plan(base, (update,))
    committed, live = commit(base, tx)
    assert live.files[physical] == after_block + b"# Guide\n\nOriginal body.\n"
    committed.verify_applied(live)
    assert (
        VfsDraft(FileSystem(live).workspace).bindings.read_text(metadata)
        == "key = 'After'\n"
    )

    _assert_undo_preserves_body_edit(base, committed, live)


@frontmatter_formats
def test_metadata_leaf_remove_owns_only_its_block(
    format_name: str, delimiter: bytes
) -> None:
    physical = PurePosixPath("guide.md")
    document = VfsPath.parse("guide.md")
    metadata = VfsPath.parse(f"guide.md/@frontmatter.{format_name}")
    block = delimiter + b"\nkey = 'After'\n" + delimiter + b"\n"
    base = Snapshot({physical: block + b"# Guide\n\nOriginal body.\n"})

    tx, _ = plan(base, (Remove(target=metadata),))
    committed, live = commit(base, tx)
    assert live.files[physical] == b"# Guide\n\nOriginal body.\n"
    committed.verify_applied(live)
    children = query_vfs(
        FileSystem(live).workspace, VfsQuery(select=".children[].path"), root=document
    )
    assert children.items == ("guide.md/# Guide",)

    _assert_undo_preserves_body_edit(base, committed, live)


@pytest.mark.parametrize("container", ["absent", "directory", "opaque"])
def test_metadata_destination_needs_an_existing_document(container: str) -> None:
    path = PurePosixPath("guide.bin" if container == "opaque" else "guide.md")
    base = Snapshot(
        {path: b"\xff"} if container == "opaque" else {},
        frozenset({path}) if container == "directory" else frozenset(),
    )
    metadata = VfsPath.parse(f"{path}/@frontmatter.yaml")
    draft = VfsDraft(FileSystem(base).workspace)
    if container == "opaque":
        with raises_conflict(Reason.MISSING):
            draft.bindings.resolve(metadata)
    else:
        assert draft.bindings.resolve(metadata) is None
    with raises_conflict(Reason.MISSING):
        draft.bindings.resolve_destination(metadata)
    with raises_conflict(Reason.MISSING):
        plan(
            base, (Insert(content="key: value", destination=VfsDestination(metadata)),)
        )


@pytest.mark.parametrize(
    ("existing", "attempted"),
    [("yaml", "toml"), ("toml", "yaml")],
    ids=["yaml-then-toml", "toml-then-yaml"],
)
def test_metadata_destination_does_not_offer_a_second_format(
    existing: str, attempted: str
) -> None:
    delimiter = "---" if existing == "yaml" else "+++"
    base = Snapshot(
        {
            PurePosixPath(
                "guide.md"
            ): f"{delimiter}\nkey = 1\n{delimiter}\n# Guide\n".encode()
        }
    )
    metadata = VfsPath.parse(f"guide.md/@frontmatter.{attempted}")
    draft = VfsDraft(FileSystem(base).workspace)
    assert draft.bindings.resolve(metadata) is None
    with raises_conflict(Reason.OCCUPIED):
        draft.bindings.resolve_destination(metadata)
    with raises_conflict(Reason.OCCUPIED):
        plan(base, (Insert(content="key = 2", destination=VfsDestination(metadata)),))


def test_metadata_insert_cannot_select_a_sibling() -> None:
    base = Snapshot({PurePosixPath("guide.md"): b"# Guide\n"})
    metadata = VfsPath.parse("guide.md/@frontmatter.yaml")
    with raises_conflict(Reason.CONSTRAINT):
        plan(
            base,
            (
                Insert(
                    content="key: value",
                    destination=VfsDestination(
                        metadata, VfsPathPart.heading("Guide", 1)
                    ),
                ),
            ),
        )


@pytest.mark.parametrize("moving", [True, False], ids=["move", "insert"])
def test_destination_uses_the_reviewed_third_same_name_sibling(moving: bool) -> None:
    path = PurePosixPath("guide.md")
    intro, first, second, third = (
        b"# Guide\n\n",
        b"## Notes\n\nFirst.\n\n",
        b"## Notes\n\nSecond.\n\n",
        b"## Notes\n\nThird.\n",
    )
    base = Snapshot({path: intro + first + second + third})
    parent = path_to_vfs(path).child(VfsPathPart.heading("Guide", 1))
    source = parent.child(VfsPathPart.heading("Notes", 2, occurrence=1))
    destination = VfsDestination(parent, VfsPathPart.heading("Notes", 2, occurrence=3))
    inserted = b"## Added\n\nNew.\n\n"
    operation = (
        Move(source=source, destination=destination)
        if moving
        else Insert(content=inserted.decode(), destination=destination)
    )
    tx, _ = plan(base, (operation,))
    committed, live = commit(base, tx)
    assert (
        live.files[path]
        == intro + (second + first if moving else first + second + inserted) + third
    )
    assert publish(live, committed.prepare_undo(live).inverse) == base


@pytest.mark.parametrize(
    ("occurrence", "reason"),
    [(None, Reason.AMBIGUOUS), (4, Reason.MISSING)],
    ids=["unnumbered", "out-of-range"],
)
def test_insert_refuses_unproven_sibling(
    occurrence: int | None, reason: Reason
) -> None:
    path = PurePosixPath("guide.md")
    base = Snapshot(
        {
            path: b"# Guide\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n\n## Notes\n\nThird.\n"
        }
    )
    destination = VfsDestination(
        path_to_vfs(path).child(VfsPathPart.heading("Guide", 1)),
        VfsPathPart.heading("Notes", 2, occurrence=occurrence),
    )
    with raises_conflict(reason):
        plan(base, (Insert(content="## Added\n", destination=destination),))


def test_second_move_uses_the_current_numbered_sibling() -> None:
    path, receiver = PurePosixPath("guide.md"), PurePosixPath("first.md")
    heading = b"# Guide\n\n"
    first = b"## Notes\n\nFirst.\n\n"
    second = b"## Notes\n\nSecond.\n\n"
    third = b"## Notes\n\nThird.\n\n"
    setup = b"## Setup\n\nConfigure.\n"
    base = Snapshot({path: heading + first + second + third + setup})
    operations = (
        Move(
            source=VfsPath.parse("guide.md/# Guide/## Notes[1]"),
            destination=VfsDestination(path_to_vfs(receiver)),
        ),
        Move(
            source=VfsPath.parse("guide.md/# Guide/## Setup"),
            destination=VfsDestination(
                VfsPath.parse("guide.md/# Guide"),
                VfsPathPart.heading("Notes", 2, occurrence=2),
            ),
        ),
    )
    tx, _ = plan(base, operations)
    committed, live = commit(base, tx)
    assert (
        live.files[path].index(b"Second.")
        < live.files[path].index(b"Configure.")
        < live.files[path].index(b"Third.")
    )
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_later_step_uses_renumbered_parent_and_checks_its_identity_on_replay() -> None:
    guide = PurePosixPath("guide.md")
    original = b"# Guide\n\nFirst.\n\n# Guide\n\nSecond.\n\n# Guide\n\nThird.\n"
    base = Snapshot({guide: original})
    first = Move(
        source=VfsPath.parse("guide.md/# Guide[1]"),
        destination=VfsDestination.parse("first.md"),
    )
    add = Insert(
        destination=VfsDestination.parse("guide.md/# Guide[2]"),
        content="## Added\n",
    )
    tx, _ = plan(base, (first, add))
    committed, live = commit(base, tx)
    assert live.files[guide].index(b"Third.") < live.files[guide].index(b"## Added")
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files
    with raises_conflict(Reason.AMBIGUOUS):
        tx.revalidate(Snapshot({guide: original.replace(b"Third.", b"Different.")}))


def test_later_move_rejects_an_ambiguous_sibling() -> None:
    base = Snapshot(
        {
            PurePosixPath(
                "guide.md"
            ): b"# Guide\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n\n## Notes\n\nThird.\n\n## Setup\n"
        }
    )
    first = Move(
        source=VfsPath.parse("guide.md/# Guide/## Notes[2]"),
        destination=VfsDestination.parse("second.md"),
    )
    second = Move(
        source=VfsPath.parse("guide.md/# Guide/## Setup"),
        destination=VfsDestination(
            VfsPath.parse("guide.md/# Guide"), VfsPathPart.heading("Notes", 2)
        ),
    )
    with raises_conflict(Reason.AMBIGUOUS):
        plan(base, (first, second))


def test_group_move_can_anchor_before_an_earlier_insertion() -> None:
    donor, receiver = PurePosixPath("donor.md"), PurePosixPath("guide.md")
    base = Snapshot(
        {
            donor: b"## Notes\n\nNotes body.\n\n## Setup\n\nConfigure.\n",
            receiver: b"# Guide\n",
        }
    )
    parent = VfsPath.parse("guide.md/# Guide")
    moves = (
        Move(
            source=VfsPath.parse("donor.md/## Notes"),
            destination=VfsDestination(parent),
        ),
        Move(
            source=VfsPath.parse("donor.md/## Setup"),
            destination=VfsDestination(parent, VfsPathPart.heading("Notes", 2)),
        ),
    )
    tx, _ = plan(base, moves)
    committed, live = commit(base, tx)
    assert live.files[receiver].index(b"## Setup") < live.files[receiver].index(
        b"## Notes"
    )
    assert publish(live, committed.prepare_undo(live).inverse) == base


@frontmatter_formats
def test_metadata_update_reports_each_occurrence_but_owns_the_block(
    format_name: str, delimiter: bytes
) -> None:
    path = PurePosixPath("guide.md")
    operator = b": " if format_name == "yaml" else b" = "
    body = b"# Guide\n\nOriginal.\n"
    block = (
        delimiter
        + b"\nfirst"
        + operator
        + b'"A"\nsecond'
        + operator
        + b'"A"\n'
        + delimiter
        + b"\n"
    )
    base = Snapshot({path: block + body})
    update = Update(
        target=VfsPath.parse(f"guide.md/@frontmatter.{format_name}"),
        scope=UpdateScope.ALL,
        old='"A"',
        new='"B"',
    )
    expected = 2
    tx, tx_cand = plan(base, (update,))
    assert tx_cand.effects.replacements == expected
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(Snapshot({path: block.replace(b'"A"', b'"B"', 1) + body}))
    with raises_conflict(Reason.CONSTRAINT):
        plan(base, (replace(update, new=f'"B"\n{delimiter.decode()}\n'),))
    validated = tx.revalidate(base)
    assert validated.candidate.effects.replacements == expected
    assert len(validated.candidate.effects.write_set) == 1
    committed, live = commit_validated(base, validated)
    assert live.files[path] == block.replace(b'"A"', b'"B"') + body
    independent = Snapshot(
        {path: live.files[path].replace(b"Original.", b"Independent.")}
    )
    assert publish(independent, committed.prepare_undo(independent).inverse).files[
        path
    ] == block + body.replace(b"Original.", b"Independent.")


def test_virtual_move_pins_the_basename_inside_an_existing_directory() -> None:
    source, folder = PurePosixPath("guide.md"), PurePosixPath("archive.md")
    raw = b"# Guide\n"
    base = Snapshot({source: raw}, frozenset({folder}))
    operation = Move(
        source=VfsPath.parse("guide.md"),
        destination=VfsDestination.parse("archive.md"),
    )
    tx, tx_cand = plan(base, (operation,))
    assert tx_cand.effects.resolved_moves == (
        ResolvedMove(
            kind=MoveKind.RELOCATE,
            source=operation.source,
            destination=VfsDestination.parse("archive.md/guide.md"),
        ),
    )
    occupied = Snapshot(dict(base.files) | {folder / source.name: b"# Already there\n"})
    with raises_conflict(Reason.OCCUPIED):
        tx.revalidate(occupied)
    committed, live = commit(base, tx)
    assert live.files == {folder / source.name: raw}
    assert publish(live, committed.prepare_undo(live).inverse) == base
