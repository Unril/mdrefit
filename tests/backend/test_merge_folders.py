"""Folder merge lifecycle, donor ordering, ignore rules, and EOL tests."""

from functools import partial
from pathlib import PurePosixPath
from typing import NamedTuple

import pytest

from mdrefit.domain.changes import ConsumedDocument, GapEvidence, SubtreeChange
from mdrefit.domain.intents import Insert, Move, MoveKind, ResolvedMove
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.errors import (
    InputErrorCode,
    Reason,
)
from mdrefit.query import VfsQuery, query_vfs
from mdrefit.storage.batch import WriteDependency
from mdrefit.storage.filesystem import FileSystem, Snapshot
from mdrefit.storage.workspace import path_to_vfs
from tests.assertions import raises_conflict, raises_input

from .support import commit, commit_validated, move_file, plan, prepare_undo, publish


class _FolderMergeFixture(NamedTuple):
    base: Snapshot
    move: Move
    install: PurePosixPath
    debug: PurePosixPath
    receiver: PurePosixPath
    install_bytes: bytes
    debug_bytes: bytes


def _folder_merge_fixture() -> _FolderMergeFixture:
    """Build the shared folder-merge snapshot and move targeting docs/installation.md."""
    install = PurePosixPath("docs/notes/01-install.md")
    debug = PurePosixPath("docs/notes/02-debug.md")
    asset = PurePosixPath("docs/notes/diagram.png")
    archived = PurePosixPath("docs/notes/archive/older.md")
    ignored = PurePosixPath("docs/notes/wip.md")
    gitignore = PurePosixPath("docs/notes/.gitignore")
    receiver = PurePosixPath("docs/installation.md")
    index = PurePosixPath("index.md")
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
        frozenset({PurePosixPath("docs/notes"), PurePosixPath("docs/notes/archive")}),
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
    asset = PurePosixPath("docs/notes/diagram.png")
    archived = PurePosixPath("docs/notes/archive/older.md")
    ignored = PurePosixPath("docs/notes/wip.md")
    index = PurePosixPath("index.md")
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
        "2 files" in warning
        and "docs/notes" in warning
        and str(notes_target) in warning
        for warning in tx_cand.effects.warnings
    )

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

    committed, applied = commit_validated(base, validated)
    assert install not in applied.files
    assert debug not in applied.files
    assert applied.files[asset] == base.files[asset]
    assert applied.files[archived] == base.files[archived]
    assert applied.files[ignored] == base.files[ignored]
    assert PurePosixPath("docs/notes") in applied.directories
    assert applied.files[receiver] == (
        b"# Installation\n\n## Setup\n\n### Notes\n\nIntro.\n"
        b"#### Install\n\n##### Requirements\n\n"
        b"See [Logs](installation.md#logs) and ![Diagram](notes/diagram.png).\n"
        b"#### Debug\n\n##### Logs\n\n###### Trace\n\n"
        b"Back to [Install](installation.md#notes) and ![Diagram](notes/diagram.png)."
    )
    assert applied.files[index] == (
        b"[Install](docs/installation.md#notes) "
        b"[Trace](docs/installation.md#trace) "
        b"[Older](docs/notes/archive/older.md)\n"
    )

    trace_path = VfsPath.parse(
        "docs/installation.md/# Installation/## Setup/### Notes/"
        "#### Debug/##### Logs/###### Trace"
    )
    (trace_body,) = query_vfs(
        FileSystem(applied).workspace, VfsQuery(select=".body"), root=trace_path
    ).items
    assert isinstance(trace_body, str)
    assert "Back to [Install](installation.md#notes)" in trace_body

    committed.verify_applied(applied)
    inverse = prepare_undo(committed, applied).inverse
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
        for check in (committed.verify_applied, partial(prepare_undo, committed)):
            with raises_conflict(Reason.OCCUPIED):
                check(occupied)


def test_folder_merge_emits_no_depth_warning_through_h6() -> None:
    base = Snapshot(
        {
            PurePosixPath("docs/notes/01-a.md"): b"# A\n\n## B\n\n### C\n\nBody.\n",
            PurePosixPath("docs/notes/02-d.md"): b"# D\n\nBody.\n",
            PurePosixPath(
                "docs/guide.md"
            ): b"# Guide\n\n## Setup\n\n### Notes\n\nIntro.\n",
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
    assert b"###### C\n" in applied.files[PurePosixPath("docs/guide.md")]
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


@pytest.mark.parametrize("occurrence", [None, 1])
def test_folder_merge_handles_duplicate_slugs_and_before_anchor(
    occurrence: int | None,
) -> None:
    first = PurePosixPath("notes/01-first.md")
    second = PurePosixPath("notes/02-second.md")
    handbook = PurePosixPath("handbook.md")
    index = PurePosixPath("index.md")
    base = Snapshot(
        {
            first: b"# Examples\n\nFirst example.\n",
            second: b"# Examples\n\nSecond example.\n",
            handbook: b"# Handbook\n\n## Intro\n\nStart.\n\n## Examples\n\nEnd.\n",
            index: b"[A](notes/01-first.md) [B](notes/02-second.md)\n",
        }
    )
    move = Move(
        source=VfsPath.parse("notes"),
        destination=VfsDestination(
            VfsPath.parse("handbook.md/# Handbook"),
            before=VfsPathPart.heading("Examples", 2, occurrence=occurrence),
        ),
    )
    tx, tx_cand = plan(base, (move,), repair_links=True)
    # The first donor becomes H2 and renumbers the original anchor before
    # the second donor is placed. Each gap records its own point in time.
    parent = VfsPath.parse("handbook.md/# Handbook")
    assert [
        change.before
        for change in tx_cand.effects.write_set
        if isinstance(change, SubtreeChange)
    ] == [
        GapEvidence(
            parent=parent,
            left=VfsPathPart.heading("Intro", 2),
            right=VfsPathPart.heading("Examples", 2),
        ),
        GapEvidence(
            parent=parent,
            left=VfsPathPart.heading("Examples", 2, occurrence=1),
            right=VfsPathPart.heading("Examples", 2, occurrence=2),
        ),
    ]
    assert tx_cand.effects.resolved_moves == (
        ResolvedMove(
            kind=MoveKind.MERGE_DIRECTORY,
            source=VfsPath.parse("notes"),
            destination=move.destination,
            donors=(path_to_vfs(first), path_to_vfs(second)),
        ),
    )
    committed, applied = commit(base, tx)
    assert applied.files[handbook] == (
        b"# Handbook\n\n## Intro\n\nStart.\n\n"
        b"## Examples\n\nFirst example.\n\n"
        b"## Examples\n\nSecond example.\n\n"
        b"## Examples\n\nEnd.\n"
    )
    assert applied.files[index] == (
        b"[A](handbook.md#handbook) [B](handbook.md#handbook)\n"
    )
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def _ignore_bypass_fixture() -> tuple[Snapshot, Move]:
    base = Snapshot(
        {
            PurePosixPath(".gitignore"): b".venv/\ndocs/drafts/\n*.tmp.md\n",
            PurePosixPath(".venv/broken.md"): b"\xff",
            PurePosixPath("docs/drafts/01-a.md"): b"# Alpha\n\nA.\n",
            PurePosixPath("docs/drafts/02-b.md"): b"# Skip\n\nDraft.\n",
            PurePosixPath("docs/drafts/03-c.md"): b"# Gamma\n\nC.\n",
            PurePosixPath("docs/handbook.md"): b"# Handbook\n\nKeep.\n",
            PurePosixPath("docs/ref.tmp.md"): b"See [Alpha](drafts/01-a.md).\n",
        }
    )
    move = move_file(PurePosixPath("docs/drafts"), PurePosixPath("docs/handbook.md"))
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
            destination=VfsDestination.parse("docs/handbook.md"),
            donors=(
                VfsPath.parse("docs/drafts/01-a.md"),
                VfsPath.parse("docs/drafts/03-c.md"),
            ),
        ),
    )

    # Irrelevant .gitignore change is harmless at revalidate.
    harmless = Snapshot(
        dict(base.files)
        | {PurePosixPath(".gitignore"): b".venv/\ndocs/drafts/\n*.tmp.md\n*.log\n"}
    )
    committed, applied = commit(harmless, tx)
    assert PurePosixPath("docs/drafts/02-b.md") in applied.files
    assert (
        applied.files[PurePosixPath("docs/ref.tmp.md")]
        == base.files[PurePosixPath("docs/ref.tmp.md")]
    )
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == harmless


@pytest.mark.parametrize(
    ("overlay_path", "content"),
    [
        (PurePosixPath("docs/drafts/01-extra.md"), b"# Extra\n\nNew.\n"),
        (PurePosixPath(".gitignore"), b".venv/\n*.tmp.md\n"),
        (PurePosixPath(".gitignore"), b".venv/\ndocs/drafts/\n"),
    ],
    ids=["extra-donor", "unignored-donor", "unignored-referrer"],
)
def test_folder_merge_membership_drift_invalidates_apply(
    overlay_path: PurePosixPath, content: bytes
) -> None:
    base, move = _ignore_bypass_fixture()
    tx, _ = plan(
        base,
        (move,),
        repair_links=True,
        include_ignored_glob="docs/drafts/0[13]-*.md",
    )
    drifted = Snapshot(dict(base.files) | {overlay_path: content})
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(drifted)


@pytest.mark.parametrize("pattern", ["", "   ", "/abs/*.md", "../up/*.md"])
def test_invalid_ignore_bypass_glob_is_rejected(pattern: str) -> None:
    base = Snapshot(
        {
            PurePosixPath("notes/a.md"): b"# A\n",
            PurePosixPath("handbook.md"): b"# Handbook\n",
        }
    )
    move = move_file(PurePosixPath("notes"), PurePosixPath("handbook.md"))
    with raises_input(InputErrorCode.INVALID_GLOB):
        plan(base, (move,), include_ignored_glob=pattern)


@pytest.mark.parametrize(
    ("files", "dirs", "source", "destination", "expected_reason"),
    [
        (
            {PurePosixPath("handbook.md"): b"# Handbook\n"},
            frozenset({PurePosixPath("empty")}),
            "empty",
            "handbook.md",
            Reason.MISSING,
        ),
        (
            {
                PurePosixPath("notes/diagram.png"): b"\x89PNG",
                PurePosixPath("notes/sub/child.md"): b"# Child\n",
                PurePosixPath("notes/.gitignore"): b"ignored.md\n",
                PurePosixPath("notes/ignored.md"): b"# Ignored\n",
                PurePosixPath("handbook.md"): b"# Handbook\n",
            },
            frozenset({PurePosixPath("notes"), PurePosixPath("notes/sub")}),
            "notes",
            "handbook.md",
            Reason.MISSING,
        ),
        (
            {
                PurePosixPath("notes/01-a.md"): b"# A\n",
                PurePosixPath("notes/handbook.md"): b"# Handbook\n",
            },
            frozenset({PurePosixPath("notes")}),
            "notes",
            "notes/handbook.md",
            Reason.CONSTRAINT,
        ),
        (
            {
                PurePosixPath("notes/01-a.md"): b"# A\n",
                PurePosixPath("notes/sub/handbook.md"): b"# Handbook\n",
            },
            frozenset({PurePosixPath("notes"), PurePosixPath("notes/sub")}),
            "notes",
            "notes/sub/handbook.md",
            Reason.CONSTRAINT,
        ),
        (
            {
                PurePosixPath("notes/01-a.md"): b"- # A\n\n  Item.\n",
                PurePosixPath("handbook.md"): b"# Handbook\n",
            },
            frozenset({PurePosixPath("notes")}),
            "notes",
            "handbook.md",
            Reason.CONSTRAINT,
        ),
        (
            {
                PurePosixPath("notes/01-a.md"): b"# A\n\n[X][ref]\n\n[ref]: a.png\n",
                PurePosixPath("notes/02-b.md"): b"# B\n\n[Y][ref]\n\n[ref]: b.png\n",
                PurePosixPath("handbook.md"): b"# Handbook\n",
            },
            frozenset({PurePosixPath("notes")}),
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
        "donor-list-root",
        "conflicting-inter-donor-defs",
    ],
)
def test_folder_merge_refuses_invalid_sources_and_donors(
    files: dict[PurePosixPath, bytes],
    dirs: frozenset[PurePosixPath],
    source: str,
    destination: str,
    expected_reason: Reason,
) -> None:
    base = Snapshot(files, dirs)
    move = Move(
        source=VfsPath.parse(source),
        destination=VfsDestination(VfsPath.parse(destination)),
    )
    with raises_conflict(expected_reason):
        plan(base, (move,))


def test_folder_merge_allows_matching_relative_definitions() -> None:
    shared_base = Snapshot(
        {
            PurePosixPath("notes/01-a.md"): b"# A\n\n[X][ref]\n\n[ref]: diagram.png\n",
            PurePosixPath("notes/02-b.md"): b"# B\n\n[Y][ref]\n\n[ref]: diagram.png\n",
            PurePosixPath("notes/diagram.png"): b"\x89PNG",
            PurePosixPath("handbook.md"): b"# Handbook\n",
        }
    )
    move = move_file(PurePosixPath("notes"), PurePosixPath("handbook.md"))
    tx, _ = plan(shared_base, (move,), repair_links=True)
    committed, applied = commit(shared_base, tx)
    assert (
        applied.files[PurePosixPath("handbook.md")].count(b"[ref]: notes/diagram.png")
        == 1
    )
    assert publish(applied, prepare_undo(committed, applied).inverse) == shared_base

    # Matching relative, external-relative, percent-encoded, and consumed-donor
    # definitions merge and undo cleanly.
    donor_link_base = Snapshot(
        {
            PurePosixPath("notes/01-a.md"): (
                b"# Alpha\n\n## Foo-Bar\n\n[Self][top] [Sub][sub] [Ext][ext]\n\n"
                b"[top]: 01-a.md\n[sub]: #foo%2Dbar\n[ext]: ../../outside.md\n"
            ),
            PurePosixPath("notes/02-b.md"): (
                b"# Beta\n\n[Other][top] [Sub][sub] [Ext][ext]\n\n"
                b"[top]: 01-a.md\n[sub]: 01-a.md#foo%2Dbar\n[ext]: ../../outside.md\n"
            ),
            PurePosixPath("handbook.md"): (
                b"# Handbook\n\n[Book][top]\n\n[top]: notes/01-a.md\n"
            ),
        }
    )
    donor_link_tx, _ = plan(donor_link_base, (move,), repair_links=True)
    donor_committed, donor_link_applied = commit(donor_link_base, donor_link_tx)
    assert (
        donor_link_applied.files[PurePosixPath("handbook.md")].count(
            b"[top]: handbook.md"
        )
        == 1
    )
    assert (
        donor_link_applied.files[PurePosixPath("handbook.md")].count(
            b"[sub]: #foo%2Dbar"
        )
        == 1
    )
    assert (
        donor_link_applied.files[PurePosixPath("handbook.md")].count(
            b"[sub]: handbook.md#foo%2Dbar"
        )
        == 0
    )
    assert (
        donor_link_applied.files[PurePosixPath("handbook.md")].count(
            b"[ext]: ../outside.md"
        )
        == 1
    )
    donor_committed.verify_applied(donor_link_applied)
    assert (
        publish(
            donor_link_applied,
            prepare_undo(donor_committed, donor_link_applied).inverse,
        )
        == donor_link_base
    )


def test_folder_merge_restores_mixed_donor_bytes() -> None:
    move = move_file(PurePosixPath("notes"), PurePosixPath("handbook.md"))
    mixed = Snapshot(
        {
            PurePosixPath("notes/01-a.md"): b"# A\r\n\nMixed.\n",
            PurePosixPath("handbook.md"): b"# Handbook\n",
        }
    )
    tx, _ = plan(mixed, (move,))
    committed, applied = commit(mixed, tx)
    assert applied.files[PurePosixPath("handbook.md")] == b"# Handbook\n# A\n\nMixed.\n"
    assert (
        publish(applied, prepare_undo(committed, applied).inverse).files == mixed.files
    )


@pytest.mark.parametrize(
    ("initial_handbook", "expected_prefix"),
    [
        (b"", b""),
        (b"   ", b"   \n"),
        (b"---\ntitle: Book\n---\n\n", b"---\ntitle: Book\n---\n\n"),
        (b"---\ntitle: Book\n---", b"---\ntitle: Book\n---\n"),
    ],
    ids=["empty-file", "whitespace-only", "frontmatter-only", "unterminated-fm"],
)
def test_folder_merge_s17_empty_receiver_preserves_headings_and_undo(
    initial_handbook: bytes, expected_prefix: bytes
) -> None:
    first = PurePosixPath("notes/01-install.md")
    second = PurePosixPath("notes/02-configure.md")
    handbook = PurePosixPath("handbook.md")
    index = PurePosixPath("index.md")
    base = Snapshot(
        {
            first: b"# Install\n\nInstall steps.\n",
            second: b"# Configure\n\nConfig steps.\n",
            handbook: initial_handbook,
            index: b"See [Install](notes/01-install.md).\n",
        }
    )
    move = move_file(PurePosixPath("notes"), handbook)
    tx, tx_cand = plan(base, (move,), repair_links=True)
    assert tx_cand.effects.resolved_moves == (
        ResolvedMove(
            kind=MoveKind.MERGE_DIRECTORY,
            source=VfsPath.parse("notes"),
            destination=move.destination,
            donors=(path_to_vfs(first), path_to_vfs(second)),
        ),
    )
    committed, applied = commit(base, tx)
    assert applied.files[handbook] == (
        expected_prefix + b"# Install\n\nInstall steps.\n# Configure\n\nConfig steps.\n"
    )
    assert applied.files[index] == b"See [Install](handbook.md).\n"
    committed.verify_applied(applied)

    inverse = prepare_undo(committed, applied).inverse
    restored = publish(applied, inverse)
    assert restored == base
    assert handbook in restored.files


@pytest.mark.parametrize("op", ["move", "copy"])
def test_folder_merge_transfers_donor_frontmatter(op: str) -> None:
    donor = PurePosixPath("notes/intro.md")
    receiver = PurePosixPath("handbook.md")
    base = Snapshot({donor: b"---\ntitle: Intro\n---\n\n# Intro\n", receiver: b""})
    source = VfsPath.parse("notes")
    destination = VfsDestination(path_to_vfs(receiver))
    operation = (
        Move(source=source, destination=destination)
        if op == "move"
        else Insert(content=source, destination=destination)
    )

    tx, _ = plan(base, (operation,))
    committed, applied = commit(base, tx)
    assert applied.files[receiver] == b"---\ntitle: Intro\n---\n\n# Intro\n"
    if op == "copy":
        assert applied.files[donor] == base.files[donor]
    else:
        assert donor not in applied.files
    assert (
        publish(applied, prepare_undo(committed, applied).inverse).files == base.files
    )


@pytest.mark.parametrize("prose", ["notes/0.md", "notes/c.md"])
def test_folder_merge_preserves_shared_links_and_per_donor_anchors(prose: str) -> None:
    guide = PurePosixPath("guide.md")
    index = PurePosixPath("index.md")
    base = Snapshot(
        {
            PurePosixPath(prose): b"Check [link](a.md#caf%C3%A9)",
            PurePosixPath("notes/a.md"): "# Café\n\n[ref]: b.md#caf%C3%A9\n".encode(),
            PurePosixPath("notes/b.md"): "# Café\n\n[ref]: #caf%C3%A9\n".encode(),
            guide: b"# Guide\n",
            index: b"# Unrelated\n\n[Go](notes/b.md#caf%C3%A9)\n",
        }
    )
    tx, candidate = plan(base, (move_file(PurePosixPath("notes"), guide),))
    assert {
        change.path.as_posix(): [anchor.after.slug for anchor in change.merged_anchors]
        for change in candidate.effects.write_set
        if isinstance(change, ConsumedDocument)
    } == {prose: [], "notes/a.md": ["café"], "notes/b.md": ["café-1"]}
    committed, applied = commit(base, tx)
    assert applied.files[guide].endswith(b"\n\n[ref]: guide.md#caf%C3%A9-1\n")
    assert b"Check [link](guide.md#caf%C3%A9)" in applied.files[guide]
    assert applied.files[index] == b"# Unrelated\n\n[Go](guide.md#caf%C3%A9-1)\n"
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_folder_merge_single_donor_into_empty_receiver_preserves_heading() -> None:
    only = PurePosixPath("notes/01-install.md")
    handbook = PurePosixPath("handbook.md")
    base = Snapshot({only: b"# Install\n\nBody.\n", handbook: b""})
    tx, candidate = plan(base, (move_file(PurePosixPath("notes"), handbook),))
    committed, applied = commit(base, tx)
    assert candidate.effects.resolved_moves[0].donors == (path_to_vfs(only),)
    assert applied.files[handbook] == b"# Install\n\nBody.\n"
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_s18_keeps_separator_on_unterminated_frontmatter_receiver() -> None:
    first = PurePosixPath("notes/01-install.md")
    second = PurePosixPath("notes/02-configure.md")
    handbook = PurePosixPath("handbook.md")
    base = Snapshot(
        {
            first: b"# Install\n\nA.\n",
            second: b"# Configure\n\nB.\n",
            handbook: b"---\ntitle: Book\n---",
        }
    )
    merge_tx, _ = plan(base, (move_file(PurePosixPath("notes"), handbook),))
    merge_committed, applied = commit(base, merge_tx)
    with_faq = Snapshot(
        dict(applied.files) | {handbook: applied.files[handbook] + b"# FAQ\n\nKeep.\n"}
    )
    merge_committed.verify_applied(with_faq)
    restored = publish(with_faq, prepare_undo(merge_committed, with_faq).inverse)
    assert restored.files[handbook] == b"---\ntitle: Book\n---\n# FAQ\n\nKeep.\n"


@pytest.mark.parametrize(
    ("first_raw", "second_raw"),
    [
        (b"\n# Install\n\nInstall steps.\n", b"# Configure\n\nConfig steps.\n"),
        (b"\n\n# Install\n\nInstall steps.\n", b"\n# Configure\n\nConfig steps.\n"),
    ],
    ids=["first-leading-blank", "both-leading-blank"],
)
def test_folder_merge_empty_receiver_leading_blank_line_preserves_blanks(
    first_raw: bytes, second_raw: bytes
) -> None:
    first = PurePosixPath("notes/01-install.md")
    second = PurePosixPath("notes/02-configure.md")
    handbook = PurePosixPath("handbook.md")
    base = Snapshot({first: first_raw, second: second_raw, handbook: b""})
    move = move_file(PurePosixPath("notes"), handbook)
    tx, _ = plan(base, (move,))
    committed, applied = commit(base, tx)
    assert applied.files[handbook] == first_raw + second_raw
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_later_donor_prose_and_repairs_belong_to_the_final_placement() -> None:
    receiver = PurePosixPath("manual.md")
    base = Snapshot(
        {
            receiver: b"# Guide\n",
            PurePosixPath("notes/1.md"): b"# Topic\n\nRead [more](other/guide.md).",
            PurePosixPath(
                "notes/2.md"
            ): b"Also [here](other/details.md).\n\n# Topic\n\nEnd.\n",
            PurePosixPath("notes/other/guide.md"): b"Guide.",
            PurePosixPath("notes/other/details.md"): b"Details.",
        }
    )
    pending, _ = plan(base, (move_file(PurePosixPath("notes"), receiver),))
    committed, applied = commit(base, pending)
    assert applied.files[receiver] == (
        b"# Guide\n# Topic\n\nRead [more](notes/other/guide.md).\n\n"
        b"Also [here](notes/other/details.md).\n\n# Topic\n\nEnd.\n"
    )
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base
