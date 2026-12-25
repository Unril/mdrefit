"""Single and grouped physical file/directory relocation tests."""

from pathlib import Path

import pytest

from mdrefit.domain.intents import (
    Move,
)
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.engine import plan, propose
from mdrefit.errors import (
    ConflictError,
    Reason,
)
from mdrefit.storage.filesystem import (
    FileSystem,
    FsEntry,
    PhysicalEvidence,
    Snapshot,
)
from mdrefit.storage.workspace import FileIdentity

from .support import CountingReader, commit, move_file, publish


def test_s09_grouped_physical_relocations_repair_mutual_and_shared_links() -> None:
    setup = Path("docs/setup.md")
    usage = Path("docs/usage.md")
    logo = Path("docs/assets/logo.png")
    readme = Path("README.md")
    base = Snapshot(
        {
            setup: b"# Setup\n\nSee [Usage](usage.md) and ![Logo](assets/logo.png).\n",
            usage: b"# Usage\n\nSee [Setup](setup.md) and ![Logo](assets/logo.png).\n",
            logo: b"\x89PNG",
            readme: b"[Setup](docs/setup.md) and [Usage](docs/usage.md)\n",
        },
        frozenset({Path("learning")}),
    )
    moves = (
        move_file(setup, Path("learning")),
        move_file(usage, Path("learning")),
    )
    tx, tx_cand = plan(base, moves, repair_links=True)
    assert len(tx_cand.batch.relocations) == 2
    committed, live = commit(base, tx)
    assert (
        live.files[Path("learning/setup.md")]
        == b"# Setup\n\nSee [Usage](usage.md) and ![Logo](../docs/assets/logo.png).\n"
    )
    assert (
        live.files[Path("learning/usage.md")]
        == b"# Usage\n\nSee [Setup](setup.md) and ![Logo](../docs/assets/logo.png).\n"
    )
    assert (
        live.files[readme]
        == b"[Setup](learning/setup.md) and [Usage](learning/usage.md)\n"
    )
    committed.verify_applied(live)
    restored = publish(live, committed.prepare_undo(live).inverse)
    assert restored.files == base.files


def test_s09_grouped_physical_relocations_without_link_repair_are_metadata_only() -> (
    None
):
    base = Snapshot(
        {
            Path("docs/a.md"): b"# A\n\n[B](b.md)\n",
            Path("docs/b.md"): b"# B\n\n[A](a.md)\n",
            Path("index.md"): b"[A](docs/a.md)\n",
        },
        frozenset({Path("out")}),
    )
    moves = (
        move_file(Path("docs/a.md"), Path("out")),
        move_file(Path("docs/b.md"), Path("out")),
    )
    reader = CountingReader(base)
    tx, tx_cand = plan(reader, moves, repair_links=False)
    assert reader.read == []
    assert not tx_cand.batch.files
    committed, live = commit(base, tx)
    assert live.files[Path("out/a.md")] == base.files[Path("docs/a.md")]
    assert live.files[Path("out/b.md")] == base.files[Path("docs/b.md")]
    undo_reader = CountingReader(live)
    assert publish(live, committed.prepare_undo(undo_reader).inverse) == base
    assert undo_reader.read == []


@pytest.mark.parametrize(
    "moves",
    [
        (
            move_file(Path("docs/a.md"), Path("out/x.md")),
            move_file(Path("docs/a.md"), Path("out/y.md")),
        ),
        (
            move_file(Path("docs/a.md"), Path("out/x.md")),
            move_file(Path("docs/b.md"), Path("out/x.md")),
        ),
        (
            move_file(Path("docs/a.md"), Path("out")),
            move_file(Path("other/a.md"), Path("out")),
        ),
        (
            move_file(Path("docs"), Path("out1")),
            move_file(Path("docs/a.md"), Path("out2/a.md")),
        ),
        (
            move_file(Path("docs/a.md"), Path("newdir")),
            move_file(Path("docs/b.md"), Path("newdir/b.md")),
        ),
        (
            move_file(Path("docs"), Path("out/sub")),
            move_file(Path("other/a.md"), Path("out/sub/a.md")),
        ),
        (
            move_file(Path("docs/a.md"), Path("docs/b.md")),
            move_file(Path("docs/b.md"), Path("docs/c.md")),
        ),
        (
            move_file(Path("docs/b.md"), Path("docs/c.md")),
            move_file(Path("docs/a.md"), Path("docs/b.md")),
        ),
        (
            move_file(Path("docs/a.md"), Path("docs/b.md")),
            move_file(Path("docs/b.md"), Path("docs/a.md")),
        ),
        (
            move_file(Path("docs/a.md"), Path("out")),
            move_file(Path("out"), Path("archive")),
        ),
    ],
    ids=[
        "dup-source",
        "dup-dest",
        "same-basename-in-dir",
        "nested-sources",
        "nested-vacant-dests",
        "nested-dir-dests",
        "chain-forward",
        "chain-reverse",
        "cycle",
        "move-into-moved-dir",
    ],
)
def test_s09_grouped_relocation_rejects_overlaps_chains_and_cycles(
    moves: tuple[Move, ...],
) -> None:
    base = Snapshot(
        {
            Path("docs/a.md"): b"# A\n",
            Path("docs/b.md"): b"# B\n",
            Path("other/a.md"): b"# Other A\n",
        },
        frozenset({Path("out")}),
    )
    with pytest.raises(ConflictError) as err:
        plan(base, moves)
    assert err.value.reason == Reason.CONSTRAINT


def test_s09_grouped_relocation_rejects_mixed_kinds_and_merges() -> None:
    base = Snapshot(
        {
            Path("docs/a.md"): b"# A\n\n## Sub\n\nBody.\n",
            Path("docs/b.md"): b"# B\n",
            Path("docs/c.md"): b"# C\n",
        }
    )
    # Mix relocation with merge (b.md into existing c.md).
    with pytest.raises(ConflictError) as merge_err:
        plan(
            base,
            (
                move_file(Path("docs/a.md"), Path("docs/x.md")),
                move_file(Path("docs/b.md"), Path("docs/c.md")),
            ),
        )
    assert merge_err.value.reason == Reason.CONSTRAINT
    # Mix relocation with section move.
    with pytest.raises(ConflictError) as mix_err:
        plan(
            base,
            (
                move_file(Path("docs/b.md"), Path("docs/x.md")),
                Move(
                    source=VfsPath.parse("docs/a.md/# A/## Sub"),
                    destination=VfsDestination(VfsPath.parse("docs/c.md/# C")),
                ),
            ),
        )
    assert mix_err.value.reason == Reason.CONSTRAINT


@pytest.mark.parametrize("reverse", [False, True], ids=["exact-first", "alias-first"])
def test_s09_grouped_relocation_rejects_case_folded_aliases_in_both_orders(
    reverse: bool,
) -> None:
    base = Snapshot({Path("docs/Guide.md"): b"# Guide\n"})
    moves = (
        move_file(Path("docs/Guide.md"), Path("out/a.md")),
        move_file(Path("docs/guide.md"), Path("out/b.md")),
    )
    with pytest.raises(ConflictError) as err:
        plan(base, moves[::-1] if reverse else moves)
    assert err.value.reason == Reason.CONSTRAINT


def test_s09_grouped_relocation_preserves_hard_links_and_case_only_renames() -> None:
    shared_id = FileIdentity(1, 42)
    base = Snapshot(
        {Path("a.md"): b"# A\n", Path("b.md"): b"# A\n"},
        identities={Path("a.md"): shared_id, Path("b.md"): shared_id},
    )
    # Distinct paths sharing one inode (hard links) are allowed.
    tx, _ = plan(
        base,
        (
            move_file(Path("a.md"), Path("out/a.md")),
            move_file(Path("b.md"), Path("out/b.md")),
        ),
    )
    validated = tx.revalidate(base)
    committed = validated.commit(
        PhysicalEvidence(
            revisions={
                Path("a.md"): None,
                Path("b.md"): None,
                Path("out/a.md"): FsEntry(Path("out/a.md"), shared_id, False),
                Path("out/b.md"): FsEntry(Path("out/b.md"), shared_id, False),
            },
            relocations=validated.candidate.batch.relocations,
        ),
    )
    live = Snapshot(
        publish(base, validated.candidate).files,
        identities={Path("out/a.md"): shared_id, Path("out/b.md"): shared_id},
    )
    assert set(live.files) == {Path("out/a.md"), Path("out/b.md")}
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files

    # Two legitimate case-only renames in one group are allowed.
    case_base = Snapshot({Path("Readme.md"): b"# R\n", Path("Guide.md"): b"# G\n"})
    case_tx, _ = plan(
        case_base,
        (
            move_file(Path("Readme.md"), Path("readme.md")),
            move_file(Path("Guide.md"), Path("guide.md")),
        ),
    )
    case_committed, case_live = commit(case_base, case_tx)
    assert {p.as_posix() for p in case_live.files} == {"readme.md", "guide.md"}
    assert {
        p.as_posix()
        for p in publish(
            case_live, case_committed.prepare_undo(case_live).inverse
        ).files
    } == {"Readme.md", "Guide.md"}


def test_created_directories_projected_on_relocation_undo_with_f03() -> None:
    dir_id = FileIdentity(1, 77)
    rel_base = Snapshot(
        {Path("a.md"): b"# A\n"}, identities={Path("a.md"): FileIdentity(1, 5)}
    )
    rel_tx, _ = plan(rel_base, (move_file(Path("a.md"), Path("new_dir/a.md")),))
    rel_cand = rel_tx.revalidate(rel_base)
    rel_applied = Snapshot(
        {Path("new_dir/a.md"): b"# A\n"},
        frozenset({Path("new_dir")}),
        identities={Path("new_dir/a.md"): FileIdentity(1, 5), Path("new_dir"): dir_id},
    )
    rel_committed = rel_cand.commit(
        PhysicalEvidence(
            revisions={
                Path("a.md"): None,
                Path("new_dir/a.md"): FsEntry(
                    Path("new_dir/a.md"), FileIdentity(1, 5), False
                ),
            },
            created={Path("new_dir"): dir_id},
            relocations=rel_cand.candidate.batch.relocations,
        ),
    )
    rel_inv = rel_committed.prepare_undo(FileSystem(rel_applied)).inverse
    assert rel_inv.batch.cleanup == {Path("new_dir"): dir_id}
    # Adding a link to new_dir/ warns on relocation undo rather than blocking it.
    rel_linked = Snapshot(
        dict(rel_applied.files) | {Path("index.md"): b"[Dir](new_dir/)\n"},
        rel_applied.directories,
        identities=rel_applied.identities,
    )
    rel_linked_inv = rel_committed.prepare_undo(FileSystem(rel_linked)).inverse
    assert any("Unresolved reference" in w for w in rel_linked_inv.effects.warnings)


def test_s09_ancestor_descendant_case_alias_detected_on_case_insensitive_posix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import mdrefit.storage.overlay as overlay_mod

    dir_id = FileIdentity(1, 10)
    distinct_dir_id = FileIdentity(1, 99)
    file_id = FileIdentity(1, 20)

    class _PosixVolumeReader(FileSystem):
        def __init__(self, *, same_dir: bool) -> None:
            super().__init__(
                Snapshot(
                    {
                        Path("docs/Dir/b.md"): b"# B\n",
                        Path("docs/dir/a.md"): b"# A\n",
                    },
                    identities={
                        Path("docs/Dir/b.md"): FileIdentity(1, 21),
                        Path("docs/dir/a.md"): file_id,
                    },
                )
            )
            self._same_dir = same_dir

        def resolve_physical(self, path: Path) -> FsEntry | None:
            if path.parts == ("docs", "Dir"):
                return FsEntry(path, dir_id, True)
            if path.parts == ("docs", "dir"):
                return FsEntry(
                    path, dir_id if self._same_dir else distinct_dir_id, True
                )
            if path.parts == ("docs", "dir", "a.md"):
                return FsEntry(path, file_id, False)
            return super().resolve_physical(path)

    moves = (
        move_file(Path("docs/Dir"), Path("out1")),
        move_file(Path("docs/dir/a.md"), Path("out2/a.md")),
    )
    monkeypatch.setattr(overlay_mod, "case_insensitive_fs", lambda: False)
    # Case-insensitive POSIX volume (same dir inode): rejected as ancestor/descendant alias.
    with pytest.raises(ConflictError) as err:
        plan(_PosixVolumeReader(same_dir=True), moves)
    assert err.value.reason == Reason.CONSTRAINT
    # Case-sensitive POSIX volume (distinct dir inodes): allowed.
    plan(_PosixVolumeReader(same_dir=False), moves)


def test_move_directory_into_itself_is_rejected() -> None:
    base = Snapshot({Path("docs/a/file.md"): b"# A\n"})
    with pytest.raises(ConflictError) as self_err:
        plan(base, (move_file(Path("docs/a"), Path("docs/a/sub")),))
    assert self_err.value.reason is Reason.CONSTRAINT


def test_relocate_directory_with_opaque_asset_and_empty_directory() -> None:
    source = Path("docs/tutorials")
    destination = Path("learning")
    base = Snapshot(
        {source / "guide.md": b"# Guide\n", source / "image.png": b"\x00\xff"},
        frozenset({source, source / "empty"}),
    )
    tx, _ = plan(base, (move_file(source, destination),), repair_links=True)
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


def test_same_depth_sibling_directory_move_rebases_redundant_parent_prefixes() -> None:
    """Moving to a same-depth sibling dir rebases redundant ../../docs/ links and preserves unchanged relatives."""
    base = Snapshot(
        {
            Path("guides/tutorials/index.md"): (
                b"# Tutorials\n\n"
                b"[Guide](../../docs/guide.md) "
                b"[Organize](./organize.md) "
                b"[Review](../../notes/review.txt)\n"
            ),
            Path("guides/tutorials/organize.md"): b"# Organize\n",
            Path("docs/guide.md"): b"# Guide\n",
            Path("notes/review.txt"): b"review",
        }
    )
    tx, _ = plan(
        base,
        (move_file(Path("guides/tutorials"), Path("docs/tutorials")),),
        repair_links=True,
    )
    committed, live = commit(base, tx)
    assert live.files[Path("docs/tutorials/index.md")] == (
        b"# Tutorials\n\n"
        b"[Guide](../guide.md) "
        b"[Organize](./organize.md) "
        b"[Review](../../notes/review.txt)\n"
    )
    restored = publish(live, committed.prepare_undo(live).inverse)
    assert restored.files == base.files


def test_posix_case_colliding_external_creation_refuses_relocation() -> None:
    """R09: revalidate rejects when a distinct entry exists at the target casing."""
    from mdrefit.domain.paths import VfsEntry, VfsEntryKind

    class _CollidingFs(FileSystem):
        def occupied_entry(self, path: VfsPath) -> VfsEntry | None:
            if path == VfsPath.parse("README.md"):
                return VfsEntry(VfsPath.parse("README.md"), VfsEntryKind.DOCUMENT)
            return super().occupied_entry(path)

        def is_same_entry(self, first: VfsPath, second: VfsPath) -> bool:
            del first, second
            return False

    base = Snapshot({Path("readme.md"): b"# A\n"})
    tx, _ = plan(base, (move_file(Path("readme.md"), Path("README.md")),))
    with pytest.raises(ConflictError) as err:
        tx.revalidate(_CollidingFs(base))
    assert err.value.reason is Reason.OCCUPIED
