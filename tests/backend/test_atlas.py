"""Reorganize the Atlas fixture in memory, leaving every original file on disk."""

from pathlib import Path

import pytest

from mdrefit.domain.intents import Insert, Move, Update, UpdateContext, UpdateScope
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.engine import plan
from mdrefit.errors import ConflictError, InputError, InputErrorCode, Reason
from mdrefit.storage.filesystem import Snapshot, WriteDependency, path_to_vfs

from .support import commit, publish, snapshot_evidence

ATLAS = Path(__file__).resolve().parents[1] / "fixtures/workspace"
OPS = Path("docs/operations.md")
HANDBOOK = Path("docs/reference/handbook.md")


@pytest.fixture
def atlas(atlas_snapshot: Snapshot) -> dict[Path, bytes]:
    return dict(atlas_snapshot.files)


def _transfer(
    source: Path,
    parent: str,
    title: str,
    *,
    destination: Path,
    under: str | None = None,
) -> Move:
    parts = (VfsPathPart.heading(under, 1),) if under else ()
    return Move(
        source=VfsPath(
            (
                *path_to_vfs(source).parts,
                VfsPathPart.heading(parent, 1),
                VfsPathPart.heading(title, 2),
            )
        ),
        destination=VfsDestination(VfsPath((*path_to_vfs(destination).parts, *parts))),
    )


def _round_trip(
    files: dict[Path, bytes],
    *moves: Move,
    warning: str | None = None,
    repair_links: bool = True,
) -> dict[Path, bytes]:
    base = Snapshot(files)
    tx, tx_cand = plan(base, moves, repair_links=repair_links)
    if warning is None:
        assert tx_cand.effects.warnings == ()
    else:
        assert any(warning in message for message in tx_cand.effects.warnings)
    result = tx.revalidate(base)
    assert result.candidate.batch.files == tx_cand.batch.files
    changes = result.candidate.batch.files
    assert len({c.path for c in changes}) == len(changes)
    for change in changes:
        assert change.before == files.get(change.path)
    committed = result.commit(snapshot_evidence(base, result.candidate))
    live = publish(base, result.candidate)
    committed.verify_applied(live)
    inverse = committed.prepare_undo(live).inverse
    assert len(inverse.batch.files) == len(changes)
    assert {c.path: (c.before, c.after) for c in inverse.batch.files} == {
        c.path: (c.after, c.before) for c in changes
    }
    assert set(inverse.batch.dependencies) == {
        WriteDependency(donor=dep.receiver, receiver=dep.donor)
        for dep in result.candidate.batch.dependencies
    }
    restored = publish(live, inverse)
    assert restored.files == files
    return dict(live.files)


def test_split_keeps_fenced_examples_and_rebases_real_links(
    atlas: dict[Path, bytes],
) -> None:
    moving = Path("docs/tutorials/moving.md")
    splitting = Path("docs/tutorials/splitting.md")
    applied = _round_trip(
        atlas,
        _transfer(OPS, "Operations", "Move a guide", destination=moving),
        _transfer(OPS, "Operations", "Split a checklist", destination=splitting),
        warning="reference definition",
    )
    eol = b"\r\n" if b"\r\n" in atlas[OPS] else b"\n"
    assert applied[OPS] == atlas[OPS].split(b"## Move a guide")[0].rstrip() + eol
    assert b"[current guide](../guide.md)" in applied[moving]
    assert b"Before the move: [Sample](../notes/inventory.txt)" in applied[moving]
    assert b"[inventory link][inventory]" in applied[moving]
    assert b"[inventory]: ../../notes/inventory.txt" in applied[splitting]
    assert b"(../operations.md#routine-maintenance)" in applied[splitting]


def test_merge_keeps_frontmatter_and_orders_three_donors(
    atlas: dict[Path, bytes],
) -> None:
    atlas[HANDBOOK] = b"# Handbook\n"
    moves = (
        _transfer(
            HANDBOOK.with_name(name),
            parent,
            title,
            destination=HANDBOOK,
            under="Handbook",
        )
        for name, parent, title in (
            ("configuration.md", "Configuration", "Field conventions"),
            ("metadata.md", "Metadata", "Placement"),
            ("checklist.md", "Checklist", "Handoff"),
        )
    )
    applied = _round_trip(atlas, *moves)
    headings = [
        line for line in applied[HANDBOOK].splitlines() if line.startswith(b"## ")
    ]
    assert headings == [b"## Field conventions", b"## Placement", b"## Handoff"]
    assert (
        b"## Field conventions" not in applied[HANDBOOK.with_name("configuration.md")]
    )
    assert b"## Placement" not in applied[HANDBOOK.with_name("metadata.md")]
    assert b"## Handoff" not in applied[HANDBOOK.with_name("checklist.md")]
    assert b"[sample review](../../notes/review.txt)" in applied[HANDBOOK]
    config = HANDBOOK.with_name("configuration.md")
    config_eol = b"\r\n" if b"\r\n" in atlas[config] else b"\n"
    assert applied[config].startswith(
        config_eol.join((b"---", b"category: reference", b"status: stable", b"---"))
    )


@pytest.mark.parametrize(
    "reverse", [False, True], ids=["donor-first", "receiver-first"]
)
def test_grouped_transfer_rejects_a_file_serving_as_donor_and_receiver(
    atlas: dict[Path, bytes], reverse: bool
) -> None:
    middle = HANDBOOK.with_name("configuration.md")
    atlas[HANDBOOK] = b"# Handbook\n"
    moves = (
        _transfer(
            OPS, "Operations", "Move a guide", destination=middle, under="Configuration"
        ),
        _transfer(
            middle,
            "Configuration",
            "Field conventions",
            destination=HANDBOOK,
            under="Handbook",
        ),
    )
    with pytest.raises(ConflictError) as error:
        plan(Snapshot(atlas), moves[::-1] if reverse else moves)
    assert error.value.reason == Reason.CONSTRAINT


@pytest.mark.parametrize("target", ["new/", "new/moving.md?view=print"])
def test_undo_warns_on_plain_late_links(atlas: dict[Path, bytes], target: str) -> None:
    receiver = Path("docs/new/moving.md")
    base = Snapshot(atlas)
    move = _transfer(OPS, "Operations", "Move a guide", destination=receiver)
    tx, _ = plan(base, (move,), repair_links=True)
    committed, live = commit(base, tx)
    with_late = Snapshot(
        dict(live.files)
        | {Path("docs/late.md"): f"[New tutorial]({target})\n".encode()}
    )
    inverse = committed.prepare_undo(with_late).inverse
    assert inverse.effects.warnings


def test_undo_refuses_unreviewed_fragment_repairs(atlas: dict[Path, bytes]) -> None:
    receiver = Path("docs/new/moving.md")
    base = Snapshot(atlas)
    move = _transfer(OPS, "Operations", "Move a guide", destination=receiver)
    tx, _ = plan(base, (move,), repair_links=True)
    committed, live = commit(base, tx)
    with_late = Snapshot(
        dict(live.files)
        | {Path("docs/late.md"): b"[New tutorial](new/moving.md#move-a-guide)\n"}
    )
    with pytest.raises(ConflictError) as error:
        committed.prepare_undo(with_late)
    assert error.value.reason == Reason.MODIFIED


def test_split_preserves_setext_hard_breaks_bom_and_each_files_line_endings() -> None:
    receiver = Path("docs/setup.md")
    base = {
        OPS: b"\xef\xbb\xbf# Operations\r\n\r\nSetup\r\n-----\r\n\r\nKeep this  \r\nLast line",
        receiver: b"# Receiver\n",
    }
    applied = _round_trip(
        base,
        _transfer(OPS, "Operations", "Setup", destination=receiver, under="Receiver"),
    )
    assert applied == {
        OPS: b"\xef\xbb\xbf# Operations\r\n\r\n",
        receiver: b"# Receiver\nSetup\n-----\n\nKeep this  \nLast line",
    }


def test_split_undo_recovers_crlf_when_donor_has_no_lines_left() -> None:
    receiver = Path("docs/setup.md")
    base = {
        OPS: b"\xef\xbb\xbfSetup\r\n-----\r\n\r\nLast line",
        receiver: b"# Receiver\n",
    }
    move = Move(
        source=path_to_vfs(OPS).child(VfsPathPart.heading("Setup", 2)),
        destination=VfsDestination(
            path_to_vfs(receiver).child(VfsPathPart.heading("Receiver", 1))
        ),
    )
    applied = _round_trip(base, move)
    assert applied == {
        OPS: b"\xef\xbb\xbf",
        receiver: b"# Receiver\nSetup\n-----\n\nLast line",
    }


def test_insert_after_unclosed_fence_refuses_with_line_number() -> None:
    original = b"# Guide\n\n~~~text\nexample"
    base = Snapshot({OPS: original})
    insert = Insert(
        content="## Notes\n\nKeep this.\n",
        destination=VfsDestination(path_to_vfs(OPS)),
    )
    with pytest.raises(ConflictError, match=r"line 3") as error:
        plan(base, (insert,))
    assert error.value.reason is Reason.CONSTRAINT


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_merge_binds_duplicate_slugs_in_final_order(order: tuple[str, str]) -> None:
    files = {HANDBOOK: b"# Handbook\n\n"}
    for name in order:
        files[Path(f"{name}.md")] = f"# Guide\n\n## Examples\n\n{name}\n\n".encode()
    index = Path("index.md")
    files[index] = b"[a](a.md#examples) [b](b.md#examples)\n"
    moves = (
        _transfer(
            Path(f"{name}.md"),
            "Guide",
            "Examples",
            destination=HANDBOOK,
            under="Handbook",
        )
        for name in order
    )
    result = _round_trip(files, *moves)
    for name, anchor in zip(order, ("examples", "examples-1"), strict=True):
        assert f"[{name}]({HANDBOOK.as_posix()}#{anchor})".encode() in result[index]


def test_prose_edits_visible_labels_without_changing_urls_or_code() -> None:
    protected = (
        b"(https://example.com/SQLite?q=SQLite#SQLite)\n\n"
        b"``example ` SQLite`` and <https://example.org/SQLite>\n\n"
        b"[db]: https://example.org/SQLite\n"
    )
    base = Snapshot({OPS: b"[SQLite]" + protected})
    op = Update(
        target=path_to_vfs(OPS),
        scope=UpdateScope.PROSE,
        old="SQLite",
        new="PostgreSQL",
    )
    tx, _ = plan(base, (op,))
    validated = tx.revalidate(base)
    expected = b"[PostgreSQL]" + protected
    assert validated.candidate.batch.files[0].after == expected
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    assert (
        committed.prepare_undo(Snapshot({OPS: expected})).inverse.batch.files[0].after
        == base.files[OPS]
    )


def test_file_link_rejects_context_argument() -> None:
    base = Snapshot({OPS: b"[Guide](guide.md)\n"})
    op = Update(
        target=path_to_vfs(OPS),
        scope=UpdateScope.FILE_LINK,
        old="docs/guide.md",
        new="docs/tutorial.md",
        context=UpdateContext(),
    )
    with pytest.raises(InputError) as error:
        plan(base, (op,))
    assert error.value.code is InputErrorCode.INVALID_OPERATION
