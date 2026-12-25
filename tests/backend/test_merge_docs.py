"""Document merge lifecycle, ownership reversal, H6 bounds, and endpoint guards."""

from pathlib import Path

import pytest

from mdrefit.domain.changes import (
    ConsumedDocument,
    SubtreeChange,
)
from mdrefit.domain.intents import Move
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.engine import plan
from mdrefit.errors import (
    ConflictError,
    Reason,
    StorageError,
    StorageErrorCode,
)
from mdrefit.storage.filesystem import (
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
        with pytest.raises(ConflictError) as exc:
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
    with pytest.raises(ConflictError) as exc:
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
    ids=[
        "yaml-frontmatter-donor",
        "toml-frontmatter-donor",
        "list-embedded-root",
        "merge-into-self",
        "multi-root-receiver",
        "receiver-with-preamble",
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
    assert live.files[Path("other.md")] == base.files[Path("other.md")]
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files
