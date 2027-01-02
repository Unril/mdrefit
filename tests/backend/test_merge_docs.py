"""Document merge lifecycle, ownership reversal, H6 bounds, and endpoint guards."""

from functools import partial
from pathlib import PurePosixPath

import pytest

from mdrefit import common
from mdrefit.domain.changes import (
    ConsumedDocument,
    PhysicalAction,
)
from mdrefit.domain.intents import Insert, Move, Update, UpdateScope
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.errors import (
    Reason,
    StorageErrorCode,
)
from mdrefit.storage.batch import WriteDependency
from mdrefit.storage.filesystem import FileSystem, Snapshot
from mdrefit.storage.workspace import path_to_vfs
from tests.assertions import raises_conflict, raises_storage

from .support import commit, commit_validated, move_file, plan, prepare_undo, publish


@pytest.mark.parametrize(
    ("receiver", "donor", "expected"),
    [
        (
            b"# Existing\n",
            b"# One\n\n- first\n- second\n",
            b"# One\n\n- first\n- second\n",
        ),
        (b"# Existing\n", b"*Title*\n===\n", b"# *Title*\n"),
        (b"Existing\n===\n", b"# *Title*\n", b"*Title*\n=======\n"),
        (b"Existing\n===\n", b"# - item\n", b"# - item\n"),
    ],
)
def test_merge_conforms_safe_headings_and_undo(
    receiver: bytes, donor: bytes, expected: bytes
) -> None:
    source, target = PurePosixPath("source.md"), PurePosixPath("target.md")
    base = Snapshot({source: donor, target: receiver})
    tx, _ = plan(base, (move_file(source, target),))
    committed, applied = commit(base, tx)
    assert (
        applied.files[target]
        == receiver + (b"\n" if not expected.startswith(b"#") else b"") + expected
    )
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_merge_reuses_titles_under_different_parents_and_renumbers_siblings() -> None:
    source, target = PurePosixPath("source.md"), PurePosixPath("target.md")
    receiver = b"# Guide\n\n## Setup\n\n### Notes\n\nOriginal.\n\n"
    donor = (
        b"### Notes\n\nMore.\n\n"
        b"## Usage\n\n### Notes\n\nExample.\n\n"
        b"## Setup\n\n### Notes\n\nAppendix.\n\n"
        b"## Index\n"
    )
    base = Snapshot({source: donor, target: receiver})
    tx, _ = plan(base, (move_file(source, target),))
    committed, applied = commit(base, tx)
    assert applied.files == {target: receiver + donor}
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_merge_retry_and_undo_reject_changed_donor_body() -> None:
    donor, receiver = PurePosixPath("notes.md"), PurePosixPath("guide.md")
    base = Snapshot({donor: b"# Donor\n\nOriginal.\n", receiver: b"# Guide\n"})
    tx, _ = plan(base, (move_file(donor, receiver),))
    committed, applied = commit(base, tx)
    edited = Snapshot(
        {receiver: applied.files[receiver].replace(b"Original.", b"Changed.")}
    )

    for check in (committed.verify_applied, partial(prepare_undo, committed)):
        with raises_conflict(Reason.MODIFIED):
            check(edited)


def test_eof_terminated_frontmatter_merge_onto_nonempty_body_and_undo() -> None:
    """Merging EOF-terminated frontmatter onto a nonempty body appends LF and round-trips."""
    base = Snapshot(
        {
            PurePosixPath("donor.md"): b"---\na: 1\n---",
            PurePosixPath("recv.md"): b"# Body\n",
        }
    )
    tx, _ = plan(
        base, (move_file(PurePosixPath("donor.md"), PurePosixPath("recv.md")),)
    )
    committed, applied = commit(base, tx)
    assert applied.files[PurePosixPath("recv.md")] == b"---\na: 1\n---\n# Body\n"
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_merge_donor_frontmatter_with_preamble_avoids_triple_newline() -> None:
    """F07: Merging a frontmatter donor with preamble text does not insert a triple newline."""
    donor, receiver = PurePosixPath("donor.md"), PurePosixPath("recv.md")
    donor_raw = b"---\ntitle: Guide\n---\n\nPreamble.\n\n# One\n\nA.\n\n# Two\n\nB.\n"
    base = Snapshot({donor: donor_raw, receiver: b"# Recv\n"})
    tx, _ = plan(base, (move_file(donor, receiver),))
    committed, applied = commit(base, tx)
    text = applied.files[receiver].decode()
    assert (
        text
        == "---\ntitle: Guide\n---\n# Recv\n\nPreamble.\n\n# One\n\nA.\n\n# Two\n\nB.\n"
    )
    restored = publish(applied, prepare_undo(committed, applied).inverse)
    assert restored.files[donor] == donor_raw


def test_plan_rejects_mismatched_merge_donor_text() -> None:
    """plan() rejects a merge when the donor file changes between staging and batch verification."""
    donor, receiver = PurePosixPath("donor.md"), PurePosixPath("recv.md")
    reads = 0

    class _ShiftingDonorSession(FileSystem):
        def read_physical_text(self, path: PurePosixPath) -> str:
            nonlocal reads
            if path == donor:
                reads += 1
                if reads > 1:
                    return "# Stale\n"
            return super().read_physical_text(path)

    with raises_conflict(Reason.MODIFIED):
        plan(
            _ShiftingDonorSession(
                Snapshot({donor: b"# Expected\n", receiver: b"# Recv\n"})
            ),
            (move_file(donor, receiver),),
        )
    assert reads >= 2


def test_equal_donors_count_separately_but_share_identical_splices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    donor = "café\r\n\nend".encode()
    base = Snapshot(
        {
            PurePosixPath("a.md"): donor,
            PurePosixPath("b.md"): donor,
            PurePosixPath("x.md"): b"",
            PurePosixPath("y.md"): b"",
        }
    )
    moves = (
        move_file(PurePosixPath("a.md"), PurePosixPath("x.md")),
        move_file(PurePosixPath("b.md"), PurePosixPath("y.md")),
    )
    # Two verbatim donors plus one distinct nonempty receiver fragment.
    budget = 2 * len(donor) + len("café\n\nend".encode())
    monkeypatch.setattr(common, "MAX_UNDO_PAYLOAD_BYTES", budget)
    plan(base, moves, repair_links=False)
    monkeypatch.setattr(common, "MAX_UNDO_PAYLOAD_BYTES", budget - 1)
    with raises_storage(StorageErrorCode.FILE_TOO_LARGE):
        plan(base, moves, repair_links=False)


@pytest.mark.parametrize(
    ("destination", "receiver_text", "owned"),
    [
        (
            "handbook.md",
            b"# Handbook\n\nKept.\n",
            b"# Notes\n\n#### Detail\n\nKeep  \nLast",
        ),
        (
            "handbook.md/# Handbook/## Parent",
            b"# Handbook\n\n## Parent\n\nKept.\n",
            b"### Notes\n\n###### Detail\n\nKeep  \nLast",
        ),
        ("handbook.md", b"", b"Notes\n=====\n\n#### Detail\n\nKeep  \nLast"),
    ],
    ids=["enclosing-title", "explicit-parent", "empty-receiver"],
)
def test_document_merge_preserves_format_and_reverses_ownership(
    destination: str, receiver_text: bytes, owned: bytes
) -> None:
    donor, receiver = PurePosixPath("notes.md"), PurePosixPath("handbook.md")
    original = b"\xef\xbb\xbfNotes\r\n=====\r\n\r\n#### Detail\r\n\r\nKeep  \r\nLast"
    metadata = b"---\ntitle: Keep\n---\n\n" if receiver_text else b""
    base = Snapshot({donor: original, receiver: metadata + receiver_text})
    move = Move(
        source=path_to_vfs(donor),
        destination=VfsDestination(VfsPath.parse(destination)),
    )
    tx, _ = plan(base, (move,))
    repaired = Snapshot(
        dict(base.files) | {donor: original.replace(b"Last", b"Changed")}
    )
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(repaired)
    mixed = Snapshot(dict(base.files) | {donor: original.replace(b"\r\n", b"\n", 1)})
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(mixed)
    mixed_tx, _ = plan(mixed, (move,))
    mixed_committed, mixed_applied = commit(mixed, mixed_tx)
    assert mixed_applied.files == {receiver: metadata + receiver_text + owned}
    restored = publish(
        mixed_applied, prepare_undo(mixed_committed, mixed_applied).inverse
    )
    assert restored.files == mixed.files
    assert (
        commit(restored, mixed_committed.as_pending())[1].files == mixed_applied.files
    )
    with raises_conflict(Reason.MODIFIED):
        mixed_tx.revalidate(base)
    format_changed = Snapshot(
        dict(base.files) | {donor: original.replace(b"\r\n", b"\n")}
    )
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(format_changed)
    validated = tx.revalidate(base)
    transfer = next(
        change
        for change in validated.candidate.effects.write_set
        if isinstance(change, ConsumedDocument)
    )
    assert transfer.action == PhysicalAction.REMOVE
    assert transfer.path == path_to_vfs(donor)
    assert transfer.receiver == path_to_vfs(receiver)
    assert transfer.text == original.decode("utf-8-sig").replace("\r\n", "\n")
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
    committed, applied = commit_validated(base, validated)
    assert applied.files == {receiver: metadata + receiver_text + owned}
    committed.verify_applied(applied)
    inverse = prepare_undo(committed, applied).inverse
    assert inverse.batch.dependencies == (
        WriteDependency(donor=receiver, receiver=donor),
    )
    assert publish(applied, inverse) == base
    for recreated in (original, b"\xff"):
        occupied = Snapshot(dict(applied.files) | {donor: recreated})
        for check in (committed.verify_applied, partial(prepare_undo, committed)):
            with raises_conflict(Reason.OCCUPIED):
                check(occupied)


def test_merge_restores_mixed_donor_edited_in_prior_step() -> None:
    donor, receiver = PurePosixPath("notes.md"), PurePosixPath("handbook.md")
    base = Snapshot({donor: b"First.\r\n\nLast.", receiver: b"Old.\n"})
    update = Update(
        target=path_to_vfs(donor), scope=UpdateScope.BODY, old="Last", new="Changed"
    )
    tx, _ = plan(base, (update, move_file(donor, receiver)))
    committed, applied = commit(base, tx)
    assert applied.files == {receiver: b"Old.\n\nFirst.\n\nChanged."}
    restored = publish(applied, prepare_undo(committed, applied).inverse)
    assert restored.files == base.files


def test_document_merge_preserves_unrelated_receiver_edits_and_refuses_a_changed_root() -> (
    None
):
    donor, receiver, index = (
        PurePosixPath("notes.md"),
        PurePosixPath("handbook.md"),
        PurePosixPath("index.md"),
    )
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
    assert applied.files[receiver] == live.files[receiver] + b"Plain donor text."
    assert applied.files[index] == b"See [Notes](handbook.md).\n"
    independent = Snapshot(
        dict(applied.files)
        | {receiver: applied.files[receiver].replace(b"Before.", b"After.")}
    )
    committed.verify_applied(independent)
    assert publish(independent, prepare_undo(committed, independent).inverse).files == {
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
    for check in (committed.verify_applied, partial(prepare_undo, committed)):
        with raises_conflict(Reason.AMBIGUOUS):
            check(changed)


def test_merge_donor_prose_into_unterminated_frontmatter_round_trips() -> None:
    """Merging preamble prose into unterminated frontmatter adds at most one LF."""
    receiver = PurePosixPath("receiver.md")
    donor = PurePosixPath("donor.md")
    base = Snapshot({receiver: b"---\ntitle: Hi\n---", donor: b"Preamble.\n"})
    tx, _ = plan(base, (move_file(donor, receiver),))

    committed, applied = commit(base, tx)
    committed.verify_applied(applied)

    assert applied.files[receiver] == b"---\ntitle: Hi\n---\nPreamble.\n"
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_merge_appended_prose_undo_ignores_unrelated_substring() -> None:
    """Appended donor prose replays exactly even when another edit repeats the text."""
    receiver = PurePosixPath("receiver.md")
    donor = PurePosixPath("donor.md")
    base = Snapshot(
        {
            receiver: b"# Receiver\n\nOriginal.\n\n",
            donor: b"Shared donor note.\n",
        }
    )
    tx, _ = plan(base, (move_file(donor, receiver),))
    committed, applied = commit(base, tx)
    drifted = Snapshot(
        {
            receiver: applied.files[receiver].replace(
                b"Original.\n", b"Mentions Shared donor note.\n\nOriginal.\n"
            ),
        }
    )

    committed.verify_applied(drifted)
    undone = publish(drifted, prepare_undo(committed, drifted).inverse)

    assert undone.files[receiver] == (
        b"# Receiver\n\nMentions Shared donor note.\n\nOriginal.\n\n"
    )
    assert undone.files[donor] == b"Shared donor note.\n"


def test_document_merge_rejects_deep_tree_exceeding_h6() -> None:
    donor, receiver, index = (
        PurePosixPath("levels.md"),
        PurePosixPath("handbook.md"),
        PurePosixPath("index.md"),
    )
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
        destination=VfsDestination.parse("handbook.md/# Handbook/## Parent"),
    )
    with raises_conflict(Reason.CONSTRAINT):
        plan(base, (move,), repair_links=True)


@pytest.mark.parametrize(
    ("source", "destination", "receiver_text"),
    [
        (b"- # Notes\n\n  Body.\n", "handbook.md", b"# Handbook\n"),
        (b"# Notes\n\n- ## Two\n", "handbook.md", b"# Handbook\n"),
        (b"# Notes\n", "notes.md/# Notes", b"# Handbook\n"),
    ],
    ids=[
        "list-embedded-root",
        "list-embedded-child",
        "merge-into-self",
    ],
)
def test_document_merge_refuses_unsafe_endpoints(
    source: bytes, destination: str, receiver_text: bytes
) -> None:
    base = Snapshot(
        {PurePosixPath("notes.md"): source, PurePosixPath("handbook.md"): receiver_text}
    )
    move = Move(
        source=VfsPath.parse("notes.md"),
        destination=VfsDestination(VfsPath.parse(destination)),
    )
    with raises_conflict(Reason.CONSTRAINT):
        plan(base, (move,))


@pytest.mark.parametrize(
    ("receiver", "donor", "destination", "line"),
    [
        pytest.param(
            b"# Guide\n\n",
            b"## One\n\n> ~~~py\n> code\n## Two\n",
            "guide.md",
            5,
            id="between-donor-sections",
        ),
        pytest.param(
            b"# Guide\n\n10. ## Note\n\n    ~~~\n    code\n",
            b"# Next\n",
            "guide.md",
            5,
            id="list-indentation-in-receiver",
        ),
        pytest.param(
            b"# Guide\n\n## Last\n\n# Later\n",
            b"### Topic\n\n~~~\ncode\n",
            "guide.md/# Guide/## Last",
            3,
            id="before-ancestor-sibling",
        ),
        pytest.param(
            b"# Guide\n\n[doc]: other.md\n",
            b"## Topic\n\n~~~\ncode\n",
            "guide.md/# Guide",
            3,
            id="before-closing-definitions",
        ),
    ],
)
def test_merge_refuses_open_fence_before_following_content(
    receiver: bytes, donor: bytes, destination: str, line: int
) -> None:
    """Report the fence in the growing receiver or the incoming section being checked."""
    base = Snapshot(
        {PurePosixPath("notes.md"): donor, PurePosixPath("guide.md"): receiver}
    )
    move = Move(
        source=VfsPath.parse("notes.md"),
        destination=VfsDestination.parse(destination),
    )
    with raises_conflict(
        Reason.CONSTRAINT, match=rf"unclosed code fence \(line {line}\)"
    ):
        plan(base, (move,))


def test_document_merge_with_repair_links_false_revalidates_cleanly() -> None:
    base = Snapshot(
        {
            PurePosixPath("donor.md"): b"# Donor\n\nBody.\n",
            PurePosixPath("recv.md"): b"# Guide\n\nIntro.\n",
            PurePosixPath("other.md"): b"See [Donor](donor.md).\n",
        }
    )
    tx, _ = plan(
        base,
        (move_file(PurePosixPath("donor.md"), PurePosixPath("recv.md")),),
        repair_links=False,
    )
    committed, live = commit(base, tx)
    assert (
        live.files[PurePosixPath("other.md")] == base.files[PurePosixPath("other.md")]
    )
    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse).files == base.files


@pytest.mark.parametrize(
    ("metadata", "old", "new", "expected"),
    [
        (
            "---",
            "keep: one # stored\nactive: null\n",
            "active: {name: ready}\nadded: null\n",
            "keep: one # stored\nactive: {name: ready}\nadded: null\n",
        ),
        (
            "+++",
            'keep = "one" # stored\n[state]\nold = 1\n',
            "added = 42\n[state]\nready = true\n",
            'keep = "one" # stored\nadded = 42\n[state]\nready = true\n',
        ),
    ],
)
def test_merge_changes_only_owned_keys_on_undo(
    metadata: str,
    old: str,
    new: str,
    expected: str,
) -> None:
    donor, receiver = PurePosixPath("donor.md"), PurePosixPath("guide.md")

    def encoded(text: str, body: str) -> bytes:
        return f"{metadata}\n{text}{metadata}\n{body}".encode()

    base = Snapshot({donor: encoded(new, "New.\n"), receiver: encoded(old, "Old.\n")})
    tx, _ = plan(base, (move_file(donor, receiver),))
    committed, applied = commit(base, tx)
    assert applied.files == {receiver: encoded(expected, "Old.\n\nNew.\n")}
    independent = Snapshot(
        {receiver: applied.files[receiver].replace(b"one", b"unrelated edit")}
    )
    restored = publish(independent, prepare_undo(committed, independent).inverse)
    assert restored.files[receiver] == base.files[receiver].replace(
        b"one", b"unrelated edit"
    )
    assert restored.files[donor] == base.files[donor]
    changed = Snapshot(
        {receiver: applied.files[receiver].replace(b"ready", b"changed")}
    )
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, changed)


def test_folder_append_reverses_nested_roots_and_prose_in_order() -> None:
    receiver = PurePosixPath("guide.md")
    base = Snapshot(
        {
            PurePosixPath("sources/a.md"): b"## One\n",
            PurePosixPath("sources/b.md"): b"Text.\n\n#### Deep\n",
            receiver: b"Intro.\n",
        }
    )
    tx, _ = plan(base, (move_file(PurePosixPath("sources"), receiver),))
    committed, applied = commit(base, tx)
    assert applied.files[receiver] == b"Intro.\n## One\n\nText.\n\n#### Deep\n"
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


@pytest.mark.parametrize(
    "metadata",
    [b"---\n- first\n- second\n---\n", b"+++\ntitle = 'Guide'\n+++\n"],
    ids=["non-mapping", "different-format"],
)
def test_merge_refuses_metadata_that_cannot_be_combined(metadata: bytes) -> None:
    donor, receiver = PurePosixPath("notes.md"), PurePosixPath("guide.md")
    base = Snapshot(
        {
            donor: metadata + b"# Notes\n",
            receiver: b"---\nowner: ops\n---\n# Guide\n",
        }
    )
    with raises_conflict(Reason.CONSTRAINT, match="frontmatter|Frontmatter"):
        plan(base, (move_file(donor, receiver),))


def test_repeated_frontmatter_donor_keys_reverse_to_initial_receiver_values() -> None:
    receiver = PurePosixPath("handbook.md")
    base = Snapshot(
        {
            PurePosixPath("notes/01.md"): b"---\nstatus: one\n---\n# First\n",
            PurePosixPath("notes/02.md"): b"---\nstatus: two\n---\n# Last\n",
            receiver: b"---\nstatus: original\n---\n# Receiver\n",
        }
    )
    tx, _ = plan(base, (move_file(PurePosixPath("notes"), receiver),))
    committed, applied = commit(base, tx)
    assert (
        applied.files[receiver]
        == b"---\nstatus: two\n---\n# Receiver\n# First\n# Last\n"
    )
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


@pytest.mark.parametrize(
    ("before", "incoming", "merged"),
    [
        pytest.param(
            b"---\n{owner:    'ops', status: draft} # keep\n---\n",
            b"---\n{status: live, expires: null}\n---\n",
            b"---\n{owner:    'ops', status: live, expires: null} # keep\n---\n",
            id="flow-yaml",
        ),
        pytest.param(
            b"+++\nowner = 'ops' # keep\n[build]\nold = 1\n+++\n",
            b"+++\nrelease = 2\n[build]\nnew = 2\n+++\n",
            b"+++\nowner = 'ops' # keep\nrelease = 2\n[build]\nnew = 2\n+++\n",
            id="toml-scalar-and-table",
        ),
    ],
)
def test_merge_undo_restores_replaced_keys_and_keeps_later_metadata(
    before: bytes, incoming: bytes, merged: bytes
) -> None:
    donor, receiver = PurePosixPath("notes.md"), PurePosixPath("guide.md")
    base = Snapshot({donor: incoming + b"# Notes\n", receiver: before + b"# Guide\n"})
    tx, _ = plan(base, (move_file(donor, receiver),))
    committed, applied = commit(base, tx)
    assert applied.files == {receiver: merged + b"# Guide\n# Notes\n"}
    edited = Snapshot({receiver: applied.files[receiver].replace(b"'ops'", b"'docs'")})
    committed.verify_applied(edited)
    restored = publish(edited, prepare_undo(committed, edited).inverse)
    assert restored.files == {
        donor: base.files[donor],
        receiver: base.files[receiver].replace(b"'ops'", b"'docs'"),
    }


@pytest.mark.parametrize(
    ("fence", "owner", "incoming", "drift", "key"),
    [
        ("---", "owner: ops", "expires: null\n", "", "expires"),
        (
            "---",
            "owner: ops",
            "build: {flags: [true]}\n",
            "build: {flags: [1]}\n",
            "build",
        ),
        (
            "+++",
            'owner = "ops"',
            "build = {flags = [true]}\n",
            "build = {flags = [1]}\n",
            "build",
        ),
        ("---", "owner: ops", "version: 1\n", "version: 1.0\n", "version"),
        ("+++", 'owner = "ops"', "version = 1\n", "version = 1.0\n", "version"),
        ("---", "owner: ops", "status: ready\n", "status: ready # added\n", "status"),
        (
            "---",
            "owner: ops",
            "status: |\n  ready\n",
            "status: | # added\n  ready\n",
            "status",
        ),
        ("+++", 'owner = "ops"', "version = 1\n", "version = 1 # added\n", "version"),
    ],
    ids=[
        "yaml-null-removed",
        "yaml-nested-bool",
        "toml-nested-bool",
        "yaml-int-float",
        "toml-int-float",
        "yaml-inline-comment",
        "yaml-block-comment",
        "toml-inline-comment",
    ],
)
def test_owned_frontmatter_key_drift_blocks_retry_and_undo(
    fence: str,
    owner: str,
    incoming: str,
    drift: str,
    key: str,
) -> None:
    donor, receiver = PurePosixPath("notes.md"), PurePosixPath("guide.md")
    base = Snapshot(
        {
            donor: f"{fence}\n{incoming}{fence}\n# Notes\n".encode(),
            receiver: f"{fence}\n{owner}\n{fence}\n# Guide\n".encode(),
        }
    )
    tx, _ = plan(base, (move_file(donor, receiver),))
    committed, applied = commit(base, tx)
    merged = applied.files[receiver]
    assert incoming.encode() in merged
    edited = Snapshot({receiver: merged.replace(incoming.encode(), drift.encode())})
    for check in (committed.verify_applied, partial(prepare_undo, committed)):
        with raises_conflict(Reason.MODIFIED, match=key):
            check(edited)


@pytest.mark.parametrize(
    ("fence", "adopted", "added"),
    [
        (b"---\n", b"status: ready\n", b"added: retained\n"),
        (b"+++\n", b"[build]\nversion = 1\n", b"[author]\nname = 'Sam'\n"),
    ],
    ids=["yaml-key", "toml-table"],
)
def test_frontmatter_adoption_preserves_later_receiver_keys_on_undo(
    fence: bytes, adopted: bytes, added: bytes
) -> None:
    receiver, donor = PurePosixPath("handbook.md"), PurePosixPath("notes.md")
    base = Snapshot({receiver: b"Old.\n", donor: fence + adopted + fence + b"New.\n"})
    tx, _ = plan(base, (move_file(donor, receiver),))
    committed, applied = commit(base, tx)
    assert applied.files[receiver].startswith(fence + adopted + fence)
    edited = Snapshot(
        {receiver: applied.files[receiver].replace(adopted, adopted + added)}
    )
    restored = publish(edited, prepare_undo(committed, edited).inverse)
    assert restored.files == {
        receiver: fence + added + fence + b"Old.\n",
        donor: base.files[donor],
    }


def test_chained_merges_verify_each_version_of_the_same_key() -> None:
    first, second, receiver = (
        PurePosixPath("one.md"),
        PurePosixPath("two.md"),
        PurePosixPath("guide.md"),
    )
    base = Snapshot(
        {
            first: b"---\nstatus: draft\n---\n# First\n",
            second: b"---\nstatus: ready\n---\n# Second\n",
            receiver: b"---\nowner: ops\n---\n# Guide\n",
        }
    )
    tx, _ = plan(base, (move_file(first, receiver), move_file(second, receiver)))
    committed, applied = commit(base, tx)
    merged = applied.files[receiver]
    assert b"status: ready" in merged
    edited = Snapshot({receiver: merged.replace(b"ops", b"ops # independent")})
    committed.verify_applied(edited)
    restored = publish(edited, prepare_undo(committed, edited).inverse)
    assert restored.files[receiver] == base.files[receiver].replace(
        b"ops", b"ops # independent"
    )
    with raises_conflict(Reason.MODIFIED, match="status"):
        committed.verify_applied(
            Snapshot({receiver: merged.replace(b"ready", b"draft")})
        )


def test_copy_document_rebases_only_the_appended_preamble() -> None:
    source, receiver = PurePosixPath("notes/intro.md"), PurePosixPath("guide.md")
    base = Snapshot(
        {
            source: b"See [chart](chart.png).\n",
            receiver: b"Old.\n",
            PurePosixPath("notes/chart.png"): b"image",
        }
    )
    copy = Insert(
        content=path_to_vfs(source), destination=VfsDestination(path_to_vfs(receiver))
    )
    tx, _ = plan(base, (copy,))
    committed, applied = commit(base, tx)
    assert applied.files[source] == base.files[source]
    assert applied.files[receiver] == b"Old.\n\nSee [chart](notes/chart.png).\n"
    assert publish(applied, prepare_undo(committed, applied).inverse) == base
