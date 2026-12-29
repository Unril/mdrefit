"""Document-level ownership and transfer of closing reference definitions."""

from pathlib import PurePosixPath

import pytest

from mdrefit.domain.intents import Insert, Move, Remove, Update, UpdateScope
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.errors import Reason
from mdrefit.storage.filesystem import Snapshot
from tests.assertions import raises_conflict

from .support import commit, move_file, plan, publish


def _assert_notes_round_trip(
    original: bytes, *operations: Update | Remove | Insert, expected: bytes
) -> None:
    path = PurePosixPath("notes.md")
    base = Snapshot({path: original})
    tx, _ = plan(base, operations)
    committed, applied = commit(base, tx)
    assert applied.files[path] == expected
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


def test_last_body_and_closing_definitions_have_independent_ownership() -> None:
    _assert_notes_round_trip(
        b"# Main\nOld\n\n[a]: target.md\n\n[b]: <other.md>\n\n",
        Update(
            target=VfsPath.parse("notes.md/# Main"),
            scope=UpdateScope.BODY,
            new="New\n\n",
        ),
        Update(
            target=VfsPath.parse("notes.md/@references"),
            scope=UpdateScope.ALL,
            old="other.md",
            new="more.md",
        ),
        expected=b"# Main\nNew\n\n[a]: target.md\n\n[b]: <more.md>\n\n",
    )


def test_body_replacement_preserves_definition_separator() -> None:
    operation = Update(
        target=VfsPath.parse("notes.md/# Main"), scope=UpdateScope.BODY, new="New"
    )
    _assert_notes_round_trip(
        b"# Main\nOld\n\n[a]: target.md\n",
        operation,
        expected=b"# Main\nNew\n\n[a]: target.md\n",
    )


def test_insert_definitions_into_document_without_closing_block() -> None:
    slot = VfsDestination(VfsPath.parse("notes.md/@references"))
    _assert_notes_round_trip(
        b"# Main\nOld",
        Insert(content="[a]: target.md\n", destination=slot),
        expected=b"# Main\nOld\n\n[a]: target.md\n",
    )


def test_insert_section_cannot_discard_definitions() -> None:
    path = PurePosixPath("notes.md")
    base = Snapshot({path: b"# Main\n"})
    slot = VfsDestination(VfsPath.parse("notes.md"))
    with raises_conflict(Reason.CONSTRAINT, match="@references"):
        plan(base, (Insert(content="# More\n\n[a]: target.md\n", destination=slot),))


@pytest.mark.parametrize("move", [False, True])
def test_transfer_closing_definitions_rebases_links_and_roundtrips(
    *, move: bool
) -> None:
    donor, target = PurePosixPath("docs/a.md"), PurePosixPath("b.md")
    base = Snapshot(
        {
            donor: b"# A\n\n[a]: image.png\n[c]: more.md\n",
            target: b"# B\n\n[b]: b.png\n",
        }
    )
    source = VfsPath.parse("docs/a.md/@references")
    destination = VfsDestination(VfsPath.parse("b.md/@references" if move else "b.md"))
    operation = (
        Move(source=source, destination=destination)
        if move
        else Insert(content=source, destination=destination)
    )
    tx, _ = plan(base, (operation,), repair_links=True)
    committed, applied = commit(base, tx)
    assert applied.files[donor] == (b"# A\n\n" if move else base.files[donor])
    assert (
        applied.files[target]
        == b"# B\n\n[b]: b.png\n[a]: docs/image.png\n[c]: docs/more.md\n"
    )
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


@pytest.mark.parametrize(
    "operation",
    [
        Move(
            source=VfsPath.parse("a.md/@references"),
            destination=VfsDestination(VfsPath.parse("z/b.md")),
        ),
        Remove(target=VfsPath.parse("a.md/@references")),
    ],
)
@pytest.mark.parametrize(
    ("use", "warn"),
    [
        (b"[see][a]\n", True),
        (b"# Topic\n\n![image][a]\n", True),
        (b"![outer ![inner][a]](img.png)\n", True),
        (b"![outer ![mid [see][a]](img.png)](img.png)\n", True),
        (b"`![outer ![inner][a]](img.png)`\n", False),
        (b"`[a]`\n", False),
    ],
)
def test_departing_definitions_warn_only_for_resolved_donor_uses(
    operation: Move | Remove, use: bytes, *, warn: bool
) -> None:
    donor = PurePosixPath("a.md")
    base = Snapshot(
        {
            donor: use + b"\n[a]: img.png\n",
            PurePosixPath("z/b.md"): b"# Receiver\n",
            PurePosixPath("img.png"): b"png",
        }
    )
    tx, candidate = plan(base, (operation,), repair_links=True)
    assert (
        any("reference definition" in warning for warning in candidate.effects.warnings)
        is warn
    )
    committed, applied = commit(base, tx)
    assert applied.files[donor] == use + b"\n"
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


@pytest.mark.parametrize(
    "operation",
    [
        Move(
            source=VfsPath.parse("a.md/@references"),
            destination=VfsDestination(VfsPath.parse("z/b.md")),
        ),
        Insert(
            content=VfsPath.parse("a.md/@references"),
            destination=VfsDestination(VfsPath.parse("z/b.md")),
        ),
        move_file(PurePosixPath("a.md"), PurePosixPath("z/b.md")),
    ],
)
def test_transfer_multiline_definition_preserves_layout_and_rebases_destination(
    operation: Move | Insert,
) -> None:
    donor, target = PurePosixPath("a.md"), PurePosixPath("z/b.md")
    base = Snapshot(
        {
            donor: (
                b'[a]:\n  image.png\n[b]:\n  <image.png> "title"\n'
                b'[c]: image.png "my\n  title"\n[d\ne]: image.png\n[f\\]g]: image.png\n'
            ),
            target: b"# B\n\n",
            PurePosixPath("image.png"): b"image",
        }
    )
    tx, _ = plan(base, (operation,), repair_links=True)
    committed, applied = commit(base, tx)
    assert applied.files[target] == (
        b'# B\n\n[a]:\n  ../image.png\n[b]:\n  <../image.png> "title"\n'
        b'[c]: ../image.png "my\n  title"\n[d\ne]: ../image.png\n[f\\]g]: ../image.png\n'
    )
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


def test_copy_definitions_preserves_donor_uses_without_a_split_warning() -> None:
    base = Snapshot(
        {
            PurePosixPath("a.md"): b"[see][a]\n\n[a]: image.png\n",
            PurePosixPath("b.md"): b"# B\n",
            PurePosixPath("image.png"): b"image",
        }
    )
    operation = Insert(
        content=VfsPath.parse("a.md/@references"),
        destination=VfsDestination(VfsPath.parse("b.md")),
    )
    _, candidate = plan(base, (operation,), repair_links=True)
    assert not any(
        "reference definition" in warning for warning in candidate.effects.warnings
    )


@pytest.mark.parametrize(
    ("old", "new", "warn"),
    [
        ("[first]: one.md\n", "", True),
        ("[second]", "[other]", True),
        (None, "", True),
        ("[first]", "[FIRST]", False),
        ("one.md", "third.md", False),
        ("[unused]: extra.md\n", "", False),
    ],
)
def test_definition_updates_warn_for_lost_normalized_labels(
    old: str | None, new: str, *, warn: bool
) -> None:
    path = PurePosixPath("a.md")
    base = Snapshot(
        {
            path: b"[use][FIRST]\n\n# Topic\n\n![pic][second]\n\n[first]: one.md\n[second]: two.md\n[unused]: extra.md\n"
        }
    )
    operation = Update(
        target=VfsPath.parse("a.md/@references"),
        scope=UpdateScope.ALL,
        old=old,
        new=new,
    )
    tx, candidate = plan(base, (operation,))
    assert (
        any("reference definition" in warning for warning in candidate.effects.warnings)
        is warn
    )
    committed, applied = commit(base, tx)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


@pytest.mark.parametrize("copied", [False, True])
def test_section_transfer_keeps_its_parsed_definition_without_a_split_warning(
    *, copied: bool
) -> None:
    base = Snapshot(
        {
            PurePosixPath("a.md"): b"# Guide\n\n[one]\n\n[one]: one.md\n\n# More\n",
            PurePosixPath("one.md"): b"# One\n",
            PurePosixPath("b.md"): b"# Receiver\n",
        }
    )
    source = VfsPath.parse("a.md/# Guide")
    destination = VfsDestination(VfsPath.parse("b.md"))
    operation = (
        Insert(content=source, destination=destination)
        if copied
        else Move(source=source, destination=destination)
    )
    tx, candidate = plan(base, (operation,))
    assert not any(
        "reference definition" in warning for warning in candidate.effects.warnings
    )
    committed, applied = commit(base, tx)
    receiver = applied.files[PurePosixPath("b.md")].splitlines()
    assert b"[one]" in receiver
    assert b"[one]: one.md" in receiver
    if copied:
        assert applied.files[PurePosixPath("a.md")] == base.files[PurePosixPath("a.md")]
    else:
        assert b"# Guide" not in applied.files[PurePosixPath("a.md")]
        assert b"[one]: one.md" not in applied.files[PurePosixPath("a.md")]
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


@pytest.mark.parametrize(
    ("body", "warn"),
    [
        ("No links remain.\n\n", False),
        ("An unrelated [inline](one.md).\n\n", False),
        ("[a](one.md) and `[a]`\n\n", False),
        ("Escaped \\[a] and [a][other]\n\n[other]: one.md\n\n", False),
        ("[**a**][a]\n\n", True),
        ("Kept [see][A] here.\n\n", True),
    ],
)
def test_body_replacement_checks_only_surviving_reference_uses(
    body: str, *, warn: bool
) -> None:
    base = Snapshot(
        {
            PurePosixPath("a.md"): b"# Guide\n\n[see][a]\n\n[a]: one.md\n\n# More\n",
            PurePosixPath("one.md"): b"# One\n",
        }
    )
    operation = Update(
        target=VfsPath.parse("a.md/# Guide"), scope=UpdateScope.BODY, new=body
    )
    _, candidate = plan(base, (operation,))
    assert (
        any("reference definition" in warning for warning in candidate.effects.warnings)
        is warn
    )


def test_duplicate_omission_does_not_transfer_an_orphan_separator_to_the_receivers_body() -> (
    None
):
    source, target = PurePosixPath("a.md"), PurePosixPath("b.md")
    base = Snapshot(
        {
            source: b"[first]: image.png\n\n[one]: icon.png\n",
            target: b"[First]: image.png\n\n# Footer\n",
            PurePosixPath("image.png"): b"image",
            PurePosixPath("icon.png"): b"icon",
        }
    )
    operation = Insert(
        content=VfsPath.parse("a.md/@references"),
        destination=VfsDestination(VfsPath.parse("b.md")),
    )
    tx, _ = plan(base, (operation,))
    committed, applied = commit(base, tx)
    assert (
        applied.files[target] == b"[First]: image.png\n\n# Footer\n\n[one]: icon.png\n"
    )
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


def test_literal_insert_rejects_conflicting_normalized_labels() -> None:
    base = Snapshot({PurePosixPath("b.md"): b"[my label]: base.md\n"})
    operation = Insert(
        content="[ My  Label ]: changed.md\n",
        destination=VfsDestination(VfsPath.parse("b.md/@references")),
    )
    with raises_conflict(Reason.CONSTRAINT, match="MY LABEL"):
        plan(base, (operation,))


@pytest.mark.parametrize(
    "operation",
    [
        Insert(
            content="[  First ]: image.png\n[keep]: docs/new.png\n",
            destination=VfsDestination(VfsPath.parse("b.md/@references")),
        ),
        Insert(
            content=VfsPath.parse("docs/a.md/@references"),
            destination=VfsDestination(VfsPath.parse("b.md")),
        ),
        Move(
            source=VfsPath.parse("docs/a.md/@references"),
            destination=VfsDestination(VfsPath.parse("b.md")),
        ),
        move_file(PurePosixPath("docs/a.md"), PurePosixPath("b.md")),
    ],
)
def test_equivalent_label_is_skipped_before_rebasing_a_retained_definition(
    operation: Move | Insert,
) -> None:
    source, target = PurePosixPath("docs/a.md"), PurePosixPath("b.md")
    base = Snapshot(
        {
            source: b"[ FIRST ]: ../image.png\n[keep]: new.png\n",
            target: b'[first]: image.png "Receiver title"\n',
            PurePosixPath("image.png"): b"image",
            PurePosixPath("docs/new.png"): b"new",
        }
    )
    tx, _ = plan(base, (operation,), repair_links=True)
    committed, applied = commit(base, tx)
    assert (
        applied.files[target]
        == b'[first]: image.png "Receiver title"\n[keep]: docs/new.png\n'
    )
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


def test_copy_definitions_rejects_normalized_conflicts() -> None:
    base = Snapshot(
        {
            PurePosixPath("a.md"): b"[A]: first.md\n",
            PurePosixPath("b.md"): b"[a]: second.md\n",
        }
    )
    with raises_conflict(Reason.CONSTRAINT, match="Conflicting"):
        plan(
            base,
            (
                Insert(
                    content=VfsPath.parse("a.md/@references"),
                    destination=VfsDestination(VfsPath.parse("b.md")),
                ),
            ),
        )


def test_merge_keeps_combined_definitions_after_new_sections() -> None:
    donor, target = PurePosixPath("a.md"), PurePosixPath("b.md")
    base = Snapshot({donor: b"# A\n\n[a]: x\n", target: b"# B\n\n[b]: y\n"})
    tx, _ = plan(base, (move_file(donor, target),))
    committed, applied = commit(base, tx)
    assert applied.files[target] == b"# B\n\n# A\n\n[b]: y\n[a]: x\n"
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


def test_undo_restores_embedded_definitions_as_part_of_a_removed_section() -> None:
    _assert_notes_round_trip(
        b"# Local\n\n[local]: here\n\n# More\n\n[final]: there\n",
        Remove(target=VfsPath.parse("notes.md/# Local")),
        expected=b"# More\n\n[final]: there\n",
    )


@pytest.mark.parametrize(
    "text",
    [
        b"> [a]: quoted\n",
        b"- [a]: local\n",
        b"    [a]: code\n",
        b"[a]: early\n\nMore\n",
    ],
)
def test_nested_and_embedded_definitions_do_not_create_a_closing_block(
    text: bytes,
) -> None:
    base = Snapshot({PurePosixPath("notes.md"): text})
    operation = Update(
        target=VfsPath.parse("notes.md/@references"),
        scope=UpdateScope.ALL,
        new="[a]: end\n",
    )
    with raises_conflict(Reason.MISSING):
        plan(base, (operation,))


def test_remove_only_closing_top_level_definitions() -> None:
    retained = (
        b"[early]: keep\n\nText\n\n> [quoted]: keep\n\n```\n[code]: keep\n```\n\n"
    )
    _assert_notes_round_trip(
        retained + b'[last]: remove\n  "title"\n',
        Remove(target=VfsPath.parse("notes.md/@references")),
        expected=retained,
    )
