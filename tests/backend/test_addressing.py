"""Backend lifecycle tests for metadata leaves, destination pinning, and grouped moves."""

from dataclasses import replace
from pathlib import Path

import pytest

from mdrefit.domain.intents import (
    Insert,
    Move,
    MoveKind,
    Remove,
    ResolvedMove,
    Update,
    UpdateScope,
)
from mdrefit.domain.paths import (
    VacantDestination,
    VfsDestination,
    VfsEntryKind,
    VfsPath,
    VfsPathPart,
)
from mdrefit.domain.vfs import VfsDraft
from mdrefit.engine import plan
from mdrefit.errors import ConflictError, Reason
from mdrefit.storage.filesystem import FileSystem, Snapshot, path_to_vfs

from .support import commit, publish, snapshot_evidence


@pytest.mark.parametrize(
    ("format_name", "delimiter"),
    [("yaml", b"---"), ("toml", b"+++")],
    ids=["yaml", "toml"],
)
def test_metadata_leaf_insert_owns_only_its_block(
    format_name: str, delimiter: bytes
) -> None:
    physical = Path("guide.md")
    document = VfsPath.parse("guide.md")
    metadata = VfsPath.parse(f"guide.md/@frontmatter.{format_name}")
    base = Snapshot({physical: b"# Guide\n\nOriginal body.\n"})
    draft = VfsDraft(FileSystem(base))
    vacancy = draft.resolve_destination(metadata)
    assert isinstance(vacancy, VacantDestination)
    assert vacancy.ancestor == draft.resolve(document)
    insert = Insert(content="key = 'Before'", destination=VfsDestination(metadata))
    expected_block = delimiter + b"\nkey = 'Before'\n" + delimiter + b"\n"

    tx, _ = plan(base, (insert,))
    committed, live = commit(base, tx)
    assert live.files[physical] == expected_block + b"# Guide\n\nOriginal body.\n"
    committed.verify_applied(live)

    after_draft = VfsDraft(FileSystem(live))
    children = after_draft.list_children(document, include_ignored=True)
    assert children[0].kind is VfsEntryKind.FRONTMATTER
    assert children[0].path == metadata
    assert after_draft.read_text(metadata) == "key = 'Before'\n"
    with pytest.raises(ConflictError) as exc:
        plan(live, (insert,))
    assert exc.value.reason == Reason.OCCUPIED

    independent = Snapshot(
        {physical: live.files[physical].replace(b"Original", b"Changed")}
    )
    restored = publish(independent, committed.prepare_undo(independent).inverse)
    assert restored.files[physical] == base.files[physical].replace(
        b"Original", b"Changed"
    )


@pytest.mark.parametrize(
    ("format_name", "delimiter"),
    [("yaml", b"---"), ("toml", b"+++")],
    ids=["yaml", "toml"],
)
def test_metadata_leaf_update_owns_only_its_block(
    format_name: str, delimiter: bytes
) -> None:
    physical = Path("guide.md")
    metadata = VfsPath.parse(f"guide.md/@frontmatter.{format_name}")
    before_block = delimiter + b"\nkey = 'Before'\n" + delimiter + b"\n"
    after_block = delimiter + b"\nkey = 'After'\n" + delimiter + b"\n"
    base = Snapshot({physical: before_block + b"# Guide\n\nOriginal body.\n"})
    update = Update(target=metadata, scope=UpdateScope.ALL, old="Before", new="After")

    tx, _ = plan(base, (update,))
    committed, live = commit(base, tx)
    assert live.files[physical] == after_block + b"# Guide\n\nOriginal body.\n"
    committed.verify_applied(live)
    assert VfsDraft(FileSystem(live)).read_text(metadata) == "key = 'After'\n"

    independent = Snapshot(
        {physical: live.files[physical].replace(b"Original", b"Changed")}
    )
    restored = publish(independent, committed.prepare_undo(independent).inverse)
    assert restored.files[physical] == base.files[physical].replace(
        b"Original", b"Changed"
    )


@pytest.mark.parametrize(
    ("format_name", "delimiter"),
    [("yaml", b"---"), ("toml", b"+++")],
    ids=["yaml", "toml"],
)
def test_metadata_leaf_remove_owns_only_its_block(
    format_name: str, delimiter: bytes
) -> None:
    physical = Path("guide.md")
    document = VfsPath.parse("guide.md")
    metadata = VfsPath.parse(f"guide.md/@frontmatter.{format_name}")
    block = delimiter + b"\nkey = 'After'\n" + delimiter + b"\n"
    base = Snapshot({physical: block + b"# Guide\n\nOriginal body.\n"})

    tx, _ = plan(base, (Remove(target=metadata),))
    committed, live = commit(base, tx)
    assert live.files[physical] == b"# Guide\n\nOriginal body.\n"
    committed.verify_applied(live)
    children = VfsDraft(FileSystem(live)).list_children(document, include_ignored=True)
    assert not any(entry.kind is VfsEntryKind.FRONTMATTER for entry in children)

    independent = Snapshot(
        {physical: live.files[physical].replace(b"Original", b"Changed")}
    )
    restored = publish(independent, committed.prepare_undo(independent).inverse)
    assert restored.files[physical] == base.files[physical].replace(
        b"Original", b"Changed"
    )


@pytest.mark.parametrize("container", ["absent", "directory", "opaque"])
def test_metadata_destination_needs_an_existing_document(container: str) -> None:
    path = Path("guide.bin" if container == "opaque" else "guide.md")
    base = Snapshot(
        {path: b"\xff"} if container == "opaque" else {},
        frozenset({path}) if container == "directory" else frozenset(),
    )
    metadata = VfsPath.parse(f"{path}/@frontmatter.yaml")
    draft = VfsDraft(FileSystem(base))
    if container == "opaque":
        with pytest.raises(ConflictError) as resolve_error:
            draft.resolve(metadata)
        assert resolve_error.value.reason == Reason.MISSING
    else:
        assert draft.resolve(metadata) is None
    with pytest.raises(ConflictError) as error:
        draft.resolve_destination(metadata)
    assert error.value.reason == Reason.MISSING
    with pytest.raises(ConflictError) as error:
        plan(
            base, (Insert(content="key: value", destination=VfsDestination(metadata)),)
        )
    assert error.value.reason == Reason.MISSING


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
        {Path("guide.md"): f"{delimiter}\nkey = 1\n{delimiter}\n# Guide\n".encode()}
    )
    metadata = VfsPath.parse(f"guide.md/@frontmatter.{attempted}")
    draft = VfsDraft(FileSystem(base))
    assert draft.resolve(metadata) is None
    with pytest.raises(ConflictError) as error:
        draft.resolve_destination(metadata)
    assert error.value.reason == Reason.OCCUPIED
    with pytest.raises(ConflictError) as error:
        plan(base, (Insert(content="key = 2", destination=VfsDestination(metadata)),))
    assert error.value.reason == Reason.OCCUPIED


def test_metadata_insert_cannot_select_a_sibling() -> None:
    base = Snapshot({Path("guide.md"): b"# Guide\n"})
    metadata = VfsPath.parse("guide.md/@frontmatter.yaml")
    with pytest.raises(ConflictError) as error:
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
    assert error.value.reason == Reason.CONSTRAINT


@pytest.mark.parametrize("moving", [True, False], ids=["move", "insert"])
def test_destination_uses_the_reviewed_third_same_name_sibling(moving: bool) -> None:
    path = Path("guide.md")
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
    tx, tx_cand = plan(base, (operation,))
    if moving:
        assert tx_cand.effects.resolved_moves == (
            ResolvedMove(
                kind=MoveKind.MOVE_SECTION, source=source, destination=destination
            ),
        )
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
    path = Path("guide.md")
    base = Snapshot(
        {
            path: b"# Guide\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n\n## Notes\n\nThird.\n"
        }
    )
    destination = VfsDestination(
        path_to_vfs(path).child(VfsPathPart.heading("Guide", 1)),
        VfsPathPart.heading("Notes", 2, occurrence=occurrence),
    )
    with pytest.raises(ConflictError) as error:
        plan(base, (Insert(content="## Added\n", destination=destination),))
    assert error.value.reason == reason


def test_group_move_keeps_the_original_numbered_sibling_after_detach() -> None:
    path, receiver = Path("guide.md"), Path("first.md")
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
    tx, tx_cand = plan(base, operations)
    move = tx_cand.effects.resolved_moves[1]
    assert isinstance(move, ResolvedMove)
    assert move.destination.before == VfsPathPart.heading("Notes", 2, occurrence=1)
    assert move.original_anchor == VfsPath.parse("guide.md/# Guide/## Notes[2]")
    with pytest.raises(ConflictError) as error:
        tx.revalidate(Snapshot({path: heading + first + third + setup}))
    assert error.value.reason == Reason.AMBIGUOUS
    validated = tx.revalidate(base)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    live = publish(base, validated.candidate)
    assert live.files[path].index(b"Configure.") < live.files[path].index(b"Second.")
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base


def _assert_group_move_parent(
    base: Snapshot,
    guide: Path,
    drifted: Snapshot,
    moves: tuple[Move, ...],
    *,
    original: VfsPath,
    expected_dest: VfsPath,
    ordered_pair: tuple[str, str] | None = None,
) -> None:
    tx, tx_cand = plan(base, moves)
    resolved = tx_cand.effects.resolved_moves[-1]
    assert isinstance(resolved, ResolvedMove)
    assert resolved.destination.path == expected_dest
    assert resolved.original_anchor == original
    with pytest.raises(ConflictError) as error:
        tx.revalidate(drifted)
    assert error.value.reason == Reason.AMBIGUOUS
    committed, live = commit(base, tx)
    original_second = VfsDraft(FileSystem(live)).read_text(resolved.destination.path)
    assert "Configure." in original_second
    if ordered_pair is not None:
        first_text, second_text = ordered_pair
        assert original_second.index(first_text) < original_second.index(second_text)
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base
    assert guide in live.files


@pytest.mark.parametrize(
    (
        "variant",
        "nested",
        "move_specs",
        "original_str",
        "expected_dest_str",
        "ordered_pair",
    ),
    [
        (
            "append",
            False,
            (
                ("guide.md/# Guide[1]", "first.md", None),
                ("guide.md/# Donor/## Setup", "guide.md/# Guide[2]", None),
            ),
            "guide.md/# Guide[2]",
            "guide.md/# Guide[1]",
            None,
        ),
        (
            "repeated-ancestor",
            True,
            (
                ("guide.md/# Guide[1]", "first.md", None),
                ("guide.md/# Donor/### Setup", "guide.md/# Guide[2]/## Details", None),
            ),
            "guide.md/# Guide[2]/## Details",
            "guide.md/# Guide[1]/## Details",
            None,
        ),
        (
            "new-sibling",
            False,
            (
                ("guide.md/# Guide[1]", "first.md", None),
                ("guide.md/# Donor/## Later", "guide.md/# Guide[2]", None),
                ("guide.md/# Donor/## Setup", "guide.md/# Guide[2]", "Later"),
            ),
            "guide.md/# Guide[2]",
            "guide.md/# Guide[1]",
            ("Configure.", "Land first."),
        ),
        (
            "now-unique",
            False,
            (
                ("guide.md/# Guide[1]", "first.md", None),
                ("guide.md/# Guide[3]", "third.md", None),
                ("guide.md/# Donor/## Setup", "guide.md/# Guide[2]", None),
            ),
            "guide.md/# Guide[2]",
            "guide.md/# Guide",
            None,
        ),
    ],
    ids=["append", "repeated-ancestor", "new-sibling", "now-unique"],
)
def test_group_move_keeps_original_parent_after_renumbering(
    variant: str,
    nested: bool,
    move_specs: tuple[tuple[str, str, str | None], ...],
    original_str: str,
    expected_dest_str: str,
    ordered_pair: tuple[str, str] | None,
) -> None:
    del variant
    guide = Path("guide.md")
    if nested:
        heading = b"# Guide\n\n## Details\n\n"
        first, second, third = (
            heading + body + b"\n\n" for body in (b"First.", b"Second.", b"Third.")
        )
        donor = b"# Donor\n\n### Setup\n\nConfigure.\n\n## Later\n\nLand first.\n"
    else:
        first, second, third = (
            b"# Guide\n\n" + body + b"\n\n"
            for body in (b"First.", b"Second.", b"Third.")
        )
        donor = b"# Donor\n\n## Setup\n\nConfigure.\n\n## Later\n\nLand first.\n"
    moves = tuple(
        Move(
            source=VfsPath.parse(src),
            destination=VfsDestination(
                VfsPath.parse(dst),
                VfsPathPart.heading(before, 2) if before is not None else None,
            ),
        )
        for src, dst, before in move_specs
    )
    _assert_group_move_parent(
        Snapshot({guide: first + second + third + donor}),
        guide,
        Snapshot({guide: first + third + second + donor}),
        moves,
        original=VfsPath.parse(original_str),
        expected_dest=VfsPath.parse(expected_dest_str),
        ordered_pair=ordered_pair,
    )


@pytest.mark.parametrize("before", [False, True], ids=["append", "missing-sibling"])
def test_group_move_refuses_explicit_parent_moved_out_of_file(before: bool) -> None:
    guide = Path("guide.md")
    base = Snapshot(
        {
            guide: b"# Guide\n\nFirst.\n\n# Guide\n\nSecond.\n\n## Later\n\nStays.\n\n# Donor\n\n## Setup\n"
        }
    )
    parent = VfsPath.parse("guide.md/# Guide[1]")
    moves = (
        Move(source=parent, destination=VfsDestination(VfsPath.parse("first.md"))),
        Move(
            source=VfsPath.parse("guide.md/# Donor/## Setup"),
            destination=VfsDestination(
                parent, VfsPathPart.heading("Later", 2) if before else None
            ),
        ),
    )
    with pytest.raises(ConflictError) as error:
        plan(base, moves)
    assert error.value.reason == Reason.MODIFIED


@pytest.mark.parametrize(
    ("anchor", "reason"),
    [("Notes[2]", Reason.MODIFIED), ("Notes", Reason.AMBIGUOUS)],
    ids=["removed-numbered", "ambiguous-unnumbered"],
)
def test_group_move_does_not_reinterpret_a_lost_or_ambiguous_anchor(
    anchor: str, reason: Reason
) -> None:
    guide = Path("guide.md")
    notes = b"# Guide\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n\n## Setup\n"
    if anchor == "Notes[2]":
        notes = notes.replace(b"## Setup", b"## Notes\n\nThird.\n\n## Setup")
    operations = (
        Move(
            source=VfsPath.parse("guide.md/# Guide/## Notes[2]"),
            destination=VfsDestination(VfsPath.parse("second.md")),
        ),
        Move(
            source=VfsPath.parse("guide.md/# Guide/## Setup"),
            destination=VfsDestination(
                VfsPath.parse("guide.md/# Guide"),
                VfsPath.parse(f"guide.md/## {anchor}").parts[-1],
            ),
        ),
    )
    with pytest.raises(ConflictError) as error:
        plan(Snapshot({guide: notes}), operations)
    assert error.value.reason == reason


def test_group_move_can_anchor_before_an_earlier_insertion() -> None:
    donor, receiver = Path("donor.md"), Path("guide.md")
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


@pytest.mark.parametrize(
    ("format_name", "delimiter"),
    [("yaml", b"---"), ("toml", b"+++")],
    ids=["yaml", "toml"],
)
def test_metadata_update_reports_each_occurrence_but_owns_the_block(
    format_name: str, delimiter: bytes
) -> None:
    path = Path("guide.md")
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
    with pytest.raises(ConflictError) as error:
        tx.revalidate(Snapshot({path: block.replace(b'"A"', b'"B"', 1) + body}))
    assert error.value.reason == Reason.MODIFIED
    with pytest.raises(ConflictError) as error:
        plan(base, (replace(update, new=f'"B"\n{delimiter.decode()}\n'),))
    assert error.value.reason == Reason.CONSTRAINT
    validated = tx.revalidate(base)
    assert validated.candidate.effects.replacements == expected
    assert len(validated.candidate.effects.write_set) == 1
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    live = publish(base, validated.candidate)
    assert live.files[path] == block.replace(b'"A"', b'"B"') + body
    independent = Snapshot(
        {path: live.files[path].replace(b"Original.", b"Independent.")}
    )
    assert publish(independent, committed.prepare_undo(independent).inverse).files[
        path
    ] == block + body.replace(b"Original.", b"Independent.")


def test_virtual_move_pins_the_basename_inside_an_existing_directory() -> None:
    source, folder = Path("guide.md"), Path("archive.md")
    raw = b"# Guide\n"
    base = Snapshot({source: raw}, frozenset({folder}))
    operation = Move(
        source=VfsPath.parse("guide.md"),
        destination=VfsDestination(VfsPath.parse("archive.md")),
    )
    tx, tx_cand = plan(base, (operation,))
    assert tx_cand.effects.resolved_moves == (
        ResolvedMove(
            kind=MoveKind.RELOCATE,
            source=operation.source,
            destination=VfsDestination(VfsPath.parse("archive.md/guide.md")),
        ),
    )
    occupied = Snapshot(dict(base.files) | {folder / source.name: b"# Already there\n"})
    with pytest.raises(ConflictError) as error:
        tx.revalidate(occupied)
    assert error.value.reason == Reason.OCCUPIED
    committed, live = commit(base, tx)
    assert live.files == {folder / source.name: raw}
    assert publish(live, committed.prepare_undo(live).inverse) == base
