from itertools import product
from pathlib import Path

import pytest

from mdrefit.domain.changes import TextChange, TextSlice
from mdrefit.domain.documents import Document, Fragment, replace_document
from mdrefit.domain.edits import CharOffset
from mdrefit.domain.intents import (
    HunkConstraints,
    Insert,
    Move,
    Update,
    UpdateContext,
    UpdateScope,
)
from mdrefit.domain.matching import exact_position
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.engine import CommittedTransaction, plan
from mdrefit.errors import ConflictError, Reason
from mdrefit.storage.filesystem import FileSystem, Snapshot, path_to_vfs

from .support import commit, move_file, publish, snapshot_evidence
from .support import section_update as update


def snapshot(text: str) -> Snapshot:
    return Snapshot({Path("guide.md"): text.encode()})


@pytest.mark.parametrize(
    ("apply_order", "undo_order"), list(product([(0, 1), (1, 0)], repeat=2))
)
def test_independent_previews_in_one_body(
    apply_order: tuple[int, int], undo_order: tuple[int, int]
) -> None:
    base = snapshot(
        "## Installation\n\nUse SQLite with Python.\n\n## Configuration\n\nKeep this.\n"
    )
    transactions = (
        plan(base, (update("SQLite", "PostgreSQL"),))[0],
        plan(base, (update("Python", "Rust"),))[0],
    )
    live = base
    committed_list: list[CommittedTransaction] = []
    for i in apply_order:
        validated = transactions[i].revalidate(live)
        live = publish(live, validated.candidate)
        committed_list.append(
            validated.commit(snapshot_evidence(base, validated.candidate))
        )
    assert b"Use PostgreSQL with Rust." in live.files[Path("guide.md")]
    by_idx = dict(zip(apply_order, committed_list, strict=True))
    for i in undo_order:
        live = publish(live, by_idx[i].prepare_undo(live).inverse)
    assert live.files == base.files


def test_contextual_selection_and_gap() -> None:
    base = snapshot("## Installation\n\nfoo bar foo\n")
    with pytest.raises(ConflictError) as exc:
        plan(base, (update("foo", "bar", context=UpdateContext()),))
    assert exc.value.reason == Reason.AMBIGUOUS
    tx, tx_cand = plan(
        base, (update("foo", "bar", context=UpdateContext(after=" bar")),)
    )
    assert any(
        "1 existing destination occurrence" in warning
        for warning in tx_cand.effects.warnings
    )
    committed, live = commit(base, tx)
    assert live.files == snapshot("## Installation\n\nbar bar foo\n").files
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files
    base = snapshot("## Installation\n\na blue door\n")
    tx, tx_cand = plan(
        base,
        (update("blue ", "", context=UpdateContext(before="a ", after="door")),),
    )
    committed, live = commit(base, tx)
    assert live.files == snapshot("## Installation\n\na door\n").files
    with pytest.raises(ConflictError) as exc:
        committed.prepare_undo(snapshot("## Installation\n\na red door\n"))
    assert exc.value.reason == Reason.AMBIGUOUS
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files


def test_partial_satisfaction_rejected_and_conflicting_updates() -> None:
    base = snapshot("## Installation\n\nA A\n")
    tx, tx_cand = plan(base, (update("A", "B"),))
    live = snapshot("## Installation\n\nB A\n")
    assert tx_cand.effects.replacements == 2
    with pytest.raises(ConflictError) as exc:
        tx.revalidate(live)
    assert exc.value.reason == Reason.MODIFIED
    tx2, _ = plan(base, (update("A", "C"),))
    with pytest.raises(ConflictError) as exc2:
        tx2.revalidate(live)
    assert exc2.value.reason == Reason.MODIFIED


def test_retry_verifies_committed_scoped_outcomes() -> None:
    heading = "## Installation\n\n"
    base = snapshot(heading + "First: A.\n\nSecond: A.\n")
    tx, _ = plan(base, (update("A", "B"),))
    committed, applied = commit(base, tx)
    committed.verify_applied(applied)
    with pytest.raises(ConflictError) as exc:
        committed.verify_applied(snapshot(heading + "First: B.\n\nSecond: C.\n"))
    assert exc.value.reason == Reason.MODIFIED
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


@pytest.mark.parametrize(
    ("base_body", "drift_body", "warning_substr", "expected_reason"),
    [
        ("A\nA\nTail\n", "B\nTail\n", None, Reason.MODIFIED),
        (
            "B\nA\nTail\n",
            "B\nTail\n",
            "1 existing destination occurrence",
            Reason.MODIFIED,
        ),
        ("A\nA\nTail\n", "B\nOther B\nTail\n", None, Reason.AMBIGUOUS),
    ],
    ids=[
        "surviving-satisfied-line",
        "surviving-preexisting-destination",
        "two-owned-lines-matched-to-one",
    ],
)
def test_retry_and_undo_refuse_ambiguous_drift(
    base_body: str,
    drift_body: str,
    warning_substr: str | None,
    expected_reason: Reason,
) -> None:
    heading = "## Installation\n\n"
    preapply = snapshot(heading + base_body)
    tx, tx_cand = plan(preapply, (update("A", "B"),))
    if warning_substr is not None:
        assert any(warning_substr in w for w in tx_cand.effects.warnings)
    committed, applied = commit(preapply, tx)
    assert applied == snapshot(heading + "B\nB\nTail\n")
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == preapply

    drift = snapshot(heading + drift_body)
    with pytest.raises(ConflictError) as exc:
        committed.verify_applied(drift)
    assert exc.value.reason == expected_reason
    with pytest.raises(ConflictError) as exc:
        committed.prepare_undo(drift)
    assert exc.value.reason == expected_reason


@pytest.mark.parametrize("other", ["Other:\n", "Other:\nB\n"], ids=["removed", "kept"])
def test_explicit_context_distinguishes_owned_line_after_drift(other: str) -> None:
    heading = "## Installation\n\n"
    base = snapshot(heading + "Owned:\nA\nOther:\nB\n")
    tx, _ = plan(base, (update("A", "B", context=UpdateContext(before="Owned:\n")),))
    validated = tx.revalidate(base)
    applied = publish(base, validated.candidate)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base

    drift = snapshot(heading + f"Note.\n\nOwned:\nB\n{other}")
    committed.verify_applied(drift)
    assert publish(drift, committed.prepare_undo(drift).inverse) == snapshot(
        heading + f"Note.\n\nOwned:\nA\n{other}"
    )
    unrelated = snapshot(heading + "Owned:\nOther:\nB\n")
    with pytest.raises(ConflictError) as exc:
        committed.verify_applied(unrelated)
    assert exc.value.reason == Reason.AMBIGUOUS
    with pytest.raises(ConflictError) as exc:
        committed.prepare_undo(unrelated)
    assert exc.value.reason == Reason.AMBIGUOUS


@pytest.mark.parametrize("phase", ["retry", "undo"])
@pytest.mark.parametrize(
    ("base_body", "committed_body", "drift_body"),
    [
        ("B\nA\nX\nTail\n", "B\nB\nB\nTail\n", "B\nB\nTail\n"),
        ("A\nX\nTail\n", "B\nB\nTail\n", "B\nB\nB\nTail\n"),
    ],
    ids=["ambiguous-committed", "ambiguous-live"],
)
def test_exact_evidence_rejects_overlapping_candidates(
    phase: str, base_body: str, committed_body: str, drift_body: str
) -> None:
    heading = "## Installation\n\n"
    base = snapshot(heading + base_body)
    tx, _ = plan(base, (update("A\nX", "B\nB", context=UpdateContext()),))
    validated = tx.revalidate(base)
    applied = publish(base, validated.candidate)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    assert applied == snapshot(heading + committed_body)
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base

    verify = committed.verify_applied if phase == "retry" else committed.prepare_undo
    with pytest.raises(ConflictError) as exc:
        verify(snapshot(heading + drift_body))
    assert exc.value.reason == Reason.AMBIGUOUS


@pytest.mark.parametrize(
    "context",
    [UpdateContext(before="B\n"), UpdateContext(after="\nTail\n")],
    ids=["before", "after"],
)
def test_explicit_context_distinguishes_overlapping_candidates(
    context: UpdateContext,
) -> None:
    heading = "## Installation\n\n"
    base = snapshot(heading + "B\nA\nX\nTail\n")
    tx, _ = plan(base, (update("A\nX", "B\nB", context=context),))
    committed = commit(base, tx)[0]

    drift = snapshot(heading + "Note.\n\nB\nB\nB\nTail\n")
    committed.verify_applied(drift)
    assert publish(drift, committed.prepare_undo(drift).inverse) == snapshot(
        heading + "Note.\n\nB\nA\nX\nTail\n"
    )


def test_exact_evidence_rejects_a_unique_committed_match_at_the_wrong_offset() -> None:
    recorded = TextSlice(
        owner=VfsPath.parse("guide.md"),
        fragment=Fragment.BODY,
        source="B\nB\nB\nTail\n",
        start=CharOffset(0),
        value="B\nB",
    )
    with pytest.raises(ConflictError) as exc:
        exact_position("B\nB\nTail\n", recorded, UpdateContext(after="\nTail\n"))
    assert exc.value.reason == Reason.AMBIGUOUS


def test_scoped_substitution_keeps_nonoverlapping_spans() -> None:
    heading = "## Installation\n\n"
    base = snapshot(heading + "A A A\n")
    tx, _ = plan(base, (update("A A", "B"),))
    assert publish(base, tx.revalidate(base).candidate) == snapshot(heading + "B A\n")


def test_partial_apply_rejected_for_scoped_substitution() -> None:
    heading = "## Installation\n\n"
    tx, _ = plan(snapshot(heading + "First: A.\nSecond: A.\n"), (update("A", "B"),))
    preapply = snapshot(heading + "First: B.\nSecond: A.\n")
    with pytest.raises(ConflictError) as exc:
        tx.revalidate(preapply)
    assert exc.value.reason == Reason.MODIFIED


def test_completely_satisfied_scoped_substitution_rejects_pending_apply() -> None:
    heading = "## Installation\n\n"
    tx, _ = plan(snapshot(heading + "A A\n"), (update("A", "B"),))
    live = snapshot(heading + "B B\n")
    with pytest.raises(ConflictError) as exc:
        tx.revalidate(live)
    assert exc.value.reason in {Reason.MODIFIED, Reason.MISSING}


def test_partial_prose_satisfaction_rejected_and_offsets_tracked() -> None:
    heading = "## Installation\n\n"
    base = snapshot(heading + "Café uses Go, then Go and `BETA`.\n")
    tx, tx_cand = plan(base, (update("Go", "BETA", scope=UpdateScope.PROSE),))
    first, second = tx_cand.effects.write_set
    assert isinstance(first, TextChange)
    assert isinstance(second, TextChange)
    assert second.before.start == len("\nCafé uses Go, then ")
    assert second.after.start == len("\nCafé uses BETA, then ")
    assert first.before.source is second.before.source
    assert first.before.excluded is second.before.excluded
    assert first.after.source is second.after.source
    assert first.after.excluded is second.after.excluded
    preapply = snapshot(heading + "Café uses Go, then BETA and `BETA`.\n")
    with pytest.raises(ConflictError) as exc:
        tx.revalidate(preapply)
    assert exc.value.reason == Reason.MODIFIED
    committed, applied = commit(base, tx)
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


def test_scoped_reversal_after_rewrite_and_body_boundary() -> None:
    base = snapshot("## Installation\n\nSQLite\n\n### Advanced\n\nSQLite\n")
    tx, tx_cand = plan(base, (update("SQLite", "PostgreSQL"),))
    validated = tx.revalidate(base)
    assert (
        publish(base, validated.candidate).files
        == snapshot("## Installation\n\nPostgreSQL\n\n### Advanced\n\nSQLite\n").files
    )
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    live = snapshot(
        "## Installation\n\nOur PostgreSQL-inspired design.\n\n### Advanced\n\nSQLite\n"
    )
    with pytest.raises(ConflictError) as exc:
        committed.prepare_undo(live)
    assert exc.value.reason == Reason.MODIFIED

    tx, tx_cand = plan(
        base, (update("", "new ", context=UpdateContext(after="SQLite")),)
    )
    assert (
        publish(base, tx_cand).files
        == snapshot("## Installation\n\nnew SQLite\n\n### Advanced\n\nSQLite\n").files
    )


def test_ambiguous_partial_satisfaction_refused() -> None:
    base = snapshot("## Installation\n\naa\n")
    tx, _ = plan(base, (update("a", "aa"),))
    with pytest.raises(ConflictError) as exc:
        tx.revalidate(snapshot("## Installation\n\naaa\n"))
    assert exc.value.reason == Reason.MODIFIED


def test_new_sibling_and_scoped_prose_moved_into_code_refused() -> None:
    base = snapshot("## Installation\n\nSQLite\n")
    tx, _ = plan(base, (update("SQLite", "PostgreSQL", scope=UpdateScope.PROSE),))
    with pytest.raises(ConflictError) as exc:
        tx.revalidate(
            snapshot("## Installation\n\nSQLite\n\n## Installation\n\nOther.\n")
        )
    assert exc.value.reason == Reason.AMBIGUOUS
    with pytest.raises(ConflictError) as exc:
        tx.revalidate(snapshot("## Installation\n\n```\nSQLite\n```\n"))
    assert exc.value.reason in {Reason.MODIFIED, Reason.MISSING}
    committed = commit(base, tx)[0]
    with pytest.raises(ConflictError) as exc:
        committed.prepare_undo(snapshot("## Installation\n\n```\nPostgreSQL\n```\n"))
    assert exc.value.reason == Reason.MODIFIED


def test_literal_crossing_section_boundary_keeps_unrelated_edits() -> None:
    path = Path("guide.md")
    base = snapshot("## Installation\n\nFirst.\n\n## Usage\n\nSecond.\n")
    op = Update(
        target=path_to_vfs(path),
        scope=UpdateScope.ALL,
        old="First.\n\n## Usage\n\nSecond.",
        new="Changed first.\n\n## Usage\n\nChanged second.",
    )
    tx, _ = plan(base, (op,))
    committed, live = commit(base, tx)
    assert (
        live.files[path]
        == b"## Installation\n\nChanged first.\n\n## Usage\n\nChanged second.\n"
    )
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files


def test_retry_verifies_effect_and_undo_lifecycle() -> None:
    base = snapshot(
        "## Installation\n\na blue door\n\n## Configuration\n\nKeep this.\n"
    )
    tx, _ = plan(
        base,
        (update("blue ", "", context=UpdateContext(before="a ", after="door")),),
    )
    validated = tx.revalidate(base)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    changed = snapshot(
        "## Installation\n\na red door\n\n## Configuration\n\nKeep this.\n"
    )
    with pytest.raises(ConflictError) as exc:
        committed.verify_applied(changed)
    assert exc.value.reason == Reason.AMBIGUOUS
    with pytest.raises(ConflictError) as exc:
        committed.prepare_undo(changed)
    assert exc.value.reason == Reason.AMBIGUOUS
    live = publish(base, validated.candidate)
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base


@pytest.mark.parametrize("new", ["Rust", ""])
def test_contextual_update_refuses_an_independently_satisfied_replacement(
    new: str,
) -> None:
    base = snapshot("## Installation\n\nUse Python here.\n")
    tx, _ = plan(base, (update("Python", new, context=UpdateContext()),))
    with pytest.raises(ConflictError) as exc:
        tx.revalidate(snapshot(f"## Installation\n\nUse {new} here.\n"))
    assert exc.value.reason in {Reason.AMBIGUOUS, Reason.MISSING}


@pytest.mark.parametrize("new", ["Rust", ""])
def test_prose_ignores_code_drift_through_apply_retry_and_undo(new: str) -> None:
    heading = "## Installation\n\n"
    base = snapshot(heading + "Use Python here.\n")
    tx, tx_cand = plan(base, (update("Python", new, scope=UpdateScope.PROSE),))
    assert publish(base, tx_cand) == snapshot(heading + f"Use {new} here.\n")

    code = "\n`Python Rust`\n\n~~~text\nPython Rust\n~~~\n"
    drifted = snapshot(heading + "Note.\n\nUse Python here.\n" + code)
    validated = tx.revalidate(drifted)
    live = publish(drifted, validated.candidate)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    assert live == snapshot(heading + f"Note.\n\nUse {new} here.\n" + code)

    later_code = "\n`Python Rust`\n"
    later = snapshot(heading + f"Note.\n\nUse {new} here.\n" + code + later_code)
    committed.verify_applied(later)
    assert publish(later, committed.prepare_undo(later).inverse) == snapshot(
        heading + "Note.\n\nUse Python here.\n" + code + later_code
    )


def test_prose_retry_rejects_when_replacement_is_only_in_code() -> None:
    base = snapshot("## Installation\n\nPython\n")
    tx, _ = plan(base, (update("Python", "Rust", scope=UpdateScope.PROSE),))
    committed = commit(base, tx)[0]
    with pytest.raises(ConflictError) as exc:
        committed.verify_applied(snapshot("## Installation\n\n`Rust`\n"))
    assert exc.value.reason == Reason.MODIFIED


def test_section_thematic_breaks_do_not_create_frontmatter() -> None:
    base = snapshot("## Installation\n---\n\nFirst Python paragraph.\n\n---\n")
    expected = snapshot("## Installation\n---\n\nFirst Rust paragraph.\n\n---\n")
    tx, tx_cand = plan(base, (update("Python", "Rust", scope=UpdateScope.PROSE),))
    assert publish(base, tx_cand) == expected
    committed = commit(base, tx)[0]
    committed.verify_applied(expected)
    assert publish(expected, committed.prepare_undo(expected).inverse) == base


@pytest.mark.parametrize("markers", [("---", "..."), ("+++", "+++")])
@pytest.mark.parametrize(
    "scope", [UpdateScope.BODY, UpdateScope.ALL, UpdateScope.PROSE]
)
@pytest.mark.parametrize("headingless", [False, True])
def test_document_update_leaves_metadata_outside_markdown_scopes(
    markers: tuple[str, str], scope: UpdateScope, headingless: bool
) -> None:
    opener, closer = markers
    metadata = f'{opener}\r\nlabel: "[Python](old.md)"\r\n# Hidden\r\n{closer}\r\n'
    intro = "\r\nCafé uses Python and `Python`.\r\n"
    section = "" if headingless else "\r\n# Visible\r\n\r\nPython\r\n"
    if scope == UpdateScope.BODY:
        changed = "\r\nCafé uses Rust and `Rust`.\r\n" + section
    elif scope == UpdateScope.ALL:
        changed = "\r\nCafé uses Rust and `Rust`.\r\n" + section.replace(
            "Python", "Rust"
        )
    else:
        changed = "\r\nCafé uses Rust and `Python`.\r\n" + section.replace(
            "Python", "Rust"
        )
    base = snapshot(metadata + intro + section)
    expected = snapshot(metadata + changed)
    op = Update(target=VfsPath.parse("guide.md"), scope=scope, old="Python", new="Rust")
    tx, tx_cand = plan(base, (op,))
    assert publish(base, tx_cand) == expected
    committed = commit(base, tx)[0]
    committed.verify_applied(expected)
    assert publish(expected, committed.prepare_undo(expected).inverse) == base


def test_document_edit_preserves_list_heading_text_edits() -> None:
    original = "- Entry\n  ## Task\n\n  Details.\n"
    doc = Document.parse(original)
    replace_document(doc, original.replace("Entry", "Other"))
    assert doc.markdown() == original.replace("Entry", "Other")


def test_empty_introduction_is_a_distinct_body() -> None:
    base = snapshot("---\n# Metadata comment\n...\n# Visible\n\nBody.\n")
    operation = Update(
        target=VfsPath.parse("guide.md"),
        scope=UpdateScope.BODY,
        old="",
        new="Intro.\n\n",
        context=UpdateContext(),
    )
    tx, _ = plan(base, (operation,))
    committed, live = commit(base, tx)
    assert live == snapshot(
        "---\n# Metadata comment\n...\nIntro.\n\n# Visible\n\nBody.\n"
    )
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_contextual_eof_insert_preserves_crlf_and_shifted_undo_coordinates() -> None:
    base = snapshot("## Installation\r\n\r\nCafé")
    op = update("", " ☕", context=UpdateContext(before="Café"))
    tx, tx_cand = plan(base, (op,))
    assert publish(base, tx_cand) == snapshot("## Installation\r\n\r\nCafé ☕")

    live = snapshot("## Installation\r\n\r\nIntro.\r\n\r\nCafé")
    validated = tx.revalidate(live)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    assert publish(live, validated.candidate) == snapshot(
        "## Installation\r\n\r\nIntro.\r\n\r\nCafé ☕"
    )
    later = snapshot("## Installation\r\n\r\nA longer intro.\r\n\r\nCafé ☕")
    committed.verify_applied(later)
    assert publish(later, committed.prepare_undo(later).inverse) == snapshot(
        "## Installation\r\n\r\nA longer intro.\r\n\r\nCafé"
    )


def test_prose_undo_uses_exact_owned_code_postimage_after_shift() -> None:
    base = snapshot("## Installation\n\nUse Python.\n")
    tx, tx_cand = plan(base, (update("Python", "`Rust`", scope=UpdateScope.PROSE),))
    expected = snapshot("## Installation\n\nUse `Rust`.\n")
    assert publish(base, tx_cand) == expected
    validated = tx.revalidate(base)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    assert publish(base, validated.candidate) == expected
    committed.verify_applied(expected)
    assert publish(expected, committed.prepare_undo(expected).inverse) == base

    shifted = snapshot("## Installation\n\nNote.\n\nUse `Rust`.\n\nUnowned `Rust`.\n")
    committed.verify_applied(shifted)
    assert publish(shifted, committed.prepare_undo(shifted).inverse) == snapshot(
        "## Installation\n\nNote.\n\nUse Python.\n\nUnowned `Rust`.\n"
    )
    now_fenced = snapshot("## Installation\n\n```text\nUse `Rust`.\n```\n")
    with pytest.raises(ConflictError) as exc:
        committed.verify_applied(now_fenced)
    assert exc.value.reason == Reason.MODIFIED
    with pytest.raises(ConflictError) as exc:
        committed.prepare_undo(now_fenced)
    assert exc.value.reason == Reason.MODIFIED


def test_cross_fragment_collision_requires_the_exact_owned_occurrence() -> None:
    path = Path("guide.md")
    base = snapshot("## Installation\n\nUse Python.\n\n### Child\n\nRust.\n")
    op = Update(
        target=path_to_vfs(path),
        scope=UpdateScope.PROSE,
        old="Python",
        new="Rust",
    )
    tx, tx_cand = plan(base, (op,))
    assert any(
        "1 existing destination occurrence" in warning
        for warning in tx_cand.effects.warnings
    )
    committed, live = commit(base, tx)
    assert live == snapshot("## Installation\n\nUse Rust.\n\n### Child\n\nRust.\n")
    shifted = snapshot("## Installation\n\nNote.\n\nUse Rust.\n\n### Child\n\nRust.\n")
    committed.verify_applied(shifted)
    assert publish(shifted, committed.prepare_undo(shifted).inverse) == snapshot(
        "## Installation\n\nNote.\n\nUse Python.\n\n### Child\n\nRust.\n"
    )
    rewritten = snapshot(
        "## Installation\n\nA Rust-inspired tool.\n\n### Child\n\nRust.\n"
    )
    with pytest.raises(ConflictError) as exc:
        committed.verify_applied(rewritten)
    assert exc.value.reason == Reason.MODIFIED
    with pytest.raises(ConflictError) as exc:
        committed.prepare_undo(rewritten)
    assert exc.value.reason == Reason.MODIFIED


@pytest.mark.parametrize("phase", ["retry", "undo"])
def test_later_cross_fragment_collision_does_not_claim_unowned_values(
    phase: str,
) -> None:
    heading = "## Installation\n\n"
    other = "\n## Other\n\n"
    reviewed = snapshot(heading + "Use Python.\n" + other + "Other.\n")
    op = Update(
        target=VfsPath.parse("guide.md"),
        scope=UpdateScope.PROSE,
        old="Python",
        new="Rust",
    )
    tx, _ = plan(reviewed, (op,))
    validated = tx.revalidate(reviewed)
    applied = publish(reviewed, validated.candidate)
    committed = validated.commit(snapshot_evidence(reviewed, validated.candidate))
    assert applied == snapshot(heading + "Use Rust.\n" + other + "Other.\n")

    # An independent destination is not owned, but exact undo of the actual write is safe.
    live = snapshot(heading + "Note.\n\nUse Rust.\n" + other + "Use Rust.\n")
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == snapshot(
        heading + "Note.\n\nUse Python.\n" + other + "Use Rust.\n"
    )
    rewritten = snapshot(heading + "A Rust-inspired tool.\n" + other + "Use Rust.\n")
    verify = committed.verify_applied if phase == "retry" else committed.prepare_undo
    with pytest.raises(ConflictError) as exc:
        verify(rewritten)
    assert exc.value.reason == Reason.MODIFIED


def test_cross_fragment_collision_supplied_before_apply_rejects() -> None:
    heading = "## Installation\n\n"
    other = "\n## Other\n\n"
    reviewed = snapshot(heading + "Use Python.\n" + other + "Use Python.\n")
    op = Update(
        target=VfsPath.parse("guide.md"),
        scope=UpdateScope.PROSE,
        old="Python",
        new="Rust",
    )
    tx, _ = plan(reviewed, (op,))
    preapply = snapshot(heading + "Use Python.\n" + other + "Use Rust.\n")
    with pytest.raises(ConflictError) as exc:
        tx.revalidate(preapply)
    assert exc.value.reason == Reason.MODIFIED


def test_loss_of_independently_satisfied_value_requires_exact_owned_postimage() -> None:
    first = "## Installation\n\n"
    second = "\n## Other\n\n"
    base = snapshot(first + "Use Python.\n" + second + "Use Python.\n")
    op = Update(
        target=VfsPath.parse("guide.md"),
        scope=UpdateScope.PROSE,
        old="Python",
        new="Rust",
    )
    tx, _ = plan(base, (op,))
    preapply = snapshot(first + "Use Rust.\n" + second + "Use Python.\n")
    with pytest.raises(ConflictError) as exc:
        tx.revalidate(preapply)
    assert exc.value.reason == Reason.MODIFIED


def test_apply_allows_unreviewed_new_value_in_other_fragment() -> None:
    intro = "## Use Python\n\nUse Python.\n\n## Other\n\n"
    base = snapshot(intro + "Other.\n")
    op = Update(
        target=VfsPath.parse("guide.md"),
        scope=UpdateScope.PROSE,
        old="Python",
        new="Rust",
    )
    tx, _ = plan(base, (op,))
    other_live = snapshot(intro + "Rust.\n")
    assert publish(other_live, tx.revalidate(other_live).candidate) == snapshot(
        "## Use Python\n\nUse Rust.\n\n## Other\n\nRust.\n"
    )


def test_apply_allows_collision_moving_between_fragments_when_counts_match() -> None:
    base = snapshot(
        "## Installation\n\nUse Python.\n\n## Known\n\nRust.\n\n## Other\n\nOther.\n"
    )
    op = Update(
        target=VfsPath.parse("guide.md"),
        scope=UpdateScope.PROSE,
        old="Python",
        new="Rust",
    )
    tx, _ = plan(base, (op,))
    moved = snapshot(
        "## Installation\n\nUse Python.\n\n## Known\n\nOther.\n\n## Other\n\nRust.\n"
    )
    assert publish(moved, tx.revalidate(moved).candidate) == snapshot(
        "## Installation\n\nUse Rust.\n\n## Known\n\nOther.\n\n## Other\n\nRust.\n"
    )


@pytest.mark.parametrize(
    "select_document", [True, False], ids=["excluded-code", "outside-subtree"]
)
def test_scoped_unique_value_ignores_unselected_destinations(
    select_document: bool,
) -> None:
    heading = "## Installation\n\n"
    base = snapshot(heading + "Use Python.\n")
    target = (
        VfsPath.parse("guide.md")
        if select_document
        else VfsPath.parse("guide.md").child(VfsPathPart.heading("Installation", 2))
    )
    op = Update(
        target=target,
        scope=UpdateScope.PROSE,
        old="Python",
        new="Rust",
    )
    tx, _ = plan(base, (op,))
    committed = commit(base, tx)[0]
    trailing = "\n## Other\n\n" + (
        "`Rust`\n\n~~~\nRust\n~~~\n" if select_document else "Rust.\n"
    )
    live = snapshot(heading + "A Rust-inspired tool.\n" + trailing)
    for check in (committed.verify_applied, committed.prepare_undo):
        with pytest.raises(ConflictError) as exc:
            check(live)
        assert exc.value.reason == Reason.MODIFIED


def test_scoped_reversal_rejects_rewritten_prose_even_when_both_fragments_owned() -> (
    None
):
    base = snapshot("## Installation\n\nUse Python.\n\n## Other\n\nUse Python.\n")
    op = Update(
        target=VfsPath.parse("guide.md"),
        scope=UpdateScope.PROSE,
        old="Python",
        new="Rust",
    )
    tx, _ = plan(base, (op,))
    validated = tx.revalidate(base)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    assert publish(base, validated.candidate) == snapshot(
        "## Installation\n\nUse Rust.\n\n## Other\n\nUse Rust.\n"
    )

    live = snapshot(
        "## Installation\n\nA Rust-inspired tool.\n\n## Other\n\nUse Rust.\n"
    )
    for check in (committed.verify_applied, committed.prepare_undo):
        with pytest.raises(ConflictError) as exc:
            check(live)
        assert exc.value.reason == Reason.MODIFIED


def test_scoped_postimage_follows_the_renamed_selection() -> None:
    suffix = "\nBody.\n\n## Other\n\nOther.\n"
    base = snapshot("## Python\n" + suffix)
    tx, _ = plan(
        base,
        (update("Python", "Rust", title="Python", scope=UpdateScope.ALL),),
    )
    validated = tx.revalidate(base)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    assert publish(base, validated.candidate) == snapshot("## Rust\n" + suffix)

    drift = "\nBody.\n\n## Other\n\nRust.\n"
    live = snapshot("## Rust\n" + drift)
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == snapshot(
        "## Python\n" + drift
    )


@pytest.mark.parametrize(
    ("old", "new", "original", "committed_text", "unowned"),
    [
        ("a", "aa", "a", "aa", "aardwolf"),
        ("aa", "a", "aa", "a", "anew"),
        ("ab", "bc", "aab", "abc", "ab. xbcz"),
    ],
    ids=["expanding", "shrinking", "overlapping-postimage"],
)
def test_overlapping_substitution_does_not_reverse_a_new_word(
    old: str, new: str, original: str, committed_text: str, unowned: str
) -> None:
    heading = "## Installation\n\n"
    base = snapshot(heading + original + "\n")
    tx, _ = plan(base, (update(old, new),))
    validated = tx.revalidate(base)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    assert publish(base, validated.candidate) == snapshot(
        heading + committed_text + "\n"
    )
    shifted = snapshot(heading + "Note.\n\n" + committed_text + "\n")
    committed.verify_applied(shifted)
    assert publish(shifted, committed.prepare_undo(shifted).inverse) == snapshot(
        heading + "Note.\n\n" + original + "\n"
    )
    rewritten = snapshot(heading + unowned + "\n")
    with pytest.raises(ConflictError) as exc:
        committed.verify_applied(rewritten)
    assert exc.value.reason == Reason.MODIFIED
    with pytest.raises(ConflictError) as exc:
        committed.prepare_undo(rewritten)
    assert exc.value.reason == Reason.MODIFIED


@pytest.mark.parametrize(
    ("before", "after", "drifted", "context"),
    [
        ("Prior\n", "Next\n", "Changed\nNext\n", UpdateContext(after="Next\n")),
        ("", "Next\n", "Added\nNext\n", UpdateContext(after="Next\n")),
        ("Prior\n", "", "Changed\n", UpdateContext()),
        ("Prior\n", "", "Prior\nAdded\n", UpdateContext()),
    ],
    ids=["interior-left", "bof", "eof-left", "eof-edge"],
)
def test_deleted_line_retry_and_undo_require_both_gap_boundaries(
    before: str, after: str, drifted: str, context: UpdateContext
) -> None:
    heading = "## Installation\n"
    base = snapshot(heading + before + "Delete\n" + after)
    tx, _ = plan(base, (update("Delete\n", "", context=context),))
    committed, live = commit(base, tx)
    assert live == snapshot(heading + before + after)
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base
    with pytest.raises(ConflictError) as exc:
        committed.verify_applied(snapshot(heading + drifted))
    assert exc.value.reason == Reason.AMBIGUOUS
    with pytest.raises(ConflictError) as exc:
        committed.prepare_undo(snapshot(heading + drifted))
    assert exc.value.reason == Reason.AMBIGUOUS


@pytest.mark.parametrize("scope", [UpdateScope.HEADING, UpdateScope.ALL])
def test_heading_update_refuses_to_move_text_into_body(scope: UpdateScope) -> None:
    base = snapshot("## Setup\n\nOriginal body.\n")
    with pytest.raises(ConflictError) as exc:
        plan(
            base,
            (update("Setup", "Install\nExtra", title="Setup", scope=scope),),
        )
    assert exc.value.reason == Reason.CONSTRAINT


def test_mixed_unsupported_groups_refused() -> None:
    base = snapshot("## Installation\n\nOld.\n")
    with pytest.raises(ConflictError) as exc:
        plan(base, (update("Old.", "New."), update("New.", "Final.")))
    assert exc.value.reason == Reason.CONSTRAINT
    with pytest.raises(ConflictError) as exc:
        plan(
            base,
            (
                move_file(Path("guide.md"), Path("new.md")),
                update("Old.", "New."),
            ),
        )
    assert exc.value.reason == Reason.CONSTRAINT
    hunk = update("Old.\n", "New.\n", context=UpdateContext(hunk=HunkConstraints()))
    with pytest.raises(ConflictError) as exc:
        plan(base, (hunk, update("Old.", "Different.")))
    assert exc.value.reason == Reason.CONSTRAINT
    anchored = Move(
        source=VfsPath.parse("guide.md"),
        destination=VfsDestination(
            VfsPath.parse("new.md"), before=VfsPathPart.heading("Next", 2)
        ),
    )
    with pytest.raises(ConflictError, match="cannot select a sibling") as exc:
        plan(base, (anchored,))
    assert exc.value.reason == Reason.CONSTRAINT


def test_multiline_explicit_context_remains_required() -> None:
    base = snapshot("## Installation\n\nPrevious line.\nOld.\n")
    tx, _ = plan(
        base,
        (update("Old.", "New.", context=UpdateContext(before="Previous line.\n")),),
    )
    with pytest.raises(ConflictError) as exc:
        tx.revalidate(snapshot("## Installation\n\nChanged line.\nOld.\n"))
    assert exc.value.reason in {Reason.AMBIGUOUS, Reason.MISSING}


def test_all_scope_updates_heading_and_its_body() -> None:
    path = Path("guide.md")
    base = snapshot("# SQLite\n\nSQLite\n")
    tx, _ = plan(
        base,
        (
            Update(
                target=path_to_vfs(path),
                scope=UpdateScope.ALL,
                old="SQLite",
                new="PostgreSQL",
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert live.files[path] == b"# PostgreSQL\n\nPostgreSQL\n"
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files


def test_preview_apply_and_undo_isolated_replacement() -> None:
    path = Path("guide.md")
    original = b"# Guide\n\nUse SQLite.\n"
    base = Snapshot({path: original})
    tx, tx_cand = plan(
        base,
        (
            Update(
                target=path_to_vfs(path),
                scope=UpdateScope.ALL,
                old="SQLite",
                new="PostgreSQL",
            ),
        ),
    )

    assert base.files[path] == original
    assert len(tx_cand.batch.files) == 1
    expected = b"# Guide\n\nUse PostgreSQL.\n"
    change = tx_cand.batch.files[0]
    assert (change.path, change.before, change.after) == (path, original, expected)
    committed = commit(base, tx)[0]
    live = Snapshot({path: expected})
    committed.verify_applied(live)
    inverse = committed.prepare_undo(live).inverse
    assert [(c.path, c.before, c.after) for c in inverse.batch.files] == [
        (path, expected, original)
    ]


@pytest.mark.parametrize(
    ("source", "heading", "old", "new", "expected"),
    [
        (b"- ## -\n\n  body\n", "## -", "-", "x", b"- ## x\n\n  body\n"),
        (b"1. ## 1.\n\n   body\n", "## 1.", "1.", "One", b"1. ## One\n\n   body\n"),
        (
            b"- a\n  b\n  ===\n\n  body\n",
            "# a b",
            "b",
            "c",
            b"- a\n  c\n  ===\n\n  body\n",
        ),
    ],
    ids=["bullet-dash", "ordered-number", "multiline-list-setext"],
)
def test_heading_update_on_list_owned_atx_heading_matching_list_marker(
    source: bytes, heading: str, old: str, new: str, expected: bytes
) -> None:
    base = Snapshot({Path("a.md"): source})
    tx, _ = plan(
        base,
        (
            Update(
                target=VfsPath.parse(f"a.md/{heading}"),
                scope=UpdateScope.HEADING,
                old=old,
                new=new,
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert live.files[Path("a.md")] == expected
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files


@pytest.mark.parametrize(
    "corrupted",
    [b"\xff\xfe", b"## Dup\r\n\nBody\n"],
    ids=["invalid-utf8", "mixed-line-endings"],
)
def test_revalidate_reports_ambiguous_when_duplicate_heading_file_cannot_decode(
    tmp_path: Path, corrupted: bytes
) -> None:
    path = tmp_path / "guide.md"
    path.write_bytes(b"## Dup\n\nBody\n\n## Dup\n\nOther\n")
    op = Update(
        target=VfsPath.parse("guide.md/## Dup[1]"),
        scope=UpdateScope.BODY,
        old="Body",
        new="Changed",
    )
    tx, _ = plan(FileSystem(tmp_path), (op,))
    path.write_bytes(corrupted)
    with pytest.raises(ConflictError) as exc:
        tx.revalidate(FileSystem(tmp_path))
    assert exc.value.reason == Reason.AMBIGUOUS


def test_f12_update_whole_fragment_frontmatter_heading_level_insert_and_drop_fm() -> (
    None
):
    """F12: old=None, @frontmatter BODY/ALL, heading level, full-doc insert, drop_donor_frontmatter."""
    guide = Path("guide.md")
    base = Snapshot(
        {guide: b"---\ntitle: Old\n---\n\n# Guide\n\nBody text.\n\n## Sub\n"}
    )

    # 1. old=None whole-body replacement
    tx, _ = plan(
        base,
        (
            Update(
                target=VfsPath.parse("guide.md/# Guide"),
                scope=UpdateScope.BODY,
                old=None,
                new="\nReplaced body.\n\n",
            ),
        ),
    )
    _, live = commit(base, tx)
    assert b"Replaced body." in live.files[guide]
    assert b"Body text." not in live.files[guide]

    # 2. @frontmatter.yaml accepts both BODY and ALL
    for scope in (UpdateScope.BODY, UpdateScope.ALL):
        fm_tx, _ = plan(
            base,
            (
                Update(
                    target=VfsPath.parse("guide.md/@frontmatter.yaml"),
                    scope=scope,
                    old="title: Old",
                    new="title: New",
                ),
            ),
        )
        _, fm_live = commit(base, fm_tx)
        assert b"title: New" in fm_live.files[guide]

    # 3. Heading-level update respects hierarchy and H1-H6
    level_base = Snapshot({guide: b"# Top\n\n## Mid\n\n#### Leaf\n"})
    lvl_tx, _ = plan(
        level_base,
        (
            Update(
                target=VfsPath.parse("guide.md/# Top/## Mid"),
                scope=UpdateScope.HEADING,
                old="## Mid",
                new="### Mid",
            ),
        ),
    )
    _, lvl_live = commit(level_base, lvl_tx)
    assert lvl_live.files[guide] == b"# Top\n\n### Mid\n\n#### Leaf\n"
    with pytest.raises(ConflictError) as bad_lvl:
        plan(
            level_base,
            (
                Update(
                    target=VfsPath.parse("guide.md/# Top/## Mid"),
                    scope=UpdateScope.HEADING,
                    old="## Mid",
                    new="#### Mid",
                ),
            ),
        )
    assert bad_lvl.value.reason == Reason.CONSTRAINT

    # 4. Full-document Insert into vacant .md
    full_doc = "---\ntitle: Created\n---\n\n# Created\n\nHello.\n"
    ins_tx, _ = plan(
        Snapshot({}),
        (
            Insert(
                content=full_doc, destination=VfsDestination(VfsPath.parse("new.md"))
            ),
        ),
    )
    _, ins_live = commit(Snapshot({}), ins_tx)
    assert ins_live.files[Path("new.md")] == full_doc.encode()

    # 5. Move(drop_donor_frontmatter=True)
    donor, recv = Path("donor.md"), Path("recv.md")
    merge_base = Snapshot(
        {
            donor: b"---\ntitle: DropMe\n---\n\n# Donor\n\nPayload.\n",
            recv: b"# Recv\n",
        }
    )
    drop_tx, _ = plan(
        merge_base,
        (
            Move(
                source=path_to_vfs(donor),
                destination=VfsDestination(path_to_vfs(recv)),
                drop_donor_frontmatter=True,
            ),
        ),
    )
    committed, merged = commit(merge_base, drop_tx)
    assert b"DropMe" not in merged.files[recv]
    assert b"Payload." in merged.files[recv]
    # Undo restores donor with its original frontmatter intact.
    restored = publish(merged, committed.prepare_undo(merged).inverse)
    assert restored.files[donor] == merge_base.files[donor]


def test_f13_missing_heading_suggests_up_to_five_candidates() -> None:
    """F13: ConflictError(MISSING) suggests up to 5 candidate VfsPaths in the document."""
    guide = Path("guide.md")
    headings = "\n\n".join(f"## Note {i}\n\nBody {i}." for i in range(1, 8))
    base = Snapshot({guide: f"# Guide\n\n{headings}\n".encode()})
    with pytest.raises(ConflictError) as exc:
        plan(
            base,
            (
                Update(
                    target=VfsPath.parse("guide.md/# Guide/## Missing Note"),
                    scope=UpdateScope.BODY,
                    old="Body",
                    new="Other",
                ),
            ),
        )
    assert exc.value.reason == Reason.MISSING
    assert "Did you mean" in str(exc.value)
    assert str(exc.value).count("guide.md/# Guide/## Note ") <= 5


@pytest.mark.parametrize(
    ("old", "new"),
    [("=====", "-----"), ("Title\n=====", "Title\n-----")],
)
def test_setext_heading_level_update_and_undo(old: str, new: str) -> None:
    """R16: Update(scope=HEADING) supports Setext level changes and restores cleanly on undo."""
    doc = Path("a.md")
    base = Snapshot({doc: b"Title\n=====\n\nBody.\n"})
    tx, _ = plan(
        base,
        (
            Update(
                target=VfsPath.parse("a.md/# Title"),
                scope=UpdateScope.HEADING,
                old=old,
                new=new,
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert live.files[doc] == b"Title\n-----\n\nBody.\n"
    undone = publish(live, committed.prepare_undo(live).inverse)
    assert undone.files[doc] == base.files[doc]


def test_heading_level_edit_uses_matched_spans_not_substrings() -> None:
    """F04: ATX '#' in title stays title-only; Setext underline with context edits level only."""
    atx_doc = Path("atx.md")
    atx_base = Snapshot({atx_doc: b"## C# Guide\n\nBody.\n"})
    tx_sharp, _ = plan(
        atx_base,
        (
            Update(
                target=VfsPath.parse("atx.md/## C# Guide"),
                scope=UpdateScope.HEADING,
                old="#",
                new="sharp",
            ),
        ),
    )
    _, live_sharp = commit(atx_base, tx_sharp)
    assert live_sharp.files[atx_doc] == b"## Csharp Guide\n\nBody.\n"

    tx_hash_space, _ = plan(
        atx_base,
        (
            Update(
                target=VfsPath.parse("atx.md/## C# Guide"),
                scope=UpdateScope.HEADING,
                old="# ",
                new="## ",
            ),
        ),
    )
    _, live_hash_space = commit(atx_base, tx_hash_space)
    assert live_hash_space.files[atx_doc] == b"## C## Guide\n\nBody.\n"

    setext_doc = Path("setext.md")
    setext_base = Snapshot({setext_doc: b"A --- B\n---\n\nBody.\n"})
    tx_setext, _ = plan(
        setext_base,
        (
            Update(
                target=VfsPath.parse("setext.md/## A --- B"),
                scope=UpdateScope.HEADING,
                old="---",
                new="===",
                context=UpdateContext(before="\n"),
            ),
        ),
    )
    committed, live_setext = commit(setext_base, tx_setext)
    assert live_setext.files[setext_doc] == b"A --- B\n===\n\nBody.\n"
    undone = publish(live_setext, committed.prepare_undo(live_setext).inverse)
    assert undone.files[setext_doc] == setext_base.files[setext_doc]


def test_update_heading_and_body_hoisted_addresses_and_replacement_accumulation() -> (
    None
):
    """F08 & F15: Multi-match heading+body updates refresh paths only on headings and accumulate counts."""
    doc = Path("doc.md")
    base = Snapshot({doc: b"# Foo\n\nFoo one.\n\n## Foo Sub\n\nFoo two.\n"})
    tx, _ = plan(
        base,
        (
            Update(
                target=VfsPath.parse("doc.md"),
                scope=UpdateScope.ALL,
                old="Foo",
                new="Bar",
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert live.files[doc] == b"# Bar\n\nBar one.\n\n## Bar Sub\n\nBar two.\n"
    undone = publish(live, committed.prepare_undo(live).inverse)
    assert undone.files[doc] == base.files[doc]

    from mdrefit.domain.updates import apply_update
    from mdrefit.domain.vfs import VfsDraft

    acc_base = Snapshot({doc: b"---\ntitle: Alpha\n---\n\nOld body.\n"})
    draft = VfsDraft(FileSystem(acc_base))
    draft.load_documents((VfsPath.parse("doc.md"),), discover=False)
    apply_update(
        draft,
        Update(
            target=VfsPath.parse("doc.md/@frontmatter.yaml"),
            scope=UpdateScope.BODY,
            old="Alpha",
            new="Beta",
        ),
    )
    apply_update(
        draft,
        Update(
            target=VfsPath.parse("doc.md"),
            scope=UpdateScope.BODY,
            old=None,
            new="\nNew body.\n",
        ),
    )
    assert draft.replacements == 2

    mixed_base = Snapshot(
        {
            Path("doc.md"): b"---\ntitle: Alpha\n---\n\nOld text.\n",
            Path("other.md"): b"# Other\n\nOld text and Old text.\n",
        }
    )
    mixed_draft = VfsDraft(FileSystem(mixed_base))
    mixed_draft.load_documents(
        (VfsPath.parse("doc.md"), VfsPath.parse("other.md")), discover=False
    )
    mixed_ops = (
        Update(
            target=VfsPath.parse("doc.md/@frontmatter.yaml"),
            scope=UpdateScope.BODY,
            old="Alpha",
            new="Alpha",
        ),
        Update(
            target=VfsPath.parse("other.md"),
            scope=UpdateScope.PROSE,
            old="Old text",
            new="New text",
        ),
    )
    for op in mixed_ops:
        apply_update(mixed_draft, op)
    assert len(mixed_draft.changes().write_set) == 2


def test_update_scope_and_metadata_constraint_errors() -> None:
    """Reject invalid scopes, empty old without context, opaque files, and absent frontmatter."""
    base = Snapshot(
        {
            Path("doc.md"): b"# Guide\n\nBody.\n",
            Path("fm.md"): b"---\ntitle: Hi\n---\n\nBody.\n",
            Path("data.bin"): b"\x00\x01",
        }
    )
    invalid_cases: list[tuple[Update, Reason]] = [
        (
            Update(
                target=VfsPath.parse("doc.md/# Guide"),
                scope=UpdateScope.BODY,
                old="",
                new="added",
            ),
            Reason.CONSTRAINT,
        ),
        (
            Update(
                target=VfsPath.parse("fm.md/@frontmatter.yaml"),
                scope=UpdateScope.PROSE,
                old="Hi",
                new="Bye",
            ),
            Reason.CONSTRAINT,
        ),
        (
            Update(
                target=VfsPath.parse("doc.md/@frontmatter.yaml"),
                scope=UpdateScope.ALL,
                old="a",
                new="b",
            ),
            Reason.MISSING,
        ),
        (
            Update(
                target=VfsPath.parse("data.bin"),
                scope=UpdateScope.PROSE,
                old="a",
                new="b",
            ),
            Reason.MISSING,
        ),
        (
            Update(
                target=VfsPath.parse("doc.md/# Guide"),
                scope=UpdateScope.FILE_LINK,
                old="a.md",
                new="b.md",
            ),
            Reason.MISSING,
        ),
    ]
    for op, expected_reason in invalid_cases:
        with pytest.raises(ConflictError) as err:
            plan(base, (op,))
        assert err.value.reason is expected_reason


def test_operations_validation_matrix(tmp_path: Path) -> None:
    """Validate Pydantic operation models and translation guards via prepare_operation."""
    from pydantic import ValidationError

    from mdrefit.backend import Backend
    from mdrefit.errors import InputError, InputErrorCode
    from mdrefit.operations import (
        CliCopyOp,
        CliMoveOp,
        CliRemoveOp,
        CliUpdateOp,
        TransferItem,
        prepare_operation,
    )

    ws = tmp_path / "ops_ws"
    ws.mkdir()
    (ws / "a.md").write_text("# A\n\nBody.\n", encoding="utf-8")
    backend = Backend.for_workspace(ws)

    # Pydantic model constraints on MoveOp.
    for bad_kwargs in (
        {"op": "move"},
        {
            "op": "move",
            "source": "a.md",
            "items": [TransferItem(source="a.md", destination="b.md")],
        },
        {
            "op": "move",
            "items": [TransferItem(source="a.md", destination="b.md")],
            "destination": "c.md",
        },
        {"op": "move", "source": "a.md"},
    ):
        with pytest.raises(ValidationError):
            CliMoveOp.model_validate(bad_kwargs)

    # Multi-segment before anchor raises INVALID_PATH.
    with pytest.raises(InputError) as before_err:
        prepare_operation(
            backend,
            CliCopyOp(op="copy", source="a.md", destination="b.md", before="# A/## B"),
        )
    assert before_err.value.code is InputErrorCode.INVALID_PATH

    # Empty items list raises INVALID_OPERATION.
    with pytest.raises(InputError) as empty_err:
        prepare_operation(backend, CliMoveOp(op="move", items=[]))
    assert empty_err.value.code is InputErrorCode.INVALID_OPERATION

    # Duplicate targets in grouped remove raise CONSTRAINT.
    with pytest.raises(ConflictError) as dup_err:
        prepare_operation(backend, CliRemoveOp(op="remove", target=["a.md", "a.md"]))
    assert dup_err.value.reason is Reason.CONSTRAINT

    # Contextual flags or empty old on file_link update raise INVALID_OPERATION.
    for bad_update in (
        CliUpdateOp(
            op="update",
            target="a.md",
            scope=UpdateScope.FILE_LINK,
            old="x.md",
            new="y.md",
            unique=True,
        ),
        CliUpdateOp(
            op="update",
            target="a.md",
            scope=UpdateScope.FILE_LINK,
            old="",
            new="y.md",
        ),
        CliUpdateOp(
            op="update",
            target="a.md",
            scope=UpdateScope.PROSE,
            old="",
            new="y",
            before_context="",
            after_context="",
        ),
    ):
        with pytest.raises(InputError) as upd_err:
            prepare_operation(backend, bad_update)
        assert upd_err.value.code is InputErrorCode.INVALID_OPERATION
