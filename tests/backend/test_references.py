"""Link repair, merge definition resolution, revalidation, and CommonMark rebasing tests."""

from pathlib import PurePosixPath

import pytest

from mdrefit.domain.intents import (
    Insert,
    Move,
    Remove,
    Update,
    UpdateContext,
    UpdateScope,
)
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.engine import PendingTransaction
from mdrefit.errors import InputErrorCode, Reason
from mdrefit.storage.filesystem import Snapshot
from mdrefit.storage.workspace import path_to_vfs
from tests.assertions import raises_conflict, raises_input

from .support import (
    CountingReader,
    commit,
    commit_validated,
    move_file,
    plan,
    prepare_undo,
    publish,
)


def test_empty_fragment_stays_with_file_when_empty_slug_heading_moves() -> None:
    index = PurePosixPath("index.md")
    base = Snapshot(
        {
            PurePosixPath("guide.md"): b"# Guide\n\n## ???\n",
            index: b"[top](guide.md#)\n",
        }
    )
    move = Move(
        source=VfsPath.parse("guide.md/# Guide/## ???"),
        destination=VfsDestination.parse("other.md"),
    )
    tx, _ = plan(base, (move,))
    committed, applied = commit(base, tx)
    assert not committed.summary.warnings
    assert applied.files[index] == base.files[index]


def test_document_merge_binds_plain_links_and_duplicate_fragments_to_final_roots() -> (
    None
):
    donor, receiver, index, asset = map(
        PurePosixPath, ("docs/guide.md", "handbook.md", "index.md", "docs/icon.png")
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
    late = Snapshot(
        dict(base.files) | {PurePosixPath("late.md"): b"[Late](docs/guide.md)\n"}
    )
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(late)
    committed, applied = commit(base, tx)
    assert applied.files[receiver].endswith(
        b"Preamble [asset](docs/icon.png).\n\n## Example\n\nOne.\n\n## Example\n\nTwo.\n"
    )
    assert (
        applied.files[index]
        == b"[Guide](handbook.md) [One](handbook.md#example-1) [Two](handbook.md#example-2).\n"
    )
    assert applied.files[asset] == base.files[asset]
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base
    late = Snapshot(
        dict(applied.files)
        | {PurePosixPath("late.md"): b"[Late](handbook.md#example-2)\n"}
    )
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, late)


@pytest.mark.parametrize(
    "donor_first", [False, True], ids=["receiver-first", "donor-first"]
)
def test_document_merge_refuses_conflicting_effective_definitions(
    donor_first: bool,
) -> None:
    donor, receiver = PurePosixPath("notes/donor.md"), PurePosixPath("handbook.md")
    source = (
        b"# Donor\n\n[Donor asset][asset label].\n\n[  ASSET   LABEL  ]: icon.png\n"
    )
    receiver_body = b"# Handbook\n\n## Existing\n\n[Receiver asset][Asset Label].\n\n[Asset Label]: icon.png\n"
    base = Snapshot(
        {
            donor: source,
            receiver: receiver_body,
            PurePosixPath("icon.png"): b"receiver",
            PurePosixPath("notes/icon.png"): b"donor",
        }
    )
    before = VfsPathPart.heading("Existing", 2) if donor_first else None
    move = Move(
        source=path_to_vfs(donor),
        destination=VfsDestination(path_to_vfs(receiver).child("# Handbook"), before),
    )
    with raises_conflict(
        Reason.CONSTRAINT, match="Conflicting merge reference definition: ASSET LABEL"
    ):
        plan(base, (move,))

    distinct = Snapshot(
        dict(base.files)
        | {receiver: receiver_body.replace(b"Asset Label", b"Other Label")}
    )
    tx, _ = plan(distinct, (move,))
    with raises_conflict(Reason.CONSTRAINT, match="ASSET LABEL"):
        tx.revalidate(base)
    committed, applied = commit(distinct, tx)
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == distinct


@pytest.mark.parametrize(
    "definition",
    [
        pytest.param(b"[asset]: ../icon.png\n[ASSET]: shadowed.png\n", id="shadowed"),
        pytest.param(b"[asset]:\n  ../icon.png\n", id="multiline"),
    ],
)
def test_merge_before_section_keeps_receiver_definition_for_same_asset(
    definition: bytes,
) -> None:
    donor, receiver = PurePosixPath("notes/donor.md"), PurePosixPath("handbook.md")
    base = Snapshot(
        {
            donor: b"# Donor\n\n[Donor][asset].\n\n" + definition,
            receiver: b"# Handbook\n\n## Existing\n\n[Existing][asset].\n\n[asset]: icon.png\n",
            PurePosixPath("icon.png"): b"shared",
        }
    )
    move = Move(
        source=path_to_vfs(donor),
        destination=VfsDestination(
            path_to_vfs(receiver).child("# Handbook"),
            VfsPathPart.heading("Existing", 2),
        ),
    )
    tx, _ = plan(base, (move,), repair_links=True)
    committed, applied = commit(base, tx)
    assert applied.files[receiver].endswith(b"[asset]: icon.png\n")
    assert b"shadowed.png" not in applied.files[receiver]
    assert applied.files[receiver].count(b"[asset]:") == 1
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_document_merge_preserves_the_heading_after_blank_lines() -> None:
    donor, receiver, index = (
        PurePosixPath("notes.md"),
        PurePosixPath("handbook.md"),
        PurePosixPath("index.md"),
    )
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
        applied.files[receiver] == b"# Handbook\n\nKept.\n\n \t\n# Chosen\n\nContent."
    )
    assert applied.files[index] == b"[Notes](handbook.md)\n"
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_document_merge_maps_a_plain_link_even_without_a_slug() -> None:
    donor, receiver, index = map(PurePosixPath, ("notes.md", "handbook.md", "index.md"))
    base = Snapshot(
        {donor: b"# !!!\n", receiver: b"# Handbook\n", index: b"[Notes](notes.md)\n"}
    )
    _, candidate = plan(base, (move_file(donor, receiver),))
    assert publish(base, candidate).files[index] == b"[Notes](handbook.md)\n"


def test_repair_links_in_heading_and_its_descendants() -> None:
    source, target, index = (
        PurePosixPath("a.md"),
        PurePosixPath("b.md"),
        PurePosixPath("index.md"),
    )
    text = b"# [Guide](a.md)\n\n[Guide](a.md)\n\n## More\n\n[Guide](a.md)\n"
    base = Snapshot({source: b"# Guide\n", index: text})
    tx, _ = plan(base, (move_file(source, target),), repair_links=True)
    committed, live = commit(base, tx)
    assert live.files[index] == text.replace(b"a.md", b"b.md")
    assert publish(live, prepare_undo(committed, live).inverse).files == base.files


def test_relocation_undo_nested_and_duplicate_linked_headings() -> None:
    """QR-F02 recheck: clean undo succeeds with nested/duplicate linked headings in referrer and moved file."""
    source, target, index, extra = (
        PurePosixPath("a.md"),
        PurePosixPath("sub/a.md"),
        PurePosixPath("index.md"),
        PurePosixPath("x.md"),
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
    assert publish(live, prepare_undo(committed, live).inverse).files == base.files


@pytest.mark.parametrize("authored", [False, True], ids=["repair", "new-link"])
def test_link_to_existing_extended_heading_is_not_parsed_as_heading(
    authored: bool,
) -> None:
    guide, index = PurePosixPath("guide.md"), PurePosixPath("index.md")
    base = Snapshot(
        {
            guide: b"# Guide\n\n####### Details\n",
            index: b"# Index\n\nAbout.\n\n[Existing](guide.md#details)\n",
            **(
                {PurePosixPath("unrelated.md"): b"# Invalid\r\n\nElsewhere.\n"}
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
        operation = move_file(index, PurePosixPath("docs/index.md"))
    tx, tx_cand = plan(base, (operation,), repair_links=True)
    assert not any("H7" in warning for warning in tx_cand.effects.warnings)
    if not authored:
        assert any(
            "guide.md#details" in warning for warning in tx_cand.effects.warnings
        )
    assert tx.revalidate(base).candidate.effects.warnings == tx_cand.effects.warnings
    _committed, live = commit(base, tx)
    assert live.files[guide] == base.files[guide]
    if authored:
        assert b"[New](guide.md#details)" in live.files[index]
    else:
        assert PurePosixPath("docs/index.md") in live.files


@pytest.mark.parametrize(
    ("source", "renamed"),
    [(b"## Setup ##\n", b"## Install ##\n"), (b"Setup\n-----\n", b"Install\n-----\n")],
    ids=["atx", "setext"],
)
def test_heading_rename_repairs_incoming_links_and_reverses(
    source: bytes, renamed: bytes
) -> None:
    guide, readme = PurePosixPath("docs/guide.md"), PurePosixPath("README.md")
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
    assert publish(live, prepare_undo(committed, live).inverse).files == base.files


def test_ignored_explicit_heading_repairs_external_backlinks() -> None:
    guide, index = PurePosixPath("guide.md"), PurePosixPath("index.md")
    base = Snapshot(
        {
            guide: b"## Topic\n",
            index: b"[Guide](guide.md#topic)\n",
            PurePosixPath(".gitignore"): b"guide.md\nunrelated.md\n",
            PurePosixPath("unrelated.md"): b"# Invalid\r\n\nIgnored.\n",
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
        "Unresolved reference" in warning for warning in committed.summary.warnings
    )
    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse) == base


def _plan_definition_removal(
    scope: UpdateScope, *, backlink: bytes | None = None
) -> tuple[Snapshot, PendingTransaction]:
    guide = PurePosixPath("guide.md")
    files = {
        guide: b"# [Shown][ref]\n\n[ref]: other.md\n",
        PurePosixPath("other.md"): b"# Other\n",
    }
    if backlink is not None:
        files[PurePosixPath("index.md")] = backlink
    base = Snapshot(files)
    operation = Update(
        target=path_to_vfs(guide).child("@references"),
        scope=scope,
        old="[ref]: other.md\n",
        new="",
    )
    tx, _ = plan(base, (operation,), repair_links=True)
    return base, tx


@pytest.mark.parametrize("scope", [UpdateScope.BODY, UpdateScope.ALL])
@pytest.mark.parametrize(
    "backlink",
    [b"[Guide](guide.md#shown)\n", None],
    ids=["backlink-present", "backlink-absent"],
)
def test_definition_change_reconciles_existing_and_absent_backlinks(
    scope: UpdateScope, backlink: bytes | None
) -> None:
    guide, index = PurePosixPath("guide.md"), PurePosixPath("index.md")
    base, tx = _plan_definition_removal(scope, backlink=backlink)
    committed, live = commit(base, tx)
    assert live.files[guide] == b"# [Shown][ref]\n\n"
    if backlink is not None:
        assert live.files[index] == b"[Guide](guide.md#shownref)\n"
    else:
        assert index not in live.files
    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse) == base

    new_backlink = Snapshot(
        dict(live.files) | {PurePosixPath("late.md"): b"[Guide](guide.md#shownref)\n"}
    )
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, new_backlink)

    drifted = Snapshot(
        dict(live.files)
        | {guide: live.files[guide] + b"## Added\n\n[REF]: alternate.md\n"}
    )
    with raises_conflict(Reason.MODIFIED):
        committed.verify_applied(drifted)


@pytest.mark.parametrize("scope", [UpdateScope.BODY, UpdateScope.ALL])
def test_definition_change_rejects_late_backlink_on_revalidate(
    scope: UpdateScope,
) -> None:
    base, tx = _plan_definition_removal(scope)
    changed = Snapshot(
        dict(base.files) | {PurePosixPath("index.md"): b"[Guide](guide.md#shown)\n"}
    )
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(changed)


def test_anchor_retry_retains_earlier_edits_and_reverses_both_steps() -> None:
    guide, index = PurePosixPath("guide.md"), PurePosixPath("index.md")
    base = Snapshot(
        {
            guide: b"# [Shown][ref]\n\nFirst.\n\n[ref]: other.md\n",
            index: b"[Reviewed](guide.md#shown)\n",
        }
    )
    prose = Update(
        target=path_to_vfs(guide), scope=UpdateScope.PROSE, old="First.", new="Second."
    )
    remove_definition = Update(
        target=path_to_vfs(guide).child("@references"),
        scope=UpdateScope.BODY,
        old="[ref]: other.md\n",
        new="",
    )
    tx, _ = plan(base, (prose, remove_definition))
    committed, applied = commit(base, tx)
    assert applied.files[guide] == b"# [Shown][ref]\n\nSecond.\n\n"
    assert applied.files[index] == b"[Reviewed](guide.md#shownref)\n"
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def _review_anchor_change() -> tuple[Snapshot, PendingTransaction]:
    """Removing the definition changes the slug of the linked heading."""
    guide, index = PurePosixPath("guide.md"), PurePosixPath("index.md")
    backlink = b"[Reviewed](guide.md#shown)\n"
    source = b"Intro.\n\n" + backlink + b"\nOutro.\n"
    base = Snapshot({guide: b"# [Shown][ref]\n\n[ref]: other.md\n", index: source})
    op = Update(
        target=path_to_vfs(guide).child("@references"),
        scope=UpdateScope.BODY,
        old="[ref]: other.md\n",
        new="",
    )
    tx, _ = plan(base, (op,), repair_links=True)
    return base, tx


@pytest.mark.parametrize(
    "prefix", [b"", b"Independent paragraph.\n\n"], ids=["unchanged", "shifted"]
)
def test_structural_revalidation_proves_the_reviewed_backlink(prefix: bytes) -> None:
    base, tx = _review_anchor_change()
    index = PurePosixPath("index.md")
    source = prefix + base.files[index]
    live = Snapshot(dict(base.files) | {index: source})
    validated = tx.revalidate(live)
    assert publish(live, validated.candidate).files[index] == source.replace(
        b"#shown", b"#shownref"
    )


def test_structural_revalidation_rejects_substituted_backlink() -> None:
    base, tx = _review_anchor_change()
    replacement = b"Intro.\n\nOutro.\n\n[Later](guide.md#shown)\n"
    live = Snapshot(dict(base.files) | {PurePosixPath("index.md"): replacement})
    with raises_conflict(Reason.AMBIGUOUS):
        tx.revalidate(live)


@pytest.mark.parametrize("scope", [UpdateScope.BODY, UpdateScope.ALL])
def test_revalidation_refuses_new_semantic_anchor_change(scope: UpdateScope) -> None:
    guide = PurePosixPath("guide.md")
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
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(live)


def test_reorder_duplicate_slugs_preserves_both_original_targets() -> None:
    path = PurePosixPath("guide.md")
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
    assert publish(live, prepare_undo(committed, live).inverse).files == base.files


def test_remove_target_warns_but_refuses_silent_duplicate_switch() -> None:
    path = PurePosixPath("guide.md")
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
    with raises_conflict(Reason.AMBIGUOUS):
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


def test_file_link_chains_a_document_update_and_a_closing_definition_update() -> None:
    path = PurePosixPath("index.md")
    base = Snapshot({path: b"[one](a.md)\n\n[ref]: a.md\n"})
    first = Update(
        target=path_to_vfs(path), scope=UpdateScope.FILE_LINK, old="a.md", new="b.md"
    )
    second = Update(
        target=path_to_vfs(path).child("@references"),
        scope=UpdateScope.FILE_LINK,
        old="b.md",
        new="c.md",
    )
    tx, _ = plan(base, (first, second))
    committed, applied = commit(base, tx)
    assert applied.files[path] == b"[one](b.md)\n\n[ref]: c.md\n"
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_file_link_update_stays_inside_each_inline_block() -> None:
    path = PurePosixPath("index.md")
    literal = (
        b"[x\n# Heading](a.md)\n\n"
        b"[y\n```\nexample\n```\n](a.md)\n\n"
        b'[z](a.md\n# Heading)\n\n[title](a.md "open\n# Heading")\n\n'
    )
    base = Snapshot({path: literal + b"[multi\nline](a.md)\n"})
    update = Update(
        target=path_to_vfs(path), scope=UpdateScope.FILE_LINK, old="a.md", new="b.md"
    )
    tx, _ = plan(base, (update,))
    committed, applied = commit(base, tx)
    assert applied.files[path] == literal + b"[multi\nline](b.md)\n"
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_file_link_update_resolves_relative_spellings_and_preserves_query() -> None:
    path = PurePosixPath("docs/index.md")
    source = b"[One](foo.md) [Two](./foo.md?x=1) [Three](../docs/foo.md#setup) [Other](../foo.md)\n\n`[Code](foo.md)`\n"
    base = Snapshot({path: source, PurePosixPath("docs/foo.md"): b"## Setup\n"})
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
    donor, receiver = (
        PurePosixPath("docs/guide.md"),
        PurePosixPath("docs/tutorials/setup.md"),
    )
    source = b"## Setup\n\n[Image](../assets/icon.png) [Other](#usage)\n\n## Usage\n\nUse it.\n"
    base = Snapshot({donor: source, PurePosixPath("assets/icon.png"): b"image"})
    copy = Insert(
        content=path_to_vfs(donor).child(VfsPathPart.heading("Setup", 2)),
        destination=VfsDestination(path_to_vfs(receiver)),
    )
    _tx, tx_cand = plan(base, (copy,), repair_links=True)
    assert (
        publish(base, tx_cand).files[receiver]
        == b"## Setup\n\n[Image](../../assets/icon.png) [Other](../guide.md#usage)\n\n"
    )


def test_extraction_repairs_heading_link_and_backlink_to_generated_slug() -> None:
    guide, index, asset = (
        PurePosixPath("guide.md"),
        PurePosixPath("index.md"),
        PurePosixPath("asset.md"),
    )
    directory = PurePosixPath("docs")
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
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(late)
    committed, applied = commit(base, tx)
    assert (
        applied.files[directory / "notes-1.md"]
        == b"### [Notes](../asset.md)\n\nSecond.\n"
    )
    assert applied.files[index] == b"[Second](docs/notes-1.md#notes)\n"
    assert (
        publish(applied, prepare_undo(committed, applied).inverse).files == base.files
    )


def test_section_transfer_rejects_late_unreviewed_repairs() -> None:
    donor, target, readme = (
        PurePosixPath("guide.md"),
        PurePosixPath("setup.md"),
        PurePosixPath("README.md"),
    )
    base = Snapshot({donor: b"## Setup\n\nInstructions.\n", readme: b"Index.\n"})
    move = Move(
        source=path_to_vfs(donor).child(VfsPathPart.heading("Setup", 2)),
        destination=VfsDestination(path_to_vfs(target)),
    )
    tx, _ = plan(base, (move,), repair_links=True)
    edited = Snapshot(dict(base.files) | {readme: b"[Late](guide.md#setup)\n"})
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(edited)
    committed, live = commit(base, tx)
    edited = Snapshot(dict(live.files) | {readme: b"[Late](setup.md#setup)\n"})
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, edited)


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
    path, target = PurePosixPath("guide.md"), PurePosixPath("old.md")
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
    committed, live = commit(base, tx)
    assert live.files[path] == metadata + b"[Intro](new.md)" + eol + b"# Visible" + eol
    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse) == base


@pytest.mark.parametrize("relocate", [False, True], ids=["explicit", "repair"])
def test_link_updates_retry_after_headings_become_duplicates(*, relocate: bool) -> None:
    page, old, new = map(PurePosixPath, ("page.md", "old.md", "new.md"))
    text = b"# [Topic](old.md)\n\n[More](old.md)\n\n" * 2
    base = Snapshot({page: text, old: b"# Target\n"})
    op = (
        move_file(old, new)
        if relocate
        else Update(
            target=path_to_vfs(page),
            scope=UpdateScope.FILE_LINK,
            old="old.md",
            new="new.md",
        )
    )
    tx, _ = plan(base, (op,))
    committed, live = commit(base, tx)
    assert live.files[page] == text.replace(b"old.md", b"new.md")
    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_file_link_retry_and_undo_require_a_live_reviewed_link() -> None:
    path = PurePosixPath("guide.md")
    base = Snapshot({path: b"Prior\n[Use](old.md)\n"})
    op = Update(
        target=path_to_vfs(path),
        scope=UpdateScope.FILE_LINK,
        old="old.md",
        new="new.md",
    )
    tx, _ = plan(base, (op,))
    committed, live = commit(base, tx)
    assert live.files[path] == b"Prior\n[Use](new.md)\n"
    shifted = Snapshot({path: b"Intro.\n\nPrior\n[Use](new.md)\n"})
    committed.verify_applied(shifted)
    assert publish(shifted, prepare_undo(committed, shifted).inverse).files[path] == (
        b"Intro.\n\nPrior\n[Use](old.md)\n"
    )
    edited = Snapshot({path: b"Prior\n\n```markdown\n[Use](new.md)\n```\n"})
    with raises_conflict(Reason.MODIFIED):
        committed.verify_applied(edited)
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, edited)


def test_document_splice_shifts_unedited_reference_inside_a_body() -> None:
    path = PurePosixPath("guide.md")
    source = b"## First\n\nEnd.\n\n## Next\n\n[Ref](target.md)\n"
    base = Snapshot({path: source, PurePosixPath("target.md"): b"# Target\n"})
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
    assert publish(live, prepare_undo(committed, live).inverse).files == base.files


def test_heading_repair_uses_the_previously_relocated_link_source() -> None:
    guide, original, relocated = (
        PurePosixPath("guide.md"),
        PurePosixPath("a.md"),
        PurePosixPath("b.md"),
    )
    base = Snapshot({guide: b"# Guide\n", original: b"[Read](guide.md#guide)\n"})
    rename = Update(
        target=VfsPath.parse("guide.md/# Guide"),
        scope=UpdateScope.HEADING,
        old="Guide",
        new="Notes",
    )
    tx, _ = plan(base, (move_file(original, relocated), rename))
    committed, applied = commit(base, tx)
    assert applied.files[relocated] == b"[Read](guide.md#notes)\n"
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_document_splice_skips_reference_index_per_contract() -> None:
    path = PurePosixPath("guide.md")
    other = PurePosixPath("other.md")
    source = b"## First\n\nEnd.\n\n## Next\n\n[Ref](target.md)\n"
    base = Snapshot(
        {path: source, PurePosixPath("target.md"): b"# Target\n", other: b"# Other\n"}
    )
    operation = Update(
        target=path_to_vfs(path),
        scope=UpdateScope.ALL,
        old="End.\n\n## Next\n\n",
        new="End.\n\n## Next\n\n```\n",
    )
    reader = CountingReader(base)
    tx, _ = plan(reader, (operation,))
    assert other not in reader.read
    committed, live = commit(base, tx)
    assert b"```\n[Ref](target.md)" in live.files[path]
    assert publish(live, prepare_undo(committed, live).inverse).files == base.files


def test_case_only_directory_rename_repairs_descendant_links() -> None:
    base = Snapshot(
        {
            PurePosixPath("docs/guide.md"): b"# Guide\n",
            PurePosixPath("index.md"): b"See [Guide](docs/guide.md).\n",
        }
    )
    tx, _ = plan(
        base,
        (move_file(PurePosixPath("docs"), PurePosixPath("Docs")),),
        repair_links=True,
    )
    committed, live = commit(base, tx)
    assert live.files[PurePosixPath("index.md")] == b"See [Guide](Docs/guide.md).\n"
    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse).files == base.files


@pytest.mark.parametrize(
    ("section", "expect_warning"),
    [
        ("## Code", False),
        ("## Ref", True),
        ("## Img", True),
        ("## Inline", False),
        ("## Local", False),
        ("## Parent/### Mixed", True),
        (r"## \[shortcut\]", True),
    ],
    ids=["code", "ref", "img", "inline", "local-definition", "nested-mixed", "heading"],
)
def test_split_reference_warning_tracks_parsed_reference_links_only(
    section: str, expect_warning: bool
) -> None:
    base = Snapshot(
        {
            PurePosixPath("a.md"): (
                b"# A\n\n## Code\n\n`matrix[i][j]`\n\n"
                b"## Ref\n\nSee [shortcut].\n\n"
                b"## Img\n\n![pic][shortcut]\n\n"
                b"## Inline\n\n[link](b.md) ![pic](b.md)\n\n"
                b"## Local\n\n[local]\n\n[local]: b.md\n\nEnd of local notes.\n\n"
                b"## Parent\n\n### Mixed\n\n[link](b.md) and [shortcut].\n\n"
                b"## [shortcut]\n\n"
                b"## Footer\n\n[shortcut]: b.md\n"
            ),
            PurePosixPath("b.md"): b"# B\n",
        }
    )
    _tx, tx_cand = plan(
        base,
        (
            Move(
                source=VfsPath.parse(f"a.md/# A/{section}"),
                destination=VfsDestination.parse("b.md"),
            ),
        ),
    )
    has_warning = any("reference definition" in w for w in tx_cand.effects.warnings)
    assert has_warning is expect_warning


@pytest.mark.parametrize(
    "context",
    [UpdateContext(), UpdateContext(before="NOPE")],
    ids=["empty", "nonempty"],
)
def test_file_link_with_context_raises_invalid_operation(
    context: UpdateContext,
) -> None:
    base = Snapshot(
        {PurePosixPath("a.md"): b"See [B](b.md).\n", PurePosixPath("b.md"): b"# B\n"}
    )
    with raises_input(InputErrorCode.INVALID_OPERATION):
        plan(
            base,
            (
                Update(
                    target=VfsPath.parse("a.md"),
                    scope=UpdateScope.FILE_LINK,
                    old="b.md",
                    new="c.md",
                    context=context,
                ),
            ),
        )


def test_merge_plain_link_preserves_unencoded_unicode_slug_consistently() -> None:
    base = Snapshot(
        {
            PurePosixPath("donor.md"): "# Café\n\nBody.\n".encode(),
            PurePosixPath("recv.md"): b"# Guide\n\nIntro.\n",
            PurePosixPath(
                "index.md"
            ): b"See [Cafe](donor.md) and [Ref](donor.md#caf\xc3\xa9).\n",
        }
    )
    _tx, tx_cand = plan(
        base,
        (move_file(PurePosixPath("donor.md"), PurePosixPath("recv.md")),),
        repair_links=True,
    )
    assert (
        publish(base, tx_cand).files[PurePosixPath("index.md")]
        == "See [Cafe](recv.md) and [Ref](recv.md#café).\n".encode()
    )


@pytest.mark.parametrize("destination", ["guide.md", "guide.md/# Guide"])
def test_literal_insert_without_anchor_shift_reads_only_receiver_for_preview(
    destination: str,
) -> None:
    guide, unrelated = PurePosixPath("guide.md"), PurePosixPath("unrelated.md")
    base = Snapshot({guide: b"# Guide\n", unrelated: b"[Broken](missing.md)\n"})
    reader = CountingReader(base)
    insert = Insert(content="## Added\n", destination=VfsDestination.parse(destination))

    pending, candidate = plan(reader, (insert,))

    assert set(reader.read) == {guide}
    assert not candidate.effects.warnings
    preview = CountingReader(base)
    pending.replay(preview)
    assert set(preview.read) == {guide}

    applying = CountingReader(base)
    validated = pending.revalidate(applying)
    assert set(applying.read) == {guide, unrelated}
    _, live = commit_validated(base, validated)
    assert live.files[guide].endswith(b"## Added\n")


def test_insert_anchor_shift_repairs_links_by_default() -> None:
    """Insert shifting a heading slug triggers on-demand link repair with default Step.repair_links."""
    from mdrefit import engine
    from mdrefit.domain.intents import Step
    from mdrefit.storage.filesystem import FileSystem

    guide, index = PurePosixPath("guide.md"), PurePosixPath("index.md")
    base = Snapshot(
        {
            guide: b"# Guide\n\n## Notes\n\nOriginal.\n",
            index: b"See [Notes](guide.md#notes).\n",
        }
    )
    planned = engine.plan(
        FileSystem(base),
        (
            Step(
                operation=Insert(
                    content="## Notes\n\nInserted.\n",
                    destination=VfsDestination(
                        path_to_vfs(guide).child(VfsPathPart.heading("Guide", 1)),
                        before=VfsPathPart.heading("Notes", 2),
                    ),
                )
            ),
        ),
    )
    assert not isinstance(planned, engine.NoopResult)
    tx, _, _ = planned
    committed, live = commit(base, tx)
    assert live.files[index] == b"See [Notes](guide.md#notes-1).\n"
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_commonmark_titled_and_angle_links_rebase_with_angle_wrapping() -> None:
    """F07: Titled/angle inline links and definitions parse and wrap spaced targets in <...>."""
    old_doc = PurePosixPath("old.md")
    index = PurePosixPath("index.md")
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
    tx, _ = plan(base, (move_file(old_doc, PurePosixPath("my guide.md")),))
    committed, live = commit(base, tx)
    assert live.files[index] == (
        b'[Inline](<my guide.md> "My Title")\n'
        b"[Angle](<my guide.md>)\n"
        b"[Ref][r]\n\n"
        b'[r]: <my guide.md> "Ref Title"\n'
    )
    undone = publish(live, prepare_undo(committed, live).inverse)
    assert undone.files == base.files


def test_moving_file_repairs_outer_linked_image_badge() -> None:
    """R03: Relocating a badge's target repairs the outer link while leaving the image intact."""
    old_doc = PurePosixPath("docs/guide.md")
    new_doc = PurePosixPath("guides/guide.md")
    readme = PurePosixPath("README.md")
    base = Snapshot(
        {
            old_doc: b"# Guide\n",
            PurePosixPath("img.png"): b"png",
            readme: b"[![Badge](img.png)](docs/guide.md)\n",
        }
    )
    tx, _ = plan(base, (move_file(old_doc, new_doc),))
    committed, live = commit(base, tx)
    assert live.files[readme] == b"[![Badge](img.png)](guides/guide.md)\n"
    undone = publish(live, prepare_undo(committed, live).inverse)
    assert undone.files[readme] == base.files[readme]
