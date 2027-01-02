"""Core section move, copy, reorder, duplicate disambiguation, and separator cleanup tests."""

from pathlib import Path, PurePosixPath

import pytest

from mdrefit.backend import EditId, TransactionStatus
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
from mdrefit.engine import (
    AppliedEdit,
    CommitCandidate,
    CommittedTransaction,
)
from mdrefit.errors import (
    Reason,
    TransactionCode,
)
from mdrefit.storage.batch import WriteDependency
from mdrefit.storage.filesystem import Snapshot
from mdrefit.storage.workspace import FileIdentity, path_to_vfs
from tests.assertions import raises_conflict, raises_transaction

from .store_helpers import build_backend
from .store_helpers import build_store as _make_store
from .store_helpers import write_text as _write_text
from .support import (
    commit,
    commit_validated,
    move_file,
    plan,
    prepare,
    prepare_undo,
    publish,
)


def test_trim_donor_tails_before_setext_heading_keeps_separator() -> None:
    """Moving a section before a Setext heading does not fuse into a Setext underline."""
    base = Snapshot(
        {
            PurePosixPath("doc.md"): (
                b"# A\n\n## B\n\nBody\n\n## MoveMe\n\nMoved\n\nC\n===\n"
            ),
            PurePosixPath("out.md"): b"# Out\n",
        }
    )
    tx, _ = plan(
        base,
        (
            Move(
                source=VfsPath.parse("doc.md/# A/## MoveMe"),
                destination=VfsDestination.parse("out.md"),
            ),
        ),
    )
    committed, applied = commit(base, tx)
    assert b"Body\n\nC\n===" in applied.files[PurePosixPath("doc.md")]
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_candidate_keeps_logical_effects_separate_through_undo() -> None:
    donor, receiver = PurePosixPath("guide.md"), PurePosixPath("tutorials.md")
    base = Snapshot({donor: b"## Setup\n\nInstructions.\n"})
    source = path_to_vfs(donor).child(VfsPathPart.heading("Setup", 2))
    move = Move(source=source, destination=VfsDestination(path_to_vfs(receiver)))
    tx, tx_cand = plan(base, (move,))
    assert isinstance(tx_cand, CommitCandidate)
    assert tx_cand.batch.dependencies == (
        WriteDependency(donor=donor, receiver=receiver),
    )

    independent = b"Introduction.\n\n"
    current = Snapshot({donor: independent + base.files[donor]})
    committed, live = commit(current, tx)
    result = prepare_undo(committed, live).inverse
    assert result.batch.dependencies == (
        WriteDependency(donor=receiver, receiver=donor),
    )
    assert publish(live, result) == current


@pytest.mark.parametrize(
    ("body", "child"),
    [
        (b"body\n", b"## Two\n"),
        (b"body\n\n", b"Two\n---\n"),
        (b"\n", b"Two\n---\n"),
        (b"", b"Two\n---\n"),
    ],
)
def test_setext_move_does_not_absorb_preceding_prose(body: bytes, child: bytes) -> None:
    source, target = PurePosixPath("a.md"), PurePosixPath("b.md")
    base = Snapshot(
        {source: b"# One\n" + body + b"## Two\nother\n", target: b"Root\n====\n"}
    )
    move = Move(
        source=VfsPath.parse("a.md/# One"), destination=VfsDestination.parse("b.md")
    )
    tx, _ = plan(base, (move,))
    committed, applied = commit(base, tx)
    assert (
        applied.files[target] == b"Root\n====\n\nOne\n===\n" + body + child + b"other\n"
    )
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_cross_document_move_conforms_after_changing_level() -> None:
    source, target = PurePosixPath("source.md"), PurePosixPath("target.md")
    base = Snapshot({source: b"# Child\n\n### Detail\n", target: b"Root\n====\n"})
    move = Move(
        source=VfsPath.parse("source.md/# Child"),
        destination=VfsDestination.parse("target.md/# Root"),
    )
    tx, _ = plan(base, (move,))
    committed, applied = commit(base, tx)
    assert applied.files[target] == b"Root\n====\n\nChild\n-----\n\n#### Detail\n"
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


@pytest.mark.parametrize("directory", [False, True], ids=["document", "directory"])
def test_reviewed_vacant_rename_never_becomes_another_move(directory: bool) -> None:
    source, target = PurePosixPath("guide.md"), PurePosixPath("manual.md")
    base = Snapshot({source: b"# Guide\n"})
    move = Move(
        source=path_to_vfs(source),
        destination=VfsDestination(path_to_vfs(target)),
    )
    tx, _ = plan(base, (move,))
    live = (
        Snapshot(base.files, frozenset({target}))
        if directory
        else Snapshot(dict(base.files) | {target: b"# Manual\n"})
    )
    with raises_conflict(Reason.OCCUPIED):
        tx.revalidate(live)


@pytest.mark.parametrize(
    "with_identities", [False, True], ids=["content", "identities"]
)
@pytest.mark.parametrize(
    "receiver_after",
    [None, b"## FAQ\n\nAltered.\n"],
    ids=["missing", "replaced"],
)
def test_copy_inserts_duplicate_section_without_cancelling(
    receiver_after: bytes | None,
    with_identities: bool,
) -> None:
    donor = PurePosixPath("guide.md")
    receiver = PurePosixPath("faq.md")
    source = path_to_vfs(donor).child(VfsPathPart.heading("FAQ", 2))
    raw = b"## FAQ\n\nAnswers.\n"
    identities = (
        {
            donor: FileIdentity(device=1, inode=1),
            receiver: FileIdentity(device=1, inode=2),
        }
        if with_identities
        else {}
    )
    base = Snapshot({donor: raw, receiver: raw}, identities=identities)
    tx, candidate = plan(
        base,
        (
            Insert(
                content=source,
                destination=VfsDestination(path_to_vfs(receiver)),
            ),
        ),
    )
    assert len(candidate.batch.files) == 1
    assert candidate.batch.files[0].after == raw + raw
    committed, live = commit(base, tx)
    assert live.files[receiver] == raw + raw
    committed.verify_applied(live)
    drifted_files = {donor: raw}
    if receiver_after is not None:
        drifted_files[receiver] = receiver_after
    with raises_conflict(Reason.AMBIGUOUS):
        prepare_undo(committed, Snapshot(drifted_files))
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_copy_fresh_into_inferred_parent_and_undo_preserves_empty_file() -> None:
    donor = PurePosixPath("a.md")
    receiver = PurePosixPath("b.md")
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
    assert publish(live, prepare_undo(committed, live).inverse).files == base.files


def test_insert_before_sibling_and_append_at_eof_undo_independently() -> None:
    guide = PurePosixPath("guide.md")
    setup = b"# Guide\n\n## Setup\n\n"
    steps = b"### Steps\n\nFollow these.\n\n"
    tips = "### Tips\n\nStart here.\n\n"
    appendix = "## Appendix\n\nReferences.\n"
    base = Snapshot({guide: setup + steps})
    insert = Insert(
        destination=VfsDestination(
            VfsPath.parse("guide.md/# Guide/## Setup"),
            before=VfsPathPart.heading("Steps", 3),
        ),
        content=tips,
    )
    append = Insert(destination=VfsDestination(path_to_vfs(guide)), content=appendix)
    tips_tx, _ = plan(base, (insert,))
    tips_edit, with_tips = commit(base, tips_tx)
    appendix_tx, _ = plan(with_tips, (append,))
    appendix_edit, both = commit(with_tips, appendix_tx)
    assert both.files[guide] == setup + tips.encode() + steps + appendix.encode()

    only_appendix = publish(
        both,
        tips_edit.prepare_undo(
            both,
            later_committed=(
                AppliedEdit(edit_id=EditId("00000002"), transaction=appendix_edit),
            ),
        ).inverse,
    )
    assert only_appendix.files[guide] == setup + steps + appendix.encode()
    restored = publish(
        only_appendix,
        appendix_edit.prepare_undo(only_appendix, later_committed=()).inverse,
    )
    assert restored == base


def test_reorder_same_file_and_reject_occupied_donor_gap() -> None:
    path = PurePosixPath("guide.md")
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
    assert publish(edited, prepare_undo(committed, edited).inverse).files[
        path
    ] == base.files[path].replace(b"Text three.", b"Updated three.")
    occupied = Snapshot(
        {path: live.files[path].replace(b"## Three", b"## Extra\n\nOther.\n\n## Three")}
    )
    committed.verify_applied(occupied)
    with raises_conflict(Reason.OCCUPIED):
        prepare_undo(committed, occupied)


@pytest.mark.parametrize(
    ("destination", "prefix", "heading", "expected_order"),
    [
        pytest.param(
            VfsDestination(
                VfsPath.parse("guide.md/# Guide"),
                VfsPathPart.heading("Notes", 2, occurrence=2),
            ),
            b"# Guide\n\n",
            b"## Notes\n\n",
            (b"First.", b"Configure.", b"Second."),
            id="before-second-sibling",
        ),
        pytest.param(
            VfsDestination.parse("guide.md/# Guide[2]"),
            b"",
            b"# Guide\n\n",
            (b"First.", b"Second.", b"Configure."),
            id="inside-second-parent",
        ),
    ],
)
def test_move_refuses_repeated_destination_reordered_after_preview(
    destination: VfsDestination,
    prefix: bytes,
    heading: bytes,
    expected_order: tuple[bytes, bytes, bytes],
) -> None:
    donor, receiver = PurePosixPath("donor.md"), PurePosixPath("guide.md")
    subtree = b"## Setup\n\nConfigure.\n"
    first, second = heading + b"First.\n\n", heading + b"Second.\n\n"
    base = Snapshot({donor: subtree, receiver: prefix + first + second})
    move = Move(source=VfsPath.parse("donor.md/## Setup"), destination=destination)
    tx, _ = plan(base, (move,))
    with raises_conflict(Reason.AMBIGUOUS):
        tx.revalidate(Snapshot({donor: subtree, receiver: prefix + second + first}))

    committed, applied = commit(base, tx)
    text = applied.files[receiver]
    left, middle, right = expected_order
    assert text.index(left) < text.index(middle) < text.index(right)
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_move_allows_receiver_drift_with_unrelated_repeated_headings() -> None:
    donor, receiver = PurePosixPath("donor.md"), PurePosixPath("guide.md")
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
    assert publish(applied, prepare_undo(committed, applied).inverse) == drifted


def test_transfer_preserves_independent_edits_and_rejects_modified_subtree() -> None:
    source = PurePosixPath("guide.md")
    receiver = PurePosixPath("tutorial.md")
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
    assert live.files[receiver] == b"## Setup\n\nInstructions.\n\n### Child\n\nMore.\n"
    assert publish(live, prepare_undo(committed, live).inverse).files == newer.files
    modified = Snapshot(
        dict(live.files)
        | {receiver: live.files[receiver].replace(b"Instructions.", b"Edited.")}
    )
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, modified)


def test_preview_pins_existing_move_forms_in_request_order() -> None:
    source, target = PurePosixPath("guide.md"), PurePosixPath("docs/manual.md")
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
        ),
        ResolvedMove(
            kind=MoveKind.MOVE_SECTION,
            source=use,
            destination=VfsDestination(guide),
        ),
    )
    assert (
        tx.revalidate(base).candidate.effects.resolved_moves
        == tx_cand.effects.resolved_moves
    )
    with raises_conflict(Reason.MISSING):
        plan(Snapshot({source: b"# Guide\n"}), moves)


def test_review_warns_about_automatic_subtree_releveling() -> None:
    base = Snapshot(
        {
            PurePosixPath("a.md"): b"# Setup\n\n### Child\n",
            PurePosixPath("b.md"): b"# Guide\n",
        }
    )
    move = Move(
        source=VfsPath.parse("a.md/# Setup"),
        destination=VfsDestination.parse("b.md/# Guide"),
    )
    _, candidate = plan(base, (move,))
    assert candidate.effects.warnings == (
        "Shift heading 'Setup' and its subtree from H1 to H2 in b.md.",
    )


def test_transfer_preserves_levels_within_h6_without_depth_warnings() -> None:
    donor, receiver, unrelated = map(
        PurePosixPath, ("donor.md", "receiver.md", "unrelated.md")
    )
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
    committed, live = commit_validated(base, validated)
    assert live.files[receiver] == b"# Receiver\n\n## One\n\n###### Child\n\n## Two\n"
    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse) == base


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
    guide, receiver = PurePosixPath("guide.md"), PurePosixPath("receiver.md")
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
    tx, _ = plan(base, moves)
    committed, applied = commit(base, tx)
    committed.verify_applied(applied)
    assert applied.files[guide] == remaining
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


@pytest.mark.parametrize("destination", ["receiver.md", "charlie.md"])
@pytest.mark.parametrize(
    "repeated_ancestor", [False, True], ids=["sibling", "ancestor"]
)
def test_donor_tail_cleanup_uses_the_surviving_section_address(
    destination: str, repeated_ancestor: bool
) -> None:
    guide, receiver, index = (
        PurePosixPath("guide.md"),
        PurePosixPath("receiver.md"),
        PurePosixPath("index.md"),
    )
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
            destination=VfsDestination.parse("first.md"),
        ),
    )
    tx, _ = plan(base, moves, repair_links=True)
    committed, applied = commit(base, tx)
    committed.verify_applied(applied)
    assert applied.files[guide] == remaining
    assert (
        applied.files[index]
        == b"[First](first.md#notes) and [Second](guide.md#notes).\n"
    )
    assert publish(applied, prepare_undo(committed, applied).inverse) == base
    drifted = Snapshot(
        dict(applied.files) | {guide: remaining.replace(b"Second:", b"Changed:")}
    )
    with raises_conflict(Reason.AMBIGUOUS):
        committed.verify_applied(drifted)
    with raises_conflict(Reason.AMBIGUOUS):
        prepare_undo(committed, drifted)


def test_extraction_cleans_the_tail_before_the_next_reorder() -> None:
    guide = PurePosixPath("guide.md")
    alpha = b"## Alpha\n\nFirst.\n\n"
    bravo = b"## Bravo\n\nSecond.\n\n"
    base = Snapshot({guide: alpha + bravo + b"## Charlie\n\nThird.\n"})
    moves = (
        Move(
            source=VfsPath.parse("guide.md/## Charlie"),
            destination=VfsDestination.parse("charlie.md"),
        ),
        Move(
            source=VfsPath.parse("guide.md/## Alpha"),
            destination=VfsDestination(path_to_vfs(guide)),
        ),
    )
    tx, _ = plan(base, moves)
    committed, applied = commit(base, tx)
    assert applied.files[guide] == bravo.removesuffix(b"\n") + alpha
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


@pytest.mark.parametrize("extract_extra", [False, True], ids=["ordinary", "mixed"])
@pytest.mark.parametrize("repair_on_tail", [False, True], ids=["plain", "link"])
def test_receiver_separator_retry_uses_its_final_range(
    extract_extra: bool, repair_on_tail: bool
) -> None:
    donor, receiver = PurePosixPath("donor.md"), PurePosixPath("receiver.md")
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
                destination=VfsDestination.parse("extra.md"),
            ),
        )
    tx, tx_cand = plan(base, moves, repair_links=True)
    validated = tx.revalidate(base)
    assert validated.candidate.batch == tx_cand.batch
    committed, applied = commit_validated(base, validated)
    repaired = tail.replace(b"donor.md#charlie", b"receiver.md#charlie")
    assert applied.files[receiver] == (
        b"## Notes\n\nInserted.\n\n## Notes\n\nFirst.\n\n## Notes\n\n"
        + repaired
        + b"\n## Charlie\n\nCharlie.\n\n"
    )
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base

    observed = applied.files[receiver]
    drifted = Snapshot(
        dict(applied.files)
        | {receiver: observed.replace(repaired + b"\n", repaired + b"\n\n")}
    )
    with raises_conflict(Reason.AMBIGUOUS):
        committed.verify_applied(drifted)


def test_receiver_separator_retry_keeps_independent_prose_but_requires_its_line() -> (
    None
):
    donor, receiver = PurePosixPath("donor.md"), PurePosixPath("receiver.md")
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
    assert publish(independent, prepare_undo(committed, independent).inverse).files == {
        donor: base.files[donor],
        receiver: b"## Notes\n\nAdded.\n\nLast.",
    }
    drifted = Snapshot(
        dict(applied.files) | {receiver: observed.replace(b"Last.", b"Changed.")}
    )
    with raises_conflict(Reason.AMBIGUOUS):
        committed.verify_applied(drifted)
    with raises_conflict(Reason.AMBIGUOUS):
        prepare_undo(committed, drifted)


def test_grouped_split_and_merge_one_final_change_per_path() -> None:
    donor, first, second = (
        PurePosixPath("guide.md"),
        PurePosixPath("one.md"),
        PurePosixPath("two.md"),
    )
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
    committed, split = commit_validated(base, validated)
    assert split.files == {
        donor: b"Intro.\n\n",
        first: b"## One\n\nFirst.\n\n",
        second: b"## Two\n\nSecond.\n",
    }
    edited = Snapshot(
        dict(split.files) | {first: split.files[first] + b"# Independent\n\nOther.\n"}
    )
    committed.verify_applied(edited)
    rewritten = edited.files[first].replace(b"First.", b"Changed.")
    blocked = Snapshot(dict(edited.files) | {first: rewritten})
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, blocked)
    assert publish(edited, prepare_undo(committed, edited).inverse).files == {
        donor: base.files[donor],
        first: b"# Independent\n\nOther.\n",
    }


def test_split_with_duplicate_parent_uses_current_donor_address() -> None:
    donor, child_file, parent_file = map(
        PurePosixPath, ("guide.md", "child.md", "parent.md")
    )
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
    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_group_can_undo_child_added_to_an_earlier_receiver() -> None:
    first, second, receiver = map(PurePosixPath, ("parent.md", "child.md", "out.md"))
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
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, edited)
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_retry_ignores_ambiguity_in_inverse_only_donor_gap() -> None:
    donor, receiver = PurePosixPath("source.md"), PurePosixPath("out.md")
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
    with raises_conflict(Reason.AMBIGUOUS):
        prepare_undo(committed, edited)
    assert publish(live, prepare_undo(committed, live).inverse) == base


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
def test_same_slot_section_move_in_group_is_skipped(
    original: bytes, keep_part: VfsPathPart
) -> None:
    donor, receiver = PurePosixPath("guide.md"), PurePosixPath("out.md")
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
    pending, candidate = plan(Snapshot({donor: original}), operations)
    assert tuple(item.step.operation for item in pending.steps) == (operations[1],)
    assert candidate.effects.resolved_moves[0].source == operations[1].source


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
    path = PurePosixPath("guide.md")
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
    assert publish(live, prepare_undo(committed, live).inverse).files == base.files
    edited = Snapshot({path: inserted.encode() + live.files[path]})
    with raises_conflict(Reason.AMBIGUOUS):
        prepare_undo(committed, edited)


@pytest.mark.parametrize(
    ("destination", "expected_reason"),
    [
        ("existing.md/child.md", Reason.MISSING),
        ("folder.md", Reason.CONSTRAINT),
        ("image.bin", Reason.CONSTRAINT),
        ("../escape.md", Reason.CONSTRAINT),
    ],
    ids=["child-of-file", "directory", "opaque-file", "outside-workspace"],
)
def test_invalid_structural_destination_refused(
    destination: str, expected_reason: Reason
) -> None:
    base = Snapshot(
        {PurePosixPath("existing.md"): b"# Guide\n"},
        frozenset({PurePosixPath("folder.md")}),
    )
    with raises_conflict(expected_reason):
        plan(
            base,
            (
                Insert(
                    content="## Notes\n",
                    destination=VfsDestination(path_to_vfs(PurePosixPath(destination))),
                ),
            ),
        )


@pytest.mark.parametrize("moving", [True, False], ids=["move", "insert"])
def test_missing_destination_heading_does_not_create_a_document(moving: bool) -> None:
    base = Snapshot({PurePosixPath("guide.md"): b"# Guide\n\n## Notes\n"})
    destination = VfsDestination.parse("missing.md/# Parent")
    operation = (
        Move(source=VfsPath.parse("guide.md/# Guide/## Notes"), destination=destination)
        if moving
        else Insert(content="## Notes\n", destination=destination)
    )
    with raises_conflict(Reason.MISSING):
        plan(base, (operation,))


def test_rebased_copy_at_eof_inserts_rebased_copy() -> None:
    donor, target = PurePosixPath("guide.md"), PurePosixPath("docs/guide.md")
    base = Snapshot(
        {donor: b"# Guide\n\n[doc](asset.md)", target: b"# Guide\n\n[doc](../asset.md)"}
    )
    clone = Insert(
        content=path_to_vfs(donor).child(VfsPathPart.heading("Guide", 1)),
        destination=VfsDestination(path_to_vfs(target)),
    )
    tx, _ = plan(base, (clone,), repair_links=True)
    committed, applied = commit(base, tx)
    assert (
        applied.files[target]
        == b"# Guide\n\n[doc](../asset.md)\n# Guide\n\n[doc](../asset.md)"
    )
    committed.verify_applied(applied)


def test_undo_section_move_when_original_gap_neighbor_disappeared_fails_missing() -> (
    None
):
    gap_base = Snapshot(
        {
            PurePosixPath(
                "src.md"
            ): b"# Src\n\n## One\n\n1.\n\n## Two\n\n2.\n\n## Three\n\n3.\n",
            PurePosixPath("dst.md"): b"# Dst\n",
        }
    )
    mv_tx, _ = plan(
        gap_base,
        (
            Move(
                source=VfsPath.parse("src.md/# Src/## Two"),
                destination=VfsDestination.parse("dst.md/# Dst"),
            ),
        ),
    )
    mv_committed, mv_live = commit(gap_base, mv_tx)
    shifted = Snapshot(
        dict(mv_live.files)
        | {PurePosixPath("src.md"): b"# Src\n\n## One\n\n1.\n\n## Renamed\n\n3.\n"}
    )
    with raises_conflict(Reason.MISSING):
        prepare_undo(mv_committed, shifted)


_STATEFUL_GUIDE = (
    b"# Guide\n\n"
    b"## Setup\n\n"
    b"Use alpha here.\n\n"
    b"See [Ref](notes.md#ref).\n\n"
    b"## Usage\n\n"
    b"Run alpha command.\n"
)
_STATEFUL_NOTES = (
    b"# Notes\n\n## Ref\n\nDetails about alpha.\n\nBack to [Setup](guide.md#setup).\n"
)


def _stateful_seed() -> Snapshot:
    return Snapshot(
        {
            PurePosixPath("guide.md"): _STATEFUL_GUIDE,
            PurePosixPath("notes.md"): _STATEFUL_NOTES,
        }
    )


def test_out_of_order_same_file_section_swap_undo_rejected(tmp_path: Path) -> None:
    """Undoing edit 1 before edit 2 after a same-file reorder fails MODIFIED; reverse order restores seed."""
    seed = _stateful_seed()
    move_setup = Move(
        source=VfsPath.parse("guide.md/# Guide/## Setup"),
        destination=VfsDestination.parse("guide.md/# Guide"),
    )
    move_usage = Move(
        source=VfsPath.parse("guide.md/# Guide/## Usage"),
        destination=VfsDestination.parse("guide.md/# Guide"),
    )
    tx1, _ = plan(seed, (move_setup,))
    c1, s1 = commit(seed, tx1)
    tx2, _ = plan(s1, (move_usage,))
    c2, s2 = commit(s1, tx2)

    with raises_conflict(Reason.MODIFIED):
        c1.prepare_undo(
            s2,
            later_committed=(AppliedEdit(edit_id=EditId("00000002"), transaction=c2),),
        )
    with raises_conflict(Reason.MODIFIED):
        c1.verify_applied(s2)

    # Safe reverse order (2, 1) restores exact seed bytes including separators.
    restored_1 = publish(s2, c2.prepare_undo(s2, later_committed=()).inverse)
    restored_seed = publish(
        restored_1, c1.prepare_undo(restored_1, later_committed=()).inverse
    )
    assert restored_seed.files == seed.files

    # Through Backend: unsafe undo leaves bytes and edit 1's COMMITTED status untouched.
    ws = (tmp_path / "ws").resolve()
    db = tmp_path / "state.db"
    _write_text(ws / "guide.md", _STATEFUL_GUIDE.decode("utf-8"))
    _write_text(ws / "notes.md", _STATEFUL_NOTES.decode("utf-8"))
    backend = build_backend(ws, _make_store(ws, db_path=db))
    edit1 = prepare(backend, move_setup).edit_id
    backend.apply(edit1)
    edit2 = prepare(backend, move_usage).edit_id
    backend.apply(edit2)
    before_bytes = (ws / "guide.md").read_bytes()

    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED, reason=Reason.MODIFIED):
        backend.undo(edit1)

    assert (ws / "guide.md").read_bytes() == before_bytes
    statuses = {row.edit_id: row.status for row in backend.list_records()}
    assert statuses[edit1] is TransactionStatus.COMMITTED
    assert statuses[edit2] is TransactionStatus.COMMITTED


def test_out_of_order_cross_file_four_move_cycle_undo_rejected() -> None:
    """Undoing edit 2 out of order in the 4-move Guide/Notes cycle fails MODIFIED; reverse restores seed."""
    seed = _stateful_seed()
    moves = (
        Move(
            source=VfsPath.parse("guide.md/# Guide/## Setup"),
            destination=VfsDestination.parse("notes.md/# Notes"),
        ),
        Move(
            source=VfsPath.parse("notes.md/# Notes/## Setup"),
            destination=VfsDestination.parse("guide.md/# Guide"),
        ),
        Move(
            source=VfsPath.parse("guide.md/# Guide/## Usage"),
            destination=VfsDestination.parse("notes.md/# Notes"),
        ),
        Move(
            source=VfsPath.parse("notes.md/# Notes/## Usage"),
            destination=VfsDestination.parse("guide.md/# Guide"),
        ),
    )
    commits: list[CommittedTransaction] = []
    live = seed
    for move in moves:
        tx, _ = plan(live, (move,))
        committed, live = commit(live, tx)
        commits.append(committed)

    with raises_conflict(Reason.MODIFIED):
        commits[1].prepare_undo(
            live,
            later_committed=tuple(
                AppliedEdit(edit_id=EditId(f"{idx:08x}"), transaction=tx)
                for idx, tx in enumerate(commits[2:], start=3)
            ),
        )
    with raises_conflict(Reason.MODIFIED):
        commits[1].verify_applied(live)

    restored = live
    for committed in reversed(commits):
        restored = publish(
            restored, committed.prepare_undo(restored, later_committed=()).inverse
        )
    assert restored.files == seed.files


def test_independent_sibling_insertions_remain_undoable_out_of_order() -> None:
    """Inserting siblings without crossing a placed section keeps retry and undo valid out of order."""
    seed = _stateful_seed()
    # Case 1: insert ## Middle between ## Setup (left) and moved ## Ref (placed).
    move_ref = Move(
        source=VfsPath.parse("notes.md/# Notes/## Ref"),
        destination=VfsDestination.parse("guide.md/# Guide"),
    )
    tx_ref, _ = plan(seed, (move_ref,))
    c_ref, s_ref = commit(seed, tx_ref)
    insert_middle = Insert(
        content="## Middle\n\nUnrelated.\n\n",
        destination=VfsDestination(
            VfsPath.parse("guide.md/# Guide"),
            VfsPathPart.heading("Ref", 2),
        ),
    )
    tx_mid, _ = plan(s_ref, (insert_middle,))
    c_mid, s_mid = commit(s_ref, tx_mid)

    c_ref.verify_applied(s_mid)
    after_undo_ref = publish(
        s_mid,
        c_ref.prepare_undo(
            s_mid,
            later_committed=(
                AppliedEdit(edit_id=EditId("00000002"), transaction=c_mid),
            ),
        ).inverse,
    )
    restored = publish(
        after_undo_ref, c_mid.prepare_undo(after_undo_ref, later_committed=()).inverse
    )
    assert restored.files == seed.files

    # Case 2: append ## Added 1 then ## Added 2, undo ## Added 1 out of order first.
    tx_a1, _ = plan(
        seed,
        (
            Insert(
                content="## Added 1\n\nFirst.\n",
                destination=VfsDestination.parse("guide.md/# Guide"),
            ),
        ),
    )
    c_a1, s_a1 = commit(seed, tx_a1)
    tx_a2, _ = plan(
        s_a1,
        (
            Insert(
                content="## Added 2\n\nSecond.\n",
                destination=VfsDestination.parse("guide.md/# Guide"),
            ),
        ),
    )
    c_a2, s_a2 = commit(s_a1, tx_a2)

    c_a1.verify_applied(s_a2)
    after_undo_a1 = publish(
        s_a2,
        c_a1.prepare_undo(
            s_a2,
            later_committed=(
                AppliedEdit(edit_id=EditId("00000002"), transaction=c_a2),
            ),
        ).inverse,
    )
    c_a2.verify_applied(after_undo_a1)
    restored_2 = publish(
        after_undo_a1, c_a2.prepare_undo(after_undo_a1, later_committed=()).inverse
    )
    assert restored_2.files == seed.files


def test_f02_retry_checks_indexed_neighbor_in_placed_gap() -> None:
    """F02: verify_applied checks indexed gap neighbors via after.paths() on revision drift."""
    guide = PurePosixPath("guide.md")
    base = Snapshot({guide: b"# Guide\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n"})
    tx, _ = plan(
        base,
        (
            Insert(
                content="## Added\n\nBody.\n",
                destination=VfsDestination.parse("guide.md/# Guide"),
            ),
        ),
    )
    committed, applied = commit(base, tx)
    drifted = Snapshot(
        {
            guide: applied.files[guide].replace(
                b"## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n",
                b"## Notes\n\nSecond.\n\n## Notes\n\nFirst.\n",
            )
        }
    )
    with raises_conflict(Reason.AMBIGUOUS):
        committed.verify_applied(drifted)


def test_f03_unindexed_duplicate_neighbor_side_checks() -> None:
    """F03: unindexed duplicate neighbor on expected side passes, wrong side fails MODIFIED, straddling fails AMBIGUOUS."""
    guide = PurePosixPath("guide.md")
    base = Snapshot({guide: b"# Guide\n\n## Notes\n\nFirst.\n\n## Tail\n\nEnd.\n"})
    tx, _ = plan(
        base,
        (
            Insert(
                content="## Target\n\nBody.\n\n",
                destination=VfsDestination(
                    VfsPath.parse("guide.md/# Guide"),
                    before=VfsPathPart.heading("Tail", 2),
                ),
            ),
        ),
    )
    committed, applied = commit(base, tx)
    # Duplicate ## Notes strictly on the expected (left) side -> allowed.
    both_left = Snapshot(
        {
            guide: (
                b"# Guide\n\n## Notes\n\nExtra.\n\n## Notes\n\nFirst.\n\n"
                b"## Target\n\nBody.\n\n## Tail\n\nEnd.\n"
            )
        }
    )
    committed.verify_applied(both_left)

    # All ## Notes on the wrong (right) side -> MODIFIED.
    both_right = Snapshot(
        {
            guide: (
                b"# Guide\n\n## Target\n\nBody.\n\n## Notes\n\nFirst.\n\n"
                b"## Notes\n\nExtra.\n\n## Tail\n\nEnd.\n"
            )
        }
    )
    with raises_conflict(Reason.MODIFIED):
        committed.verify_applied(both_right)

    # ## Notes straddling ## Target (one left, one right) -> AMBIGUOUS.
    straddling = Snapshot(
        {
            guide: (
                b"# Guide\n\n## Notes\n\nFirst.\n\n## Target\n\nBody.\n\n"
                b"## Notes\n\nExtra.\n\n## Tail\n\nEnd.\n"
            )
        }
    )
    with raises_conflict(Reason.AMBIGUOUS):
        committed.verify_applied(straddling)
    assert b"## Target\n\nBody.\n\n## Tail" in applied.files[guide]

    # Symmetric right-side neighbor checks (## Tail on right of ## Target).
    both_tail_right = Snapshot(
        {
            guide: (
                b"# Guide\n\n## Notes\n\nFirst.\n\n## Target\n\nBody.\n\n"
                b"## Tail\n\nEnd.\n\n## Tail\n\nMore.\n"
            )
        }
    )
    committed.verify_applied(both_tail_right)
    tail_straddling = Snapshot(
        {
            guide: (
                b"# Guide\n\n## Tail\n\nExtra.\n\n## Notes\n\nFirst.\n\n"
                b"## Target\n\nBody.\n\n## Tail\n\nEnd.\n"
            )
        }
    )
    with raises_conflict(Reason.AMBIGUOUS):
        committed.verify_applied(tail_straddling)


def test_r06_moved_section_blocks_child_insert_but_allows_sibling_insert() -> None:
    """R06: inserting ### Child inside moved ## Ref blocks undoing Ref first; reverse restores seed."""
    seed = _stateful_seed()
    move_ref = Move(
        source=VfsPath.parse("notes.md/# Notes/## Ref"),
        destination=VfsDestination.parse("guide.md/# Guide"),
    )
    tx1, _ = plan(seed, (move_ref,))
    c1, s1 = commit(seed, tx1)
    insert_child = Insert(
        content="### Child\n\nNested.\n",
        destination=VfsDestination.parse("guide.md/# Guide/## Ref"),
    )
    tx2, _ = plan(s1, (insert_child,))
    c2, s2 = commit(s1, tx2)

    later = (AppliedEdit(edit_id=EditId("00000002"), transaction=c2),)
    with raises_conflict(
        Reason.MODIFIED, match=r"Later edit 00000002 changed guide\.md/# Guide/## Ref"
    ):
        c1.prepare_undo(s2, later_committed=later)

    r1 = publish(s2, c2.prepare_undo(s2, later_committed=()).inverse)
    r0 = publish(r1, c1.prepare_undo(r1, later_committed=()).inverse)
    assert r0.files == seed.files


@pytest.mark.parametrize(
    ("later_op", "expected_path"),
    [
        pytest.param(
            Insert(
                content="### Child\n\nNested.\n",
                destination=VfsDestination.parse("guide.md/# Guide/## Install"),
            ),
            r"guide\.md/# Guide/## Install",
            id="child-insert-inside-renamed-heading",
        ),
        pytest.param(
            Insert(
                content="## Setup\n\nNew collision.\n",
                destination=VfsDestination.parse("guide.md/# Guide"),
            ),
            r"guide\.md/# Guide/## Setup",
            id="exact-name-collision-insert",
        ),
    ],
)
def test_d1_heading_rename_blocks_later_pure_insert_in_renamed_or_colliding_path(
    later_op: Insert, expected_path: str
) -> None:
    """D1: heading rename blocks out-of-order undo when a later pure insert targets or collides with it."""
    seed = _stateful_seed()
    rename = Update(
        target=VfsPath.parse("guide.md/# Guide/## Setup"),
        scope=UpdateScope.HEADING,
        old="Setup",
        new="Install",
    )
    tx1, _ = plan(seed, (rename,))
    c1, s1 = commit(seed, tx1)
    tx2, _ = plan(s1, (later_op,))
    c2, s2 = commit(s1, tx2)

    with raises_conflict(
        Reason.MODIFIED, match=rf"Later edit 00000002 changed {expected_path}"
    ):
        c1.prepare_undo(
            s2,
            later_committed=(AppliedEdit(edit_id=EditId("00000002"), transaction=c2),),
        )

    r1 = publish(s2, c2.prepare_undo(s2, later_committed=()).inverse)
    r0 = publish(r1, c1.prepare_undo(r1, later_committed=()).inverse)
    assert r0.files == seed.files


def test_out_of_order_structural_matrix_file_dir_occurrence_and_multi_step_rename() -> (
    None
):
    """F01/F07: file relocation, dir relocation, occurrence shift, and multi-step rename block out-of-order undo."""
    # 1. File relocation + later insert in relocated file.
    seed1 = _stateful_seed()
    tx1, _ = plan(
        seed1, (move_file(PurePosixPath("notes.md"), PurePosixPath("docs/notes.md")),)
    )
    c1, s1 = commit(seed1, tx1)
    tx2, _ = plan(
        s1,
        (
            Insert(
                content="## Extra\n\nBody.\n",
                destination=VfsDestination.parse("docs/notes.md/# Notes"),
            ),
        ),
    )
    c2, s2 = commit(s1, tx2)
    with raises_conflict(Reason.MODIFIED, match=r"Later edit 00000002 changed "):
        c1.prepare_undo(
            s2,
            later_committed=(AppliedEdit(edit_id=EditId("00000002"), transaction=c2),),
        )
    r1 = publish(s2, c2.prepare_undo(s2, later_committed=()).inverse)
    assert publish(r1, c1.prepare_undo(r1, later_committed=()).inverse).files == (
        seed1.files
    )

    # 2. Directory relocation + later edit inside relocated directory.
    seed2 = Snapshot(
        {PurePosixPath("docs/guide.md"): b"# Guide\n\n## Intro\n\nText.\n"}
    )
    dtx1, _ = plan(
        seed2, (move_file(PurePosixPath("docs"), PurePosixPath("handbook")),)
    )
    dc1, ds1 = commit(seed2, dtx1)
    dtx2, _ = plan(
        ds1,
        (
            Update(
                target=VfsPath.parse("handbook/guide.md/# Guide/## Intro"),
                scope=UpdateScope.HEADING,
                old="Intro",
                new="Overview",
            ),
        ),
    )
    dc2, ds2 = commit(ds1, dtx2)
    with raises_conflict(Reason.MODIFIED, match=r"Later edit 00000002 changed "):
        dc1.prepare_undo(
            ds2,
            later_committed=(AppliedEdit(edit_id=EditId("00000002"), transaction=dc2),),
        )
    dr1 = publish(ds2, dc2.prepare_undo(ds2, later_committed=()).inverse)
    assert publish(dr1, dc1.prepare_undo(dr1, later_committed=()).inverse).files == (
        seed2.files
    )

    # 3. Occurrence shift: remove earlier duplicate heading shifting later occurrence.
    seed3 = Snapshot(
        {
            PurePosixPath("doc.md"): (
                b"# Doc\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n"
            )
        }
    )
    otx1, _ = plan(
        seed3,
        (
            Insert(
                content="### Child\n\nBody.\n",
                destination=VfsDestination.parse("doc.md/# Doc/## Notes[2]"),
            ),
        ),
    )
    oc1, os1 = commit(seed3, otx1)
    otx2, _ = plan(os1, (Remove(target=VfsPath.parse("doc.md/# Doc/## Notes[1]")),))
    oc2, os2 = commit(os1, otx2)
    with raises_conflict(Reason.MODIFIED, match=r"Later edit 00000002 changed "):
        oc1.prepare_undo(
            os2,
            later_committed=(AppliedEdit(edit_id=EditId("00000002"), transaction=oc2),),
        )
    or1 = publish(os2, oc2.prepare_undo(os2, later_committed=()).inverse)
    assert publish(or1, oc1.prepare_undo(or1, later_committed=()).inverse).files == (
        seed3.files
    )

    # 4. Multi-step rename + sibling rename blocked out of order; safe reverse restores exact bytes.
    seed4 = _stateful_seed()
    rtx1, _ = plan(
        seed4,
        (
            Update(
                target=VfsPath.parse("guide.md/# Guide/## Setup"),
                scope=UpdateScope.HEADING,
                old="Setup",
                new="Install",
            ),
            Update(
                target=VfsPath.parse("guide.md/# Guide/## Install"),
                scope=UpdateScope.HEADING,
                old="Install",
                new="Bootstrap",
            ),
        ),
    )
    rc1, rs1 = commit(seed4, rtx1)
    rtx2, _ = plan(
        rs1,
        (
            Update(
                target=VfsPath.parse("guide.md/# Guide/## Bootstrap"),
                scope=UpdateScope.HEADING,
                old="Bootstrap",
                new="Init",
            ),
        ),
    )
    rc2, rs2 = commit(rs1, rtx2)
    with raises_conflict(Reason.MODIFIED, match=r"Later edit 00000002 changed "):
        rc1.prepare_undo(
            rs2,
            later_committed=(AppliedEdit(edit_id=EditId("00000002"), transaction=rc2),),
        )
    rr1 = publish(rs2, rc2.prepare_undo(rs2, later_committed=()).inverse)
    assert publish(rr1, rc1.prepare_undo(rr1, later_committed=()).inverse).files == (
        seed4.files
    )


def test_unrelated_parents_and_none_history_fail_closed_vs_prose_undo() -> None:
    """Unrelated parents undo freely; later_committed=None fails structural undo but allows prose undo."""
    seed = _stateful_seed()
    # Unrelated parents (guide.md vs notes.md): move/insert undo out of order freely.
    tx_g, _ = plan(
        seed,
        (
            Insert(
                content="## Extra Guide\n\nBody.\n",
                destination=VfsDestination.parse("guide.md/# Guide"),
            ),
        ),
    )
    c_g, s_g = commit(seed, tx_g)
    tx_n, _ = plan(
        s_g,
        (
            Insert(
                content="## Extra Note\n\nBody.\n",
                destination=VfsDestination.parse("notes.md/# Notes"),
            ),
        ),
    )
    c_n, s_n = commit(s_g, tx_n)
    after_g = publish(
        s_n,
        c_g.prepare_undo(
            s_n,
            later_committed=(AppliedEdit(edit_id=EditId("00000002"), transaction=c_n),),
        ).inverse,
    )
    assert publish(
        after_g, c_n.prepare_undo(after_g, later_committed=()).inverse
    ).files == (seed.files)

    # later_committed=None fails closed for structural undo.
    with raises_conflict(Reason.MODIFIED, match="without later committed history"):
        c_g.prepare_undo(s_g, later_committed=None)

    # later_committed=None succeeds for prose-only undo.
    prose_tx, _ = plan(
        seed,
        (
            Update(
                target=VfsPath.parse("guide.md"),
                scope=UpdateScope.PROSE,
                old="alpha",
                new="omega",
            ),
        ),
    )
    c_prose, s_prose = commit(seed, prose_tx)
    assert not c_prose.needs_later_history
    assert (
        publish(
            s_prose, c_prose.prepare_undo(s_prose, later_committed=None).inverse
        ).files
        == seed.files
    )


def test_f01_created_receiver_extract_and_literal_insert_block_out_of_order_undo(
    tmp_path: Path,
) -> None:
    """F01: created receivers (extract or single-section literal insert) block undo when a later edit writes into them."""
    # (a) Extract section to vacant tutorials/ref.md + Insert ## Extra into tutorials/ref.md.
    ws_a = (tmp_path / "ws_a").resolve()
    guide_text = _STATEFUL_GUIDE.decode("utf-8")
    notes_text = _STATEFUL_NOTES.decode("utf-8")
    _write_text(ws_a / "guide.md", guide_text)
    _write_text(ws_a / "notes.md", notes_text)
    be_a = build_backend(
        ws_a,
        _make_store(ws_a, db_path=tmp_path / "a.db", ids=["00000001", "00000002"]),
    )
    extract_id = prepare(
        be_a,
        Move(
            source=VfsPath.parse("notes.md/# Notes/## Ref"),
            destination=VfsDestination.parse("tutorials/ref.md"),
        ),
    ).edit_id
    be_a.apply(extract_id)
    insert_extra_id = prepare(
        be_a,
        Insert(
            content="## Extra\n\nMore.\n",
            destination=VfsDestination.parse("tutorials/ref.md"),
        ),
    ).edit_id
    be_a.apply(insert_extra_id)

    with raises_transaction(
        TransactionCode.UNDO_FILE_CHANGED,
        reason=Reason.MODIFIED,
        match=rf"Later edit {insert_extra_id} changed tutorials/ref\.md",
    ):
        be_a.undo(extract_id)

    be_a.undo(insert_extra_id)
    be_a.undo(extract_id)
    assert (ws_a / "guide.md").read_bytes() == _STATEFUL_GUIDE
    assert (ws_a / "notes.md").read_bytes() == _STATEFUL_NOTES
    assert not (ws_a / "tutorials/ref.md").exists()
    assert not (ws_a / "tutorials").exists()

    # (b) Single-section literal Insert # New into vacant new.md + Insert # Second into new.md.
    ws_b = (tmp_path / "ws_b").resolve()
    _write_text(ws_b / "guide.md", guide_text)
    be_b = build_backend(
        ws_b,
        _make_store(ws_b, db_path=tmp_path / "b.db", ids=["00000001", "00000002"]),
    )
    first_id = prepare(
        be_b,
        Insert(
            content="# New\n\nBody.\n",
            destination=VfsDestination.parse("new.md"),
        ),
    ).edit_id
    be_b.apply(first_id)
    second_id = prepare(
        be_b,
        Insert(
            content="# Second\n\nMore.\n",
            destination=VfsDestination.parse("new.md"),
        ),
    ).edit_id
    be_b.apply(second_id)

    with raises_transaction(
        TransactionCode.UNDO_FILE_CHANGED,
        reason=Reason.MODIFIED,
        match=rf"Later edit {second_id} changed new\.md",
    ):
        be_b.undo(first_id)

    be_b.undo(second_id)
    be_b.undo(first_id)
    assert (ws_b / "guide.md").read_bytes() == _STATEFUL_GUIDE
    assert not (ws_b / "new.md").exists()


def test_f02_pure_insert_conflicts_block_out_of_order_undo() -> None:
    """F02: pure inserts colliding with or nesting under an earlier pure insert/parent block undo with blocker ID."""
    # Case 1: Insert ## Ref + Insert ### Child inside ## Ref.
    seed1 = _stateful_seed()
    tx1, _ = plan(
        seed1,
        (
            Insert(
                content="## Ref\n\nInserted.\n",
                destination=VfsDestination.parse("guide.md/# Guide"),
            ),
        ),
    )
    c1, s1 = commit(seed1, tx1)
    tx2, _ = plan(
        s1,
        (
            Insert(
                content="### Child\n\nNested.\n",
                destination=VfsDestination.parse("guide.md/# Guide/## Ref"),
            ),
        ),
    )
    c2, s2 = commit(s1, tx2)
    with raises_conflict(
        Reason.MODIFIED, match=r"Later edit 00000002 changed guide\.md/# Guide/## Ref"
    ):
        c1.prepare_undo(
            s2,
            later_committed=(AppliedEdit(edit_id=EditId("00000002"), transaction=c2),),
        )
    r1 = publish(s2, c2.prepare_undo(s2, later_committed=()).inverse)
    assert publish(r1, c1.prepare_undo(r1, later_committed=()).inverse).files == (
        seed1.files
    )

    # Case 2: Copy ## Ref + duplicate Insert ## Ref in same parent.
    tx_cp, _ = plan(
        seed1,
        (
            Insert(
                content=VfsPath.parse("notes.md/# Notes/## Ref"),
                destination=VfsDestination.parse("guide.md/# Guide"),
            ),
        ),
    )
    c_cp, s_cp = commit(seed1, tx_cp)
    tx_dup, _ = plan(
        s_cp,
        (
            Insert(
                content="## Ref\n\nDuplicate.\n",
                destination=VfsDestination.parse("guide.md/# Guide"),
            ),
        ),
    )
    c_dup, s_dup = commit(s_cp, tx_dup)
    with raises_conflict(
        Reason.MODIFIED, match=r"Later edit 00000002 changed guide\.md/# Guide/## Ref"
    ):
        c_cp.prepare_undo(
            s_dup,
            later_committed=(
                AppliedEdit(edit_id=EditId("00000002"), transaction=c_dup),
            ),
        )
    r_cp = publish(s_dup, c_dup.prepare_undo(s_dup, later_committed=()).inverse)
    assert publish(r_cp, c_cp.prepare_undo(r_cp, later_committed=()).inverse).files == (
        seed1.files
    )

    # Case 3: Insert into ## Notes + pure Insert duplicate ## Notes sibling in same parent.
    seed3 = Snapshot({PurePosixPath("doc.md"): b"# Doc\n\n## Notes\n\nFirst.\n"})
    tx_in, _ = plan(
        seed3,
        (
            Insert(
                content="### Item\n\nBody.\n",
                destination=VfsDestination.parse("doc.md/# Doc/## Notes"),
            ),
        ),
    )
    c_in, s_in = commit(seed3, tx_in)
    tx_sib, _ = plan(
        s_in,
        (
            Insert(
                content="## Notes\n\nSecond.\n",
                destination=VfsDestination.parse("doc.md/# Doc"),
            ),
        ),
    )
    c_sib, s_sib = commit(s_in, tx_sib)
    with raises_conflict(
        Reason.MODIFIED, match=r"Later edit 00000002 changed doc\.md/# Doc/## Notes"
    ):
        c_in.prepare_undo(
            s_sib,
            later_committed=(
                AppliedEdit(edit_id=EditId("00000002"), transaction=c_sib),
            ),
        )
    r_in = publish(s_sib, c_sib.prepare_undo(s_sib, later_committed=()).inverse)
    assert publish(r_in, c_in.prepare_undo(r_in, later_committed=()).inverse).files == (
        seed3.files
    )
