"""Uniform and grouped Remove, directory cleanup, and transaction state-transition tests."""

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from mdrefit.domain.changes import (
    PhysicalAction,
    PhysicalChange,
)
from mdrefit.domain.intents import Move, Remove, Update, UpdateScope
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.engine import CommittedTransaction, PendingTransaction, plan
from mdrefit.errors import (
    MAX_FILE_BYTES,
    MAX_UNDO_PAYLOAD_BYTES,
    ConflictError,
    Reason,
    StorageError,
    StorageErrorCode,
)
from mdrefit.storage.batch import finalize_batch_evidence
from mdrefit.storage.filesystem import (
    DirectoryAction,
    DirectoryChange,
    FileBatch,
    FileSystem,
    Snapshot,
    path_to_vfs,
)
from mdrefit.storage.workspace import FileIdentity, FilePermissions, FileRevision

from .support import commit, publish


def _commit_extraction_with_dir(
    base: Snapshot,
    donor: Path,
    dest: Path,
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
        finalize_batch_evidence(
            cand.candidate.batch,
            obs.guards(),
            created={dest.parent: dir_id},
            cleanup_warnings=(),
        ),
    )
    return committed, applied


def test_s30_remove_document_and_opaque_file_warn_and_restore_verbatim() -> None:
    doc = Path("docs/obsolete.md")
    asset = Path("docs/logo.png")
    index = Path("index.md")
    doc_raw = b"\xef\xbb\xbf# Obsolete\r\n\r\nOld.\r\n"
    asset_raw = b"\x89PNG\xff\x00\x01"
    base = Snapshot(
        {
            doc: doc_raw,
            asset: asset_raw,
            index: b"[Old](docs/obsolete.md) and ![Logo](docs/logo.png)\n",
        }
    )
    # Remove Markdown document.
    doc_tx, doc_tx_cand = plan(base, (Remove(target=path_to_vfs(doc)),))
    assert any("obsolete.md" in w for w in doc_tx_cand.effects.warnings)
    doc_committed, after_doc = commit(base, doc_tx)
    assert doc not in after_doc.files
    doc_committed.verify_applied(after_doc)
    assert publish(after_doc, doc_committed.prepare_undo(after_doc).inverse) == base
    # Recreated file blocks retry and undo.
    recreated = Snapshot(dict(after_doc.files) | {doc: b"# New\n"})
    for check in (doc_committed.verify_applied, doc_committed.prepare_undo):
        with pytest.raises(ConflictError) as err:
            check(recreated)
        assert err.value.reason == Reason.OCCUPIED

    # Remove opaque binary file.
    bin_tx, bin_tx_cand = plan(base, (Remove(target=path_to_vfs(asset)),))
    assert any("logo.png" in w for w in bin_tx_cand.effects.warnings)
    bin_committed, after_bin = commit(base, bin_tx)
    assert asset not in after_bin.files
    bin_committed.verify_applied(after_bin)
    assert publish(after_bin, bin_committed.prepare_undo(after_bin).inverse) == base


def test_s30_remove_directory_captures_inventory_empty_dirs_and_restores() -> None:
    legacy_md = Path("docs/legacy/old.md")
    legacy_bin = Path("docs/legacy/icon.bin")
    legacy_ignored = Path("docs/legacy/secret.tmp")
    empty_sub = Path("docs/legacy/empty_sub")
    index = Path("index.md")
    base = Snapshot(
        {
            legacy_md: b"# Old\n\nBody.\n",
            legacy_bin: b"\xff\xfe",
            legacy_ignored: b"ignored",
            Path(".gitignore"): b"*.tmp\n",
            index: b"See [Old](docs/legacy/old.md).\n",
        },
        frozenset({Path("docs/legacy"), empty_sub}),
    )
    with pytest.raises(ConflictError) as ignored_err:
        plan(base, (Remove(target=VfsPath.parse("docs/legacy")),))
    assert ignored_err.value.reason == Reason.CONSTRAINT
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
        dict(base.files) | {Path("docs/legacy/extra.md"): b"# New\n"},
        base.directories,
    )
    with pytest.raises(ConflictError) as drift_err:
        tx.revalidate(drifted)
    assert drift_err.value.reason == Reason.MODIFIED

    committed, live = commit(base, tx)
    assert legacy_md not in live.files
    assert legacy_bin not in live.files
    assert legacy_ignored not in live.files
    assert Path("docs/legacy") not in live.directories
    assert empty_sub not in live.directories
    committed.verify_applied(live)

    inverse = committed.prepare_undo(live).inverse
    restored = publish(live, inverse)
    assert restored == base
    assert Path("docs/legacy") in restored.directories
    assert empty_sub in restored.directories


def test_s30_remove_enforces_size_cap_and_rejects_workspace_root() -> None:
    oversized = Snapshot({Path("huge.bin"): b"x" * (MAX_FILE_BYTES + 1)})
    with pytest.raises(StorageError) as single_err:
        plan(oversized, (Remove(target=VfsPath.parse("huge.bin")),))
    assert single_err.value.code is StorageErrorCode.FILE_TOO_LARGE

    chunk = MAX_FILE_BYTES
    cumulative = Snapshot(
        {
            Path(f"dir/part{i}.bin"): b"x" * chunk
            for i in range(MAX_UNDO_PAYLOAD_BYTES // chunk + 1)
        }
    )
    with pytest.raises(StorageError) as dir_err:
        plan(cumulative, (Remove(target=VfsPath.parse("dir")),))
    assert dir_err.value.code is StorageErrorCode.FILE_TOO_LARGE

    with pytest.raises(ConflictError) as root_err:
        plan(Snapshot({Path("a.md"): b"# A\n"}), (Remove(target=VfsPath()),))
    assert root_err.value.reason == Reason.CONSTRAINT


def test_s30_grouped_remove_restores_adjacent_siblings() -> None:
    guide = Path("guide.md")
    other = Path("other.md")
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
    with pytest.raises(ConflictError) as gap_err:
        committed.prepare_undo(occupied)
    assert gap_err.value.reason == Reason.OCCUPIED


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
def test_s30_grouped_remove_rejects_overlaps(first: str, second: str) -> None:
    overlap_base = Snapshot({Path("docs/a.md"): b"# Guide\n\n## Sub\n"})
    with pytest.raises(ConflictError) as err:
        plan(
            overlap_base,
            (
                Remove(target=VfsPath.parse(first)),
                Remove(target=VfsPath.parse(second)),
            ),
        )
    assert err.value.reason == Reason.CONSTRAINT


def test_file_batch_is_empty_accounts_for_cleanup_and_directories() -> None:
    assert FileBatch(()).is_empty()
    assert not FileBatch((), cleanup={Path("docs"): FileIdentity(1, 2)}).is_empty()
    assert not FileBatch(
        (),
        directories=(
            DirectoryChange(path=Path("docs"), action=DirectoryAction.CREATE),
        ),
    ).is_empty()


def test_created_directories_projected_on_logical_undo_with_f03() -> None:
    donor = Path("guide.md")
    dest = Path("tutorials/setup.md")
    dir_id = FileIdentity(1, 77)
    base = Snapshot({donor: b"# Guide\n\n## Setup\n\nSteps.\n"})
    committed, applied = _commit_extraction_with_dir(
        base, donor, dest, dir_id, "guide.md/# Guide/## Setup"
    )
    inv = committed.prepare_undo(FileSystem(applied)).inverse
    assert inv.batch.cleanup == {Path("tutorials"): dir_id}
    # Populated created dir is NOT scheduled for cleanup.
    populated = Snapshot(
        dict(applied.files) | {Path("tutorials/other.md"): b"# Keep\n"},
        applied.directories,
        identities=applied.identities,
    )
    assert committed.prepare_undo(FileSystem(populated)).inverse.batch.cleanup == {}
    # Adding a link to tutorials/ warns on undo rather than blocking it.
    linked = Snapshot(
        dict(applied.files) | {Path("index.md"): b"[Dir](tutorials/)\n"},
        applied.directories,
        identities=applied.identities,
    )
    linked_inv = committed.prepare_undo(FileSystem(linked)).inverse
    assert any("Unresolved reference" in w for w in linked_inv.effects.warnings)


def test_immutable_transaction_type_states_preserve_pending_and_commit_cleanly() -> (
    None
):
    path = Path("guide.md")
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
    attr = "repair_links"
    with pytest.raises(FrozenInstanceError):
        setattr(tx, attr, True)

    # Failed revalidation leaves PendingTransaction untouched.
    drifted = Snapshot({path: b"## Notes\n\nChanged.\n\n## Notes\n\nSecond.\n"})
    with pytest.raises(ConflictError) as amb_err:
        tx.revalidate(drifted)
    assert amb_err.value.reason == Reason.AMBIGUOUS

    validated = tx.revalidate(base)
    applied = publish(base, validated.candidate)

    evidence = finalize_batch_evidence(
        validated.candidate.batch,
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
        setattr(committed, attr, True)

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
def test_s30_grouped_remove_rejects_indexed_and_unindexed_same_or_nested_section(
    first: str, second: str
) -> None:
    base = Snapshot(
        {Path("guide.md"): b"# Guide\n\n## Notes\n\nBody.\n\n### Child\n\nSub.\n"}
    )
    with pytest.raises(ConflictError) as err:
        plan(
            base,
            (Remove(target=VfsPath.parse(first)), Remove(target=VfsPath.parse(second))),
        )
    assert err.value.reason == Reason.CONSTRAINT


def test_s30_grouped_remove_allows_distinct_case_differing_sibling_headings() -> None:
    guide = Path("guide.md")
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


def test_undo_logical_foreign_replaced_created_dir_does_not_falsely_trigger_f03() -> (
    None
):
    donor = Path("guide.md")
    dest = Path("tutorials/setup.md")
    orig_dir_id = FileIdentity(1, 77)
    foreign_dir_id = FileIdentity(1, 88)
    base = Snapshot({donor: b"# Guide\n\n## Setup\n\nSteps.\n"})
    committed, applied = _commit_extraction_with_dir(
        base, donor, dest, orig_dir_id, "guide.md/# Guide/## Setup"
    )
    # Replaced tutorials/ with a foreign directory triggers MODIFIED in verify_evidence.
    replaced = Snapshot(
        dict(applied.files) | {Path("index.md"): b"[Dir](tutorials/)\n"},
        frozenset({Path("tutorials")}),
        identities={Path("tutorials"): foreign_dir_id},
    )
    with pytest.raises(ConflictError) as err:
        committed.prepare_undo(FileSystem(replaced))
    assert err.value.reason is Reason.MODIFIED


def test_removing_empty_non_ignored_directory_succeeds() -> None:
    empty_base = Snapshot({}, frozenset({Path("empty_dir")}))
    empty_tx, _ = plan(empty_base, (Remove(target=VfsPath.parse("empty_dir")),))
    _, empty_live = commit(empty_base, empty_tx)
    assert Path("empty_dir") not in empty_live.directories


def test_undo_deleted_opaque_file_rejects_external_recreation() -> None:
    base = Snapshot({Path("asset.bin"): b"\x00\x01\x02"})
    rm_tx, _ = plan(base, (Remove(target=VfsPath.parse("asset.bin")),))
    committed, live = commit(base, rm_tx)
    tampered = Snapshot(dict(live.files) | {Path("asset.bin"): b"\xff\xfe"})
    with pytest.raises(ConflictError) as replay_err:
        committed.prepare_undo(tampered)
    assert replay_err.value.reason is Reason.OCCUPIED


@pytest.mark.parametrize("occurrence", [1, 2])
def test_remove_repeated_sibling_heading_undoes_cleanly(occurrence: int) -> None:
    doc = Path("doc.md")
    base = Snapshot({doc: b"# Doc\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n"})
    tx, _ = plan(
        base,
        (Remove(target=VfsPath.parse(f"doc.md/# Doc/## Notes[{occurrence}]")),),
    )
    committed, live = commit(base, tx)
    assert publish(live, committed.prepare_undo(live).inverse) == base


@pytest.mark.skipif(
    Path("A") != Path("a"),
    reason="Case-insensitive include_ignored_glob check applies only on case-insensitive hosts",
)
def test_include_ignored_glob_matches_case_insensitively_in_overlay() -> None:
    base = Snapshot(
        {
            Path(".gitignore"): b"BUILD/\n",
            Path("a.md"): b"# A\n",
            Path("BUILD/doc.md"): b"# Build\n\n[A](../a.md)\n",
        }
    )
    rm_tx, _ = plan(
        base,
        (Remove(target=VfsPath.parse("BUILD")),),
        include_ignored_glob="build/**",
    )
    _, removed_live = commit(base, rm_tx)
    assert Path("BUILD/doc.md") not in removed_live.files

    mv_tx, _ = plan(
        base,
        (
            Move(
                source=VfsPath.parse("a.md"),
                destination=VfsDestination(VfsPath.parse("b.md")),
            ),
        ),
        include_ignored_glob="build/**",
    )
    _, moved_live = commit(base, mv_tx)
    assert moved_live.files[Path("BUILD/doc.md")] == b"# Build\n\n[A](../b.md)\n"
