"""Tests for section transfers, copies, reorders, relocations, and grouped lifecycles."""

from pathlib import Path

import pytest

from mdrefit.domain.intents import Insert, Move, MoveKind, ResolvedMove
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.engine import CommitCandidate, plan, propose
from mdrefit.errors import ConflictError, Reason
from mdrefit.storage.filesystem import (
    FileSystem,
    FsEntry,
    FsMove,
    Snapshot,
    WriteDependency,
    path_to_vfs,
    verify_fs_relocation,
)
from mdrefit.storage.workspace import FileIdentity

from .support import commit, move_file, publish, snapshot_evidence


def test_candidate_keeps_logical_effects_separate_through_undo() -> None:
    donor, receiver = Path("guide.md"), Path("tutorials.md")
    base = Snapshot({donor: b"## Setup\n\nInstructions.\n"})
    source = path_to_vfs(donor).child(VfsPathPart.heading("Setup", 2))
    move = Move(source=source, destination=VfsDestination(path_to_vfs(receiver)))
    tx, tx_cand = plan(base, (move,))
    reviewed = tx_cand
    assert isinstance(reviewed, CommitCandidate)
    assert not hasattr(reviewed.effects, "batch")
    assert reviewed.batch.dependencies == (
        WriteDependency(donor=donor, receiver=receiver),
    )

    independent = b"Introduction.\n\n"
    current = Snapshot({donor: independent + base.files[donor]})
    validated = tx.revalidate(current)
    assert reviewed.batch.files != validated.candidate.batch.files
    assert tx_cand is reviewed
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    live = publish(current, validated.candidate)
    result = committed.prepare_undo(live).inverse
    assert result.batch.dependencies == (
        WriteDependency(donor=receiver, receiver=donor),
    )
    assert publish(live, result) == current
    assert tx_cand is reviewed


@pytest.mark.parametrize("directory", [False, True], ids=["document", "directory"])
def test_reviewed_vacant_rename_never_becomes_another_move(directory: bool) -> None:
    source, target = Path("guide.md"), Path("manual.md")
    base = Snapshot({source: b"# Guide\n"})
    move = Move(
        source=path_to_vfs(source),
        destination=VfsDestination(path_to_vfs(target)),
    )
    tx, tx_cand = plan(base, (move,))
    reviewed = tx_cand
    live = (
        Snapshot(base.files, frozenset({target}))
        if directory
        else Snapshot(dict(base.files) | {target: b"# Manual\n"})
    )
    with pytest.raises(ConflictError) as exc:
        tx.revalidate(live)
    assert exc.value.reason == Reason.OCCUPIED
    assert tx_cand is reviewed


@pytest.mark.parametrize(
    "receiver_after",
    [None, b"## FAQ\n\nAltered.\n"],
    ids=["missing", "replaced"],
)
def test_copy_inserts_duplicate_section_without_cancelling(
    receiver_after: bytes | None,
) -> None:
    donor = Path("guide.md")
    receiver = Path("faq.md")
    source = path_to_vfs(donor).child(VfsPathPart.heading("FAQ", 2))
    raw = b"## FAQ\n\nAnswers.\n"
    base = Snapshot({donor: raw, receiver: raw})
    tx, tx_cand = plan(
        base,
        (
            Insert(
                content=source,
                destination=VfsDestination(path_to_vfs(receiver)),
            ),
        ),
    )
    assert len(tx_cand.batch.files) == 1
    assert tx_cand.batch.files[0].after == raw + raw
    committed, live = commit(base, tx)
    assert live.files[receiver] == raw + raw
    drifted_files = {donor: raw}
    if receiver_after is not None:
        drifted_files[receiver] = receiver_after
    with pytest.raises(ConflictError) as exc:
        committed.prepare_undo(Snapshot(drifted_files))
    assert exc.value.reason == Reason.AMBIGUOUS
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_copy_fresh_into_inferred_parent_and_undo_preserves_empty_file() -> None:
    donor = Path("a.md")
    receiver = Path("b.md")
    raw = b"## FAQ\n\nAnswers.\n"
    base = Snapshot({donor: raw, receiver: b"# Guide\n\n"})
    tx, tx_cand = plan(
        base,
        (
            Insert(
                content=path_to_vfs(donor).child(VfsPathPart.heading("FAQ", 2)),
                destination=VfsDestination(path_to_vfs(receiver)),
            ),
        ),
    )
    assert publish(base, tx_cand).files[receiver] == b"# Guide\n\n" + raw
    base = Snapshot({donor: raw, receiver: b""})
    tx, tx_cand = plan(
        base,
        (
            Insert(
                content=path_to_vfs(donor).child(VfsPathPart.heading("FAQ", 2)),
                destination=VfsDestination(path_to_vfs(receiver)),
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files


def test_reorder_same_file_and_reject_occupied_donor_gap() -> None:
    path = Path("guide.md")
    base = Snapshot(
        {
            path: b"# Guide\n\n## One\n\nText one.\n\n## Two\n\nText two.\n\n## Three\n\nText three.\n"
        }
    )
    parent = path_to_vfs(path).child(VfsPathPart.heading("Guide", 1))
    operation = Move(
        source=parent.child(VfsPathPart.heading("Two", 2)),
        destination=VfsDestination(parent, VfsPathPart.heading("One", 2)),
    )
    tx, _ = plan(base, (operation,))
    committed, live = commit(base, tx)
    assert (
        live.files[path]
        == b"# Guide\n\n## Two\n\nText two.\n\n## One\n\nText one.\n\n## Three\n\nText three.\n"
    )
    edited = Snapshot(
        {path: live.files[path].replace(b"Text three.", b"Updated three.")}
    )
    assert publish(edited, committed.prepare_undo(edited).inverse).files[
        path
    ] == base.files[path].replace(b"Text three.", b"Updated three.")
    occupied = Snapshot(
        {path: live.files[path].replace(b"## Three", b"## Extra\n\nOther.\n\n## Three")}
    )
    committed.verify_applied(occupied)
    with pytest.raises(ConflictError) as exc:
        committed.prepare_undo(occupied)
    assert exc.value.reason == Reason.OCCUPIED


@pytest.mark.parametrize("placement", ["sibling", "parent"])
def test_move_refuses_repeated_destination_reordered_after_preview(
    placement: str,
) -> None:
    donor, receiver = Path("donor.md"), Path("guide.md")
    subtree = b"## Setup\n\nConfigure.\n"
    if placement == "sibling":
        prefix = b"# Guide\n\n"
        first, second = b"## Notes\n\nFirst.\n\n", b"## Notes\n\nSecond.\n\n"
        destination = VfsDestination(
            VfsPath.parse("guide.md/# Guide"),
            VfsPathPart.heading("Notes", 2, occurrence=2),
        )
    else:
        prefix = b""
        first, second = b"# Guide\n\nFirst.\n\n", b"# Guide\n\nSecond.\n\n"
        destination = VfsDestination(VfsPath.parse("guide.md/# Guide[2]"))
    base = Snapshot({donor: subtree, receiver: prefix + first + second})
    move = Move(source=VfsPath.parse("donor.md/## Setup"), destination=destination)
    tx, tx_cand = plan(base, (move,))
    reviewed = tx_cand
    drifted = Snapshot({donor: subtree, receiver: prefix + second + first})
    with pytest.raises(ConflictError) as error:
        tx.revalidate(drifted)
    assert error.value.reason == Reason.AMBIGUOUS
    assert tx_cand is reviewed

    committed, applied = commit(base, tx)
    text = applied.files[receiver]
    if placement == "sibling":
        assert (
            text.index(b"First.") < text.index(b"Configure.") < text.index(b"Second.")
        )
    else:
        assert (
            text.index(b"First.") < text.index(b"Second.") < text.index(b"Configure.")
        )
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


def test_move_allows_receiver_drift_with_unrelated_repeated_headings() -> None:
    donor, receiver = Path("donor.md"), Path("guide.md")
    unrelated = b"# Other\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n\n"
    guide = b"# Guide\n\n## End\n\nKeep.\n"
    subtree = b"## Setup\n\nConfigure.\n"
    base = Snapshot({donor: subtree, receiver: unrelated + guide})
    destination = VfsDestination(
        VfsPath.parse("guide.md/# Guide"), VfsPathPart.heading("End", 2)
    )
    move = Move(source=VfsPath.parse("donor.md/## Setup"), destination=destination)
    tx, _ = plan(base, (move,))
    changed = unrelated.replace(b"First.", b"An unrelated edit.")
    drifted = Snapshot({donor: subtree, receiver: changed + guide})
    committed, applied = commit(drifted, tx)
    assert applied.files[receiver].startswith(changed)
    assert applied.files[receiver].index(b"Configure.") < applied.files[receiver].index(
        b"Keep."
    )
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == drifted


def test_transfer_preserves_independent_edits_and_rejects_modified_subtree() -> None:
    source = Path("guide.md")
    receiver = Path("tutorial.md")
    base = Snapshot(
        {source: b"Intro.\n\n## Setup\n\nInstructions.\n\n### Child\n\nMore.\n"}
    )
    operation = Move(
        source=path_to_vfs(source).child(VfsPathPart.heading("Setup", 2)),
        destination=VfsDestination(path_to_vfs(receiver)),
    )
    tx, _ = plan(base, (operation,))
    newer = Snapshot(
        {source: base.files[source].replace(b"Intro.", b"Another introduction.")}
    )
    committed, live = commit(newer, tx)
    assert live.files[source] == b"Another introduction.\n\n"
    assert live.files[receiver] == b"# Setup\n\nInstructions.\n\n## Child\n\nMore.\n"
    assert publish(live, committed.prepare_undo(live).inverse).files == newer.files
    modified = Snapshot(
        dict(live.files)
        | {receiver: live.files[receiver].replace(b"Instructions.", b"Edited.")}
    )
    with pytest.raises(ConflictError) as exc:
        committed.prepare_undo(modified)
    assert exc.value.reason == Reason.MODIFIED


def test_preview_pins_existing_move_forms_in_request_order() -> None:
    source, target = Path("guide.md"), Path("docs/manual.md")
    base = Snapshot(
        {source: b"# Guide\n\n## Setup\n\n## Use\n\n## End\n"},
        frozenset({target.parent}),
    )
    _relocate, relocate_cand = plan(base, (move_file(source, target),))
    assert relocate_cand.effects.resolved_moves == (
        ResolvedMove(
            kind=MoveKind.RELOCATE,
            source=path_to_vfs(source),
            destination=VfsDestination(path_to_vfs(target)),
        ),
    )
    with pytest.raises(ConflictError) as self_err:
        plan(base, (move_file(source, source),))
    assert self_err.value.reason is Reason.CONSTRAINT

    guide = path_to_vfs(source).child(VfsPathPart.heading("Guide", 1))
    setup, use = (
        guide.child(VfsPathPart.heading(title, 2)) for title in ("Setup", "Use")
    )
    end = VfsPathPart.heading("End", 2)
    moves = (
        Move(source=setup, destination=VfsDestination(guide, end)),
        Move(source=use, destination=VfsDestination(path_to_vfs(source))),
    )
    tx, tx_cand = plan(base, moves)
    assert tx_cand.effects.resolved_moves == (
        ResolvedMove(
            kind=MoveKind.MOVE_SECTION,
            source=setup,
            destination=VfsDestination(guide, end),
            original_anchor=guide.child(end),
        ),
        ResolvedMove(
            kind=MoveKind.MOVE_SECTION, source=use, destination=VfsDestination(guide)
        ),
    )
    assert (
        tx.revalidate(base).candidate.effects.resolved_moves
        == tx_cand.effects.resolved_moves
    )
    with pytest.raises(ConflictError) as error:
        plan(Snapshot({source: b"# Guide\n"}), moves)
    assert error.value.reason == Reason.MISSING


def test_transfer_preserves_levels_within_h6_without_depth_warnings() -> None:
    donor, receiver, unrelated = map(Path, ("donor.md", "receiver.md", "unrelated.md"))
    base = Snapshot(
        {
            donor: b"## One\n\n###### Child\n\n## Two\n",
            receiver: b"# Receiver\n\n",
            unrelated: b"## Unrelated\n",
        }
    )
    slot = VfsDestination(
        path_to_vfs(receiver).child(VfsPathPart.heading("Receiver", 1))
    )
    tx, tx_cand = plan(
        base,
        tuple(
            Move(
                source=path_to_vfs(donor).child(VfsPathPart.heading(title, 2)),
                destination=slot,
            )
            for title in ("One", "Two")
        ),
    )
    validated = tx.revalidate(base)
    assert tx_cand.effects.warnings == ()
    assert validated.candidate.effects.warnings == ()
    live = publish(base, validated.candidate)
    assert live.files[receiver] == b"# Receiver\n\n## One\n\n###### Child\n\n## Two\n"
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_relocate_directory_with_opaque_asset_and_empty_directory() -> None:
    source = Path("docs/tutorials")
    destination = Path("learning")
    base = Snapshot(
        {source / "guide.md": b"# Guide\n", source / "image.png": b"\x00\xff"},
        frozenset({source, source / "empty"}),
    )
    tx, tx_cand = plan(base, (move_file(source, destination),), repair_links=True)
    assert not tx_cand.batch.files
    assert len(tx_cand.batch.relocations) == 1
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
    with pytest.raises(ConflictError) as exc:
        committed.verify_applied(Snapshot(live.files, frozenset({destination})))
    assert exc.value.reason == Reason.MODIFIED
    assert publish(live, committed.prepare_undo(live).inverse) == newer
    with pytest.raises(ConflictError) as exc:
        committed.prepare_undo(
            Snapshot(
                dict(live.files) | {source / "new.md": b"occupied"}, live.directories
            )
        )
    assert exc.value.reason == Reason.OCCUPIED


@pytest.mark.parametrize(
    ("name", "files", "directories"),
    [
        ("guide.md", {Path("guide.md"): b"# Guide\n"}, frozenset[Path]()),
        ("docs", dict[Path, bytes](), frozenset({Path("docs")})),
        ("docs", {Path("docs/guide.md"): b"# Guide\n"}, frozenset[Path]()),
    ],
    ids=["file", "empty-directory", "implicit-directory"],
)
def test_exact_physical_self_move_is_rejected(
    name: str, files: dict[Path, bytes], directories: frozenset[Path]
) -> None:
    path = Path(name)
    base = Snapshot(files, directories)
    missing = Snapshot({})
    operation = move_file(path, path)
    with pytest.raises(ConflictError) as error:
        plan(base, (operation,))
    assert error.value.reason is Reason.CONSTRAINT
    with pytest.raises(ConflictError) as missing_err:
        plan(missing, (operation,))
    assert missing_err.value.reason is Reason.MISSING


def test_draft_round_trip_cancels_but_public_batch_is_rejected() -> None:
    old, new, index = Path("guide.md"), Path("moved.md"), Path("index.md")
    base = Snapshot({old: b"# Guide\n", index: b"[Guide](guide.md)\n"})
    moves = (move_file(old, new), move_file(new, old))
    cancelled, _ = propose(base, moves, repair_links=True)
    assert not cancelled.effects.write_set
    assert not cancelled.batch.relocations
    assert not cancelled.batch.files
    assert publish(base, cancelled) == base
    with pytest.raises(ConflictError) as exc:
        plan(base, moves)
    assert exc.value.reason == Reason.CONSTRAINT


def test_physical_case_only_move_preserves_spelling() -> None:
    old, new = Path("Readme.md"), Path("readme.md")
    base = Snapshot({old: b"# Docs\n"})
    tx, _ = plan(base, (move_file(old, new),))
    committed, live = commit(base, tx)
    assert [path.as_posix() for path in live.files] == ["readme.md"]
    assert [
        path.as_posix()
        for path in publish(live, committed.prepare_undo(live).inverse).files
    ] == ["Readme.md"]


@pytest.mark.parametrize(
    ("ordered_moves", "middle", "remaining"),
    [
        (
            [("Alpha", "alpha.md"), ("Charlie", "receiver.md"), ("Bravo", "bravo.md")],
            "",
            b"# Guide\n\n",
        ),
        (
            [("Charlie", "receiver.md"), ("Bravo", "receiver.md")],
            "",
            b"# Guide\n\n## Alpha\n\nFirst.\n",
        ),
        (
            [("Charlie", "receiver.md"), ("Bravo/### Child", "child.md")],
            "### Child\n\n#### Leaf\n\nKeep.\n\n",
            b"# Guide\n\n## Alpha\n\nFirst.\n\n## Bravo\n\nSecond.\n\n",
        ),
        (
            [("Charlie", "charlie.md"), ("Bravo/### Child/#### Leaf", "leaf.md")],
            "### Child\n\n#### Leaf\n\nKeep.\n\n",
            b"# Guide\n\n## Alpha\n\nFirst.\n\n## Bravo\n\nSecond.\n\n### Child\n\n",
        ),
        (
            [("Charlie", "receiver.md")],
            "",
            b"# Guide\n\n## Alpha\n\nFirst.\n\n## Bravo\n\nSecond.\n",
        ),
    ],
    ids=["mixed", "ordinary-only", "tail-ancestor", "tail-owner", "single-cleanup"],
)
def test_group_tail_cleanup_preserves_exact_lifecycle(
    ordered_moves: list[tuple[str, str]], middle: str, remaining: bytes
) -> None:
    guide, receiver = Path("guide.md"), Path("receiver.md")
    base = Snapshot(
        {
            guide: (
                f"# Guide\n\n## Alpha\n\nFirst.\n\n## Bravo\n\nSecond.\n\n{middle}"
                "## Charlie\n\nLast.\n"
            ).encode(),
            receiver: b"# Receiver\n",
        }
    )
    moves = tuple(
        Move(
            source=VfsPath.parse(f"guide.md/# Guide/## {source}"),
            destination=VfsDestination(VfsPath.parse(destination)),
        )
        for source, destination in ordered_moves
    )
    tx, tx_cand = plan(base, moves)
    validated = tx.revalidate(base)
    assert validated.candidate.batch == tx_cand.batch
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    applied = publish(base, validated.candidate)
    committed.verify_applied(applied)
    assert applied.files[guide] == remaining
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


@pytest.mark.parametrize("destination", ["receiver.md", "charlie.md"])
@pytest.mark.parametrize(
    "repeated_ancestor", [False, True], ids=["sibling", "ancestor"]
)
def test_donor_tail_cleanup_uses_the_surviving_section_address(
    destination: str, repeated_ancestor: bool
) -> None:
    guide, receiver, index = Path("guide.md"), Path("receiver.md"), Path("index.md")
    child = b"### Keep\n\n" if repeated_ancestor else b""
    first, second = (
        b"## Notes\n\nFirst.\n\n",
        b"## Notes\n\n" + child + b"Second: [First](#notes).\n",
    )
    remaining = second.replace(b"(#notes)", b"(first.md#notes)")
    charlie = "### Charlie" if repeated_ancestor else "## Charlie"
    base = Snapshot(
        {
            guide: first + second + f"\n{charlie}\n\nThird.\n".encode(),
            receiver: b"# Receiver\n",
            index: b"[First](guide.md#notes) and [Second](guide.md#notes-1).\n",
        }
    )
    source = f"## Notes[2]/{charlie}" if repeated_ancestor else charlie
    moves = (
        Move(
            source=VfsPath.parse(f"guide.md/{source}"),
            destination=VfsDestination(VfsPath.parse(destination)),
        ),
        Move(
            source=VfsPath.parse("guide.md/## Notes[1]"),
            destination=VfsDestination(VfsPath.parse("first.md")),
        ),
    )
    tx, tx_cand = plan(base, moves, repair_links=True)
    validated = tx.revalidate(base)
    assert validated.candidate.batch == tx_cand.batch
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    applied = publish(base, validated.candidate)
    committed.verify_applied(applied)
    assert applied.files[guide] == remaining
    assert (
        applied.files[index]
        == b"[First](first.md#notes) and [Second](guide.md#notes).\n"
    )
    assert publish(applied, committed.prepare_undo(applied).inverse) == base
    drifted = Snapshot(
        dict(applied.files) | {guide: remaining.replace(b"Second:", b"Changed:")}
    )
    with pytest.raises(ConflictError) as exc:
        committed.verify_applied(drifted)
    assert exc.value.reason == Reason.AMBIGUOUS
    with pytest.raises(ConflictError) as exc:
        committed.prepare_undo(drifted)
    assert exc.value.reason == Reason.AMBIGUOUS


def test_donor_tail_cleanup_leaves_a_new_interior_separator_intact() -> None:
    guide = Path("guide.md")
    alpha = b"## Alpha\n\nFirst.\n\n"
    bravo = b"## Bravo\n\nSecond.\n\n"
    base = Snapshot({guide: alpha + bravo + b"## Charlie\n\nThird.\n"})
    moves = (
        Move(
            source=VfsPath.parse("guide.md/## Charlie"),
            destination=VfsDestination(VfsPath.parse("charlie.md")),
        ),
        Move(
            source=VfsPath.parse("guide.md/## Alpha"),
            destination=VfsDestination(path_to_vfs(guide)),
        ),
    )
    tx, _ = plan(base, moves)
    committed, applied = commit(base, tx)
    assert applied.files[guide] == bravo + alpha
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


@pytest.mark.parametrize("extract_extra", [False, True], ids=["ordinary", "mixed"])
@pytest.mark.parametrize("repair_on_tail", [False, True], ids=["plain", "link"])
def test_receiver_separator_retry_uses_its_final_range(
    extract_extra: bool, repair_on_tail: bool
) -> None:
    donor, receiver = Path("donor.md"), Path("receiver.md")
    tail = b"[Second](donor.md#charlie)." if repair_on_tail else b"Second."
    base = Snapshot(
        {
            donor: b"## Charlie\n\nCharlie.\n\n## Notes\n\nInserted.\n\n## Extra\n\nExtra.\n",
            receiver: b"## Notes\n\nFirst.\n\n## Notes\n\n" + tail,
        }
    )
    moves = (
        Move(
            source=VfsPath.parse("donor.md/## Charlie"),
            destination=VfsDestination(path_to_vfs(receiver)),
        ),
        Move(
            source=VfsPath.parse("donor.md/## Notes"),
            destination=VfsDestination(
                path_to_vfs(receiver), VfsPathPart.heading("Notes", 2, occurrence=1)
            ),
        ),
    )
    if extract_extra:
        moves += (
            Move(
                source=VfsPath.parse("donor.md/## Extra"),
                destination=VfsDestination(VfsPath.parse("extra.md")),
            ),
        )
    tx, tx_cand = plan(base, moves, repair_links=True)
    validated = tx.revalidate(base)
    assert validated.candidate.batch == tx_cand.batch
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    applied = publish(base, validated.candidate)
    repaired = tail.replace(b"donor.md#charlie", b"receiver.md#charlie")
    assert applied.files[receiver] == (
        b"## Notes\n\nInserted.\n\n## Notes\n\nFirst.\n\n## Notes\n\n"
        + repaired
        + b"\n## Charlie\n\nCharlie.\n\n"
    )
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base

    observed = applied.files[receiver]
    drifted = Snapshot(
        dict(applied.files)
        | {receiver: observed.replace(repaired + b"\n", repaired + b"\n\n")}
    )
    with pytest.raises(ConflictError) as error:
        committed.verify_applied(drifted)
    assert error.value.reason == Reason.AMBIGUOUS


def test_receiver_separator_retry_keeps_independent_prose_but_requires_its_line() -> (
    None
):
    donor, receiver = Path("donor.md"), Path("receiver.md")
    base = Snapshot(
        {donor: b"## Charlie\n\nCharlie.\n", receiver: b"## Notes\n\nLast."}
    )
    move = Move(
        source=VfsPath.parse("donor.md/## Charlie"),
        destination=VfsDestination(path_to_vfs(receiver)),
    )
    tx, _ = plan(base, (move,))
    committed, applied = commit(base, tx)
    observed = applied.files[receiver]
    independent = Snapshot(
        dict(applied.files) | {receiver: observed.replace(b"Last.", b"Added.\n\nLast.")}
    )
    committed.verify_applied(independent)
    assert publish(independent, committed.prepare_undo(independent).inverse).files == {
        donor: base.files[donor],
        receiver: b"## Notes\n\nAdded.\n\nLast.",
    }
    drifted = Snapshot(
        dict(applied.files) | {receiver: observed.replace(b"Last.", b"Changed.")}
    )
    with pytest.raises(ConflictError) as error:
        committed.verify_applied(drifted)
    assert error.value.reason == Reason.AMBIGUOUS
    with pytest.raises(ConflictError) as exc:
        committed.prepare_undo(drifted)
    assert exc.value.reason == Reason.AMBIGUOUS


def test_grouped_split_and_merge_one_final_change_per_path() -> None:
    donor, first, second = Path("guide.md"), Path("one.md"), Path("two.md")
    base = Snapshot({donor: b"Intro.\n\n## One\n\nFirst.\n\n## Two\n\nSecond.\n"})
    moves = tuple(
        Move(
            source=path_to_vfs(donor).child(VfsPathPart.heading(title, 2)),
            destination=VfsDestination(path_to_vfs(dest)),
        )
        for title, dest in (("One", first), ("Two", second))
    )
    tx, _ = plan(base, moves)
    validated = tx.revalidate(base)
    assert len(validated.candidate.batch.files) == 3
    assert [
        (item.donor, item.receiver) for item in validated.candidate.batch.dependencies
    ] == [
        (donor, first),
        (donor, second),
    ]
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    split = publish(base, validated.candidate)
    assert split.files == {
        donor: b"Intro.\n\n",
        first: b"# One\n\nFirst.\n\n",
        second: b"# Two\n\nSecond.\n",
    }
    edited = Snapshot(
        dict(split.files) | {first: split.files[first] + b"# Independent\n\nOther.\n"}
    )
    committed.verify_applied(edited)
    rewritten = edited.files[first].replace(b"First.", b"Changed.")
    blocked = Snapshot(dict(edited.files) | {first: rewritten})
    with pytest.raises(ConflictError) as error:
        committed.prepare_undo(blocked)
    assert error.value.reason == Reason.MODIFIED
    assert blocked.files == dict(edited.files) | {first: rewritten}
    assert publish(edited, committed.prepare_undo(edited).inverse).files == {
        donor: base.files[donor],
        first: b"# Independent\n\nOther.\n",
    }


@pytest.mark.parametrize("phase", ["retry", "undo"])
def test_split_with_duplicate_parent_uses_current_donor_address(phase: str) -> None:
    donor, child_file, parent_file = map(Path, ("guide.md", "child.md", "parent.md"))
    base = Snapshot(
        {donor: b"# Parent\n\nFirst.\n\n# Parent\n\nSecond.\n\n## Child\n\nChild.\n"}
    )
    moves = (
        Move(
            source=VfsPath(
                (
                    *path_to_vfs(donor).parts,
                    VfsPathPart.heading("Parent", 1, occurrence=2),
                    VfsPathPart.heading("Child", 2),
                )
            ),
            destination=VfsDestination(path_to_vfs(child_file)),
        ),
        Move(
            source=path_to_vfs(donor).child(
                VfsPathPart.heading("Parent", 1, occurrence=1)
            ),
            destination=VfsDestination(path_to_vfs(parent_file)),
        ),
    )
    tx, _ = plan(base, moves)
    committed, live = commit(base, tx)
    assert live.files[donor] == b"# Parent\n\nSecond.\n\n"
    if phase == "retry":
        committed.verify_applied(live)
    else:
        assert publish(live, committed.prepare_undo(live).inverse) == base


def test_group_can_undo_child_added_to_an_earlier_receiver() -> None:
    first, second, receiver = map(Path, ("parent.md", "child.md", "out.md"))
    parent, child = VfsPathPart.heading("Parent", 1), VfsPathPart.heading("Child", 2)
    base = Snapshot({first: b"# Parent\n\nParent.\n", second: b"## Child\n\nChild.\n"})
    moves = (
        Move(
            source=path_to_vfs(first).child(parent),
            destination=VfsDestination(path_to_vfs(receiver)),
        ),
        Move(
            source=path_to_vfs(second).child(child),
            destination=VfsDestination(path_to_vfs(receiver).child(parent)),
        ),
    )
    tx, _ = plan(base, moves)
    committed, live = commit(base, tx)
    assert live.files[receiver] == b"# Parent\n\nParent.\n## Child\n\nChild.\n"
    committed.verify_applied(live)
    edited = Snapshot(
        dict(live.files)
        | {receiver: live.files[receiver].replace(b"Child.", b"Edited.")}
    )
    with pytest.raises(ConflictError) as exc:
        committed.prepare_undo(edited)
    assert exc.value.reason == Reason.MODIFIED
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_retry_ignores_ambiguity_in_inverse_only_donor_gap() -> None:
    donor, receiver = Path("source.md"), Path("out.md")
    base = Snapshot(
        {
            donor: b"Intro.\n\n## Same\n\nFirst.\n\n## Take\n\nMove.\n\n## Same\n\nSecond.\n"
        }
    )
    move = Move(
        source=path_to_vfs(donor).child(VfsPathPart.heading("Take", 2)),
        destination=VfsDestination(path_to_vfs(receiver)),
    )
    tx, _ = plan(base, (move,))
    committed, live = commit(base, tx)
    edited = Snapshot(
        dict(live.files) | {donor: live.files[donor].replace(b"Intro.", b"Edited.")}
    )
    committed.verify_applied(edited)
    with pytest.raises(ConflictError) as error:
        committed.prepare_undo(edited)
    assert error.value.reason == Reason.AMBIGUOUS
    assert publish(live, committed.prepare_undo(live).inverse) == base


@pytest.mark.parametrize(
    ("original", "keep_part"),
    [
        (
            b"## Take\n\nMove this.\n\n## Keep\n\nReviewed.\n",
            VfsPathPart.heading("Keep", 2),
        ),
        (
            b"## Take\n\nMove this.\n\n## Anchor\n\nGap evidence.\n\n"
            b"## Keep\n\nFirst.\n\n## Keep\n\nSecond.\n",
            VfsPathPart.heading("Keep", 2, occurrence=2),
        ),
    ],
    ids=["unique-heading", "ambiguous-sibling"],
)
def test_same_slot_section_move_in_group_is_rejected(
    original: bytes, keep_part: VfsPathPart
) -> None:
    donor, receiver = Path("guide.md"), Path("out.md")
    operations = (
        Move(
            source=path_to_vfs(donor).child(keep_part),
            destination=VfsDestination(path_to_vfs(donor)),
        ),
        Move(
            source=path_to_vfs(donor).child(VfsPathPart.heading("Take", 2)),
            destination=VfsDestination(path_to_vfs(receiver)),
        ),
    )
    with pytest.raises(ConflictError) as exc:
        plan(Snapshot({donor: original}), operations)
    assert exc.value.reason is Reason.CONSTRAINT


@pytest.mark.parametrize(
    ("initial", "inserted"),
    [
        (b"## Notes\n\nFirst.\n\n", "## Notes\n\nSecond.\n"),
        (b"## Notes\n\nSame.\n\n## Other\n\nOther.\n\n", "## Notes\n\nSame.\n\n"),
    ],
    ids=["distinct-duplicate", "identical-duplicate"],
)
def test_duplicate_sibling_after_drift_refuses_undo(
    initial: bytes, inserted: str
) -> None:
    path = Path("guide.md")
    base = Snapshot({path: initial})
    tx, _ = plan(
        base,
        (
            Insert(
                content=inserted,
                destination=VfsDestination(path_to_vfs(path)),
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files
    edited = Snapshot({path: inserted.encode() + live.files[path]})
    with pytest.raises(ConflictError) as error:
        committed.prepare_undo(edited)
    assert error.value.reason == Reason.AMBIGUOUS


@pytest.mark.parametrize(
    ("destination", "expected_reason"),
    [
        ("existing.md/child.md", Reason.MISSING),
        ("folder.md", Reason.CONSTRAINT),
        ("image.bin", Reason.CONSTRAINT),
        ("../escape.md", Reason.CONSTRAINT),
    ],
)
def test_invalid_structural_destination_refused(
    destination: str, expected_reason: Reason
) -> None:
    base = Snapshot({Path("existing.md"): b"# Guide\n"}, frozenset({Path("folder.md")}))
    with pytest.raises(ConflictError) as exc:
        plan(
            base,
            (
                Insert(
                    content="## Notes\n",
                    destination=VfsDestination(path_to_vfs(Path(destination))),
                ),
            ),
        )
    assert exc.value.reason == expected_reason


@pytest.mark.parametrize("moving", [True, False], ids=["move", "insert"])
def test_missing_destination_heading_does_not_create_a_document(moving: bool) -> None:
    base = Snapshot({Path("guide.md"): b"# Guide\n\n## Notes\n"})
    destination = VfsDestination(VfsPath.parse("missing.md/# Parent"))
    operation = (
        Move(source=VfsPath.parse("guide.md/# Guide/## Notes"), destination=destination)
        if moving
        else Insert(content="## Notes\n", destination=destination)
    )
    with pytest.raises(ConflictError) as error:
        plan(base, (operation,))
    assert error.value.reason == Reason.MISSING


def test_rebased_copy_at_eof_inserts_rebased_copy() -> None:
    donor, target = Path("guide.md"), Path("docs/guide.md")
    base = Snapshot(
        {donor: b"# Guide\n\n[doc](asset.md)", target: b"# Guide\n\n[doc](../asset.md)"}
    )
    clone = Insert(
        content=path_to_vfs(donor).child(VfsPathPart.heading("Guide", 1)),
        destination=VfsDestination(path_to_vfs(target)),
    )
    tx, tx_cand = plan(base, (clone,), repair_links=True)
    assert len(tx_cand.batch.files) == 1
    assert (
        tx_cand.batch.files[0].after
        == b"# Guide\n\n[doc](../asset.md)\n# Guide\n\n[doc](../asset.md)"
    )
    validated = tx.revalidate(base)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    committed.verify_applied(publish(base, validated.candidate))


def test_verify_relocation_rejects_case_alias_reoccupation() -> None:
    if Path("A") != Path("a"):
        pytest.skip("Case-folding alias check applies only on case-insensitive hosts")
    move = FsMove(
        source=Path("docs"),
        destination=Path("guides"),
        members=(
            FsEntry(Path("docs"), FileIdentity(0, 0), True),
            FsEntry(Path("docs/a.md"), FileIdentity(0, 0), False),
        ),
    )
    reoccupied = Snapshot({Path("guides/a.md"): b"# A\n", Path("DOCS/b.md"): b"# B\n"})
    with pytest.raises(ConflictError) as error:
        verify_fs_relocation(FileSystem(reoccupied), move)
    assert error.value.reason == Reason.OCCUPIED

    # Ancestor-only case alias (Docs/a.md moved -> docs/a.md recreated).
    nested = FsMove(
        source=Path("Docs/a.md"),
        destination=Path("other/a.md"),
        members=(FsEntry(Path("Docs/a.md"), FileIdentity(0, 0), False),),
    )
    ancestor_alias = Snapshot(
        {Path("other/a.md"): b"# A\n", Path("docs/a.md"): b"# A\n"}
    )
    with pytest.raises(ConflictError) as nested_error:
        verify_fs_relocation(FileSystem(ancestor_alias), nested)
    assert nested_error.value.reason == Reason.OCCUPIED


def test_virtual_overlay_remaps_case_alias_under_relocated_dir(tmp_path: Path) -> None:
    """R06: occupied_entry on a relocated case alias returns the destination-space path."""
    if Path("A") != Path("a"):
        pytest.skip("Case-folding alias check applies only on case-insensitive hosts")
    from mdrefit.domain.changes import Relocation
    from mdrefit.domain.virtual_overlay import VirtualOverlay

    (tmp_path / "old").mkdir()
    (tmp_path / "old" / "Guide.md").write_text("# Guide\n", encoding="utf-8")
    overlay = VirtualOverlay(FileSystem(tmp_path))
    overlay.relocations.append(
        Relocation(source=VfsPath.parse("old"), destination=VfsPath.parse("new"))
    )
    entry = overlay.occupied_entry(VfsPath.parse("new/guide.md"))
    assert entry is not None
    assert entry.path == VfsPath.parse("new/Guide.md")

    # F07: Unrelated case-mismatched chained move must not alter projection.
    (tmp_path / "old" / "sub").mkdir()
    (tmp_path / "old" / "sub" / "Guide.md").write_text("# Sub\n", encoding="utf-8")
    chained = VirtualOverlay(FileSystem(tmp_path))
    chained.relocations.extend(
        (
            Relocation(source=VfsPath.parse("old"), destination=VfsPath.parse("new")),
            Relocation(
                source=VfsPath.parse("New/sub"), destination=VfsPath.parse("final")
            ),
        )
    )
    chained_entry = chained.occupied_entry(VfsPath.parse("new/sub/guide.md"))
    assert chained_entry is not None
    assert chained_entry.path == VfsPath.parse("new/sub/Guide.md")


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (b"# Doc\n\nIntro.\n", b"# Doc\n\nIntro.\n\nTwo\n---\n\nBody.\n"),
        (b"# Doc\n", b"# Doc\n\nTwo\n---\n\nBody.\n"),
        (b"# Doc", b"# Doc\n\nTwo\n---\n\nBody.\n"),
        (b"One\n===\n", b"One\n===\n\nTwo\n---\n\nBody.\n"),
        (b"# Doc\n\n## One\n", b"# Doc\n\n## One\n\nTwo\n---\n\nBody.\n"),
    ],
)
def test_insert_setext_heading_after_empty_body_heading(
    source: bytes, expected: bytes
) -> None:
    """F01: Setext blank-line separation routes to BODY instead of crossing HEADING bounds."""
    doc = Path("a.md")
    base = Snapshot({doc: source})
    tx, _ = plan(
        base,
        (
            Insert(
                content="Two\n---\n\nBody.\n",
                destination=VfsDestination(path_to_vfs(doc)),
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert live.files[doc] == expected
    undone = publish(live, committed.prepare_undo(live).inverse)
    assert undone.files[doc] == base.files[doc]
