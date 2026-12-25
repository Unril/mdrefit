"""Tests for section extraction (T4) and whole-document merge (T5)."""

from pathlib import Path
from typing import NamedTuple

import pytest

from mdrefit.domain.changes import (
    ConsumedDocument,
    SubtreeChange,
    WrapperAction,
    WrapperChange,
)
from mdrefit.domain.intents import Insert, Move, MoveKind, ResolvedMove
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.domain.vfs import VfsDraft
from mdrefit.engine import plan
from mdrefit.errors import (
    ConflictError,
    InputError,
    InputErrorCode,
    Reason,
    StorageError,
    StorageErrorCode,
)
from mdrefit.storage.filesystem import (
    FileBatch,
    FileSystem,
    Snapshot,
    WriteDependency,
    path_to_vfs,
)

from .support import commit, move_file, publish, snapshot_evidence


@pytest.mark.parametrize(
    ("destination", "receiver_text", "owned"),
    [
        (
            "handbook.md",
            b"# Handbook\n\nKept.\n",
            b"\nNotes\n-----\n\n### Detail\n\nKeep  \nLast",
        ),
        (
            "handbook.md/# Handbook/## Parent",
            b"# Handbook\n\n## Parent\n\nKept.\n",
            b"### Notes\n\n#### Detail\n\nKeep  \nLast",
        ),
        ("handbook.md", b"", b"Notes\n=====\n\n## Detail\n\nKeep  \nLast"),
    ],
    ids=["enclosing-title", "explicit-parent", "empty-receiver"],
)
def test_document_merge_preserves_format_and_reverses_ownership(
    destination: str, receiver_text: bytes, owned: bytes
) -> None:
    donor, receiver = Path("notes.md"), Path("handbook.md")
    original = b"\xef\xbb\xbfNotes\r\n=====\r\n\r\n##### Detail\r\n\r\nKeep  \r\nLast"
    metadata = b"---\ntitle: Keep\n---\n\n" if receiver_text else b""
    base = Snapshot({donor: original, receiver: metadata + receiver_text})
    move = Move(
        source=path_to_vfs(donor),
        destination=VfsDestination(VfsPath.parse(destination)),
    )
    tx, tx_cand = plan(base, (move,))
    assert any(
        "notes.md" in message and "consum" in message.lower()
        for message in tx_cand.effects.warnings
    )
    repaired = Snapshot(
        dict(base.files) | {donor: original.replace(b"Last", b"Changed")}
    )
    with pytest.raises(ConflictError) as exc:
        tx.revalidate(repaired)
    assert exc.value.reason == Reason.MODIFIED
    mixed = Snapshot(dict(base.files) | {donor: original.replace(b"\r\n", b"\n", 1)})
    with pytest.raises(ConflictError) as exc:
        tx.revalidate(mixed)
    assert exc.value.reason == Reason.MODIFIED
    with pytest.raises(StorageError) as failure:
        plan(mixed, (move,))
    assert failure.value.code is StorageErrorCode.UNSUPPORTED_LINE_ENDINGS
    format_changed = Snapshot(
        dict(base.files) | {donor: original.replace(b"\r\n", b"\n")}
    )
    with pytest.raises(ConflictError) as exc:
        tx.revalidate(format_changed)
    assert exc.value.reason == Reason.MODIFIED
    validated = tx.revalidate(base)
    transfer = next(
        change
        for change in validated.candidate.effects.write_set
        if isinstance(change, SubtreeChange)
    )
    assert transfer.before == ConsumedDocument(
        path=path_to_vfs(donor),
        text="Notes\n=====\n\n##### Detail\n\nKeep  \nLast",
    )
    assert validated.candidate.batch.dependencies == (
        WriteDependency(donor=donor, receiver=receiver),
    )
    deletion = next(
        change for change in validated.candidate.batch.files if change.path == donor
    )
    assert (
        deletion.before,
        deletion.after,
        deletion.format.bom,
        deletion.format.newline,
    ) == (original, None, True, "\r\n")
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    applied = publish(base, validated.candidate)
    assert applied.files == {receiver: metadata + receiver_text + owned}
    committed.verify_applied(applied)
    inverse = committed.prepare_undo(applied).inverse
    assert inverse.batch.dependencies == (
        WriteDependency(donor=receiver, receiver=donor),
    )
    assert publish(applied, inverse) == base
    for recreated in (original, b"\xff"):
        occupied = Snapshot(dict(applied.files) | {donor: recreated})
        for check in (committed.verify_applied, committed.prepare_undo):
            with pytest.raises(ConflictError) as error:
                check(occupied)
            assert error.value.reason == Reason.OCCUPIED


def test_document_merge_preserves_unrelated_receiver_edits_and_refuses_a_changed_root() -> (
    None
):
    donor, receiver, index = Path("notes.md"), Path("handbook.md"), Path("index.md")
    original = b"\xef\xbb\xbf# Handbook\r\n\r\n## Existing\r\n\r\nKeep.\r\n\r\n"
    base = Snapshot(
        {
            donor: b"Plain donor text.",
            receiver: original,
            index: b"See [Notes](notes.md).\n",
        }
    )
    tx, _ = plan(base, (move_file(donor, receiver),), repair_links=True)
    live = Snapshot(
        dict(base.files) | {receiver: original.replace(b"Keep.", b"Before.")}
    )
    committed, applied = commit(live, tx)
    assert (
        applied.files[receiver]
        == live.files[receiver] + b"## notes\r\n\r\nPlain donor text."
    )
    assert applied.files[index] == b"See [Notes](handbook.md#notes).\n"
    independent = Snapshot(
        dict(applied.files)
        | {receiver: applied.files[receiver].replace(b"Before.", b"After.")}
    )
    committed.verify_applied(independent)
    assert publish(independent, committed.prepare_undo(independent).inverse).files == {
        donor: base.files[donor],
        receiver: original.replace(b"Keep.", b"After."),
        index: base.files[index],
    }
    changed = Snapshot(
        dict(independent.files)
        | {
            receiver: independent.files[receiver].replace(
                b"Plain donor", b"Changed donor"
            )
        }
    )
    slug_drift = Snapshot(
        dict(independent.files)
        | {receiver: independent.files[receiver].replace(b"## Existing", b"## notes!")}
    )
    for check in (committed.verify_applied, committed.prepare_undo):
        with pytest.raises(ConflictError) as exc:
            check(changed)
        assert exc.value.reason == Reason.MODIFIED
        with pytest.raises(ConflictError, match="heading anchors changed") as exc:
            check(slug_drift)
        assert exc.value.reason == Reason.MODIFIED


def test_document_merge_rejects_deep_tree_exceeding_h6() -> None:
    donor, receiver, index = Path("levels.md"), Path("handbook.md"), Path("index.md")
    headings = "".join(f"{'#' * level} Level {level}\n\n" for level in range(1, 7))
    base = Snapshot(
        {
            donor: headings.encode(),
            receiver: b"# Handbook\n\n## Parent\n",
            index: b"[Deep](levels.md#level-6)\n",
        }
    )
    move = Move(
        source=path_to_vfs(donor),
        destination=VfsDestination(VfsPath.parse("handbook.md/# Handbook/## Parent")),
    )
    with pytest.raises(ConflictError, match=r"Level 5.*H7") as exc:
        plan(base, (move,), repair_links=True)
    assert exc.value.reason == Reason.CONSTRAINT


@pytest.mark.parametrize(
    ("source", "destination", "receiver_text"),
    [
        (b"---\na: b\n---\n\n# Notes\n", "handbook.md", b"# Handbook\n"),
        (b"+++\na = 1\n+++\n\n# Notes\n", "handbook.md", b"# Handbook\n"),
        (b"- # Notes\n\n  Body.\n", "handbook.md", b"# Handbook\n"),
        (b"# Notes\n", "notes.md/# Notes", b"# Handbook\n"),
        (b"# Notes\n", "handbook.md", b"# One\n\n# Two\n"),
        (b"# Notes\n", "handbook.md", b"Preamble outside.\n\n# Handbook\n"),
    ],
)
def test_document_merge_refuses_unsafe_endpoints(
    source: bytes, destination: str, receiver_text: bytes
) -> None:
    base = Snapshot({Path("notes.md"): source, Path("handbook.md"): receiver_text})
    move = Move(
        source=VfsPath.parse("notes.md"),
        destination=VfsDestination(VfsPath.parse(destination)),
    )
    with pytest.raises(ConflictError) as error:
        plan(base, (move,))
    assert error.value.reason == Reason.CONSTRAINT


def test_extraction_refuses_generated_slug_drift_at_apply() -> None:
    guide, directory = Path("guide.md"), Path("docs")
    base = Snapshot(
        {guide: b"# Guide\n\n### Intro\n\nA.\n\n### Notes\n\nB.\n"},
        frozenset({directory}),
    )
    move = Move(
        source=VfsPath.parse("guide.md/# Guide/### Notes"),
        destination=VfsDestination(VfsPath.parse("docs")),
    )
    tx, _ = plan(base, (move,))
    # Adding an earlier root heading with the same slug ("notes") keeps
    # guide.md/# Guide/### Notes at the same address while shifting its
    # derived extraction filename from notes.md to notes-1.md at apply time.
    drifted = Snapshot(
        {
            guide: (
                b"# Notes\n\nEarlier.\n\n# Guide\n\n### Intro\n\nA.\n\n"
                b"### Notes\n\nB.\n"
            )
        },
        frozenset({directory}),
    )
    with pytest.raises(ConflictError) as error:
        tx.revalidate(drifted)
    assert error.value.reason == Reason.MODIFIED


def test_extraction_uses_original_slug_and_normalizes_both_destination_forms() -> None:
    guide, directory = Path("guide.md"), Path("docs")
    original = b"\xef\xbb\xbf# Guide\r\n\r\n### Notes\r\n\r\nFirst.\r\n\r\n### Notes ###\r\n\r\nLast.\r\n\r\n##### Detail\r\n\r\n```\r\n### Not a heading\r\n```"
    base = Snapshot({guide: original}, frozenset({directory}))
    source = VfsPath.parse("guide.md/# Guide/### Notes[2]")
    batches: list[FileBatch] = []
    for destination, final in (
        ("docs", "docs/notes-1.md"),
        ("docs/notes-1.md", "docs/notes-1.md"),
        ("absent/nested/notes.md", "absent/nested/notes.md"),
    ):
        move = Move(
            source=source, destination=VfsDestination(VfsPath.parse(destination))
        )
        tx, tx_cand = plan(base, (move,))
        assert tx_cand.effects.resolved_moves == (
            ResolvedMove(
                kind=MoveKind.EXTRACT_SECTION,
                source=source,
                destination=VfsDestination(VfsPath.parse(final)),
            ),
        )
        occupied = Snapshot(
            dict(base.files) | {Path(final): b"# Occupied\n"}, base.directories
        )
        with pytest.raises(ConflictError) as exc:
            tx.revalidate(occupied)
        assert exc.value.reason == Reason.OCCUPIED
        validated = tx.revalidate(base)
        batches.append(validated.candidate.batch)
        committed = validated.commit(snapshot_evidence(base, validated.candidate))
        applied = publish(base, validated.candidate)
        assert (
            applied.files[Path(final)]
            == b"\xef\xbb\xbf# Notes ###\r\n\r\nLast.\r\n\r\n## Detail\r\n\r\n```\r\n### Not a heading\r\n```"
        )
        assert (
            applied.files[guide]
            == b"\xef\xbb\xbf# Guide\r\n\r\n### Notes\r\n\r\nFirst.\r\n"
        )
        committed.verify_applied(applied)
        assert (
            publish(applied, committed.prepare_undo(applied).inverse).files
            == base.files
        )
    assert batches[0] == batches[1]


@pytest.mark.parametrize(
    ("title", "destination", "donor_name", "occupied", "reason"),
    [
        ("!!!", "docs", "guide.md", False, Reason.CONSTRAINT),
        ("CON", "docs", "guide.md", False, Reason.CONSTRAINT),
        ("Notes", "missing", "guide.md", False, Reason.CONSTRAINT),
        ("Notes", "docs", "guide.md", True, Reason.OCCUPIED),
        ("Notes", "docs", "docs/notes.md", False, Reason.OCCUPIED),
    ],
)
def test_extraction_refuses_unsafe_or_occupied_filename(
    title: str, destination: str, donor_name: str, occupied: bool, reason: Reason
) -> None:
    donor = Path(donor_name)
    files = {donor: f"## {title}\n\nContent.\n".encode()}
    if occupied:
        files[Path("docs/notes.md")] = b"# Existing\n"
    base = Snapshot(files, frozenset({Path("docs")}))
    move = Move(
        source=VfsPath.parse(f"{donor_name}/## {title}"),
        destination=VfsDestination(VfsPath.parse(destination)),
    )
    with pytest.raises(ConflictError) as error:
        plan(base, (move,))
    assert error.value.reason == reason


def test_grouped_extraction_preserves_original_slugs_after_detach() -> None:
    guide, docs = Path("guide.md"), Path("docs")
    base = Snapshot(
        {guide: b"# Guide\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n"},
        frozenset({docs}),
    )
    moves = tuple(
        Move(
            source=VfsPath.parse(f"guide.md/# Guide/## Notes[{ordinal}]"),
            destination=VfsDestination(path_to_vfs(docs)),
        )
        for ordinal in (1, 2)
    )
    tx, _ = plan(base, moves)
    committed, applied = commit(base, tx)
    assert applied.files[docs / "notes.md"] == b"# Notes\n\nFirst.\n\n"
    assert applied.files[docs / "notes-1.md"] == b"# Notes\n\nSecond.\n"
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


def test_extraction_keeps_setext_syntax_and_hard_breaks() -> None:
    guide, receiver = Path("guide.md"), Path("notes.md")
    base = Snapshot({guide: b"# Guide\n\nNotes\n-----\n\nKeep this  \nLast"})
    move = Move(
        source=VfsPath.parse("guide.md/# Guide/## Notes"),
        destination=VfsDestination(path_to_vfs(receiver)),
    )
    tx, _ = plan(base, (move,))
    committed, applied = commit(base, tx)
    assert applied.files[receiver] == b"Notes\n=====\n\nKeep this  \nLast"
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


@pytest.mark.parametrize("destination", ["notes.md", "docs"])
@pytest.mark.parametrize("heading", ["# Notes", "### Notes"])
def test_extraction_rejects_a_list_owned_root(heading: str, destination: str) -> None:
    guide = Path("guide.md")
    base = Snapshot(
        {guide: f"# Guide\n\n- {heading}\n\n  Content.\n".encode()},
        frozenset({Path("docs")}),
    )
    parent = "# Guide/" if heading.startswith("##") else ""
    move = Move(
        source=VfsPath.parse(f"guide.md/{parent}{heading}"),
        destination=VfsDestination(VfsPath.parse(destination)),
    )
    with pytest.raises(ConflictError) as error:
        plan(base, (move,))
    assert error.value.reason == Reason.CONSTRAINT


def test_extraction_preserves_nested_lists_in_a_standalone_h1_body() -> None:
    guide, receiver = Path("guide.md"), Path("notes.md")
    section = b"# Notes\n\n- Keep this\n  - And its child\n"
    base = Snapshot({guide: b"# Guide\n\n" + section})
    move = Move(
        source=VfsPath.parse("guide.md/# Notes"),
        destination=VfsDestination(path_to_vfs(receiver)),
    )
    tx, _ = plan(base, (move,))
    committed, applied = commit(base, tx)
    assert applied.files[receiver] == section
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


def test_grouped_extraction_refuses_colliding_slugs() -> None:
    files = {Path(filename): b"## Notes\n" for filename in ("first.md", "second.md")}
    base = Snapshot(files, frozenset({Path("docs")}))
    moves = tuple(
        Move(
            source=VfsPath.parse(f"{path}/## Notes"),
            destination=VfsDestination(VfsPath.parse("docs")),
        )
        for path in files
    )
    with pytest.raises(ConflictError) as error:
        plan(base, moves)
    assert error.value.reason == Reason.OCCUPIED


def test_adjacent_extractions_restore_one_outer_gap_in_source_order() -> None:
    guide = Path("guide.md")
    original = b"# Guide\n\n## Intro\n\nIntro body.\n\n## Install\n\nInstall body.\n\n## Configure\n\nConfigure body.\n\n## Verify\n\nVerify body.\n\n## Reference\n\nReference body.\n"
    base = Snapshot({guide: original})
    order = ("Verify", "Install", "Configure")
    moves = tuple(
        Move(
            source=VfsPath.parse(f"guide.md/# Guide/## {title}"),
            destination=VfsDestination(VfsPath.parse(f"{title.lower()}.md")),
        )
        for title in order
    )
    tx, tx_cand = plan(base, moves)
    effects = [
        change
        for change in tx_cand.effects.write_set
        if isinstance(change, SubtreeChange)
    ]
    assert len(effects) == 3
    assert len({change.restore_gap for change in effects}) == 1
    validated = tx.revalidate(base)
    assert (
        len([file for file in validated.candidate.batch.files if file.path == guide])
        == 1
    )
    assert [
        dependency.receiver.name
        for dependency in validated.candidate.batch.dependencies
    ] == [f"{title.lower()}.md" for title in order]
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    applied = publish(base, validated.candidate)
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base
    occupied = Snapshot(
        dict(applied.files)
        | {
            guide: applied.files[guide].replace(
                b"## Reference", b"## Occupant\n\nOther.\n\n## Reference"
            )
        }
    )
    with pytest.raises(ConflictError) as error:
        committed.prepare_undo(occupied)
    assert error.value.reason == Reason.OCCUPIED
    edited = Snapshot(
        dict(applied.files)
        | {guide: applied.files[guide].replace(b"Intro body.", b"Independent edit.")}
    )
    inverse = committed.prepare_undo(edited).inverse
    assert [dependency.donor.name for dependency in inverse.batch.dependencies] == [
        f"{title.lower()}.md" for title in reversed(order)
    ]
    assert publish(edited, inverse).files == {
        guide: original.replace(b"Intro body.", b"Independent edit.")
    }


def test_document_merge_with_repair_links_false_revalidates_cleanly() -> None:
    base = Snapshot(
        {
            Path("donor.md"): b"# Donor\n\nBody.\n",
            Path("recv.md"): b"# Guide\n\nIntro.\n",
            Path("other.md"): b"See [Donor](donor.md).\n",
        }
    )
    tx, _ = plan(
        base,
        (
            Move(
                source=path_to_vfs(Path("donor.md")),
                destination=VfsDestination(path_to_vfs(Path("recv.md"))),
            ),
        ),
        repair_links=False,
    )
    committed, live = commit(base, tx)
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files


class _FolderMergeFixture(NamedTuple):
    base: Snapshot
    move: Move
    install: Path
    debug: Path
    receiver: Path
    install_bytes: bytes
    debug_bytes: bytes


def _folder_merge_fixture() -> _FolderMergeFixture:
    """Build the shared folder-merge snapshot and move targeting docs/installation.md."""
    install = Path("docs/notes/01-install.md")
    debug = Path("docs/notes/02-debug.md")
    asset = Path("docs/notes/diagram.png")
    archived = Path("docs/notes/archive/older.md")
    ignored = Path("docs/notes/wip.md")
    gitignore = Path("docs/notes/.gitignore")
    receiver = Path("docs/installation.md")
    index = Path("index.md")
    install_bytes = (
        b"\xef\xbb\xbf# Install\r\n\r\n## Requirements\r\n\r\n"
        b"See [Logs](02-debug.md#logs) and ![Diagram](diagram.png).\r\n"
    )
    debug_bytes = (
        b"# Debug\n\n## Logs\n\n### Trace\n\n"
        b"Back to [Install](01-install.md) and ![Diagram](diagram.png)."
    )
    base = Snapshot(
        {
            install: install_bytes,
            debug: debug_bytes,
            asset: b"\x89PNG\xff",
            archived: b"# Older\n\nKept.\n",
            ignored: b"# WIP\n\nIgnored.\n",
            gitignore: b"wip.md\n",
            receiver: b"# Installation\n\n## Setup\n\n### Notes\n\nIntro.\n",
            index: (
                b"[Install](docs/notes/01-install.md) "
                b"[Trace](docs/notes/02-debug.md#trace) "
                b"[Older](docs/notes/archive/older.md)\n"
            ),
        },
        frozenset({Path("docs/notes"), Path("docs/notes/archive")}),
    )
    notes_target = VfsPath.parse(
        "docs/installation.md/# Installation/## Setup/### Notes"
    )
    move = Move(
        source=VfsPath.parse("docs/notes"),
        destination=VfsDestination(notes_target),
    )
    return _FolderMergeFixture(
        base=base,
        move=move,
        install=install,
        debug=debug,
        receiver=receiver,
        install_bytes=install_bytes,
        debug_bytes=debug_bytes,
    )


def test_folder_merge_under_section_orders_donors_repairs_links_and_reverses() -> None:
    fx = _folder_merge_fixture()
    base, move, install, debug, receiver = (
        fx.base,
        fx.move,
        fx.install,
        fx.debug,
        fx.receiver,
    )
    asset = Path("docs/notes/diagram.png")
    archived = Path("docs/notes/archive/older.md")
    ignored = Path("docs/notes/wip.md")
    index = Path("index.md")
    notes_target = move.destination.path

    tx, tx_cand = plan(base, (move,), repair_links=True)

    assert tx_cand.effects.resolved_moves == (
        ResolvedMove(
            kind=MoveKind.MERGE_DIRECTORY,
            source=VfsPath.parse("docs/notes"),
            destination=VfsDestination(notes_target),
            donors=(path_to_vfs(install), path_to_vfs(debug)),
        ),
    )
    assert any(
        "01-install.md" in warning and "consum" in warning.lower()
        for warning in tx_cand.effects.warnings
    )
    assert any(
        "02-debug.md" in warning and "consum" in warning.lower()
        for warning in tx_cand.effects.warnings
    )
    assert not any("reaches H" in warning for warning in tx_cand.effects.warnings)

    validated = tx.revalidate(base)
    assert sum(file.path == receiver for file in validated.candidate.batch.files) == 1
    assert validated.candidate.batch.dependencies == (
        WriteDependency(donor=install, receiver=receiver),
        WriteDependency(donor=debug, receiver=receiver),
    )
    deletions = {
        file.path: file
        for file in validated.candidate.batch.files
        if file.after is None
    }
    assert set(deletions) == {install, debug}
    assert (deletions[install].format.bom, deletions[install].format.newline) == (
        True,
        "\r\n",
    )
    assert (deletions[debug].format.bom, deletions[debug].format.newline) == (
        False,
        "\n",
    )

    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    applied = publish(base, validated.candidate)
    assert install not in applied.files
    assert debug not in applied.files
    assert applied.files[asset] == base.files[asset]
    assert applied.files[archived] == base.files[archived]
    assert applied.files[ignored] == base.files[ignored]
    assert Path("docs/notes") in applied.directories
    assert applied.files[receiver] == (
        b"# Installation\n\n## Setup\n\n### Notes\n\nIntro.\n"
        b"#### Install\n\n##### Requirements\n\n"
        b"See [Logs](installation.md#logs) and ![Diagram](notes/diagram.png).\n"
        b"#### Debug\n\n##### Logs\n\n###### Trace\n\n"
        b"Back to [Install](installation.md#install) and ![Diagram](notes/diagram.png)."
    )
    assert applied.files[index] == (
        b"[Install](docs/installation.md#install) "
        b"[Trace](docs/installation.md#trace) "
        b"[Older](docs/notes/archive/older.md)\n"
    )

    reloaded = VfsDraft(FileSystem(applied))
    trace_path = VfsPath.parse(
        "docs/installation.md/# Installation/## Setup/### Notes/"
        "#### Debug/##### Logs/###### Trace"
    )
    assert "Back to [Install](installation.md#install)" in reloaded.read_text(
        trace_path
    )

    committed.verify_applied(applied)
    inverse = committed.prepare_undo(applied).inverse
    assert inverse.batch.dependencies == (
        WriteDependency(donor=receiver, receiver=debug),
        WriteDependency(donor=receiver, receiver=install),
    )
    assert publish(applied, inverse) == base


def test_folder_merge_rejects_recreated_donor_on_retry_and_undo() -> None:
    fx = _folder_merge_fixture()
    base, move, install, debug, install_bytes = (
        fx.base,
        fx.move,
        fx.install,
        fx.debug,
        fx.install_bytes,
    )
    tx, _ = plan(base, (move,), repair_links=True)
    committed, applied = commit(base, tx)

    for donor_path, recreated in ((install, install_bytes), (debug, b"\xff")):
        occupied = Snapshot(
            dict(applied.files) | {donor_path: recreated}, applied.directories
        )
        for check in (committed.verify_applied, committed.prepare_undo):
            with pytest.raises(ConflictError) as error:
                check(occupied)
            assert error.value.reason == Reason.OCCUPIED


def test_folder_merge_emits_no_depth_warning_through_h6() -> None:
    base = Snapshot(
        {
            Path("docs/notes/01-a.md"): b"# A\n\n## B\n\n### C\n\nBody.\n",
            Path("docs/notes/02-d.md"): b"# D\n\nBody.\n",
            Path("docs/guide.md"): b"# Guide\n\n## Setup\n\n### Notes\n\nIntro.\n",
        }
    )
    move = Move(
        source=VfsPath.parse("docs/notes"),
        destination=VfsDestination(
            VfsPath.parse("docs/guide.md/# Guide/## Setup/### Notes")
        ),
    )
    tx, tx_cand = plan(base, (move,), repair_links=True)
    assert not any(
        "reaches H" in warning or "targets H" in warning
        for warning in tx_cand.effects.warnings
    )
    committed, applied = commit(base, tx)
    assert b"###### C\n" in applied.files[Path("docs/guide.md")]
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


def test_folder_merge_handles_duplicate_slugs_and_before_anchor() -> None:
    first = Path("notes/01-first.md")
    second = Path("notes/02-second.md")
    handbook = Path("handbook.md")
    index = Path("index.md")
    base = Snapshot(
        {
            first: b"# Examples\n\nFirst example.\n",
            second: b"# Examples\n\nSecond example.\n",
            handbook: b"# Handbook\n\n## Intro\n\nStart.\n\n## Reference\n\nEnd.\n",
            index: b"[A](notes/01-first.md) [B](notes/02-second.md)\n",
        }
    )
    move = Move(
        source=VfsPath.parse("notes"),
        destination=VfsDestination(
            VfsPath.parse("handbook.md"), before=VfsPathPart("## Reference")
        ),
    )
    tx, tx_cand = plan(base, (move,), repair_links=True)
    assert tx_cand.effects.resolved_moves == (
        ResolvedMove(
            kind=MoveKind.MERGE_DIRECTORY,
            source=VfsPath.parse("notes"),
            destination=VfsDestination(
                VfsPath.parse("handbook.md/# Handbook"),
                before=VfsPathPart("## Reference"),
            ),
            donors=(path_to_vfs(first), path_to_vfs(second)),
        ),
    )
    committed, applied = commit(base, tx)
    assert applied.files[handbook] == (
        b"# Handbook\n\n## Intro\n\nStart.\n\n"
        b"## Examples\n\nFirst example.\n\n"
        b"## Examples\n\nSecond example.\n\n"
        b"## Reference\n\nEnd.\n"
    )
    assert applied.files[index] == (
        b"[A](handbook.md#examples) [B](handbook.md#examples-1)\n"
    )
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


def _ignore_bypass_fixture() -> tuple[Snapshot, Move]:
    base = Snapshot(
        {
            Path(".gitignore"): b".venv/\ndocs/drafts/\n*.tmp.md\n",
            Path(".venv/broken.md"): b"\xff",
            Path("docs/drafts/01-a.md"): b"# Alpha\n\nA.\n",
            Path("docs/drafts/02-b.md"): b"# Skip\n\nDraft.\n",
            Path("docs/drafts/03-c.md"): b"# Gamma\n\nC.\n",
            Path("docs/handbook.md"): b"# Handbook\n\nKeep.\n",
            Path("docs/ref.tmp.md"): b"See [Alpha](drafts/01-a.md).\n",
        }
    )
    move = Move(
        source=VfsPath.parse("docs/drafts"),
        destination=VfsDestination(VfsPath.parse("docs/handbook.md")),
    )
    return base, move


def test_folder_merge_ignore_rules_bypass_glob_and_harmless_drift() -> None:
    base, move = _ignore_bypass_fixture()
    # Explicitly named ignored directory docs/drafts/ auto-opts in its direct .md files
    # while still honoring deeper .gitignore rules (.venv/) and excluding .git/.
    auto_tx, auto_cand = plan(base, (move,), repair_links=True)
    assert len(auto_cand.effects.resolved_moves) == 1
    assert auto_cand.effects.resolved_moves[0].kind is MoveKind.MERGE_DIRECTORY
    assert any(".gitignore-excluded" in w for w in auto_cand.effects.warnings)
    del auto_tx

    # Explicit bypass glob includes matching ignored donors without scanning .venv/.
    tx, tx_cand = plan(
        base,
        (move,),
        repair_links=True,
        include_ignored_glob="docs/drafts/0[13]-*.md",
    )
    assert tx_cand.effects.resolved_moves == (
        ResolvedMove(
            kind=MoveKind.MERGE_DIRECTORY,
            source=VfsPath.parse("docs/drafts"),
            destination=VfsDestination(VfsPath.parse("docs/handbook.md/# Handbook")),
            donors=(
                VfsPath.parse("docs/drafts/01-a.md"),
                VfsPath.parse("docs/drafts/03-c.md"),
            ),
        ),
    )

    # Irrelevant .gitignore change is harmless at revalidate.
    harmless = Snapshot(
        dict(base.files)
        | {Path(".gitignore"): b".venv/\ndocs/drafts/\n*.tmp.md\n*.log\n"}
    )
    committed, applied = commit(harmless, tx)
    assert Path("docs/drafts/02-b.md") in applied.files
    assert applied.files[Path("docs/ref.tmp.md")] == base.files[Path("docs/ref.tmp.md")]
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == harmless


@pytest.mark.parametrize(
    ("overlay_path", "content"),
    [
        (Path("docs/drafts/01-extra.md"), b"# Extra\n\nNew.\n"),
        (Path(".gitignore"), b".venv/\n*.tmp.md\n"),
        (Path(".gitignore"), b".venv/\ndocs/drafts/\n"),
    ],
    ids=["extra-donor", "unignored-donor", "unignored-referrer"],
)
def test_folder_merge_membership_drift_invalidates_apply(
    overlay_path: Path, content: bytes
) -> None:
    base, move = _ignore_bypass_fixture()
    tx, _ = plan(
        base,
        (move,),
        repair_links=True,
        include_ignored_glob="docs/drafts/0[13]-*.md",
    )
    drifted = Snapshot(dict(base.files) | {overlay_path: content})
    with pytest.raises(ConflictError) as drift:
        tx.revalidate(drifted)
    assert drift.value.reason == Reason.MODIFIED


@pytest.mark.parametrize("pattern", ["", "   ", "/abs/*.md", "../up/*.md"])
def test_invalid_ignore_bypass_glob_is_rejected(pattern: str) -> None:
    base = Snapshot(
        {Path("notes/a.md"): b"# A\n", Path("handbook.md"): b"# Handbook\n"}
    )
    move = Move(
        source=VfsPath.parse("notes"),
        destination=VfsDestination(VfsPath.parse("handbook.md")),
    )
    with pytest.raises(InputError) as error:
        plan(base, (move,), include_ignored_glob=pattern)
    assert error.value.code is InputErrorCode.INVALID_GLOB


@pytest.mark.parametrize(
    ("files", "dirs", "source", "destination", "expected_reason"),
    [
        (
            {Path("handbook.md"): b"# Handbook\n"},
            frozenset({Path("empty")}),
            "empty",
            "handbook.md",
            Reason.MISSING,
        ),
        (
            {
                Path("notes/diagram.png"): b"\x89PNG",
                Path("notes/sub/child.md"): b"# Child\n",
                Path("notes/.gitignore"): b"ignored.md\n",
                Path("notes/ignored.md"): b"# Ignored\n",
                Path("handbook.md"): b"# Handbook\n",
            },
            frozenset({Path("notes"), Path("notes/sub")}),
            "notes",
            "handbook.md",
            Reason.MISSING,
        ),
        (
            {
                Path("notes/01-a.md"): b"# A\n",
                Path("notes/handbook.md"): b"# Handbook\n",
            },
            frozenset({Path("notes")}),
            "notes",
            "notes/handbook.md",
            Reason.CONSTRAINT,
        ),
        (
            {
                Path("notes/01-a.md"): b"# A\n",
                Path("notes/sub/handbook.md"): b"# Handbook\n",
            },
            frozenset({Path("notes"), Path("notes/sub")}),
            "notes",
            "notes/sub/handbook.md",
            Reason.CONSTRAINT,
        ),
        (
            {Path("01-a.md"): b"# A\n", Path("handbook.md"): b"# Handbook\n"},
            frozenset[Path](),
            "",
            "handbook.md",
            Reason.CONSTRAINT,
        ),
        (
            {
                Path("notes/01-a.md"): b"---\nk: v\n---\n\n# A\n",
                Path("handbook.md"): b"# Handbook\n",
            },
            frozenset({Path("notes")}),
            "notes",
            "handbook.md",
            Reason.CONSTRAINT,
        ),
        (
            {
                Path("notes/01-a.md"): b"- # A\n\n  Item.\n",
                Path("handbook.md"): b"# Handbook\n",
            },
            frozenset({Path("notes")}),
            "notes",
            "handbook.md",
            Reason.CONSTRAINT,
        ),
        (
            {
                Path("notes/01-a.md"): b"# A\n\n[X][ref]\n\n[ref]: a.png\n",
                Path("notes/02-b.md"): b"# B\n\n[Y][ref]\n\n[ref]: b.png\n",
                Path("handbook.md"): b"# Handbook\n",
            },
            frozenset({Path("notes")}),
            "notes",
            "handbook.md",
            Reason.CONSTRAINT,
        ),
    ],
    ids=[
        "empty-folder",
        "only-ineligible",
        "direct-self-containment",
        "nested-self-containment",
        "root-self-containment",
        "donor-frontmatter",
        "donor-list-root",
        "conflicting-inter-donor-defs",
    ],
)
def test_folder_merge_refuses_invalid_sources_and_donors(
    files: dict[Path, bytes],
    dirs: frozenset[Path],
    source: str,
    destination: str,
    expected_reason: Reason,
) -> None:
    base = Snapshot(files, dirs)
    move = Move(
        source=VfsPath.parse(source) if source else VfsPath(()),
        destination=VfsDestination(VfsPath.parse(destination)),
    )
    with pytest.raises(ConflictError) as error:
        plan(base, (move,))
    assert error.value.reason == expected_reason


def test_folder_merge_allows_matching_relative_definitions_and_rejects_mixed_eol() -> (
    None
):
    shared_base = Snapshot(
        {
            Path("notes/01-a.md"): b"# A\n\n[X][ref]\n\n[ref]: diagram.png\n",
            Path("notes/02-b.md"): b"# B\n\n[Y][ref]\n\n[ref]: diagram.png\n",
            Path("notes/diagram.png"): b"\x89PNG",
            Path("handbook.md"): b"# Handbook\n",
        }
    )
    move = Move(
        source=VfsPath.parse("notes"),
        destination=VfsDestination(VfsPath.parse("handbook.md")),
    )
    tx, _ = plan(shared_base, (move,), repair_links=True)
    committed, applied = commit(shared_base, tx)
    assert applied.files[Path("handbook.md")].count(b"[ref]: notes/diagram.png") == 2
    assert publish(applied, committed.prepare_undo(applied).inverse) == shared_base

    # Matching relative, external-relative, percent-encoded, and consumed-donor
    # definitions merge and undo cleanly.
    donor_link_base = Snapshot(
        {
            Path("notes/01-a.md"): (
                b"# Alpha\n\n## Foo-Bar\n\n[Self][top] [Sub][sub] [Ext][ext]\n\n"
                b"[top]: 01-a.md\n[sub]: #foo%2Dbar\n[ext]: ../../outside.md\n"
            ),
            Path("notes/02-b.md"): (
                b"# Beta\n\n[Other][top] [Sub][sub] [Ext][ext]\n\n"
                b"[top]: 01-a.md\n[sub]: 01-a.md#foo%2Dbar\n[ext]: ../../outside.md\n"
            ),
            Path("handbook.md"): (
                b"# Handbook\n\n[Book][top]\n\n[top]: notes/01-a.md\n"
            ),
        }
    )
    donor_link_tx, _ = plan(donor_link_base, (move,), repair_links=True)
    donor_committed, donor_link_applied = commit(donor_link_base, donor_link_tx)
    assert (
        donor_link_applied.files[Path("handbook.md")].count(b"[top]: handbook.md#alpha")
        == 3
    )
    assert (
        donor_link_applied.files[Path("handbook.md")].count(b"[sub]: #foo%2Dbar") == 1
    )
    assert (
        donor_link_applied.files[Path("handbook.md")].count(
            b"[sub]: handbook.md#foo%2Dbar"
        )
        == 1
    )
    assert (
        donor_link_applied.files[Path("handbook.md")].count(b"[ext]: ../outside.md")
        == 2
    )
    donor_committed.verify_applied(donor_link_applied)
    assert (
        publish(
            donor_link_applied,
            donor_committed.prepare_undo(donor_link_applied).inverse,
        )
        == donor_link_base
    )

    mixed = Snapshot(
        {
            Path("notes/01-a.md"): b"# A\r\n\nMixed.\n",
            Path("handbook.md"): b"# Handbook\n",
        }
    )
    with pytest.raises(StorageError) as failure:
        plan(mixed, (move,))
    assert failure.value.code is StorageErrorCode.UNSUPPORTED_LINE_ENDINGS


@pytest.mark.parametrize(
    "initial_handbook",
    [b"", b"   ", b"---\ntitle: Book\n---\n\n", b"---\ntitle: Book\n---"],
    ids=["empty-file", "whitespace-only", "frontmatter-only", "unterminated-fm"],
)
def test_folder_merge_s17_empty_receiver_wrapper_and_undo(
    initial_handbook: bytes,
) -> None:
    first = Path("notes/01-install.md")
    second = Path("notes/02-configure.md")
    handbook = Path("handbook.md")
    index = Path("index.md")
    base = Snapshot(
        {
            first: b"# Install\n\nInstall steps.\n",
            second: b"# Configure\n\nConfig steps.\n",
            handbook: initial_handbook,
            index: b"See [Install](notes/01-install.md).\n",
        }
    )
    move = Move(
        source=VfsPath.parse("notes"),
        destination=VfsDestination(VfsPath.parse("handbook.md")),
    )
    tx, tx_cand = plan(base, (move,), repair_links=True)
    assert tx_cand.effects.resolved_moves == (
        ResolvedMove(
            kind=MoveKind.MERGE_DIRECTORY,
            source=VfsPath.parse("notes"),
            destination=VfsDestination(VfsPath.parse("handbook.md")),
            donors=(path_to_vfs(first), path_to_vfs(second)),
        ),
    )
    wrappers = [
        change
        for change in tx_cand.effects.write_set
        if isinstance(change, WrapperChange) and change.action is WrapperAction.CREATE
    ]
    assert len(wrappers) == 1
    assert wrappers[0].heading_text == "# handbook\n\n"

    committed, applied = commit(base, tx)
    expected_prefix = (
        initial_handbook + b"\n"
        if initial_handbook and not initial_handbook.endswith(b"\n")
        else initial_handbook
    )
    assert applied.files[handbook] == (
        expected_prefix
        + b"# handbook\n\n## Install\n\nInstall steps.\n## Configure\n\nConfig steps.\n"
    )
    assert applied.files[index] == b"See [Install](handbook.md#install).\n"
    committed.verify_applied(applied)

    # Undo restores donors, removes empty wrapper, and retains preexisting handbook.md.
    inverse = committed.prepare_undo(applied).inverse
    assert publish(applied, inverse) == base
    assert handbook in publish(applied, inverse).files

    # Newly added external link to the generated wrapper blocks S17 undo.
    linked_wrapper = Snapshot(
        dict(applied.files)
        | {index: applied.files[index] + b"And [Book](handbook.md#handbook).\n"}
    )
    with pytest.raises(ConflictError) as link_err:
        committed.prepare_undo(linked_wrapper)
    assert link_err.value.reason == Reason.MODIFIED


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b"# handbook", b"# Book"),
        (b"# handbook\n\n", b"Preamble.\n\n# handbook\n\n"),
        (b"# handbook\n\n", b"# handbook\n"),
        (b"Config steps.\n", b"Config steps.\n\n# Appendix\n\nExtra root.\n"),
    ],
    ids=["heading", "preamble", "separator", "extra-root"],
)
def test_folder_merge_s17_wrapper_mutation_blocks_retry_and_undo(
    old: bytes, new: bytes
) -> None:
    handbook = Path("handbook.md")
    base = Snapshot(
        {
            Path("notes/01-install.md"): b"# Install\n\nInstall steps.\n",
            Path("notes/02-configure.md"): b"# Configure\n\nConfig steps.\n",
            handbook: b"",
            Path("index.md"): b"See [Install](notes/01-install.md).\n",
        }
    )
    move = Move(
        source=VfsPath.parse("notes"),
        destination=VfsDestination(VfsPath.parse("handbook.md")),
    )
    tx, _ = plan(base, (move,), repair_links=True)
    committed, applied = commit(base, tx)
    drifted = Snapshot(
        dict(applied.files) | {handbook: applied.files[handbook].replace(old, new, 1)}
    )
    for check in (committed.verify_applied, committed.prepare_undo):
        with pytest.raises(ConflictError) as err:
            check(drifted)
        assert err.value.reason == Reason.MODIFIED


def test_folder_merge_s18_keeps_wrapper_around_independent_content() -> None:
    first = Path("notes/01-install.md")
    second = Path("notes/02-configure.md")
    handbook = Path("handbook.md")
    index = Path("index.md")
    base = Snapshot(
        {
            first: b"# Install\n\nInstall steps.\n",
            second: b"# Configure\n\nConfig steps.\n",
            handbook: b"",
            index: b"See [Install](notes/01-install.md).\n",
        }
    )
    merge_tx, _ = plan(
        base,
        (
            Move(
                source=VfsPath.parse("notes"),
                destination=VfsDestination(VfsPath.parse("handbook.md")),
            ),
        ),
        repair_links=True,
    )
    merge_committed, applied = commit(base, merge_tx)

    # Variant A: insert sibling ## FAQ under wrapper via a second transaction + external wrapper link.
    faq_tx, _ = plan(
        applied,
        (
            Insert(
                content="## FAQ\n\nRead this first.\n",
                destination=VfsDestination(VfsPath.parse("handbook.md/# handbook")),
            ),
        ),
    )
    _, with_faq = commit(applied, faq_tx)
    with_faq_and_link = Snapshot(
        dict(with_faq.files)
        | {index: with_faq.files[index] + b"Also [Book](handbook.md#handbook).\n"}
    )
    merge_committed.verify_applied(with_faq_and_link)
    with pytest.raises(ConflictError) as faq_err:
        merge_committed.prepare_undo(with_faq_and_link)
    assert faq_err.value.reason == Reason.MODIFIED

    # Variant B: independent prose under wrapper also rejects folder-merge undo.
    with_prose = Snapshot(
        dict(applied.files)
        | {
            handbook: applied.files[handbook].replace(
                b"# handbook\n\n", b"# handbook\n\nOverview.\n\n", 1
            )
        }
    )
    merge_committed.verify_applied(with_prose)
    with pytest.raises(ConflictError) as prose_err:
        merge_committed.prepare_undo(with_prose)
    assert prose_err.value.reason == Reason.MODIFIED

    # Inserting inside an owned donor subtree refuses both retry and undo.
    inside_donor = Snapshot(
        dict(applied.files)
        | {handbook: applied.files[handbook] + b"### Nested FAQ\n\nOwned.\n"}
    )
    for check in (merge_committed.verify_applied, merge_committed.prepare_undo):
        with pytest.raises(ConflictError) as err:
            check(inside_donor)
        assert err.value.reason == Reason.MODIFIED


def test_folder_merge_single_donor_into_empty_receiver_omits_wrapper() -> None:
    only = Path("notes/01-install.md")
    handbook = Path("handbook.md")
    base = Snapshot({only: b"# Install\n\nBody.\n", handbook: b""})
    tx, tx_cand = plan(
        base,
        (
            Move(
                source=VfsPath.parse("notes"),
                destination=VfsDestination(VfsPath.parse("handbook.md")),
            ),
        ),
    )
    assert not any(
        isinstance(change, WrapperChange) for change in tx_cand.effects.write_set
    )
    committed, applied = commit(base, tx)
    assert applied.files[handbook] == b"# Install\n\nBody.\n"
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


def test_s18_keeps_separator_on_unterminated_frontmatter_receiver() -> None:
    first = Path("notes/01-install.md")
    second = Path("notes/02-configure.md")
    handbook = Path("handbook.md")
    base = Snapshot(
        {
            first: b"# Install\n\nA.\n",
            second: b"# Configure\n\nB.\n",
            handbook: b"---\ntitle: Book\n---",
        }
    )
    merge_tx, _ = plan(
        base,
        (
            Move(
                source=VfsPath.parse("notes"),
                destination=VfsDestination(VfsPath.parse("handbook.md")),
            ),
        ),
    )
    merge_committed, applied = commit(base, merge_tx)
    with_faq = Snapshot(
        dict(applied.files) | {handbook: applied.files[handbook] + b"## FAQ\n\nKeep.\n"}
    )
    merge_committed.verify_applied(with_faq)
    with pytest.raises(ConflictError) as err:
        merge_committed.prepare_undo(with_faq)
    assert err.value.reason == Reason.MODIFIED


@pytest.mark.parametrize(
    ("first_raw", "second_raw"),
    [
        (b"\n# Install\n\nInstall steps.\n", b"# Configure\n\nConfig steps.\n"),
        (b"\n\n# Install\n\nInstall steps.\n", b"\n# Configure\n\nConfig steps.\n"),
    ],
    ids=["first-leading-blank", "both-leading-blank"],
)
def test_folder_merge_empty_receiver_leading_blank_line_preserves_wrapper_body_edits(
    first_raw: bytes, second_raw: bytes
) -> None:
    first = Path("notes/01-install.md")
    second = Path("notes/02-configure.md")
    handbook = Path("handbook.md")
    base = Snapshot({first: first_raw, second: second_raw, handbook: b""})
    move = Move(
        source=VfsPath.parse("notes"),
        destination=VfsDestination(VfsPath.parse("handbook.md")),
    )
    tx, _ = plan(base, (move,))
    committed, applied = commit(base, tx)
    assert applied.files[handbook].startswith(b"# handbook\n\n## Install\n")
    committed.verify_applied(applied)

    # Clean S17 undo restores donors verbatim including leading blank lines.
    assert publish(applied, committed.prepare_undo(applied).inverse) == base

    # Independent edits under generated wrapper reject folder-merge undo with MODIFIED.
    with_faq = Snapshot(
        dict(applied.files) | {handbook: applied.files[handbook] + b"## FAQ\n\nKeep.\n"}
    )
    committed.verify_applied(with_faq)
    with pytest.raises(ConflictError) as faq_err:
        committed.prepare_undo(with_faq)
    assert faq_err.value.reason == Reason.MODIFIED

    with_prose = Snapshot(
        dict(applied.files)
        | {
            handbook: applied.files[handbook].replace(
                b"# handbook\n\n", b"# handbook\n\nOverview.\n\n", 1
            )
        }
    )
    committed.verify_applied(with_prose)
    with pytest.raises(ConflictError) as prose_err:
        committed.prepare_undo(with_prose)
    assert prose_err.value.reason == Reason.MODIFIED


def test_drop_donor_frontmatter_with_preamble_avoids_triple_newline() -> None:
    """F07: Merging a frontmatter donor with preamble text does not insert a triple newline."""
    donor, receiver = Path("donor.md"), Path("recv.md")
    donor_raw = b"---\ntitle: DropMe\n---\n\nPreamble.\n\n# One\n\nA.\n\n# Two\n\nB.\n"
    base = Snapshot({donor: donor_raw, receiver: b"# Recv\n"})
    tx, _ = plan(
        base,
        (
            Move(
                source=path_to_vfs(donor),
                destination=VfsDestination(path_to_vfs(receiver)),
                drop_donor_frontmatter=True,
            ),
        ),
    )
    committed, applied = commit(base, tx)
    text = applied.files[receiver].decode()
    assert "## donor\n\nPreamble." in text
    assert "## donor\n\n\nPreamble." not in text
    restored = publish(applied, committed.prepare_undo(applied).inverse)
    assert restored.files[donor] == donor_raw


def test_build_batch_spec_rejects_mismatched_merge_donor_text() -> None:
    """TR-F12: _build_batch_spec verifies base donor text matches ConsumedDocument.text."""
    from mdrefit.domain.changes import ChangeSet, PlacedSection
    from mdrefit.engine import _build_batch_spec  # pyright: ignore[reportPrivateUsage]

    donor, receiver = Path("donor.md"), Path("recv.md")
    base = FileSystem(Snapshot({donor: b"# Stale\n", receiver: b"# Recv\n"}))
    draft = VfsDraft(base)
    fake_effects = ChangeSet(
        write_set=(
            SubtreeChange(
                before=ConsumedDocument(path=path_to_vfs(donor), text="# Expected\n"),
                after=PlacedSection(
                    source="## Expected\n",
                    gap=draft.gap(draft.resolve_owner(path_to_vfs(receiver)), 0),
                    part=VfsPathPart.heading("Expected", 2),
                ),
            ),
        )
    )
    with pytest.raises(ConflictError) as err:
        _build_batch_spec(draft, fake_effects, base)
    assert err.value.reason == Reason.MODIFIED
