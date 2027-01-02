"""Keep document-level reference boundaries aligned across structural edits."""

from pathlib import PurePosixPath

import pytest

from mdrefit.domain.intents import Insert, Remove, Update, UpdateScope
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.errors import Reason
from mdrefit.storage.filesystem import Snapshot
from tests.assertions import raises_conflict

from .support import commit, plan, prepare_undo, publish


@pytest.mark.parametrize(
    ("last_step", "expected"),
    [
        pytest.param(
            Update(
                target=VfsPath.parse("notes.md/@references"),
                scope=UpdateScope.ALL,
                old="old.md",
                new="new.md",
            ),
            b"# A\n\n[x]: new.md\n\n",
            id="edit-exposed-definition",
        ),
        pytest.param(
            Update(
                target=VfsPath.parse("notes.md/# A"),
                scope=UpdateScope.BODY,
                new="New body\n\n",
            ),
            b"# A\nNew body\n\n[x]: old.md\n\n",
            id="preserve-definition-on-body-replacement",
        ),
    ],
)
def test_restoring_workspace_text_also_restores_reference_ownership(
    last_step: Update, expected: bytes
) -> None:
    path = PurePosixPath("notes.md")
    document = VfsPath.parse("notes.md")
    base = Snapshot({path: b"# A\n\n[x]: old.md\n\n"})
    tx, _ = plan(
        base,
        (
            Insert(content="# B\n", destination=VfsDestination(document)),
            Update(
                target=document,
                scope=UpdateScope.ALL,
                new="# A\n\n[x]: old.md\n\n# B\n",
            ),
            Remove(target=VfsPath.parse("notes.md/# B")),
            last_step,
        ),
    )
    committed, applied = commit(base, tx)
    assert applied.files[path] == expected
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


@pytest.mark.parametrize(
    "original",
    [b"# A\n\n[x]: x.md\n\n# B\n\n", b"# A\n\n# B\n\n[x]: x.md\n\n"],
    ids=["between-definitions", "before-definitions"],
)
def test_undo_restores_chapter_at_original_boundary_after_unrelated_edit(
    original: bytes,
) -> None:
    path = PurePosixPath("notes.md")
    base = Snapshot({path: original + b"[y]: old.md\n"})
    tx, _ = plan(base, (Remove(target=VfsPath.parse("notes.md/# B")),))
    committed, applied = commit(base, tx)
    assert applied.files[path] == b"# A\n\n[x]: x.md\n\n[y]: old.md\n"
    edited = Snapshot({path: b"# A\n\n[x]: x.md\n\n[y]: mine.md\n"})
    committed.verify_applied(edited)
    restored = publish(edited, prepare_undo(committed, edited).inverse)
    assert restored.files[path] == original + b"[y]: mine.md\n"


@pytest.mark.parametrize("closing", [b"", b"[y]: other.md\n"])
def test_remove_last_chapter_exposes_definitions_for_next_step(closing: bytes) -> None:
    path = PurePosixPath("notes.md")
    prefix = b"# A\n\nRead [x].\n\n"
    base = Snapshot({path: prefix + b"[x]: old.md\n\n# B\n\nText\n\n" + closing})
    tx, _ = plan(
        base,
        (
            Remove(target=VfsPath.parse("notes.md/# B")),
            Update(
                target=VfsPath.parse("notes.md/@references"),
                scope=UpdateScope.ALL,
                old="old.md",
                new="new.md",
            ),
        ),
    )
    committed, applied = commit(base, tx)
    assert applied.files[path] == prefix + b"[x]: new.md\n\n" + closing
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_undo_refuses_edited_exposed_definition() -> None:
    path = PurePosixPath("notes.md")
    base = Snapshot({path: b"# A\n\n[x]: old.md\n\n# B\n"})
    tx, _ = plan(base, (Remove(target=VfsPath.parse("notes.md/# B")),))
    committed, applied = commit(base, tx)
    edited = Snapshot({path: applied.files[path].replace(b"old.md", b"mine.md")})
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, edited)


def test_copy_with_embedded_definitions_to_new_document() -> None:
    chapter = b"# A\n\nRead [x].\n\n[x]: old.md\n\n"
    base = Snapshot({PurePosixPath("notes.md"): chapter + b"# B\n"})
    tx, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("notes.md/# A"),
                destination=VfsDestination.parse("new.md"),
            ),
        ),
    )
    committed, applied = commit(base, tx)
    assert applied.files[PurePosixPath("new.md")] == chapter
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base
