"""repair_links=False opt-out, ignored-operand warnings, and physical move link policies."""

# --- C04: repair_links=False opt-out across structural, heading, and move edits ---
from pathlib import Path

import pytest

from mdrefit.domain.intents import (
    Insert,
    Move,
    Remove,
    Update,
    UpdateScope,
)
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.engine import plan
from mdrefit.errors import (
    ConflictError,
    Reason,
)
from mdrefit.storage.filesystem import (
    Snapshot,
    path_to_vfs,
)

from .support import commit, move_file, publish, snapshot_evidence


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


@pytest.mark.parametrize("repair_links", [False, True], ids=["no-repair", "repair"])
def test_c04_merge_definition_conflict_still_rejected_with_repair_links_false(
    repair_links: bool,
) -> None:
    base = Snapshot(
        {
            Path("notes/donor.md"): b"# Donor\n\n[X][ref]\n\n[ref]: a.png\n",
            Path("handbook.md"): b"# Handbook\n\n[Y][ref]\n\n[ref]: b.png\n",
        }
    )
    with pytest.raises(
        ConflictError, match="Conflicting merge reference definition"
    ) as err:
        plan(
            base,
            (move_file(Path("notes/donor.md"), Path("handbook.md")),),
            repair_links=repair_links,
        )
    assert err.value.reason == Reason.CONSTRAINT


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


def test_repair_links_warns_when_touching_ignored_operand_or_dir() -> None:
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


def test_physical_move_preserves_missing_local_target_and_refuses_late_links() -> None:
    source, destination, readme = Path("a.md"), Path("docs/a.md"), Path("README.md")
    base = Snapshot({source: b"[Missing](missing.md)\n", readme: b"[Guide](a.md)\n"})
    tx, tx_cand = plan(base, (move_file(source, destination),), repair_links=True)
    committed, live = commit(base, tx)
    assert live.files[destination] == b"[Missing](../missing.md)\n"
    assert live.files[readme] == b"[Guide](docs/a.md)\n"
    assert any(
        "Unresolved reference" in w and "missing.md" in w
        for w in tx_cand.effects.warnings
    )
    edited = Snapshot(
        dict(live.files) | {readme: live.files[readme] + b"[Late](docs/a.md)\n"}
    )
    with pytest.raises(ConflictError) as undo_err:
        committed.prepare_undo(edited)
    assert undo_err.value.reason == Reason.MODIFIED

    late_file = Snapshot(dict(live.files) | {Path("late.md"): b"[Late](docs/a.md)\n"})
    with pytest.raises(ConflictError) as late_err:
        committed.prepare_undo(late_file)
    assert late_err.value.reason == Reason.MODIFIED


def test_undo_created_receiver_warns_on_late_plain_file_link() -> None:
    donor, target, readme = Path("guide.md"), Path("setup.md"), Path("README.md")
    base = Snapshot({donor: b"## Setup\n\nInstructions.\n", readme: b"Index.\n"})
    tx, _ = plan(
        base,
        (
            Move(
                source=path_to_vfs(donor).child(VfsPathPart.heading("Setup", 2)),
                destination=VfsDestination(path_to_vfs(target)),
            ),
        ),
    )
    committed, live = commit(base, tx)
    edited = Snapshot(dict(live.files) | {readme: b"[Late](setup.md)\n"})
    inverse = committed.prepare_undo(edited).inverse
    assert any("Unresolved reference" in w for w in inverse.effects.warnings)
    assert publish(edited, inverse).files[readme] == b"[Late](setup.md)\n"


def test_undo_warns_on_prior_dangling_file_reference_to_created_receiver() -> None:
    donor, target, readme = Path("guide.md"), Path("setup.md"), Path("README.md")
    reference = b"[Prior](setup.md)\n"
    base = Snapshot({donor: b"## Setup\n\nInstructions.\n", readme: reference})
    move = Move(
        source=path_to_vfs(donor).child(VfsPathPart.heading("Setup", 2)),
        destination=VfsDestination(path_to_vfs(target)),
    )
    tx, _ = plan(base, (move,), repair_links=True)
    committed, live = commit(base, tx)
    assert live.files[readme] == reference
    inverse = committed.prepare_undo(live).inverse
    assert any("setup.md" in w for w in inverse.effects.warnings)
    assert publish(live, inverse).files == base.files


def test_undo_refuses_prior_fragment_reference_that_now_resolves() -> None:
    donor, target, readme = Path("guide.md"), Path("setup.md"), Path("README.md")
    reference = b"[Prior](setup.md#setup)\n"
    base = Snapshot({donor: b"## Setup\n\nInstructions.\n", readme: reference})
    move = Move(
        source=path_to_vfs(donor).child(VfsPathPart.heading("Setup", 2)),
        destination=VfsDestination(path_to_vfs(target)),
    )
    tx, _ = plan(base, (move,), repair_links=True)
    committed, live = commit(base, tx)
    assert live.files[readme] == reference
    with pytest.raises(ConflictError) as err:
        committed.prepare_undo(live)
    assert err.value.reason == Reason.MODIFIED


def test_physical_case_change_repairs_link_spelling() -> None:
    old, new, index = Path("Readme.md"), Path("readme.md"), Path("index.md")
    base = Snapshot(
        {old: b"# Docs\n", index: b"[Docs](Readme.md#docs)\n[Other](readme.md)\n"}
    )
    tx, _ = plan(base, (move_file(old, new),), repair_links=True)
    committed, live = commit(base, tx)
    assert live.files[index] == b"[Docs](readme.md#docs)\n[Other](readme.md)\n"
    # Strict reviewed-only rule: case-only undo rejects rewriting unreviewed [Other](readme.md).
    with pytest.raises(ConflictError) as undo_err:
        committed.prepare_undo(live)
    assert undo_err.value.reason == Reason.MODIFIED


def test_physical_undo_refuses_previously_dangling_links() -> None:
    old, new, index = Path("a.md"), Path("docs/a.md"), Path("index.md")
    base = Snapshot({old: b"[Prior](docs/a.md)\n", index: b"[Prior](docs/a.md)\n"})
    tx, _ = plan(base, (move_file(old, new),), repair_links=True)
    committed, live = commit(base, tx)
    assert live.files[new] == b"[Prior](a.md)\n"
    assert live.files[index] == base.files[index]
    # Strict reviewed-only rule: undo refuses to rewrite previously dangling links it did not repair.
    with pytest.raises(ConflictError) as undo_err:
        committed.prepare_undo(live)
    assert undo_err.value.reason == Reason.MODIFIED


def test_physical_undo_rebases_to_canonical_spellings_and_refuses_late_link() -> None:
    old, new, index = Path("docs/a.md"), Path("moved/a.md"), Path("index.md")
    original = b"[One](./docs/a.md) [Two](docs/./a.md)\n"
    base = Snapshot({old: b"# Docs\n", index: original})
    tx, _ = plan(base, (move_file(old, new),), repair_links=True)
    committed, live = commit(base, tx)
    canonical = b"[One](docs/a.md) [Two](docs/a.md)\n"
    assert publish(live, committed.prepare_undo(live).inverse).files[index] == canonical
    edited = Snapshot(
        dict(live.files) | {index: live.files[index] + b"[Late](moved/a.md)\n"}
    )
    with pytest.raises(ConflictError) as undo_err:
        committed.prepare_undo(edited)
    assert undo_err.value.reason == Reason.MODIFIED
