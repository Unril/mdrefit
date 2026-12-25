"""Tests for T1 engine gaps: C04, S09/C03, C10, S21, S30, cleanup, and snapshots."""

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from mdrefit.domain.changes import (
    PhysicalAction,
    PhysicalChange,
    WrapperAction,
    WrapperChange,
)
from mdrefit.domain.intents import Insert, Move, Remove, Update, UpdateScope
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
from mdrefit.storage.filesystem import (
    DirectoryAction,
    DirectoryChange,
    FileBatch,
    FileSystem,
    FsEntry,
    PhysicalEvidence,
    Snapshot,
    path_to_vfs,
)
from mdrefit.storage.workspace import FileIdentity, FilePermissions, FileRevision

from .support import commit, move_file, publish, snapshot_evidence
from .test_lazy_reader import CountingReader

# --- C04: repair_links=False default across structural, heading, and move edits ---


def test_c04_section_move_repair_links_false_skips_rewrites_and_undoes_cleanly() -> (
    None
):
    source, dest, index = Path("docs/guide.md"), Path("manual.md"), Path("index.md")
    base = Snapshot(
        {
            source: b"# Guide\n\n## Setup\n\nSee [Asset](../img.png).\n",
            dest: b"# Manual\n\n",
            index: b"Read [Setup](docs/guide.md#setup).\n",
            Path("img.png"): b"png",
        }
    )
    move = Move(
        source=VfsPath.parse("docs/guide.md/# Guide/## Setup"),
        destination=VfsDestination(VfsPath.parse("manual.md/# Manual")),
    )
    tx, tx_cand = plan(base, (move,), repair_links=False)
    assert tx.repair_links is False
    assert any("Unresolved reference" in w for w in tx_cand.effects.warnings)
    validated = tx.revalidate(base)
    assert all(change.path != index for change in validated.candidate.batch.files)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    live = publish(base, validated.candidate)
    # Neither inbound link nor outgoing relative link was modified.
    assert live.files[index] == base.files[index]
    assert b"[Asset](../img.png)" in live.files[dest]
    committed.verify_applied(live)
    # Undo succeeds even though the moved link was un-rebased.
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_c04_heading_rename_repair_links_false_warns_and_allows_late_backlinks() -> (
    None
):
    guide, index = Path("guide.md"), Path("index.md")
    base = Snapshot(
        {
            guide: b"## Installation\n\nBody.\n",
            index: b"See [Install](guide.md#installation).\n",
        }
    )
    op = Update(
        target=VfsPath.parse("guide.md/## Installation"),
        scope=UpdateScope.HEADING,
        old="Installation",
        new="Setup",
    )
    tx, tx_cand = plan(base, (op,), repair_links=False)
    assert any("#installation" in w for w in tx_cand.effects.warnings)
    # A newly added link to the old anchor does not block apply when repair_links=False.
    with_late = Snapshot(
        dict(base.files) | {Path("other.md"): b"[Late](guide.md#installation)\n"}
    )
    validated = tx.revalidate(with_late)
    assert [f.path for f in validated.candidate.batch.files] == [guide]
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    live = publish(with_late, validated.candidate)
    assert live.files[guide] == b"## Setup\n\nBody.\n"
    assert live.files[index] == base.files[index]
    # Undo also succeeds without refusing on late links.
    assert publish(live, committed.prepare_undo(live).inverse) == with_late


def test_c04_extraction_repair_links_false_warns_without_blocking_undo() -> None:
    donor, target, readme = Path("guide.md"), Path("setup.md"), Path("README.md")
    base = Snapshot(
        {donor: b"## Setup\n\nInstructions.\n", readme: b"[Prior](setup.md)\n"}
    )
    move = Move(
        source=VfsPath.parse("guide.md/## Setup"),
        destination=VfsDestination(path_to_vfs(target)),
    )
    tx, _ = plan(base, (move,), repair_links=False)
    committed, live = commit(base, tx)
    # Prior dangling placeholder allows undo.
    assert publish(live, committed.prepare_undo(live).inverse) == base
    # New link added after apply also allows undo with a dangling-link warning.
    added = Snapshot(dict(live.files) | {Path("new.md"): b"[New](setup.md)\n"})
    inverse = committed.prepare_undo(added).inverse
    assert any("Unresolved reference" in w for w in inverse.effects.warnings)
    assert publish(added, inverse) == Snapshot(
        dict(base.files) | {Path("new.md"): b"[New](setup.md)\n"}
    )


def test_c04_copy_cancellation_and_explicit_file_link_work_with_repair_links_false() -> (
    None
):
    donor, receiver = Path("docs/a.md"), Path("b.md")
    section = b"## FAQ\n\nSee [Guide](guide.md).\n"
    base = Snapshot(
        {
            donor: section,
            receiver: section,
            Path("docs/guide.md"): b"# Guide\n",
        }
    )
    copy = Insert(
        content=VfsPath.parse("docs/a.md/## FAQ"),
        destination=VfsDestination(path_to_vfs(receiver)),
    )
    _tx, tx_cand = plan(base, (copy,), repair_links=False)
    assert len(tx_cand.batch.files) == 1
    assert b"## FAQ" in (tx_cand.batch.files[0].after or b"")
    fl_base = Snapshot({Path("index.md"): b"[Old](old.md)\n"})
    fl_op = Update(
        target=VfsPath.parse("index.md"),
        scope=UpdateScope.FILE_LINK,
        old="old.md",
        new="new.md",
    )
    _fl_tx, fl_tx_cand = plan(fl_base, (fl_op,), repair_links=False)
    assert publish(fl_base, fl_tx_cand).files[Path("index.md")] == b"[Old](new.md)\n"


def test_c04_silent_target_switch_refused_with_repair_links_false() -> None:
    path = Path("guide.md")
    base = Snapshot(
        {
            path: b"[Notes](#notes)\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n",
        }
    )
    with pytest.raises(ConflictError) as err:
        plan(
            base,
            (Remove(target=VfsPath.parse("guide.md/## Notes[1]")),),
            repair_links=False,
        )
    assert err.value.reason == Reason.AMBIGUOUS


def test_c04_merge_definition_conflict_still_rejected_with_repair_links_false() -> None:
    base = Snapshot(
        {
            Path("notes/donor.md"): b"# Donor\n\n[X][ref]\n\n[ref]: a.png\n",
            Path("handbook.md"): b"# Handbook\n\n[Y][ref]\n\n[ref]: b.png\n",
        }
    )
    with pytest.raises(
        ConflictError, match="Conflicting merge reference definition"
    ) as err:
        plan(base, (move_file(Path("notes/donor.md"), Path("handbook.md")),))
    assert err.value.reason == Reason.CONSTRAINT


# --- S09 / C03: Grouped physical relocations ---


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
    assert restored.files[readme] == base.files[readme]
    assert restored.files[logo] == base.files[logo]
    assert (
        restored.files[setup]
        == b"# Setup\n\nSee [Usage](usage.md) and ![Logo](../docs/assets/logo.png).\n"
    )
    assert (
        restored.files[usage]
        == b"# Usage\n\nSee [Setup](setup.md) and ![Logo](../docs/assets/logo.png).\n"
    )


def test_s09_grouped_physical_relocations_default_metadata_only() -> None:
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


# --- C10: Homogeneous multi-document Update groups ---


@pytest.mark.parametrize("scope", [UpdateScope.PROSE, UpdateScope.ALL])
def test_c10_multi_document_update_lifecycle_counts_and_scoped_undo(
    scope: UpdateScope,
) -> None:
    a, b = Path("docs/a.md"), Path("docs/b.md")
    base = Snapshot(
        {
            a: b"# OldTool\n\nUse OldTool and `OldTool`.\n",
            b: b"# Guide\n\nRun OldTool today.\n",
        }
    )
    ops = (
        Update(target=path_to_vfs(a), scope=scope, old="OldTool", new="mdrefit"),
        Update(target=path_to_vfs(b), scope=scope, old="OldTool", new="mdrefit"),
    )
    tx, tx_cand = plan(base, ops)
    expected_count = 2 if scope == UpdateScope.PROSE else 4
    assert tx_cand.effects.replacements == expected_count
    committed, live = commit(base, tx)
    if scope == UpdateScope.PROSE:
        assert live.files[a] == b"# OldTool\n\nUse mdrefit and `OldTool`.\n"
    else:
        assert live.files[a] == b"# mdrefit\n\nUse mdrefit and `mdrefit`.\n"
    assert live.files[b] == b"# Guide\n\nRun mdrefit today.\n"
    committed.verify_applied(live)

    # Scoped undo refuses to rewrite newly authored prose in docs/b.md.
    drifted = Snapshot(
        dict(live.files) | {b: b"# Guide\n\nOur mdrefit-powered workflow.\n"}
    )
    for check in (committed.verify_applied, committed.prepare_undo):
        with pytest.raises(ConflictError) as err:
            check(drifted)
        assert err.value.reason == Reason.MODIFIED

    # A new unowned destination collision also blocks drifted undo.
    colliding = Snapshot(
        dict(drifted.files) | {b: b"# Guide\n\nOur mdrefit-powered mdrefit workflow.\n"}
    )
    with pytest.raises(ConflictError) as err:
        committed.prepare_undo(colliding)
    assert err.value.reason == Reason.MODIFIED


@pytest.mark.parametrize(
    ("target_a", "target_b", "scope"),
    [
        ("a.md", "a.md", UpdateScope.PROSE),
        ("a.md", "b.md", UpdateScope.BODY),
        ("a.md/# A", "b.md", UpdateScope.PROSE),
    ],
    ids=["duplicate-doc", "disallowed-body-scope", "section-target"],
)
def test_c10_multi_document_update_rejects_duplicates_bad_targets_and_scopes(
    target_a: str, target_b: str, scope: UpdateScope
) -> None:
    base = Snapshot(
        {
            Path("a.md"): b"# A\n\nOld.\n",
            Path("b.md"): b"# B\n\nOld.\n",
        }
    )
    with pytest.raises(ConflictError) as err:
        plan(
            base,
            (
                Update(
                    target=VfsPath.parse(target_a), scope=scope, old="Old", new="New"
                ),
                Update(
                    target=VfsPath.parse(target_b), scope=scope, old="Old", new="New"
                ),
            ),
        )
    assert err.value.reason == Reason.CONSTRAINT


# --- S21: Multi-section extraction into same absent file (# <stem> wrapper) ---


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


# --- S30: Uniform Remove across all VfsEntryKinds + grouped Remove ---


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
    assert tx_cand.batch.directories == (
        DirectoryChange(path=empty_sub, action=DirectoryAction.REMOVE),
        DirectoryChange(path=Path("docs/legacy"), action=DirectoryAction.REMOVE),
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
    assert inverse.batch.directories == (
        DirectoryChange(path=Path("docs/legacy"), action=DirectoryAction.CREATE),
        DirectoryChange(path=empty_sub, action=DirectoryAction.CREATE),
    )
    assert publish(live, inverse) == base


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


def test_s30_grouped_remove_restores_adjacent_siblings_and_rejects_overlaps() -> None:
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


# --- CreatedDirectories, FileBatch.is_empty(), F03 cleanup, TransactionSnapshot ---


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
    tx, _ = plan(
        base,
        (
            Move(
                source=VfsPath.parse("guide.md/# Guide/## Setup"),
                destination=VfsDestination(path_to_vfs(dest)),
            ),
        ),
    )
    cand = tx.revalidate(base)
    applied_snap = publish(base, cand.candidate)
    applied = Snapshot(
        applied_snap.files,
        frozenset({Path("tutorials")}),
        identities={Path("tutorials"): dir_id},
    )
    obs = FileSystem(applied)
    obs.read_physical_text(donor)
    obs.read_physical_text(dest)
    from mdrefit.storage.batch import finalize_batch_evidence

    committed = cand.commit(
        finalize_batch_evidence(
            cand.candidate.batch,
            obs.guards(),
            created={Path("tutorials"): dir_id},
            cleanup_warnings=(),
        ),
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
    assert path_to_vfs(path) in tx.fingerprint.ambiguous_base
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
    from mdrefit.storage.batch import finalize_batch_evidence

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
    assert committed.evidence.cleanup_warnings == ("note",)
    with pytest.raises(FrozenInstanceError):
        setattr(committed, attr, True)

    committed.verify_applied(applied)
    undo_token = committed.prepare_undo(applied)
    reverted = publish(applied, undo_token.inverse)
    assert reverted.files == base.files


def test_c04_undo_of_unrebased_self_link_in_extracted_section_succeeds() -> None:
    guide = Path("guide.md")
    extracted = Path("tutorials/guide.md")
    base = Snapshot({guide: b"# Guide\n\n## Setup\n\nSee [Guide](guide.md).\n"})
    move = Move(
        source=VfsPath.parse("guide.md/# Guide/## Setup"),
        destination=VfsDestination(path_to_vfs(extracted)),
    )
    tx, _ = plan(base, (move,), repair_links=False)
    committed, live = commit(base, tx)
    assert b"[Guide](guide.md)" in live.files[extracted]
    # Clean undo succeeds without falsely triggering F03 on the moved un-rebased link.
    assert publish(live, committed.prepare_undo(live).inverse) == base
    # External link to the created receiver warns on undo rather than blocking it.
    with_ext = Snapshot(
        dict(live.files) | {Path("index.md"): b"[T](tutorials/guide.md)\n"}
    )
    ext_inv = committed.prepare_undo(with_ext).inverse
    assert any("Unresolved reference" in w for w in ext_inv.effects.warnings)


def test_s30_grouped_remove_rejects_indexed_and_unindexed_same_or_nested_section() -> (
    None
):
    base = Snapshot(
        {Path("guide.md"): b"# Guide\n\n## Notes\n\nBody.\n\n### Child\n\nSub.\n"}
    )
    for pair in (
        (
            Remove(target=VfsPath.parse("guide.md/# Guide/## Notes")),
            Remove(target=VfsPath.parse("guide.md/# Guide/## Notes[1]")),
        ),
        (
            Remove(target=VfsPath.parse("guide.md/# Guide/## Notes")),
            Remove(target=VfsPath.parse("guide.md/# Guide/## Notes[1]/### Child")),
        ),
        (
            Remove(target=VfsPath.parse("guide.md/# Guide/## Notes[1]/### Child")),
            Remove(target=VfsPath.parse("guide.md/# Guide/## Notes")),
        ),
    ):
        with pytest.raises(ConflictError) as err:
            plan(base, pair)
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


def test_s09_ancestor_descendant_case_alias_detected_on_case_insensitive_posix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import mdrefit.storage.overlay as overlay_mod
    from mdrefit.domain.vfs import VfsDraft

    dir_id = FileIdentity(1, 10)
    distinct_dir_id = FileIdentity(1, 99)
    file_id = FileIdentity(1, 20)

    class _PosixVolumeReader(FileSystem):
        def __init__(self, *, same_dir: bool) -> None:
            super().__init__(Snapshot({}))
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
        VfsDraft(_PosixVolumeReader(same_dir=True)).validate_relocations(moves)
    assert err.value.reason == Reason.CONSTRAINT
    # Case-sensitive POSIX volume (distinct dir inodes): allowed.
    VfsDraft(_PosixVolumeReader(same_dir=False)).validate_relocations(moves)


def test_c04_cancelled_copy_with_repair_links_false_emits_no_split_def_warning() -> (
    None
):
    base = Snapshot(
        {
            Path(
                "docs/a.md"
            ): b"[r]: guide.md\n\n## FAQ\n\nSee [ref][r] and [G](guide.md).\n",
            Path("b.md"): b"## FAQ\n\nSee [ref][r] and [G](guide.md).\n",
            Path("docs/guide.md"): b"# Guide\n",
        }
    )
    copy = Insert(
        content=VfsPath.parse("docs/a.md/## FAQ"),
        destination=VfsDestination(VfsPath.parse("b.md")),
    )
    _tx, tx_cand = plan(base, (copy,), repair_links=False)
    assert len(tx_cand.batch.files) == 1
    assert not any("reference definition" in w for w in tx_cand.effects.warnings)


def test_undo_logical_foreign_replaced_created_dir_does_not_falsely_trigger_f03() -> (
    None
):
    donor = Path("guide.md")
    dest = Path("tutorials/setup.md")
    orig_dir_id = FileIdentity(1, 77)
    foreign_dir_id = FileIdentity(1, 88)
    base = Snapshot({donor: b"# Guide\n\n## Setup\n\nSteps.\n"})
    tx, _ = plan(
        base,
        (
            Move(
                source=VfsPath.parse("guide.md/# Guide/## Setup"),
                destination=VfsDestination(path_to_vfs(dest)),
            ),
        ),
    )
    cand = tx.revalidate(base)
    applied_files = publish(base, cand.candidate).files
    applied = Snapshot(
        applied_files,
        frozenset({Path("tutorials")}),
        identities={Path("tutorials"): orig_dir_id},
    )
    obs = FileSystem(applied)
    obs.read_physical_text(donor)
    obs.read_physical_text(dest)
    from mdrefit.storage.batch import finalize_batch_evidence

    committed = cand.commit(
        finalize_batch_evidence(
            cand.candidate.batch,
            obs.guards(),
            created={Path("tutorials"): orig_dir_id},
            cleanup_warnings=(),
        ),
    )
    # Replaced tutorials/ with a foreign directory triggers MODIFIED in verify_evidence.
    replaced = Snapshot(
        dict(applied_files) | {Path("index.md"): b"[Dir](tutorials/)\n"},
        frozenset({Path("tutorials")}),
        identities={Path("tutorials"): foreign_dir_id},
    )
    with pytest.raises(ConflictError) as err:
        committed.prepare_undo(FileSystem(replaced))
    assert err.value.reason is Reason.MODIFIED


def test_phase9_regressions_update_all_multi_missing_ignored_warn_and_crlf_undo(
    tmp_path: Path,
) -> None:
    """Cover QR-F05, TR-F03, QR-F09, and TR-F15."""
    # QR-F05: Update(scope=ALL, old=None) replaces full document markdown (preserving heading keys) and undoes cleanly.
    doc = Path("guide.md")
    base = Snapshot({doc: b"# Old\n\nBody.\n"})
    tx_all, _ = plan(
        base,
        (
            Update(
                target=VfsPath.parse("guide.md"),
                scope=UpdateScope.ALL,
                old=None,
                new="# Old\n\nReplaced.\n",
            ),
        ),
    )
    committed_all, live_all = commit(base, tx_all)
    assert live_all.files[doc] == b"# Old\n\nReplaced.\n"
    assert publish(live_all, committed_all.prepare_undo(live_all).inverse) == base

    # TR-F03: multi-target literal Update fails with Reason.MISSING if any target file is absent.
    multi_base = Snapshot({Path("a.md"): b"# A\n\nhello\n"})
    with pytest.raises(ConflictError) as miss_err:
        plan(
            multi_base,
            (
                Update(
                    target=VfsPath.parse("a.md"),
                    scope=UpdateScope.PROSE,
                    old="hello",
                    new="world",
                ),
                Update(
                    target=VfsPath.parse("missing.md"),
                    scope=UpdateScope.PROSE,
                    old="hello",
                    new="world",
                ),
            ),
        )
    assert miss_err.value.reason is Reason.MISSING

    # QR-F09: repair_links=True warns when touching ignored operand or dir with ignored .md.
    ign_base = Snapshot(
        {
            Path(".gitignore"): b"secret.md\nsub/ignored.md\n",
            Path("secret.md"): b"# Secret\n\nold\n",
            Path("sub/ignored.md"): b"# Ign\n",
            Path("sub/pub.md"): b"# Pub\n",
        }
    )
    _, ign_cand = plan(
        ign_base,
        (
            Update(
                target=VfsPath.parse("secret.md"),
                scope=UpdateScope.PROSE,
                old="old",
                new="new",
            ),
        ),
        repair_links=True,
    )
    assert any(".gitignore-excluded" in w for w in ign_cand.effects.warnings)
    _, dir_cand = plan(
        ign_base,
        (
            Move(
                source=VfsPath.parse("sub"),
                destination=VfsDestination(VfsPath.parse("moved")),
            ),
        ),
        repair_links=True,
    )
    assert any(".gitignore-excluded" in w for w in dir_cand.effects.warnings)

    # TR-F15: undo on surviving CRLF file externally converted to LF preserves LF.
    from mdrefit.backend import Backend

    crlf_file = tmp_path / "note.md"
    crlf_file.write_bytes(b"# Title\r\nhello world\r\n")
    backend = Backend.for_workspace(tmp_path)
    preview = backend.prepare(
        Update(
            target=VfsPath.parse("note.md"),
            scope=UpdateScope.PROSE,
            old="hello",
            new="hi",
        )
    )
    backend.apply(preview.edit_id)
    assert crlf_file.read_bytes() == b"# Title\r\nhi world\r\n"
    crlf_file.write_bytes(b"# Title\nhi world\n")
    backend.undo(preview.edit_id)
    assert crlf_file.read_bytes() == b"# Title\nhello world\n"

    # QR-F01 recheck: removing an empty non-ignored directory succeeds cleanly.
    empty_base = Snapshot({}, frozenset({Path("empty_dir")}))
    empty_tx, _ = plan(empty_base, (Remove(target=VfsPath.parse("empty_dir")),))
    _, empty_live = commit(empty_base, empty_tx)
    assert Path("empty_dir") not in empty_live.directories


def test_vfs_move_guards_metadata_owner_suggestions_and_undo_drift() -> None:
    """Cover dir-into-self, occupied dest, metadata owner constraint, heading suggestions, and opaque undo drift."""
    base = Snapshot(
        {
            Path("docs/a/file.md"): b"# A\n",
            Path("docs/taken.md"): b"# Taken\n",
            Path("doc.md"): (
                b"---\ntitle: Hi\n---\n\n"
                b"# Guide\n\n## Installation\n\nSteps.\n\n## Notes\n\nA.\n\n## Notes\n\nB.\n\n## Changelog\n\nC.\n"
            ),
            Path("asset.bin"): b"\x00\x01\x02",
        }
    )

    # Moving a directory into itself is rejected.
    with pytest.raises(ConflictError) as self_err:
        plan(base, (move_file(Path("docs/a"), Path("docs/a/sub")),))
    assert self_err.value.reason is Reason.CONSTRAINT

    # Inserting metadata into a document that already has frontmatter raises OCCUPIED.
    with pytest.raises(ConflictError) as fm_err:
        plan(
            base,
            (
                Insert(
                    content="## Child\n",
                    destination=VfsDestination(
                        VfsPath.parse("doc.md/@frontmatter.yaml")
                    ),
                ),
            ),
        )
    assert fm_err.value.reason is Reason.OCCUPIED

    # Missing heading suggestions include "## Installation" ahead of "## Changelog".
    with pytest.raises(ConflictError) as typo_err:
        plan(
            base,
            (
                Update(
                    target=VfsPath.parse("doc.md/# Guide/## Instalation"),
                    scope=UpdateScope.BODY,
                    old="Steps.",
                    new="Done.",
                ),
            ),
        )
    assert typo_err.value.reason is Reason.MISSING
    assert "doc.md/# Guide/## Installation" in str(typo_err.value)
    assert str(typo_err.value).index("## Installation") < str(typo_err.value).index(
        "## Changelog"
    )

    # Heading suggestions preserve duplicate sibling heading addresses ([1] and [2]).
    with pytest.raises(ConflictError) as dup_err:
        plan(
            base,
            (
                Update(
                    target=VfsPath.parse("doc.md/# Guide/## Note"),
                    scope=UpdateScope.BODY,
                    old="A.",
                    new="Z.",
                ),
            ),
        )
    assert "doc.md/# Guide/## Notes[1]" in str(dup_err.value)
    assert "doc.md/# Guide/## Notes[2]" in str(dup_err.value)

    # Undoing a deleted opaque file after external recreation with different bytes fails.
    rm_tx, _ = plan(base, (Remove(target=VfsPath.parse("asset.bin")),))
    committed, live = commit(base, rm_tx)
    tampered = Snapshot(dict(live.files) | {Path("asset.bin"): b"\xff\xfe"})
    with pytest.raises(ConflictError) as replay_err:
        committed.prepare_undo(tampered)
    assert replay_err.value.reason is Reason.OCCUPIED

    # Undoing a section move when the original gap neighbor disappeared fails with MODIFIED.
    gap_base = Snapshot(
        {
            Path(
                "src.md"
            ): b"# Src\n\n## One\n\n1.\n\n## Two\n\n2.\n\n## Three\n\n3.\n",
            Path("dst.md"): b"# Dst\n",
        }
    )
    mv_tx, _ = plan(
        gap_base,
        (
            Move(
                source=VfsPath.parse("src.md/# Src/## Two"),
                destination=VfsDestination(VfsPath.parse("dst.md/# Dst")),
            ),
        ),
    )
    mv_committed, mv_live = commit(gap_base, mv_tx)
    shifted = Snapshot(
        dict(mv_live.files)
        | {Path("src.md"): b"# Src\n\n## One\n\n1.\n\n## Renamed\n\n3.\n"}
    )
    with pytest.raises(ConflictError) as gap_err:
        mv_committed.prepare_undo(shifted)
    assert gap_err.value.reason is Reason.MISSING
