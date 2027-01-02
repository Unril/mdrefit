"""repair_links=False opt-out, ignored-operand warnings, and physical move link policies."""

# Isolated reference repair policies and opt-out behaviors.
from pathlib import PurePosixPath

import pytest

from mdrefit.domain.intents import (
    Insert,
    Move,
    Remove,
    Update,
    UpdateScope,
)
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.errors import (
    Reason,
)
from mdrefit.storage.filesystem import Snapshot
from mdrefit.storage.workspace import path_to_vfs
from tests.assertions import raises_conflict

from .support import commit, commit_validated, move_file, plan, prepare_undo, publish


def test_undo_insert_preserves_existing_backlinks_and_refuses_new_occurrences() -> None:
    guide, notes = PurePosixPath("guide.md"), PurePosixPath("notes.md")
    backlink = b"[Ref](guide.md#ref)\n"
    base = Snapshot({guide: b"# Guide\n\n[Ref](#ref)\n", notes: backlink})
    insert = Insert(
        content="## Ref\n\nHello.\n",
        destination=VfsDestination.parse("guide.md/# Guide"),
    )
    tx, _ = plan(base, (insert,))
    committed, live = commit(base, tx)

    assert publish(live, prepare_undo(committed, live).inverse) == base
    for extra in (backlink, b"[New](guide.md#ref)\n"):
        changed = Snapshot(dict(live.files) | {notes: backlink + extra})
        with raises_conflict(Reason.MODIFIED):
            prepare_undo(committed, changed)


def test_undo_insert_matches_backlink_after_duplicate_heading_renumbering() -> None:
    guide = PurePosixPath("guide.md")
    backlink = b"[old](#ref-1)\n"
    base = Snapshot({guide: b"# Guide\n\n## Ref\n\n" + backlink})
    insert = Insert(
        content="## Ref\n\nNew.\n\n",
        destination=VfsDestination.parse("guide.md/# Guide", before="## Ref"),
    )
    tx, _ = plan(base, (insert,))
    committed, live = commit(base, tx)

    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_undo_move_restores_a_dangling_backlink_but_rejects_a_duplicate() -> None:
    guide, notes = PurePosixPath("guide.md"), PurePosixPath("notes.md")
    backlink = b"[Setup](guide.md#setup)\n"
    base = Snapshot(
        {guide: b"# Guide\n", notes: b"# Notes\n\n" + backlink + b"\n## Setup\n"}
    )
    move = Move(
        source=VfsPath.parse("notes.md/# Notes/## Setup"),
        destination=VfsDestination.parse("guide.md/# Guide"),
    )
    tx, _ = plan(base, (move,))
    committed, live = commit(base, tx)

    assert publish(live, prepare_undo(committed, live).inverse) == base
    changed = Snapshot(dict(live.files) | {notes: live.files[notes] + backlink})
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, changed)


def test_section_move_repair_links_false_skips_rewrites_and_undoes_cleanly() -> None:
    source, dest, index = (
        PurePosixPath("docs/guide.md"),
        PurePosixPath("manual.md"),
        PurePosixPath("index.md"),
    )
    base = Snapshot(
        {
            source: b"# Guide\n\n## Setup\n\nSee [Asset](../img.png).\n",
            dest: b"# Manual\n\n",
            index: b"Read [Setup](docs/guide.md#setup).\n",
            PurePosixPath("img.png"): b"png",
        }
    )
    move = Move(
        source=VfsPath.parse("docs/guide.md/# Guide/## Setup"),
        destination=VfsDestination.parse("manual.md/# Manual"),
    )
    tx, tx_cand = plan(base, (move,), repair_links=False)
    assert tx.steps[0].step.repair_links is False
    assert any("Unresolved reference" in w for w in tx_cand.effects.warnings)
    validated = tx.revalidate(base)
    assert all(change.path != index for change in validated.candidate.batch.files)
    committed, live = commit_validated(base, validated)
    # Neither inbound link nor outgoing relative link was modified.
    assert live.files[index] == base.files[index]
    assert b"[Asset](../img.png)" in live.files[dest]
    committed.verify_applied(live)
    # Undo succeeds even though the moved link was un-rebased.
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_heading_rename_repair_links_false_warns_and_allows_late_backlinks() -> None:
    guide, index = PurePosixPath("guide.md"), PurePosixPath("index.md")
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
        dict(base.files)
        | {PurePosixPath("other.md"): b"[Late](guide.md#installation)\n"}
    )
    validated = tx.revalidate(with_late)
    assert [f.path for f in validated.candidate.batch.files] == [guide]
    committed, live = commit_validated(with_late, validated)
    assert live.files[guide] == b"## Setup\n\nBody.\n"
    assert live.files[index] == base.files[index]
    # Undo also succeeds without refusing on late links.
    assert publish(live, prepare_undo(committed, live).inverse) == with_late


def test_extraction_repair_links_false_warns_without_blocking_undo() -> None:
    donor, target, readme = (
        PurePosixPath("guide.md"),
        PurePosixPath("setup.md"),
        PurePosixPath("README.md"),
    )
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
    assert publish(live, prepare_undo(committed, live).inverse) == base
    # New link added after apply also allows undo with a dangling-link warning.
    added = Snapshot(dict(live.files) | {PurePosixPath("new.md"): b"[New](setup.md)\n"})
    inverse = prepare_undo(committed, added).inverse
    assert any("Unresolved reference" in w for w in inverse.effects.warnings)
    assert publish(added, inverse) == Snapshot(
        dict(base.files) | {PurePosixPath("new.md"): b"[New](setup.md)\n"}
    )


def test_copy_keeps_both_sections_and_relative_links_without_repair() -> None:
    donor, receiver = PurePosixPath("docs/a.md"), PurePosixPath("b.md")
    section = b"## FAQ\n\nSee [Guide](guide.md).\n"
    base = Snapshot(
        {
            donor: section,
            receiver: section,
            PurePosixPath("docs/guide.md"): b"# Guide\n",
        }
    )
    copy = Insert(
        content=VfsPath.parse("docs/a.md/## FAQ"),
        destination=VfsDestination(path_to_vfs(receiver)),
    )
    _, candidate = plan(base, (copy,), repair_links=False)
    assert publish(base, candidate).files == dict(base.files) | {receiver: section * 2}


def test_explicit_file_link_update_works_without_automatic_repair() -> None:
    base = Snapshot({PurePosixPath("index.md"): b"[Old](old.md)\n"})
    op = Update(
        target=VfsPath.parse("index.md"),
        scope=UpdateScope.FILE_LINK,
        old="old.md",
        new="new.md",
    )
    _, candidate = plan(base, (op,), repair_links=False)
    assert (
        publish(base, candidate).files[PurePosixPath("index.md")] == b"[Old](new.md)\n"
    )


def test_silent_target_switch_refused_with_repair_links_false() -> None:
    path = PurePosixPath("guide.md")
    base = Snapshot(
        {
            path: b"[Notes](#notes)\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n",
        }
    )
    with raises_conflict(Reason.AMBIGUOUS):
        plan(
            base,
            (Remove(target=VfsPath.parse("guide.md/## Notes[1]")),),
            repair_links=False,
        )


@pytest.mark.parametrize("repair_links", [False, True], ids=["no-repair", "repair"])
def test_merge_definition_conflict_still_rejected_with_repair_links_false(
    repair_links: bool,
) -> None:
    base = Snapshot(
        {
            PurePosixPath("notes/donor.md"): b"# Donor\n\n[X][ref]\n\n[ref]: a.png\n",
            PurePosixPath("handbook.md"): b"# Handbook\n\n[Y][ref]\n\n[ref]: b.png\n",
        }
    )
    with raises_conflict(
        Reason.CONSTRAINT, match="Conflicting merge reference definition"
    ):
        plan(
            base,
            (move_file(PurePosixPath("notes/donor.md"), PurePosixPath("handbook.md")),),
            repair_links=repair_links,
        )


def test_undo_of_unrebased_self_link_in_extracted_section_succeeds() -> None:
    guide = PurePosixPath("guide.md")
    extracted = PurePosixPath("tutorials/guide.md")
    base = Snapshot({guide: b"# Guide\n\n## Setup\n\nSee [Guide](guide.md).\n"})
    move = Move(
        source=VfsPath.parse("guide.md/# Guide/## Setup"),
        destination=VfsDestination(path_to_vfs(extracted)),
    )
    tx, _ = plan(base, (move,), repair_links=False)
    committed, live = commit(base, tx)
    assert b"[Guide](guide.md)" in live.files[extracted]
    # Clean undo succeeds without rejecting the moved un-rebased link.
    assert publish(live, prepare_undo(committed, live).inverse) == base
    # External link to the created receiver warns on undo rather than blocking it.
    with_ext = Snapshot(
        dict(live.files) | {PurePosixPath("index.md"): b"[T](tutorials/guide.md)\n"}
    )
    ext_inv = prepare_undo(committed, with_ext).inverse
    assert any("Unresolved reference" in w for w in ext_inv.effects.warnings)


def test_copy_preserves_duplicate_content_and_warns_on_split_definition() -> None:
    base = Snapshot(
        {
            PurePosixPath(
                "docs/a.md"
            ): b"[r]: guide.md\n\n## FAQ\n\nSee [ref][r] and [G](guide.md).\n",
            PurePosixPath("b.md"): b"## FAQ\n\nSee [ref][r] and [G](guide.md).\n",
            PurePosixPath("docs/guide.md"): b"# Guide\n",
        }
    )
    copy = Insert(
        content=VfsPath.parse("docs/a.md/## FAQ"),
        destination=VfsDestination.parse("b.md"),
    )
    _tx, tx_cand = plan(base, (copy,), repair_links=False)
    assert len(tx_cand.batch.files) == 1
    assert any("reference definition" in w for w in tx_cand.effects.warnings)
    assert publish(base, tx_cand).files[PurePosixPath("b.md")].count(b"## FAQ") == 2


def test_repair_links_warns_for_each_step_touching_ignored_content() -> None:
    ign_base = Snapshot(
        {
            PurePosixPath(".gitignore"): b"secret.md\nsub/ignored.md\n",
            PurePosixPath("secret.md"): b"# Secret\n\nold\n",
            PurePosixPath("sub/ignored.md"): b"# Ign\n",
            PurePosixPath("sub/pub.md"): b"# Pub\n",
        }
    )
    _, candidate = plan(
        ign_base,
        (
            Update(
                target=VfsPath.parse("secret.md"),
                scope=UpdateScope.PROSE,
                old="old",
                new="new",
            ),
            Move(
                source=VfsPath.parse("sub"),
                destination=VfsDestination.parse("moved"),
            ),
        ),
        repair_links=True,
    )
    first, second = candidate.effects.warnings
    assert ".gitignore-excluded" in first
    assert second == first


@pytest.mark.parametrize(
    ("ignored", "include"),
    [("hidden/", None), ("docs/", "docs/r.md")],
)
def test_directory_move_rebases_selected_sources_before_changing_scope(
    ignored: str, include: str | None
) -> None:
    base = Snapshot(
        {
            PurePosixPath(".gitignore"): f"{ignored}\n".encode(),
            PurePosixPath("docs/r.md"): b"[Guide](../guide.md)\n",
            PurePosixPath("guide.md"): b"# Guide\n",
        }
    )
    move = move_file(PurePosixPath("docs"), PurePosixPath("hidden/manual"))
    review, _ = plan(base, (move,), include_ignored_glob=include)

    committed, applied = commit(base, review)
    assert (
        applied.files[PurePosixPath("hidden/manual/r.md")]
        == b"[Guide](../../guide.md)\n"
    )
    assert (
        publish(applied, prepare_undo(committed, applied).inverse).files == base.files
    )


def test_directory_undo_cannot_rebase_a_link_excluded_from_review() -> None:
    base = Snapshot(
        {
            PurePosixPath(".gitignore"): b"docs/\n",
            PurePosixPath("docs/r.md"): b"[Guide](../guide.md)\n",
            PurePosixPath("guide.md"): b"# Guide\n",
        }
    )
    review, _ = plan(
        base, (move_file(PurePosixPath("docs"), PurePosixPath("shown/manual")),)
    )
    committed, applied = commit(base, review)
    assert (
        applied.files[PurePosixPath("shown/manual/r.md")]
        == base.files[PurePosixPath("docs/r.md")]
    )
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, applied)


def test_physical_move_preserves_missing_local_target_and_refuses_late_links() -> None:
    source, destination, readme = (
        PurePosixPath("a.md"),
        PurePosixPath("docs/a.md"),
        PurePosixPath("README.md"),
    )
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
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, edited)

    late_file = Snapshot(
        dict(live.files) | {PurePosixPath("late.md"): b"[Late](docs/a.md)\n"}
    )
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, late_file)


def _setup_extraction(reference: bytes) -> tuple[Snapshot, Move]:
    """Move the Setup section to the file addressed by the README link."""
    donor, target = PurePosixPath("guide.md"), PurePosixPath("setup.md")
    base = Snapshot(
        {donor: b"## Setup\n\nInstructions.\n", PurePosixPath("README.md"): reference}
    )
    move = Move(
        source=path_to_vfs(donor).child(VfsPathPart.heading("Setup", 2)),
        destination=VfsDestination(path_to_vfs(target)),
    )
    return base, move


def test_undo_created_receiver_warns_on_late_plain_file_link() -> None:
    readme = PurePosixPath("README.md")
    base, move = _setup_extraction(b"Index.\n")
    tx, _ = plan(base, (move,))
    committed, live = commit(base, tx)
    late = {readme: b"[Late](setup.md)\n"}
    edited = Snapshot(dict(live.files) | late)
    inverse = prepare_undo(committed, edited).inverse
    assert any("Unresolved reference" in w for w in inverse.effects.warnings)
    assert publish(edited, inverse).files == dict(base.files) | late


def test_undo_warns_on_prior_dangling_file_reference_to_created_receiver() -> None:
    readme = PurePosixPath("README.md")
    reference = b"[Prior](setup.md)\n"
    base, move = _setup_extraction(reference)
    tx, _ = plan(base, (move,), repair_links=True)
    committed, live = commit(base, tx)
    assert live.files[readme] == reference
    inverse = prepare_undo(committed, live).inverse
    assert any("setup.md" in w for w in inverse.effects.warnings)
    assert publish(live, inverse).files == base.files


def test_undo_refuses_prior_fragment_reference_that_now_resolves() -> None:
    readme = PurePosixPath("README.md")
    reference = b"[Prior](setup.md#setup)\n"
    base, move = _setup_extraction(reference)
    tx, _ = plan(base, (move,), repair_links=True)
    committed, live = commit(base, tx)
    assert live.files[readme] == reference
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, live)


def test_physical_undo_leaves_previously_dangling_links_alone() -> None:
    old, new, index = (
        PurePosixPath("a.md"),
        PurePosixPath("docs/a.md"),
        PurePosixPath("index.md"),
    )
    base = Snapshot({old: b"[Prior](docs/a.md)\n", index: b"[Prior](docs/a.md)\n"})
    tx, _ = plan(base, (move_file(old, new),), repair_links=True)
    committed, live = commit(base, tx)
    assert live.files[new] == b"[Prior](a.md)\n"
    assert live.files[index] == base.files[index]
    assert publish(live, prepare_undo(committed, live).inverse).files == base.files
    extra = Snapshot(dict(live.files) | {index: live.files[index] * 2})
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, extra)


@pytest.mark.parametrize("heading", [b"", b"#\n"])
def test_physical_undo_restores_exact_spellings_and_refuses_late_link(
    heading: bytes,
) -> None:
    old, new, index = (
        PurePosixPath("docs/a.md"),
        PurePosixPath("moved/a.md"),
        PurePosixPath("index.md"),
    )
    original = b"[One](./docs/a.md) [Two](docs/./a.md)\n"
    base = Snapshot({old: b"# Docs\n", index: original})
    tx, _ = plan(base, (move_file(old, new),), repair_links=True)
    committed, live = commit(base, tx)
    assert publish(live, prepare_undo(committed, live).inverse).files[index] == original
    edited = Snapshot(
        dict(live.files)
        | {index: live.files[index] + heading + b"[Late](moved/a.md)\n"}
    )
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, edited)


def test_relocation_undo_preserves_changed_label_and_original_destination() -> None:
    old, new, index = (
        PurePosixPath("a.md"),
        PurePosixPath("sub/a.md"),
        PurePosixPath("index.md"),
    )
    base = Snapshot({old: b"# Docs\n", index: b'[Old](./a.md#docs "Title")\n'})
    tx, _ = plan(base, (move_file(old, new),))
    committed, live = commit(base, tx)
    edited = Snapshot(
        dict(live.files) | {index: b'[New label](sub/a.md#docs "Title")\n'}
    )
    committed.verify_applied(edited)
    restored = publish(edited, prepare_undo(committed, edited).inverse)
    assert restored.files[index] == b'[New label](./a.md#docs "Title")\n'
    assert (
        publish(restored, committed.as_pending().replay(restored)).files == edited.files
    )


def test_relabeling_a_heading_link_changes_its_owner_address() -> None:
    old, new, index = (
        PurePosixPath("a.md"),
        PurePosixPath("b.md"),
        PurePosixPath("index.md"),
    )
    base = Snapshot({old: b"# Docs\n", index: b"# [Old](a.md)\n"})
    tx, _ = plan(base, (move_file(old, new),))
    committed, live = commit(base, tx)
    edited = Snapshot(dict(live.files) | {index: b"# [New](b.md)\n"})
    with raises_conflict(Reason.MISSING):
        committed.verify_applied(edited)
    with raises_conflict(Reason.MISSING):
        prepare_undo(committed, edited)
    renamed = Snapshot(dict(base.files) | {index: b"# [New](a.md)\n"})
    with raises_conflict(Reason.MODIFIED):
        committed.as_pending().replay(renamed)


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        pytest.param(
            b"[Placeholder](b.md) [Guide](a.md)\n",
            b"[Guide](b.md) [Placeholder](b.md)\n",
            id="relabel-indistinguishable-destinations",
        ),
        pytest.param(
            b"# A\n[Guide](a.md)\n\n# B\nText\n",
            b"# A\nText\n\n# B\n[Guide](b.md)\n",
            id="substitute-link-in-another-section",
        ),
    ],
)
def test_relocation_undo_rejects_ambiguous_link_substitution(
    original: bytes, replacement: bytes
) -> None:
    old, new, index = (
        PurePosixPath("a.md"),
        PurePosixPath("b.md"),
        PurePosixPath("index.md"),
    )
    base = Snapshot({old: b"# Docs\n", index: original})
    tx, _ = plan(base, (move_file(old, new),))
    committed, live = commit(base, tx)
    edited = Snapshot(dict(live.files) | {index: replacement})
    with raises_conflict(Reason.AMBIGUOUS):
        prepare_undo(committed, edited)


@pytest.mark.parametrize(
    ("source", "destination", "member", "target"),
    [
        ("a.md", "sub/a.md", "", "../other.md"),
        ("docs", "shown/manual", "r.md", "../../other.md"),
    ],
)
def test_relocation_undo_refuses_new_outbound_link_needing_rebase(
    source: str, destination: str, member: str, target: str
) -> None:
    old, new = PurePosixPath(source), PurePosixPath(destination)
    base = Snapshot(
        {
            PurePosixPath(".gitignore"): b"docs/\n",
            old / member: b"# Docs\n",
            PurePosixPath("other.md"): b"Text\n",
        }
    )
    tx, _ = plan(base, (move_file(old, new),))
    committed, live = commit(base, tx)
    edited = Snapshot(
        dict(live.files) | {new / member: f"# Docs\n[Late]({target})\n".encode()}
    )
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, edited)
