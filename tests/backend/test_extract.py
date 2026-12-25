"""Section extraction, slug preservation, grouped detach, and multi-section wrapper tests."""

from pathlib import Path

import pytest

from mdrefit.domain.changes import (
    SubtreeChange,
    WrapperAction,
    WrapperChange,
)
from mdrefit.domain.intents import (
    Move,
    MoveKind,
    ResolvedMove,
)
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.engine import plan
from mdrefit.errors import (
    ConflictError,
    Reason,
)
from mdrefit.storage.filesystem import (
    Snapshot,
    path_to_vfs,
)

from .support import commit, publish, snapshot_evidence

# --- C04: repair_links=False opt-out across structural, heading, and move edits ---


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


@pytest.mark.parametrize(
    ("destination", "final"),
    [
        ("docs", "docs/notes-1.md"),
        ("docs/notes-1.md", "docs/notes-1.md"),
        ("absent/nested/notes.md", "absent/nested/notes.md"),
    ],
    ids=["existing-dir", "explicit-file", "nested-absent-dir"],
)
def test_extraction_uses_original_slug_and_normalizes_both_destination_forms(
    destination: str, final: str
) -> None:
    guide, directory = Path("guide.md"), Path("docs")
    original = b"\xef\xbb\xbf# Guide\r\n\r\n### Notes\r\n\r\nFirst.\r\n\r\n### Notes ###\r\n\r\nLast.\r\n\r\n##### Detail\r\n\r\n```\r\n### Not a heading\r\n```"
    base = Snapshot({guide: original}, frozenset({directory}))
    source = VfsPath.parse("guide.md/# Guide/### Notes[2]")
    move = Move(source=source, destination=VfsDestination(VfsPath.parse(destination)))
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
    assert publish(applied, committed.prepare_undo(applied).inverse).files == base.files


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


def test_s21_multi_section_extraction_into_absent_file_synthesizes_wrapper_and_undoes() -> (
    None
):
    a, b, index = Path("docs/a.md"), Path("docs/b.md"), Path("index.md")
    faq = Path("docs/faq.md")
    base = Snapshot(
        {
            a: b"# A\n\n## FAQ\n\nAnswer A.\n",
            b: b"# B\n\n## FAQ\n\nAnswer B.\n",
            index: b"[A](docs/a.md#faq) and [B](docs/b.md#faq)\n",
        }
    )
    moves = (
        Move(
            source=VfsPath.parse("docs/a.md/# A/## FAQ"),
            destination=VfsDestination(path_to_vfs(faq)),
        ),
        Move(
            source=VfsPath.parse("docs/b.md/# B/## FAQ"),
            destination=VfsDestination(path_to_vfs(faq)),
        ),
    )
    tx, tx_cand = plan(base, moves, repair_links=True)
    wrappers = [
        c
        for c in tx_cand.effects.write_set
        if isinstance(c, WrapperChange) and c.action is WrapperAction.CREATE
    ]
    assert len(wrappers) == 1
    assert wrappers[0].heading_text == "# faq\n\n"

    committed, live = commit(base, tx)
    assert live.files[faq] == b"# faq\n\n## FAQ\n\nAnswer A.\n## FAQ\n\nAnswer B.\n"
    assert live.files[index] == b"[A](docs/faq.md#faq-1) and [B](docs/faq.md#faq-2)\n"
    committed.verify_applied(live)
    # Clean undo deletes the created faq.md file completely and restores donors & links.
    restored = publish(live, committed.prepare_undo(live).inverse)
    assert faq not in restored.files
    assert restored == base


def test_s21_multi_section_extraction_keeps_wrapper_when_independent_content_added() -> (
    None
):
    a, b, setup = Path("a.md"), Path("b.md"), Path("docs/setup.md")
    base = Snapshot(
        {
            a: b"# A\n\n## Install\n\nInstall steps.\n",
            b: b"# B\n\n## Configure\n\nConfig steps.\n",
        }
    )
    moves = (
        Move(
            source=VfsPath.parse("a.md/# A/## Install"),
            destination=VfsDestination(path_to_vfs(setup)),
        ),
        Move(
            source=VfsPath.parse("b.md/# B/## Configure"),
            destination=VfsDestination(path_to_vfs(setup)),
        ),
    )
    tx, _ = plan(base, moves)
    committed, live = commit(base, tx)
    # Add an independent sibling under # setup.
    with_extra = Snapshot(
        dict(live.files) | {setup: live.files[setup] + b"## Extra\n\nKeep me.\n"}
    )
    committed.verify_applied(with_extra)
    undone = publish(with_extra, committed.prepare_undo(with_extra).inverse)
    assert undone.files[a] == base.files[a]
    assert undone.files[b] == base.files[b]
    assert undone.files[setup] == b"# setup\n\n## Extra\n\nKeep me.\n"
