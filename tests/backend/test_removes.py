"""Uniform and grouped Remove, directory cleanup, and transaction state-transition tests."""

from dataclasses import FrozenInstanceError
from pathlib import Path, PurePosixPath

import pytest

from mdrefit.backend import Backend
from mdrefit.common import MAX_FILE_BYTES
from mdrefit.domain.changes import (
    PhysicalAction,
    PhysicalChange,
)
from mdrefit.domain.intents import Move, Remove, Update, UpdateScope
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.engine import CommittedTransaction, PendingTransaction
from mdrefit.errors import (
    Reason,
    StorageErrorCode,
    TransactionCode,
)
from mdrefit.storage.batch import (
    DirectoryAction,
    DirectoryChange,
    FileBatch,
)
from mdrefit.storage.filesystem import FileSystem, Snapshot, Workspace, path_to_vfs
from mdrefit.storage.workspace import FileIdentity, FilePermissions, FileRevision
from tests.assertions import (
    raises_conflict,
    raises_storage,
    raises_transaction,
    snapshot_tree,
)

from .support import commit, move_file, plan, prepare, publish


def _commit_extraction_with_dir(
    base: Snapshot,
    donor: PurePosixPath,
    dest: PurePosixPath,
    dir_id: FileIdentity,
    source_addr: str,
) -> tuple[CommittedTransaction, Snapshot]:
    tx, _ = plan(
        base,
        (
            Move(
                source=VfsPath.parse(source_addr),
                destination=VfsDestination(path_to_vfs(dest)),
            ),
        ),
    )
    cand = tx.revalidate(base)
    applied_files = publish(base, cand.candidate).files
    applied = Snapshot(
        applied_files,
        frozenset({dest.parent}),
        identities={dest.parent: dir_id},
    )
    obs = FileSystem(applied)
    obs.read_physical_text(donor)
    obs.read_physical_text(dest)
    committed = cand.commit(
        cand.candidate.batch.finalize_evidence(
            obs.guards(),
            created={dest.parent: dir_id},
            cleanup_warnings=(),
        ),
    )
    return committed, applied


@pytest.mark.parametrize(
    "target", [PurePosixPath("docs/obsolete.md"), PurePosixPath("docs/logo.png")]
)
def test_s30_remove_file_warns_and_restores_verbatim(target: PurePosixPath) -> None:
    doc = PurePosixPath("docs/obsolete.md")
    asset = PurePosixPath("docs/logo.png")
    index = PurePosixPath("index.md")
    doc_raw = b"\xef\xbb\xbf# Obsolete\r\n\r\nOld.\r\n"
    asset_raw = b"\x89PNG\xff\x00\x01"
    base = Snapshot(
        {
            doc: doc_raw,
            asset: asset_raw,
            index: b"[Old](docs/obsolete.md) and ![Logo](docs/logo.png)\n",
        }
    )
    tx, candidate = plan(base, (Remove(target=path_to_vfs(target)),))
    assert any(target.name in warning for warning in candidate.effects.warnings)
    committed, applied = commit(base, tx)
    assert target not in applied.files
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base

    # Recreated file blocks retry and undo.
    recreated = Snapshot(dict(applied.files) | {target: b"# New\n"})
    for check in (committed.verify_applied, committed.prepare_undo):
        with raises_conflict(Reason.OCCUPIED):
            check(recreated)


def test_s30_remove_directory_captures_inventory_empty_dirs_and_restores() -> None:
    legacy_md = PurePosixPath("docs/legacy/old.md")
    legacy_bin = PurePosixPath("docs/legacy/icon.bin")
    legacy_ignored = PurePosixPath("docs/legacy/secret.tmp")
    empty_sub = PurePosixPath("docs/legacy/empty_sub")
    index = PurePosixPath("index.md")
    base = Snapshot(
        {
            legacy_md: b"# Old\n\nBody.\n",
            legacy_bin: b"\xff\xfe",
            legacy_ignored: b"ignored",
            PurePosixPath(".gitignore"): b"*.tmp\n",
            index: b"See [Old](docs/legacy/old.md).\n",
        },
        frozenset({PurePosixPath("docs/legacy"), empty_sub}),
    )
    with raises_conflict(Reason.CONSTRAINT) as ignored_err:
        plan(base, (Remove(target=VfsPath.parse("docs/legacy")),))
    assert "docs/legacy/secret.tmp" in str(ignored_err.value)

    tx, tx_cand = plan(
        base,
        (Remove(target=VfsPath.parse("docs/legacy")),),
        include_ignored_glob="docs/legacy/*.tmp",
    )
    assert any("old.md" in w for w in tx_cand.effects.warnings)
    assert any(
        isinstance(c, PhysicalChange) and c.action is PhysicalAction.REMOVE
        for c in tx_cand.effects.write_set
    )
    # Drift inside directory before apply fails revalidation.
    drifted = Snapshot(
        dict(base.files) | {PurePosixPath("docs/legacy/extra.md"): b"# New\n"},
        base.directories,
    )
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(drifted)

    committed, live = commit(base, tx)
    assert legacy_md not in live.files
    assert legacy_bin not in live.files
    assert legacy_ignored not in live.files
    assert PurePosixPath("docs/legacy") not in live.directories
    assert empty_sub not in live.directories
    committed.verify_applied(live)

    inverse = committed.prepare_undo(live).inverse
    restored = publish(live, inverse)
    assert restored == base
    assert PurePosixPath("docs/legacy") in restored.directories
    assert empty_sub in restored.directories


def test_s30_remove_enforces_size_cap_and_rejects_workspace_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("mdrefit.common.MAX_FILE_BYTES", 32)
    monkeypatch.setattr("mdrefit.common.MAX_UNDO_PAYLOAD_BYTES", 64)
    oversized = Snapshot({PurePosixPath("huge.bin"): b"x" * 33})
    with raises_storage(StorageErrorCode.FILE_TOO_LARGE):
        plan(oversized, (Remove(target=VfsPath.parse("huge.bin")),))

    cumulative = Snapshot(
        {PurePosixPath(f"dir/part{i}.bin"): b"x" * 32 for i in range(3)}
    )
    plan(cumulative, (Remove(target=VfsPath.parse("dir/part0.bin")),))
    with raises_storage(StorageErrorCode.FILE_TOO_LARGE):
        plan(cumulative, (Remove(target=VfsPath.parse("dir")),))

    with raises_conflict(Reason.CONSTRAINT):
        plan(Snapshot({PurePosixPath("a.md"): b"# A\n"}), (Remove(target=VfsPath()),))


def test_s30_grouped_remove_restores_adjacent_siblings() -> None:
    guide = PurePosixPath("guide.md")
    other = PurePosixPath("other.md")
    base = Snapshot(
        {
            guide: (
                b"# Guide\n\n## Intro\n\nKeep.\n\n## Old1\n\nOne.\n\n"
                b"## Old2\n\nTwo.\n\n## Outro\n\nEnd.\n"
            ),
            other: b"# Other\n\n## Old\n\nDrop.\n",
        }
    )
    ops = (
        Remove(target=VfsPath.parse("guide.md/# Guide/## Old2")),
        Remove(target=VfsPath.parse("guide.md/# Guide/## Old1")),
        Remove(target=VfsPath.parse("other.md/# Other/## Old")),
    )
    tx, _ = plan(base, ops)
    committed, live = commit(base, tx)
    assert live.files[guide] == b"# Guide\n\n## Intro\n\nKeep.\n\n## Outro\n\nEnd.\n"
    assert live.files[other] == b"# Other\n\n"
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base

    # Inserting into the shared gap between Intro and Outro blocks undo.
    occupied = Snapshot(
        dict(live.files)
        | {
            guide: live.files[guide].replace(
                b"## Outro", b"## Middle\n\nNew.\n\n## Outro"
            )
        }
    )
    with raises_conflict(Reason.OCCUPIED):
        committed.prepare_undo(occupied)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("docs/a.md", "docs/a.md"),
        ("docs", "docs/a.md"),
        ("docs/a.md", "docs/a.md/# Guide"),
        ("docs/a.md/# Guide", "docs/a.md/# Guide/## Sub"),
    ],
    ids=["dup-file", "dir-and-child", "file-and-section", "parent-and-child-section"],
)
def test_s30_second_removal_skips_a_path_deleted_by_the_first(
    first: str, second: str
) -> None:
    base = Snapshot({PurePosixPath("docs/a.md"): b"# Guide\n\n## Sub\n"})
    first_remove = Remove(target=VfsPath.parse(first))
    tx, _ = plan(base, (first_remove, Remove(target=VfsPath.parse(second))))
    assert tuple(item.step.operation for item in tx.steps) == (first_remove,)
    committed, applied = commit(base, tx)
    assert publish(applied, committed.prepare_undo(applied).inverse).files == base.files


def test_file_batch_is_empty_accounts_for_cleanup_and_directories() -> None:
    assert FileBatch(()).is_empty()
    assert not FileBatch(
        (), cleanup={PurePosixPath("docs"): FileIdentity(1, 2)}
    ).is_empty()
    assert not FileBatch(
        (),
        directories=(
            DirectoryChange(path=PurePosixPath("docs"), action=DirectoryAction.CREATE),
        ),
    ).is_empty()


def test_created_directories_projected_on_logical_undo() -> None:
    donor = PurePosixPath("guide.md")
    dest = PurePosixPath("tutorials/setup.md")
    dir_id = FileIdentity(1, 77)
    base = Snapshot({donor: b"# Guide\n\n## Setup\n\nSteps.\n"})
    committed, applied = _commit_extraction_with_dir(
        base, donor, dest, dir_id, "guide.md/# Guide/## Setup"
    )
    inv = committed.prepare_undo(FileSystem(applied)).inverse
    assert inv.batch.cleanup == {PurePosixPath("tutorials"): dir_id}
    # Populated created dir is NOT scheduled for cleanup.
    populated = Snapshot(
        dict(applied.files) | {PurePosixPath("tutorials/other.md"): b"# Keep\n"},
        applied.directories,
        identities=applied.identities,
    )
    assert committed.prepare_undo(FileSystem(populated)).inverse.batch.cleanup == {}
    # Adding a link to tutorials/ warns on undo rather than blocking it.
    linked = Snapshot(
        dict(applied.files) | {PurePosixPath("index.md"): b"[Dir](tutorials/)\n"},
        applied.directories,
        identities=applied.identities,
    )
    linked_inv = committed.prepare_undo(FileSystem(linked)).inverse
    assert any("Unresolved reference" in w for w in linked_inv.effects.warnings)


def test_immutable_transaction_type_states_preserve_pending_and_commit_cleanly() -> (
    None
):
    path = PurePosixPath("guide.md")
    base = Snapshot(
        {path: b"## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n"},
        identities={path: FileIdentity(1, 1)},
    )
    op = Update(
        target=VfsPath.parse("guide.md/## Notes[2]"),
        scope=UpdateScope.BODY,
        old="Second.",
        new="Updated.",
    )
    tx, _ = plan(base, (op,))
    assert isinstance(tx, PendingTransaction)
    attr = "steps"
    with pytest.raises(FrozenInstanceError):
        setattr(tx, attr, ())

    # Failed revalidation leaves PendingTransaction untouched.
    drifted = Snapshot({path: b"## Notes\n\nChanged.\n\n## Notes\n\nSecond.\n"})
    with raises_conflict(Reason.AMBIGUOUS):
        tx.revalidate(drifted)

    validated = tx.revalidate(base)
    applied = publish(base, validated.candidate)

    evidence = validated.candidate.batch.finalize_evidence(
        {
            path: FileRevision(
                identity=FileIdentity(1, 2),
                raw=applied.files[path],
                mode=FilePermissions(0o644),
                mtime_ns=0,
                ctime_ns=0,
            )
        },
        created={},
        cleanup_warnings=("note",),
    )
    committed = validated.commit(evidence)
    assert isinstance(committed, CommittedTransaction)
    with pytest.raises(FrozenInstanceError):
        setattr(committed, attr, ())

    committed.verify_applied(applied)
    undo_token = committed.prepare_undo(applied)
    reverted = publish(applied, undo_token.inverse)
    assert reverted.files == base.files


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("guide.md/# Guide/## Notes", "guide.md/# Guide/## Notes[1]"),
        ("guide.md/# Guide/## Notes", "guide.md/# Guide/## Notes[1]/### Child"),
        ("guide.md/# Guide/## Notes[1]/### Child", "guide.md/# Guide/## Notes"),
    ],
    ids=["unindexed-and-indexed", "parent-and-child", "child-and-parent"],
)
def test_s30_ordered_section_removal_resolves_the_remaining_tree(
    first: str, second: str
) -> None:
    base = Snapshot(
        {
            PurePosixPath(
                "guide.md"
            ): b"# Guide\n\n## Notes\n\nBody.\n\n### Child\n\nSub.\n"
        }
    )
    tx, _ = plan(
        base,
        (Remove(target=VfsPath.parse(first)), Remove(target=VfsPath.parse(second))),
    )
    assert len(tx.steps) == (2 if first.endswith("Child") else 1)
    committed, applied = commit(base, tx)
    assert applied.files == {PurePosixPath("guide.md"): b"# Guide\n\n"}
    assert publish(applied, committed.prepare_undo(applied).inverse).files == base.files


@pytest.mark.parametrize(
    ("body", "change"),
    [
        pytest.param(
            "[Ref](notes.md#ref) and [Missing](lost.md)",
            move_file(PurePosixPath("notes.md"), PurePosixPath("archive.md")),
            id="move-file",
        ),
        pytest.param(
            "[Ref](notes.md#ref) and [Missing](lost.md)",
            Update(
                target=VfsPath.parse("notes.md/# Ref"),
                scope=UpdateScope.HEADING,
                old="Ref",
                new="Other",
            ),
            id="rename-heading",
        ),
        pytest.param(
            "[Ref][ID]\n\n[id]: notes.md#ref",
            Remove(target=VfsPath.parse("guide.md/@references")),
            id="remove-definition",
        ),
        pytest.param(
            "[Ref][id]\n\n[id]:\n  notes.md#ref\n[id]: lost.md",
            Remove(target=VfsPath.parse("notes.md/# Ref")),
            id="remove-referenced-heading",
        ),
    ],
)
def test_undo_removal_refuses_newly_broken_links_and_can_retry(
    tmp_path: Path, body: str, change: Move | Update | Remove
) -> None:
    root = tmp_path.resolve()
    (root / "guide.md").write_bytes(f"# Guide\n\n## Setup\n\n###\n\n{body}\n".encode())
    (root / "notes.md").write_bytes(b"# Ref\n")
    original = snapshot_tree(root)
    backend = Backend.for_workspace(root)
    removal = prepare(
        backend, Remove(target=VfsPath.parse("guide.md/# Guide/## Setup"))
    )
    backend.apply(removal.edit_id)
    later = prepare(backend, change)
    backend.apply(later.edit_id)
    before = snapshot_tree(root)
    history = backend.list_records()
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED, reason=Reason.MODIFIED):
        backend.undo(removal.edit_id)
    assert snapshot_tree(root) == before
    assert backend.list_records() == history

    backend.undo(later.edit_id)
    backend.undo(removal.edit_id)
    assert snapshot_tree(root) == original


@pytest.mark.parametrize("duplicate", [False, True], ids=["unique", "indexed"])
def test_undo_checks_the_restored_section_after_siblings_shift(
    tmp_path: Path, *, duplicate: bool
) -> None:
    guide, peer = tmp_path / "guide.md", tmp_path / "peer.md"
    prefix = b"# Alpha\n\n" if duplicate else b""
    body = b"# Middle\n\n# Alpha\n\n[Peer](peer.md)\n\n[Old](missing.md)\n\n# End\n"
    guide.write_bytes(prefix + body)
    peer.write_bytes(b"# Peer\n")
    backend = Backend.for_workspace(tmp_path)
    target = "guide.md/# Alpha" + ("[2]" if duplicate else "")
    edit = prepare(backend, Remove(target=VfsPath.parse(target)))
    backend.apply(edit.edit_id)
    inserted = b"# Alpha\n\nUnrelated.\n\n"
    guide.write_bytes(inserted + guide.read_bytes())
    peer.unlink()
    before = snapshot_tree(tmp_path)
    history = backend.list_records()
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED, reason=Reason.MODIFIED):
        backend.undo(edit.edit_id)
    assert snapshot_tree(tmp_path) == before
    assert backend.list_records() == history

    peer.write_bytes(b"# Peer\n")
    backend.undo(edit.edit_id)
    assert guide.read_bytes() == inserted + prefix + body


def test_restoring_a_section_skips_unrelated_fragment_targets(tmp_path: Path) -> None:
    guide = tmp_path / "guide.md"
    original = b"# Start\n\n# Topic\n\nText.\n\n# End\n"
    guide.write_bytes(original)
    (tmp_path / ".gitignore").write_bytes(b"large.md\n")
    backend = Backend.for_workspace(tmp_path)
    edit = prepare(backend, Remove(target=VfsPath.parse("guide.md/# Topic")))
    backend.apply(edit.edit_id)
    (tmp_path / "large.md").write_bytes(b"x" * (MAX_FILE_BYTES + 1))
    unrelated = b"\n[Unrelated](large.md#topic)\n"
    guide.write_bytes(guide.read_bytes() + unrelated)
    backend.undo(edit.edit_id)
    assert guide.read_bytes() == original + unrelated


def test_undo_restores_references_after_a_move_repairs_the_definition() -> None:
    guide = PurePosixPath("guide.md")
    notes = PurePosixPath("notes.md")
    source = (
        b"# Guide\n\n## Setup\n\n[Ref][id] and [Missing][bad]\n\n"
        b"[id]: notes.md#ref\n[bad]: lost.md\n"
    )
    base = Snapshot({guide: source, notes: b"# Ref\n"})
    removal, _ = plan(
        base, (Remove(target=VfsPath.parse("guide.md/# Guide/## Setup")),)
    )
    committed, applied = commit(base, removal)
    rename, _ = plan(applied, (move_file(notes, PurePosixPath("archive.md")),))
    _, moved = commit(applied, rename)

    restored = publish(moved, committed.prepare_undo(moved).inverse)
    assert restored.files[guide] == source.replace(b"notes.md", b"archive.md")


def test_undo_allows_an_already_broken_multiline_reference_to_stay_broken() -> None:
    guide = PurePosixPath("guide.md")
    source = b"# Guide\n\n## Setup\n\n[Ref][id]\n\n[id]:\n  lost.md\n"
    base = Snapshot({guide: source})
    removal, _ = plan(
        base, (Remove(target=VfsPath.parse("guide.md/# Guide/## Setup")),)
    )
    committed, applied = commit(base, removal)
    assert applied.files[guide] == b"# Guide\n\n[id]:\n  lost.md\n"
    live = Snapshot({guide: b"# Guide\n\n"})

    restored = publish(live, committed.prepare_undo(live).inverse)
    assert restored.files[guide] == b"# Guide\n\n## Setup\n\n[Ref][id]\n\n"


def test_s30_grouped_remove_allows_distinct_case_differing_sibling_headings() -> None:
    guide = PurePosixPath("guide.md")
    base = Snapshot(
        {guide: b"# Guide\n\n## Alpha\n\nA.\n\n## alpha\n\nB.\n\n## Keep\n\nK.\n"}
    )
    ops = (
        Remove(target=VfsPath.parse("guide.md/# Guide/## Alpha")),
        Remove(target=VfsPath.parse("guide.md/# Guide/## alpha")),
    )
    tx, _ = plan(base, ops)
    committed, live = commit(base, tx)
    assert live.files[guide] == b"# Guide\n\n## Keep\n\nK.\n"
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_undo_logical_foreign_replaced_created_dir_raises_modified() -> None:
    donor = PurePosixPath("guide.md")
    dest = PurePosixPath("tutorials/setup.md")
    orig_dir_id = FileIdentity(1, 77)
    foreign_dir_id = FileIdentity(1, 88)
    base = Snapshot({donor: b"# Guide\n\n## Setup\n\nSteps.\n"})
    committed, applied = _commit_extraction_with_dir(
        base, donor, dest, orig_dir_id, "guide.md/# Guide/## Setup"
    )
    # Replaced tutorials/ with a foreign directory triggers MODIFIED in verify_evidence.
    replaced = Snapshot(
        dict(applied.files) | {PurePosixPath("index.md"): b"[Dir](tutorials/)\n"},
        frozenset({PurePosixPath("tutorials")}),
        identities={PurePosixPath("tutorials"): foreign_dir_id},
    )
    with raises_conflict(Reason.MODIFIED):
        committed.prepare_undo(FileSystem(replaced))


def test_removing_empty_non_ignored_directory_succeeds() -> None:
    empty_base = Snapshot({}, frozenset({PurePosixPath("empty_dir")}))
    empty_tx, _ = plan(empty_base, (Remove(target=VfsPath.parse("empty_dir")),))
    _, empty_live = commit(empty_base, empty_tx)
    assert PurePosixPath("empty_dir") not in empty_live.directories


def test_undo_deleted_opaque_file_rejects_external_recreation() -> None:
    base = Snapshot({PurePosixPath("asset.bin"): b"\x00\x01\x02"})
    rm_tx, _ = plan(base, (Remove(target=VfsPath.parse("asset.bin")),))
    committed, live = commit(base, rm_tx)
    tampered = Snapshot(dict(live.files) | {PurePosixPath("asset.bin"): b"\xff\xfe"})
    with raises_conflict(Reason.OCCUPIED):
        committed.prepare_undo(tampered)


@pytest.mark.parametrize(
    ("occurrence", "remaining"),
    [(1, b"# Doc\n\n## Notes\n\nSecond.\n"), (2, b"# Doc\n\n## Notes\n\nFirst.\n")],
)
def test_remove_repeated_sibling_heading_undoes_cleanly(
    occurrence: int, remaining: bytes
) -> None:
    doc = PurePosixPath("doc.md")
    base = Snapshot({doc: b"# Doc\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n"})
    tx, _ = plan(
        base,
        (Remove(target=VfsPath.parse(f"doc.md/# Doc/## Notes[{occurrence}]")),),
    )
    committed, live = commit(base, tx)
    assert live.files[doc].rstrip(b"\n") == remaining.rstrip(b"\n")
    assert publish(live, committed.prepare_undo(live).inverse) == base


@pytest.mark.parametrize("fold_case", [True, False], ids=["nt", "posix"])
def test_include_ignored_glob_uses_host_casing_in_overlay(
    monkeypatch: pytest.MonkeyPatch, *, fold_case: bool
) -> None:
    monkeypatch.setattr(Workspace, "case_insensitive", fold_case)
    base = Snapshot(
        {
            PurePosixPath(".gitignore"): b"BUILD/\n",
            PurePosixPath("a.md"): b"# A\n",
            PurePosixPath("BUILD/doc.md"): b"# Build\n\n[A](../a.md)\n",
        }
    )
    if not fold_case:
        with raises_conflict(Reason.CONSTRAINT):
            plan(
                base,
                (Remove(target=VfsPath.parse("BUILD")),),
                include_ignored_glob="build/**",
            )
        return
    rm_tx, _ = plan(
        base,
        (Remove(target=VfsPath.parse("BUILD")),),
        include_ignored_glob="build/**",
    )
    _, removed_live = commit(base, rm_tx)
    assert PurePosixPath("BUILD/doc.md") not in removed_live.files

    mv_tx, _ = plan(
        base,
        (
            Move(
                source=VfsPath.parse("a.md"),
                destination=VfsDestination.parse("b.md"),
            ),
        ),
        include_ignored_glob="build/**",
    )
    _, moved_live = commit(base, mv_tx)
    assert (
        moved_live.files[PurePosixPath("BUILD/doc.md")] == b"# Build\n\n[A](../b.md)\n"
    )


@pytest.mark.parametrize(
    ("files", "operation", "expected_ref", "expected_other"),
    [
        (
            {
                PurePosixPath("doc.md"): b"# ![Alt][img]\n\n[img]: logo.png\n",
                PurePosixPath("ref.md"): b"[Go](doc.md#alt)\n",
                PurePosixPath("logo.png"): b"png",
            },
            Remove(target=VfsPath.parse("doc.md/@references")),
            b"[Go](doc.md#altimg)\n",
            None,
        ),
        (
            {
                PurePosixPath("doc.md"): b"# Setup\n\nFirst.\n\n# Setup\n\nSecond.\n",
                PurePosixPath("ref.md"): b"[Second](doc.md#setup-1)\n",
            },
            Remove(target=VfsPath.parse("doc.md/# Setup[1]")),
            b"[Second](doc.md#setup)\n",
            None,
        ),
        (
            {
                PurePosixPath("doc.md"): b"# Setup\n\nFirst.\n\n# Setup\n\nSecond.\n",
                PurePosixPath("ref.md"): b"[Second](doc.md#setup-1)\n",
            },
            Move(
                source=VfsPath.parse("doc.md/# Setup[1]"),
                destination=VfsDestination.parse("other.md"),
            ),
            b"[Second](doc.md#setup)\n",
            b"# Setup\n\nFirst.\n\n",
        ),
    ],
    ids=["remove-references", "remove-duplicate-heading", "move-duplicate-heading"],
)
def test_anchor_shift_records_change_repairs_and_undoes(
    files: dict[PurePosixPath, bytes],
    operation: Remove | Move,
    expected_ref: bytes,
    expected_other: bytes | None,
) -> None:
    ref = PurePosixPath("ref.md")
    base = Snapshot(files)
    tx, _ = plan(base, (operation,))
    assert tx.steps[0].effects.anchor_changes
    committed, applied = commit(base, tx)
    assert applied.files[ref] == expected_ref
    if expected_other is not None:
        assert applied.files[PurePosixPath("other.md")] == expected_other
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse).files == base.files
