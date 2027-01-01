"""Core section move, copy, reorder, duplicate disambiguation, and separator cleanup tests."""

from pathlib import Path, PurePosixPath

import pytest

from mdrefit.backend import TransactionStatus
from mdrefit.domain.intents import (
    Insert,
    Move,
    MoveKind,
    ResolvedMove,
)
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.engine import (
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
from .support import commit, commit_validated, move_file, plan, prepare, publish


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
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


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
    result = committed.prepare_undo(live).inverse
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
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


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
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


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
        {donor: FileIdentity(1, 1), receiver: FileIdentity(1, 2)}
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
        committed.prepare_undo(Snapshot(drifted_files))
    assert publish(live, committed.prepare_undo(live).inverse) == base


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
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files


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

    only_appendix = publish(both, tips_edit.prepare_undo(both).inverse)
    assert only_appendix.files[guide] == setup + steps + appendix.encode()
    restored = publish(only_appendix, appendix_edit.prepare_undo(only_appendix).inverse)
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
    assert publish(edited, committed.prepare_undo(edited).inverse).files[
        path
    ] == base.files[path].replace(b"Text three.", b"Updated three.")
    occupied = Snapshot(
        {path: live.files[path].replace(b"## Three", b"## Extra\n\nOther.\n\n## Three")}
    )
    committed.verify_applied(occupied)
    with raises_conflict(Reason.OCCUPIED):
        committed.prepare_undo(occupied)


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
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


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
    assert publish(applied, committed.prepare_undo(applied).inverse) == drifted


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
    assert publish(live, committed.prepare_undo(live).inverse).files == newer.files
    modified = Snapshot(
        dict(live.files)
        | {receiver: live.files[receiver].replace(b"Instructions.", b"Edited.")}
    )
    with raises_conflict(Reason.MODIFIED):
        committed.prepare_undo(modified)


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
    assert publish(live, committed.prepare_undo(live).inverse) == base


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
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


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
    assert publish(applied, committed.prepare_undo(applied).inverse) == base
    drifted = Snapshot(
        dict(applied.files) | {guide: remaining.replace(b"Second:", b"Changed:")}
    )
    with raises_conflict(Reason.AMBIGUOUS):
        committed.verify_applied(drifted)
    with raises_conflict(Reason.AMBIGUOUS):
        committed.prepare_undo(drifted)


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
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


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
    assert publish(applied, committed.prepare_undo(applied).inverse) == base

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
    assert publish(independent, committed.prepare_undo(independent).inverse).files == {
        donor: base.files[donor],
        receiver: b"## Notes\n\nAdded.\n\nLast.",
    }
    drifted = Snapshot(
        dict(applied.files) | {receiver: observed.replace(b"Last.", b"Changed.")}
    )
    with raises_conflict(Reason.AMBIGUOUS):
        committed.verify_applied(drifted)
    with raises_conflict(Reason.AMBIGUOUS):
        committed.prepare_undo(drifted)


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
        committed.prepare_undo(blocked)
    assert publish(edited, committed.prepare_undo(edited).inverse).files == {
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
    assert publish(live, committed.prepare_undo(live).inverse) == base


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
        committed.prepare_undo(edited)
    assert publish(live, committed.prepare_undo(live).inverse) == base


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
        committed.prepare_undo(edited)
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
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files
    edited = Snapshot({path: inserted.encode() + live.files[path]})
    with raises_conflict(Reason.AMBIGUOUS):
        committed.prepare_undo(edited)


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
        mv_committed.prepare_undo(shifted)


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
        c1.prepare_undo(s2)
    with raises_conflict(Reason.MODIFIED):
        c1.verify_applied(s2)

    # Safe reverse order (2, 1) restores exact seed bytes including separators.
    restored_1 = publish(s2, c2.prepare_undo(s2).inverse)
    restored_seed = publish(restored_1, c1.prepare_undo(restored_1).inverse)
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
        commits[1].prepare_undo(live)
    with raises_conflict(Reason.MODIFIED):
        commits[1].verify_applied(live)

    restored = live
    for committed in reversed(commits):
        restored = publish(restored, committed.prepare_undo(restored).inverse)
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
    after_undo_ref = publish(s_mid, c_ref.prepare_undo(s_mid).inverse)
    restored = publish(after_undo_ref, c_mid.prepare_undo(after_undo_ref).inverse)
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
    after_undo_a1 = publish(s_a2, c_a1.prepare_undo(s_a2).inverse)
    c_a2.verify_applied(after_undo_a1)
    restored_2 = publish(after_undo_a1, c_a2.prepare_undo(after_undo_a1).inverse)
    assert restored_2.files == seed.files
