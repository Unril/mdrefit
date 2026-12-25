"""Reference behavior through the in-memory backend."""

from pathlib import Path

import pytest

from mdrefit.domain.documents import Document
from mdrefit.domain.intents import (
    Insert,
    Move,
    Remove,
    Update,
    UpdateContext,
    UpdateScope,
)
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart, VfsView
from mdrefit.domain.references import ReferenceIndex
from mdrefit.domain.vfs import VfsDraft
from mdrefit.engine import plan
from mdrefit.errors import ConflictError, InputError, InputErrorCode, Reason
from mdrefit.storage.filesystem import FileSystem, Snapshot, path_to_vfs, vfs_to_path

from .support import commit, move_file, publish, snapshot_evidence


def test_reference_index_binds_only_the_supplied_virtual_documents() -> None:
    guide, index, hidden = (
        VfsPath.parse(path) for path in ("guide.md", "index.md", "hidden.md")
    )
    draft = VfsDraft(
        FileSystem(
            Snapshot(
                {
                    vfs_to_path(guide): b"# Topic\n",
                    vfs_to_path(index): b"[Guide](guide.md#topic)\n",
                    vfs_to_path(hidden): b"[Hidden](guide.md#topic)\n",
                }
            )
        )
    )
    owner = draft.resolve_owner(guide)
    referrer = draft.resolve_owner(index)
    draft.resolve_owner(hidden)  # A prior unrelated query must not add bindings.
    assert isinstance(owner, Document)
    assert isinstance(referrer, Document)
    documents = {guide: owner, index: referrer}
    view: VfsView = draft
    bindings = ReferenceIndex(view, documents)
    section = owner.children[0]
    owner.set_heading(section, section.heading.with_source("# Details\n"))
    from mdrefit.domain.references import RepairPlan

    repairs = bindings.propose_repairs(view, RepairPlan(documents=documents))
    assert len(repairs.edits) == 1
    assert repairs.edits[0].owner is referrer
    assert referrer.render() == "[Guide](guide.md#topic)\n"


def test_document_merge_binds_plain_links_and_duplicate_fragments_to_final_roots() -> (
    None
):
    donor, receiver, index, asset = map(
        Path, ("docs/guide.md", "handbook.md", "index.md", "docs/icon.png")
    )
    base = Snapshot(
        {
            donor: b"Preamble [asset](icon.png).\n\n## Example\n\nOne.\n\n## Example\n\nTwo.\n",
            receiver: b"# Handbook\n\n## guide\n\nOwned by receiver.\n\n## Other\n\n### Example\n\nPrior.\n",
            index: b"[Guide](docs/guide.md) [One](docs/guide.md#example) [Two](docs/guide.md#example-1).\n",
            asset: b"image",
        }
    )
    tx, _ = plan(base, (move_file(donor, receiver),), repair_links=True)
    late = Snapshot(dict(base.files) | {Path("late.md"): b"[Late](docs/guide.md)\n"})
    with pytest.raises(ConflictError) as revalidate_error:
        tx.revalidate(late)
    assert revalidate_error.value.reason == Reason.MODIFIED
    committed, applied = commit(base, tx)
    assert applied.files[receiver].endswith(
        b"## guide\n\nPreamble [asset](docs/icon.png).\n\n### Example\n\nOne.\n\n### Example\n\nTwo.\n"
    )
    assert (
        applied.files[index]
        == b"[Guide](handbook.md#guide-1) [One](handbook.md#example-1) [Two](handbook.md#example-2).\n"
    )
    assert applied.files[asset] == base.files[asset]
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base
    late = Snapshot(
        dict(applied.files) | {Path("late.md"): b"[Late](handbook.md#example-2)\n"}
    )
    with pytest.raises(ConflictError) as undo_error:
        committed.prepare_undo(late)
    assert undo_error.value.reason == Reason.MODIFIED


@pytest.mark.parametrize(
    "donor_first", [False, True], ids=["receiver-first", "donor-first"]
)
def test_document_merge_refuses_conflicting_effective_definitions(
    donor_first: bool,
) -> None:
    donor, receiver = Path("notes/donor.md"), Path("handbook.md")
    source = (
        b"# Donor\n\n[Donor asset][asset label].\n\n[  ASSET   LABEL  ]: icon.png\n"
    )
    receiver_body = b"# Handbook\n\n## Existing\n\n[Receiver asset][Asset Label].\n\n[Asset Label]: icon.png\n"
    base = Snapshot(
        {
            donor: source,
            receiver: receiver_body,
            Path("icon.png"): b"receiver",
            Path("notes/icon.png"): b"donor",
        }
    )
    before = VfsPathPart.heading("Existing", 2) if donor_first else None
    move = Move(
        source=path_to_vfs(donor),
        destination=VfsDestination(path_to_vfs(receiver), before),
    )
    with pytest.raises(
        ConflictError, match="Conflicting merge reference definition: ASSET LABEL"
    ) as err:
        plan(base, (move,))
    assert err.value.reason == Reason.CONSTRAINT

    distinct = Snapshot(
        dict(base.files)
        | {receiver: receiver_body.replace(b"Asset Label", b"Other Label")}
    )
    tx, tx_cand = plan(distinct, (move,))
    preview = tx_cand
    with pytest.raises(
        ConflictError, match="Conflicting merge reference definition: ASSET LABEL"
    ) as err:
        tx.revalidate(base)
    assert err.value.reason == Reason.CONSTRAINT
    assert tx_cand is preview
    committed, applied = commit(distinct, tx)
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == distinct


def test_document_merge_accepts_shared_definition_with_the_same_effective_asset() -> (
    None
):
    donor, receiver = Path("notes/donor.md"), Path("handbook.md")
    base = Snapshot(
        {
            donor: b"# Donor\n\n[Donor][asset].\n\n[asset]: ../icon.png\n[ASSET]: shadowed.png\n",
            receiver: b"# Handbook\n\n## Existing\n\n[Existing][asset].\n\n[asset]: icon.png\n",
            Path("icon.png"): b"shared",
        }
    )
    move = Move(
        source=path_to_vfs(donor),
        destination=VfsDestination(
            path_to_vfs(receiver), VfsPathPart.heading("Existing", 2)
        ),
    )
    tx, _ = plan(base, (move,), repair_links=True)
    committed, applied = commit(base, tx)
    assert (
        b"[asset]: icon.png\n[ASSET]: notes/shadowed.png\n" in applied.files[receiver]
    )
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


def test_document_merge_refuses_equal_definitions_if_the_new_winner_cannot_rebase() -> (
    None
):
    donor, receiver = Path("notes/donor.md"), Path("handbook.md")
    base = Snapshot(
        {
            donor: b"# Donor\n\n[Donor][asset].\n\n[asset]:\n  ../icon.png\n",
            receiver: b"# Handbook\n\n## Existing\n\n[Existing][asset].\n\n[asset]: icon.png\n",
            Path("icon.png"): b"shared",
        }
    )
    move = Move(
        source=path_to_vfs(donor),
        destination=VfsDestination(
            path_to_vfs(receiver), VfsPathPart.heading("Existing", 2)
        ),
    )
    with pytest.raises(
        ConflictError, match="Conflicting merge reference definition: ASSET"
    ) as err:
        plan(base, (move,))
    assert err.value.reason == Reason.CONSTRAINT
    # Appending keeps the receiver's proven definition effective.
    tx, _ = plan(base, (move_file(donor, receiver),), repair_links=True)
    committed, applied = commit(base, tx)
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


def test_document_merge_uses_the_covering_heading_after_blank_lines() -> None:
    donor, receiver, index = Path("notes.md"), Path("handbook.md"), Path("index.md")
    original = b"\xef\xbb\xbf\r\n \t\r\n# Chosen\r\n\r\nContent."
    base = Snapshot(
        {
            donor: original,
            receiver: b"# Handbook\n\nKept.\n",
            index: b"[Notes](notes.md)\n",
        }
    )
    tx, _ = plan(base, (move_file(donor, receiver),), repair_links=True)
    committed, applied = commit(base, tx)
    assert (
        applied.files[receiver] == b"# Handbook\n\nKept.\n\n \t\n## Chosen\n\nContent."
    )
    assert applied.files[index] == b"[Notes](handbook.md#chosen)\n"
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


def test_document_merge_refuses_a_plain_link_to_an_unlinkable_root() -> None:
    donor, receiver, index = map(Path, ("notes.md", "handbook.md", "index.md"))
    base = Snapshot(
        {donor: b"# !!!\n", receiver: b"# Handbook\n", index: b"[Notes](notes.md)\n"}
    )
    with pytest.raises(ConflictError, match="no linkable slug") as err:
        plan(base, (move_file(donor, receiver),), repair_links=True)
    assert err.value.reason == Reason.AMBIGUOUS


def test_repair_links_in_heading_and_its_descendants() -> None:
    source, target, index = Path("a.md"), Path("b.md"), Path("index.md")
    text = b"# [Guide](a.md)\n\n[Guide](a.md)\n\n## More\n\n[Guide](a.md)\n"
    base = Snapshot({source: b"# Guide\n", index: text})
    tx, _ = plan(base, (move_file(source, target),), repair_links=True)
    committed, live = commit(base, tx)
    assert live.files[index] == text.replace(b"a.md", b"b.md")
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files


def test_relocation_undo_nested_and_duplicate_linked_headings() -> None:
    """QR-F02 recheck: clean undo succeeds with nested/duplicate linked headings in referrer and moved file."""
    source, target, index, extra = (
        Path("a.md"),
        Path("sub/a.md"),
        Path("index.md"),
        Path("x.md"),
    )
    text = (
        b"# [H1](a.md)\n\n"
        b"## [H2](a.md)\n\n"
        b"[Body2](a.md)\n\n"
        b"## [Link](a.md)\n\n"
        b"First.\n\n"
        b"## [Link](a.md)\n\n"
        b"Second.\n"
    )
    moved_text = b"# [H1](x.md)\n\n[Body1](x.md)\n\n## [H2](x.md)\n\n[Body2](x.md)\n"
    base = Snapshot({source: moved_text, index: text, extra: b"# X\n"})
    tx, _ = plan(base, (move_file(source, target),), repair_links=True)
    committed, live = commit(base, tx)
    assert live.files[index] == text.replace(b"a.md", b"sub/a.md")
    assert live.files[target] == moved_text.replace(b"x.md", b"../x.md")
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files


@pytest.mark.parametrize("authored", [False, True], ids=["repair", "new-link"])
def test_link_to_existing_extended_heading_is_not_parsed_as_heading(
    authored: bool,
) -> None:
    guide, index = Path("guide.md"), Path("index.md")
    base = Snapshot(
        {
            guide: b"# Guide\n\n####### Details\n",
            index: b"# Index\n\nAbout.\n\n[Existing](guide.md#details)\n",
            **(
                {Path("unrelated.md"): b"# Invalid\r\n\nElsewhere.\n"}
                if authored
                else {}
            ),
        }
    )
    if authored:
        operation = Update(
            target=path_to_vfs(index).child(VfsPathPart.heading("Index", 1)),
            scope=UpdateScope.BODY,
            old="About.",
            new="[New](guide.md#details)",
            context=UpdateContext(),
        )
    else:
        operation = move_file(index, Path("docs/index.md"))
    tx, tx_cand = plan(base, (operation,), repair_links=True)
    # CommonMark H1-H6 ignores 7-hash lines; no extended-heading warnings are emitted.
    assert not any("H7" in warning for warning in tx_cand.effects.warnings)
    if not authored:
        assert any(
            "Unresolved reference" in warning and "guide.md#details" in warning
            for warning in tx_cand.effects.warnings
        )
    assert tx.revalidate(base).candidate.effects.warnings == tx_cand.effects.warnings


@pytest.mark.parametrize(
    ("source", "renamed"),
    [(b"## Setup ##\n", b"## Install ##\n"), (b"Setup\n-----\n", b"Install\n-----\n")],
    ids=["atx", "setext"],
)
def test_heading_rename_repairs_incoming_links_and_reverses(
    source: bytes, renamed: bytes
) -> None:
    guide, readme = Path("docs/guide.md"), Path("README.md")
    base = Snapshot(
        {
            guide: source + b"\n[Self](#setup)\n",
            readme: b"[Guide](docs/guide.md?x=1#setup)\n",
        }
    )
    rename = Update(
        target=path_to_vfs(guide).child(VfsPathPart.heading("Setup", 2)),
        scope=UpdateScope.HEADING,
        old="Setup",
        new="Install",
    )
    tx, _ = plan(base, (rename,), repair_links=True)
    committed, live = commit(base, tx)
    assert live.files[guide] == renamed + b"\n[Self](#install)\n"
    assert live.files[readme] == b"[Guide](docs/guide.md?x=1#install)\n"
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files


def test_ignored_explicit_heading_repairs_external_backlinks() -> None:
    guide, index = Path("guide.md"), Path("index.md")
    base = Snapshot(
        {
            guide: b"## Topic\n",
            index: b"[Guide](guide.md#topic)\n",
            Path(".gitignore"): b"guide.md\nunrelated.md\n",
            Path("unrelated.md"): b"# Invalid\r\n\nIgnored.\n",
        }
    )
    selected = path_to_vfs(guide).child(VfsPathPart.heading("Topic", 2))
    tx, _ = plan(
        base,
        (
            Update(
                target=selected, scope=UpdateScope.HEADING, old="Topic", new="Details"
            ),
        ),
        repair_links=True,
    )
    committed, live = commit(base, tx)
    assert live.files[index] == b"[Guide](guide.md#details)\n"
    assert not any(
        "Unresolved reference" in warning for warning in committed.effects.warnings
    )
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base


@pytest.mark.parametrize("scope", [UpdateScope.BODY, UpdateScope.ALL])
@pytest.mark.parametrize("backlink_stage", ["present", "late", "absent"])
def test_definition_change_reconciles_semantic_heading_anchors(
    scope: UpdateScope, backlink_stage: str
) -> None:
    guide, index, other = map(Path, ("guide.md", "index.md", "other.md"))
    original = b"# [Shown][ref]\n\n[ref]: other.md\n"
    backlink = b"[Guide](guide.md#shown)\n"
    base = Snapshot(
        {
            guide: original,
            other: b"# Other\n",
            **({index: backlink} if backlink_stage == "present" else {}),
        }
    )
    operation = Update(
        target=path_to_vfs(guide).child(VfsPathPart.heading("[Shown][ref]", 1)),
        scope=scope,
        old="[ref]: other.md\n",
        new="",
    )
    tx, _ = plan(base, (operation,), repair_links=True)
    if backlink_stage == "late":
        changed = Snapshot(dict(base.files) | {index: backlink})
        with pytest.raises(
            ConflictError, match="Reviewed structural effect changed"
        ) as err:
            tx.revalidate(changed)
        assert err.value.reason == Reason.MODIFIED
        return

    committed, live = commit(base, tx)
    assert live.files[guide] == b"# [Shown][ref]\n\n"
    if backlink_stage == "present":
        assert live.files[index] == b"[Guide](guide.md#shownref)\n"
    else:
        assert index not in live.files
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base

    new_backlink = Snapshot(
        dict(live.files) | {Path("late.md"): b"[Guide](guide.md#shownref)\n"}
    )
    with pytest.raises(
        ConflictError, match="Undo requires unreviewed link repairs"
    ) as err:
        committed.prepare_undo(new_backlink)
    assert err.value.reason == Reason.MODIFIED

    drifted = Snapshot(
        dict(live.files)
        | {guide: live.files[guide] + b"## Added\n\n[REF]: alternate.md\n"}
    )
    with pytest.raises(ConflictError, match="Reviewed heading anchors changed") as err:
        committed.verify_applied(drifted)
    assert err.value.reason == Reason.MODIFIED


@pytest.mark.parametrize("drift", ["unchanged", "shifted", "substituted"])
def test_structural_revalidation_proves_the_reviewed_backlink(drift: str) -> None:
    guide, index = Path("guide.md"), Path("index.md")
    backlink = b"[Reviewed](guide.md#shown)\n"
    source = b"Intro.\n\n" + backlink + b"\nOutro.\n"
    base = Snapshot({guide: b"# [Shown][ref]\n\n[ref]: other.md\n", index: source})
    op = Update(
        target=path_to_vfs(guide).child(VfsPathPart.heading("[Shown][ref]", 1)),
        scope=UpdateScope.BODY,
        old="[ref]: other.md\n",
        new="",
    )
    tx, _ = plan(base, (op,), repair_links=True)
    if drift == "substituted":
        replacement = b"Intro.\n\nOutro.\n\n[Later](guide.md#shown)\n"
        live = Snapshot(dict(base.files) | {index: replacement})
        with pytest.raises(ConflictError, match="occurrence") as err:
            tx.revalidate(live)
        assert err.value.reason == Reason.AMBIGUOUS
        return
    if drift == "shifted":
        source = b"Independent paragraph.\n\n" + source
    live = Snapshot(dict(base.files) | {index: source})
    validated = tx.revalidate(live)
    assert publish(live, validated.candidate).files[index] == source.replace(
        b"#shown", b"#shownref"
    )


@pytest.mark.parametrize("scope", [UpdateScope.BODY, UpdateScope.ALL])
def test_revalidation_refuses_new_semantic_anchor_change(scope: UpdateScope) -> None:
    guide = Path("guide.md")
    original = b"[ref]: other.md\n\n# Plain\n"
    base = Snapshot({guide: original})
    op = Update(
        target=path_to_vfs(guide),
        scope=scope,
        old="[ref]: other.md\n",
        new="",
    )
    tx, _ = plan(base, (op,), repair_links=True)
    live = Snapshot({guide: original.replace(b"Plain", b"[Shown][ref]")})
    with pytest.raises(
        ConflictError, match="Reviewed structural effect changed"
    ) as err:
        tx.revalidate(live)
    assert err.value.reason == Reason.MODIFIED


def test_reorder_duplicate_slugs_preserves_both_original_targets() -> None:
    path = Path("guide.md")
    base = Snapshot(
        {
            path: b"[First](#notes) [Second](#notes-1)\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n"
        }
    )
    move = Move(
        source=path_to_vfs(path).child(VfsPathPart.heading("Notes", 2, occurrence=2)),
        destination=VfsDestination(
            path_to_vfs(path), VfsPathPart.heading("Notes", 2, occurrence=1)
        ),
    )
    tx, _ = plan(base, (move,), repair_links=True)
    committed, live = commit(base, tx)
    assert (
        live.files[path]
        == b"[First](#notes-1) [Second](#notes)\n\n## Notes\n\nSecond.\n\n## Notes\n\nFirst.\n\n"
    )
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files


def test_remove_target_warns_but_refuses_silent_duplicate_switch() -> None:
    path = Path("guide.md")
    source = b"[Target](#notes)\n\n## Notes\n\nFirst.\n"
    base = Snapshot({path: source})
    _tx, tx_cand = plan(
        base,
        (Remove(target=path_to_vfs(path).child(VfsPathPart.heading("Notes", 2))),),
    )
    assert publish(base, tx_cand).files[path] == b"[Target](#notes)\n\n"
    assert any(
        "Unresolved reference" in w and "#notes" in w for w in tx_cand.effects.warnings
    )
    duplicate = Snapshot({path: source + b"\n## Notes\n\nSecond.\n"})
    with pytest.raises(ConflictError) as error:
        plan(
            duplicate,
            (
                Remove(
                    target=path_to_vfs(path).child(
                        VfsPathPart.heading("Notes", 2, occurrence=1)
                    )
                ),
            ),
        )
    assert error.value.reason == Reason.AMBIGUOUS


def test_file_link_update_resolves_relative_spellings_and_preserves_query() -> None:
    path = Path("docs/index.md")
    source = b"[One](foo.md) [Two](./foo.md?x=1) [Three](../docs/foo.md#setup) [Other](../foo.md)\n\n`[Code](foo.md)`\n"
    base = Snapshot({path: source, Path("docs/foo.md"): b"## Setup\n"})
    update = Update(
        target=path_to_vfs(path),
        scope=UpdateScope.FILE_LINK,
        old="docs/foo.md",
        new="docs/new guide.md",
    )
    _tx, tx_cand = plan(base, (update,))
    expected = b"[One](<new guide.md>) [Two](<./new guide.md?x=1>) [Three](<../docs/new guide.md#setup>) [Other](../foo.md)\n\n`[Code](foo.md)`\n"
    assert publish(base, tx_cand).files[path] == expected


def test_copied_links_rebase_and_follow_original_internal_targets() -> None:
    donor, receiver = Path("docs/guide.md"), Path("docs/tutorials/setup.md")
    source = b"## Setup\n\n[Image](../assets/icon.png) [Other](#usage)\n\n## Usage\n\nUse it.\n"
    base = Snapshot({donor: source, Path("assets/icon.png"): b"image"})
    copy = Insert(
        content=path_to_vfs(donor).child(VfsPathPart.heading("Setup", 2)),
        destination=VfsDestination(path_to_vfs(receiver)),
    )
    _tx, tx_cand = plan(base, (copy,), repair_links=True)
    assert (
        publish(base, tx_cand).files[receiver]
        == b"# Setup\n\n[Image](../../assets/icon.png) [Other](../guide.md#usage)\n\n"
    )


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


@pytest.mark.parametrize(
    "reference", [b"[Prior](setup.md)\n", b"[Prior](setup.md#setup)\n"]
)
def test_undo_preserves_prior_dangling_reference_to_created_receiver(
    reference: bytes,
) -> None:
    donor, target, readme = Path("guide.md"), Path("setup.md"), Path("README.md")
    base = Snapshot({donor: b"## Setup\n\nInstructions.\n", readme: reference})
    move = Move(
        source=path_to_vfs(donor).child(VfsPathPart.heading("Setup", 2)),
        destination=VfsDestination(path_to_vfs(target)),
    )
    tx, _ = plan(base, (move,), repair_links=True)
    committed, live = commit(base, tx)
    # Without previously_dangling tracking, undo warns on plain dangling links and
    # refuses unreviewed fragment repairs when a placeholder fragment now resolves.
    assert live.files[readme] == reference
    if reference == b"[Prior](setup.md)\n":
        inverse = committed.prepare_undo(live).inverse
        assert any("Unresolved reference" in w for w in inverse.effects.warnings)
        assert publish(live, inverse).files == base.files
    else:
        with pytest.raises(ConflictError) as err:
            committed.prepare_undo(live)
        assert err.value.reason == Reason.MODIFIED


def test_extraction_repairs_heading_link_and_backlink_to_generated_slug() -> None:
    guide, index, asset = Path("guide.md"), Path("index.md"), Path("asset.md")
    directory = Path("docs")
    base = Snapshot(
        {
            guide: b"# Guide\n\n### Notes\n\nFirst.\n\n### [Notes](asset.md)\n\nSecond.\n",
            index: b"[Second](guide.md#notes-1)\n",
            asset: b"# Asset\n",
        },
        frozenset({directory}),
    )
    move = Move(
        source=VfsPath.parse(r"guide.md/# Guide/### \[Notes\](asset.md)"),
        destination=VfsDestination(path_to_vfs(directory)),
    )
    tx, _ = plan(base, (move,), repair_links=True)
    late = Snapshot(
        dict(base.files) | {index: base.files[index] + b"\n[Late](guide.md#notes-1)\n"},
        base.directories,
    )
    with pytest.raises(ConflictError) as error:
        tx.revalidate(late)
    assert error.value.reason == Reason.MODIFIED
    committed, applied = commit(base, tx)
    assert (
        applied.files[directory / "notes-1.md"]
        == b"# [Notes](../asset.md)\n\nSecond.\n"
    )
    assert applied.files[index] == b"[Second](docs/notes-1.md#notes)\n"
    assert publish(applied, committed.prepare_undo(applied).inverse).files == base.files


def test_section_transfer_rejects_late_unreviewed_repairs() -> None:
    donor, target, readme = Path("guide.md"), Path("setup.md"), Path("README.md")
    base = Snapshot({donor: b"## Setup\n\nInstructions.\n", readme: b"Index.\n"})
    move = Move(
        source=path_to_vfs(donor).child(VfsPathPart.heading("Setup", 2)),
        destination=VfsDestination(path_to_vfs(target)),
    )
    tx, _ = plan(base, (move,), repair_links=True)
    edited = Snapshot(dict(base.files) | {readme: b"[Late](guide.md#setup)\n"})
    with pytest.raises(ConflictError) as revalidate_error:
        tx.revalidate(edited)
    assert revalidate_error.value.reason == Reason.MODIFIED
    committed, live = commit(base, tx)
    edited = Snapshot(dict(live.files) | {readme: b"[Late](setup.md#setup)\n"})
    with pytest.raises(ConflictError) as undo_error:
        committed.prepare_undo(edited)
    assert undo_error.value.reason == Reason.MODIFIED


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


@pytest.mark.parametrize(
    ("opener", "closer", "eol"),
    [
        (b"---", b"---", b"\n"),
        (b"---", b"...", b"\r\n"),
        (b"+++", b"+++", b"\n"),
        (b"+++", b"+++", b"\r\n"),
    ],
    ids=["yaml-lf", "yaml-dots-crlf", "toml-lf", "toml-crlf"],
)
def test_file_link_update_only_touches_markdown_after_metadata(
    opener: bytes, closer: bytes, eol: bytes
) -> None:
    path, target = Path("guide.md"), Path("old.md")
    metadata = opener + eol + b'preview: "[Old](old.md)"' + eol + closer + eol
    base = Snapshot(
        {
            path: metadata + b"[Intro](old.md)" + eol + b"# Visible" + eol,
            target: b"# Old\n",
        }
    )
    op = Update(
        target=path_to_vfs(path),
        scope=UpdateScope.FILE_LINK,
        old="old.md",
        new="new.md",
    )
    tx, _ = plan(base, (op,))
    validated = tx.revalidate(base)
    live = publish(base, validated.candidate)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    assert live.files[path] == metadata + b"[Intro](new.md)" + eol + b"# Visible" + eol
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_file_link_retry_and_undo_require_a_live_reviewed_link() -> None:
    path = Path("guide.md")
    base = Snapshot({path: b"Prior\n[Use](old.md)\n"})
    op = Update(
        target=path_to_vfs(path),
        scope=UpdateScope.FILE_LINK,
        old="old.md",
        new="new.md",
    )
    tx, _ = plan(base, (op,))
    validated = tx.revalidate(base)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    assert publish(base, validated.candidate).files[path] == b"Prior\n[Use](new.md)\n"
    shifted = Snapshot({path: b"Intro.\n\nPrior\n[Use](new.md)\n"})
    committed.verify_applied(shifted)
    assert publish(shifted, committed.prepare_undo(shifted).inverse).files[path] == (
        b"Intro.\n\nPrior\n[Use](old.md)\n"
    )
    edited = Snapshot({path: b"Prior\n\n```markdown\n[Use](new.md)\n```\n"})
    with pytest.raises(ConflictError) as retry_error:
        committed.verify_applied(edited)
    assert retry_error.value.reason == Reason.MODIFIED
    with pytest.raises(ConflictError) as undo_error:
        committed.prepare_undo(edited)
    assert undo_error.value.reason == Reason.MODIFIED


def test_document_splice_shifts_unedited_reference_inside_a_body() -> None:
    path = Path("guide.md")
    source = b"## First\n\nEnd.\n\n## Next\n\n[Ref](target.md)\n"
    base = Snapshot({path: source, Path("target.md"): b"# Target\n"})
    old = "End.\n\n## Next\n\n"
    new = "Longer ending.\n\n## Next\n\nNew intro.\n\n"
    tx, _ = plan(
        base,
        (
            Update(
                target=path_to_vfs(path),
                scope=UpdateScope.ALL,
                old=old,
                new=new,
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert live.files[path] == source.replace(old.encode(), new.encode())
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files


def test_document_splice_skips_reference_index_per_contract() -> None:
    path = Path("guide.md")
    source = b"## First\n\nEnd.\n\n## Next\n\n[Ref](target.md)\n"
    base = Snapshot({path: source, Path("target.md"): b"# Target\n"})
    operation = Update(
        target=path_to_vfs(path),
        scope=UpdateScope.ALL,
        old="End.\n\n## Next\n\n",
        new="End.\n\n## Next\n\n```\n",
    )
    tx, _ = plan(base, (operation,))
    committed, live = commit(base, tx)
    assert b"```\n[Ref](target.md)" in live.files[path]
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files


def test_case_only_directory_rename_repairs_descendant_links() -> None:
    base = Snapshot(
        {
            Path("docs/guide.md"): b"# Guide\n",
            Path("index.md"): b"See [Guide](docs/guide.md).\n",
        }
    )
    tx, _ = plan(
        base,
        (
            Move(
                source=VfsPath.parse("docs"),
                destination=VfsDestination(VfsPath.parse("Docs")),
            ),
        ),
        repair_links=True,
    )
    committed, live = commit(base, tx)
    assert live.files[Path("index.md")] == b"See [Guide](Docs/guide.md).\n"
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files


def test_split_reference_warning_tracks_parsed_reference_links_only() -> None:
    base = Snapshot(
        {
            Path("a.md"): (
                b"# A\n\n## Code\n\n`matrix[i][j]`\n\n"
                b"## Ref\n\nSee [shortcut].\n\n"
                b"## Img\n\n![pic][shortcut]\n\n"
                b"## Footer\n\n[shortcut]: b.md\n"
            ),
            Path("b.md"): b"# B\n",
        }
    )
    _tx_code, tx_code_cand = plan(
        base,
        (
            Move(
                source=VfsPath.parse("a.md/# A/## Code"),
                destination=VfsDestination(VfsPath.parse("b.md")),
            ),
        ),
    )
    assert not any("reference definition" in w for w in tx_code_cand.effects.warnings)

    for section in ("## Ref", "## Img"):
        _tx_ref, tx_ref_cand = plan(
            base,
            (
                Move(
                    source=VfsPath.parse(f"a.md/# A/{section}"),
                    destination=VfsDestination(VfsPath.parse("b.md")),
                ),
            ),
        )
        assert any("reference definition" in w for w in tx_ref_cand.effects.warnings)


def test_file_link_with_context_raises_invalid_operation() -> None:
    base = Snapshot({Path("a.md"): b"See [B](b.md).\n", Path("b.md"): b"# B\n"})
    with pytest.raises(InputError) as error:
        plan(
            base,
            (
                Update(
                    target=VfsPath.parse("a.md"),
                    scope=UpdateScope.FILE_LINK,
                    old="b.md",
                    new="c.md",
                    context=UpdateContext(before="NOPE"),
                ),
            ),
        )
    assert error.value.code is InputErrorCode.INVALID_OPERATION


def test_merge_plain_link_preserves_unencoded_unicode_slug_consistently() -> None:
    base = Snapshot(
        {
            Path("donor.md"): "# Café\n\nBody.\n".encode(),
            Path("recv.md"): b"# Guide\n\nIntro.\n",
            Path(
                "index.md"
            ): b"See [Cafe](donor.md) and [Ref](donor.md#caf\xc3\xa9).\n",
        }
    )
    _tx, tx_cand = plan(
        base,
        (
            Move(
                source=VfsPath.parse("donor.md"),
                destination=VfsDestination(VfsPath.parse("recv.md")),
            ),
        ),
        repair_links=True,
    )
    after = next(f.after for f in tx_cand.batch.files if f.path == Path("index.md"))
    assert after == "See [Cafe](recv.md#café) and [Ref](recv.md#café).\n".encode()


def test_insert_anchor_shift_repairs_links_by_default() -> None:
    """F06: Insert shifting a heading slug triggers on-demand link repair with default repair_links=True."""
    guide, index = Path("guide.md"), Path("index.md")
    base = Snapshot(
        {
            guide: b"# Guide\n\n## Notes\n\nOriginal.\n",
            index: b"See [Notes](guide.md#notes).\n",
        }
    )
    tx, _ = plan(
        base,
        (
            Insert(
                content="## Notes\n\nInserted.\n",
                destination=VfsDestination(
                    path_to_vfs(guide).child(VfsPathPart.heading("Guide", 1)),
                    before=VfsPathPart.heading("Notes", 2),
                ),
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert live.files[index] == b"See [Notes](guide.md#notes-1).\n"
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_commonmark_titled_and_angle_links_rebase_with_angle_wrapping() -> None:
    """F07: Titled/angle inline links and definitions parse and wrap spaced targets in <...>."""
    old_doc = Path("old.md")
    index = Path("index.md")
    base = Snapshot(
        {
            old_doc: b"# Old Guide\n\nBody.\n",
            index: (
                b'[Inline](old.md "My Title")\n'
                b"[Angle](<old.md>)\n"
                b"[Ref][r]\n\n"
                b'[r]: <old.md> "Ref Title"\n'
            ),
        }
    )
    tx, _ = plan(
        base,
        (
            Move(
                source=path_to_vfs(old_doc),
                destination=VfsDestination(VfsPath.parse("my guide.md")),
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert live.files[index] == (
        b'[Inline](<my guide.md> "My Title")\n'
        b"[Angle](<my guide.md>)\n"
        b"[Ref][r]\n\n"
        b'[r]: <my guide.md> "Ref Title"\n'
    )
    undone = publish(live, committed.prepare_undo(live).inverse)
    assert undone.files[old_doc] == base.files[old_doc]
    assert undone.files[index] == (
        b'[Inline](<old.md> "My Title")\n'
        b"[Angle](<old.md>)\n"
        b"[Ref][r]\n\n"
        b'[r]: <old.md> "Ref Title"\n'
    )


def test_moving_file_repairs_outer_linked_image_badge() -> None:
    """R03: Relocating a badge's target repairs the outer link while leaving the image intact."""
    old_doc = Path("docs/guide.md")
    new_doc = Path("guides/guide.md")
    readme = Path("README.md")
    base = Snapshot(
        {
            old_doc: b"# Guide\n",
            Path("img.png"): b"png",
            readme: b"[![Badge](img.png)](docs/guide.md)\n",
        }
    )
    tx, _ = plan(
        base,
        (
            Move(
                source=path_to_vfs(old_doc),
                destination=VfsDestination(path_to_vfs(new_doc)),
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert live.files[readme] == b"[![Badge](img.png)](guides/guide.md)\n"
    undone = publish(live, committed.prepare_undo(live).inverse)
    assert undone.files[readme] == base.files[readme]
