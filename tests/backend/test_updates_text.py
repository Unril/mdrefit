"""Scoped literal/prose/body updates, contextual matching, collisions, drift, and undo."""

from functools import partial
from itertools import product
from pathlib import PurePosixPath
from unittest.mock import patch

import pytest

from mdrefit.backend import EditId
from mdrefit.domain import markdown
from mdrefit.domain.changes import TextChange
from mdrefit.domain.intents import (
    Move,
    QuerySource,
    Update,
    UpdateContext,
    UpdateScope,
)
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.engine import AppliedEdit, CommittedTransaction
from mdrefit.errors import Reason
from mdrefit.storage.filesystem import Snapshot
from mdrefit.storage.workspace import path_to_vfs
from tests.assertions import raises_conflict

from .support import commit, guide_snapshot, move_file, plan, prepare_undo, publish
from .support import section_update as update


@pytest.mark.parametrize(
    ("apply_order", "undo_order"), list(product([(0, 1), (1, 0)], repeat=2))
)
def test_independent_previews_in_one_body(
    apply_order: tuple[int, int], undo_order: tuple[int, int]
) -> None:
    base = guide_snapshot(
        "## Installation\n\nUse SQLite with Python.\n\n## Configuration\n\nKeep this.\n"
    )
    transactions = (
        plan(base, (update("SQLite", "PostgreSQL"),))[0],
        plan(base, (update("Python", "Rust"),))[0],
    )
    live = base
    committed_list: list[CommittedTransaction] = []
    for i in apply_order:
        committed, live = commit(live, transactions[i])
        committed_list.append(committed)
    assert b"Use PostgreSQL with Rust." in live.files[PurePosixPath("guide.md")]
    second = committed_list[1].as_pending()
    assert second.steps[0].effects != transactions[apply_order[1]].steps[0].effects
    assert second.steps == committed_list[1].steps
    by_idx = dict(zip(apply_order, committed_list, strict=True))
    applied_entries = {
        idx: AppliedEdit(edit_id=EditId(f"{pos + 1:08x}"), transaction=tx)
        for pos, (idx, tx) in enumerate(zip(apply_order, committed_list, strict=True))
    }
    remaining = list(apply_order)
    for i in undo_order:
        pos = remaining.index(i)
        later = tuple(applied_entries[j] for j in remaining[pos + 1 :])
        remaining.pop(pos)
        live = publish(
            live, by_idx[i].prepare_undo(live, later_committed=later).inverse
        )
    assert live.files == base.files


@pytest.mark.parametrize("prefix", [b"", b"\xef\xbb\xbf"])
@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (None, "\ufeffnew\ufefftext\n", "new\ufefftext\n"),
        ("old", "\ufeffnew", "new \ufeffnew\n"),
        (None, QuerySource(root=VfsPath(), select=r'"\ufeffgenerated"'), "generated"),
    ],
)
def test_document_update_preserves_bom_on_retry_and_undo(
    prefix: bytes, old: str | None, new: str | QuerySource, expected: str
) -> None:
    path = PurePosixPath("guide.md")
    base = Snapshot({path: prefix + b"old old\n"})
    op = Update(
        target=VfsPath.parse("guide.md"), scope=UpdateScope.ALL, old=old, new=new
    )
    tx, _ = plan(base, (op,))
    committed, applied = commit(base, tx)
    assert applied.files[path] == prefix + expected.encode()
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


@pytest.mark.parametrize(
    ("target", "source", "old", "new", "expected"),
    [
        ("guide.md", "# Title\nBody\n", "# Title", "# New", "# New\nBody\n"),
        ("guide.md", "[id]: a.md\n", "[id]", "[new]", "[new]: a.md\n"),
        ("guide.md", "old old\n", "old", "old", "old \ufeffold\n"),
        ("guide.md/@references", "[id]: a.md\n", None, "[n]: a.md\n", "[n]: a.md\n"),
    ],
)
def test_update_ignores_bom_only_at_file_start(
    target: str, source: str, old: str | None, new: str, expected: str
) -> None:
    base = guide_snapshot(source)
    op = Update(
        target=VfsPath.parse(target),
        scope=UpdateScope.ALL,
        old=old,
        new="\ufeff" + new,
    )
    tx, preview = plan(base, (op,))
    assert preview.effects.replacements == 1
    committed, applied = commit(base, tx)
    assert applied == guide_snapshot(expected)
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


@pytest.mark.parametrize(
    ("source", "old", "new"),
    [
        ("before\n\n\ufeffnew\n", "before\n\n", ""),
        ("old\n", None, "\ufeff\ufeffnew\n"),
    ],
)
def test_update_rejects_text_that_would_lose_a_character_on_reload(
    source: str, old: str | None, new: str
) -> None:
    op = Update(
        target=VfsPath.parse("guide.md"), scope=UpdateScope.ALL, old=old, new=new
    )
    with raises_conflict(Reason.CONSTRAINT, match="U\\+FEFF"):
        plan(guide_snapshot(source), (op,))


def test_file_start_collision_warns_about_the_written_text() -> None:
    op = Update(
        target=VfsPath.parse("guide.md"),
        scope=UpdateScope.ALL,
        old="old",
        new="\ufeffnew",
    )
    _, preview = plan(guide_snapshot("old new\n"), (op,))
    assert any(
        "1 existing destination occurrence(s) of 'new'" in warning
        for warning in preview.effects.warnings
    )


def test_update_after_unterminated_heading_can_undo_join() -> None:
    base = guide_snapshot("## Installation")
    op = Update(
        target=VfsPath.parse("guide.md/## Installation"),
        scope=UpdateScope.BODY,
        new="Text",
    )
    tx, _ = plan(base, (op,))
    committed, live = commit(base, tx)
    assert live == guide_snapshot("## Installation\nText")
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_update_before_setext_preserves_heading_and_undo() -> None:
    base = guide_snapshot("Preamble\n\nNext\n===\n")
    op = Update(target=VfsPath.parse("guide.md"), scope=UpdateScope.BODY, new="Changed")
    tx, _ = plan(base, (op,))
    committed, live = commit(base, tx)
    assert live.files[PurePosixPath("guide.md")] == b"Changed\n\nNext\n===\n"
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_undo_last_line_after_unrelated_append() -> None:
    tx, _ = plan(
        guide_snapshot("## Installation\nold"),
        (update("old", "new", context=UpdateContext()),),
    )
    committed, _ = commit(guide_snapshot("## Installation\nold"), tx)
    live = guide_snapshot("## Installation\nnew\n\nExtra\n")
    assert publish(live, prepare_undo(committed, live).inverse) == guide_snapshot(
        "## Installation\nold\n\nExtra\n"
    )


def test_named_section_beside_untitled_branch_is_editable_and_suggested() -> None:
    tail = "##\n### Nested\nuntitled branch\n"
    base = guide_snapshot("## Installation\nbody\n" + tail)
    tx, _ = plan(base, (update("body", "done"),))
    committed, applied = commit(base, tx)
    assert applied == guide_snapshot("## Installation\ndone\n" + tail)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base

    with raises_conflict(Reason.MISSING) as missing:
        plan(base, (update("body", "done", title="Install"),))
    assert "guide.md/## Installation" in str(missing.value)


def test_update_requiring_an_unaddressable_owner_refuses_the_whole_change() -> None:
    base = guide_snapshot("## Installation\nbody\n##\nbody\n")
    op = Update(
        target=VfsPath.parse("guide.md"),
        scope=UpdateScope.PROSE,
        old="body",
        new="done",
    )
    with raises_conflict(Reason.CONSTRAINT, match="untitled"):
        plan(base, (op,))


def test_contextual_selection_and_gap() -> None:
    base = guide_snapshot("## Installation\n\nfoo bar foo\n")
    with raises_conflict(Reason.AMBIGUOUS):
        plan(base, (update("foo", "bar", context=UpdateContext()),))
    tx, tx_cand = plan(
        base, (update("foo", "bar", context=UpdateContext(after=" bar")),)
    )
    assert any(
        "1 existing destination occurrence" in warning
        for warning in tx_cand.effects.warnings
    )
    committed, live = commit(base, tx)
    assert live.files == guide_snapshot("## Installation\n\nbar bar foo\n").files
    assert publish(live, prepare_undo(committed, live).inverse).files == base.files
    base = guide_snapshot("## Installation\n\na blue door\n")
    tx, tx_cand = plan(
        base,
        (update("blue ", "", context=UpdateContext(before="a ", after="door")),),
    )
    committed, live = commit(base, tx)
    assert live.files == guide_snapshot("## Installation\n\na door\n").files
    with raises_conflict(Reason.AMBIGUOUS):
        prepare_undo(committed, guide_snapshot("## Installation\n\na red door\n"))
    assert publish(live, prepare_undo(committed, live).inverse).files == base.files


def test_context_moving_to_another_match_does_not_redirect_a_review() -> None:
    base = guide_snapshot(
        "## Installation\n\nCurrent:\nPython on Linux\nLegacy:\nPython on Mac\n"
    )
    op = update("Python", "Rust", context=UpdateContext(before="Current:\n"))
    review, preview = plan(base, (op,))
    assert b"Rust on Linux" in publish(base, preview).files[PurePosixPath("guide.md")]

    # Both original lines still exist, but the label now selects the other one.
    live = guide_snapshot(
        "## Installation\n\nLegacy:\nPython on Linux\nCurrent:\nPython on Mac\n"
    )
    with raises_conflict(Reason.MODIFIED):
        review.revalidate(live)


def test_partial_satisfaction_rejected_and_conflicting_updates() -> None:
    base = guide_snapshot("## Installation\n\nA A\n")
    tx, tx_cand = plan(base, (update("A", "B"),))
    live = guide_snapshot("## Installation\n\nB A\n")
    assert tx_cand.effects.replacements == 2
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(live)
    tx2, _ = plan(base, (update("A", "C"),))
    with raises_conflict(Reason.MODIFIED):
        tx2.revalidate(live)


def test_retry_verifies_committed_scoped_outcomes() -> None:
    heading = "## Installation\n\n"
    base = guide_snapshot(heading + "First: A.\n\nSecond: A.\n")
    tx, _ = plan(base, (update("A", "B"),))
    committed, applied = commit(base, tx)
    committed.verify_applied(applied)
    with raises_conflict(Reason.MODIFIED):
        committed.verify_applied(guide_snapshot(heading + "First: B.\n\nSecond: C.\n"))
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


@pytest.mark.parametrize(("left", "right"), [("See", "guide"), ("Read", "manual")])
def test_scoped_update_requires_both_adjacent_words(left: str, right: str) -> None:
    heading = "## Installation\n\n"
    base = guide_snapshot(heading + "Read blue guide now\n")
    tx, _ = plan(base, (update("blue", "green"),))
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(guide_snapshot(heading + f"{left} blue {right} now\n"))

    distant = guide_snapshot(heading + "Read blue guide tomorrow\n")
    committed, applied = commit(distant, tx)
    assert applied == guide_snapshot(heading + "Read green guide tomorrow\n")
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(
            committed, guide_snapshot(heading + f"{left} green {right} tomorrow\n")
        )
    later = guide_snapshot(heading + "Read green guide later\n")
    assert publish(later, prepare_undo(committed, later).inverse) == guide_snapshot(
        heading + "Read blue guide later\n"
    )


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
    preapply = guide_snapshot(heading + base_body)
    tx, tx_cand = plan(preapply, (update("A", "B"),))
    if warning_substr is not None:
        assert any(warning_substr in w for w in tx_cand.effects.warnings)
    committed, applied = commit(preapply, tx)
    assert applied == guide_snapshot(heading + "B\nB\nTail\n")
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == preapply

    drift = guide_snapshot(heading + drift_body)
    with raises_conflict(expected_reason):
        committed.verify_applied(drift)
    with raises_conflict(expected_reason):
        prepare_undo(committed, drift)


@pytest.mark.parametrize("other", ["Other:\n", "Other:\nB\n"], ids=["removed", "kept"])
def test_explicit_context_distinguishes_owned_line_after_drift(other: str) -> None:
    heading = "## Installation\n\n"
    base = guide_snapshot(heading + "Owned:\nA\nOther:\nB\n")
    tx, _ = plan(base, (update("A", "B", context=UpdateContext(before="Owned:\n")),))
    committed, applied = commit(base, tx)
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base

    drift = guide_snapshot(heading + f"Note.\n\nOwned:\nB\n{other}")
    committed.verify_applied(drift)
    assert publish(drift, prepare_undo(committed, drift).inverse) == guide_snapshot(
        heading + f"Note.\n\nOwned:\nA\n{other}"
    )
    unrelated = guide_snapshot(heading + "Owned:\nOther:\nB\n")
    with raises_conflict(Reason.AMBIGUOUS):
        committed.verify_applied(unrelated)
    with raises_conflict(Reason.AMBIGUOUS):
        prepare_undo(committed, unrelated)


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
    base = guide_snapshot(heading + base_body)
    tx, _ = plan(base, (update("A\nX", "B\nB", context=UpdateContext()),))
    committed, applied = commit(base, tx)
    assert applied == guide_snapshot(heading + committed_body)
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base

    verify = (
        committed.verify_applied
        if phase == "retry"
        else partial(prepare_undo, committed)
    )
    with raises_conflict(Reason.AMBIGUOUS):
        verify(guide_snapshot(heading + drift_body))


@pytest.mark.parametrize(
    "context",
    [UpdateContext(before="B\n"), UpdateContext(after="\nTail\n")],
    ids=["before", "after"],
)
def test_explicit_context_distinguishes_overlapping_candidates(
    context: UpdateContext,
) -> None:
    heading = "## Installation\n\n"
    base = guide_snapshot(heading + "B\nA\nX\nTail\n")
    tx, _ = plan(base, (update("A\nX", "B\nB", context=context),))
    committed = commit(base, tx)[0]

    drift = guide_snapshot(heading + "Note.\n\nB\nB\nB\nTail\n")
    committed.verify_applied(drift)
    assert publish(drift, prepare_undo(committed, drift).inverse) == guide_snapshot(
        heading + "Note.\n\nB\nA\nX\nTail\n"
    )


def test_scoped_substitution_keeps_nonoverlapping_spans() -> None:
    heading = "## Installation\n\n"
    base = guide_snapshot(heading + "A A A\n")
    tx, _ = plan(base, (update("A A", "B"),))
    assert publish(base, tx.revalidate(base).candidate) == guide_snapshot(
        heading + "B A\n"
    )


def test_completely_satisfied_scoped_substitution_rejects_pending_apply() -> None:
    heading = "## Installation\n\n"
    tx, _ = plan(guide_snapshot(heading + "A A\n"), (update("A", "B"),))
    live = guide_snapshot(heading + "B B\n")
    with raises_conflict(Reason.MISSING):
        tx.revalidate(live)


def test_partial_prose_satisfaction_rejected_and_offsets_tracked() -> None:
    heading = "## Installation\n\n"
    base = guide_snapshot(heading + "Café uses Go, then Go and `BETA`.\n")
    tx, tx_cand = plan(base, (update("Go", "BETA", scope=UpdateScope.PROSE),))
    (change,) = tx_cand.effects.write_set
    assert isinstance(change, TextChange)
    _, (edit, after) = change.after_slices(change.result)
    assert edit.start == len("\nCafé uses Go, then ")
    assert after.start == len("\nCafé uses BETA, then ")
    preapply = guide_snapshot(heading + "Café uses Go, then BETA and `BETA`.\n")
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(preapply)
    committed, applied = commit(base, tx)
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_scoped_reversal_after_rewrite_and_body_boundary() -> None:
    base = guide_snapshot("## Installation\n\nSQLite\n\n### Advanced\n\nSQLite\n")
    tx, tx_cand = plan(base, (update("SQLite", "PostgreSQL"),))
    committed, applied = commit(base, tx)
    assert (
        applied.files
        == guide_snapshot(
            "## Installation\n\nPostgreSQL\n\n### Advanced\n\nSQLite\n"
        ).files
    )
    live = guide_snapshot(
        "## Installation\n\nOur PostgreSQL-inspired design.\n\n### Advanced\n\nSQLite\n"
    )
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, live)

    tx, tx_cand = plan(
        base, (update("", "new ", context=UpdateContext(after="SQLite")),)
    )
    assert (
        publish(base, tx_cand).files
        == guide_snapshot(
            "## Installation\n\nnew SQLite\n\n### Advanced\n\nSQLite\n"
        ).files
    )


def test_ambiguous_partial_satisfaction_refused() -> None:
    base = guide_snapshot("## Installation\n\naa\n")
    tx, _ = plan(base, (update("a", "aa"),))
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(guide_snapshot("## Installation\n\naaa\n"))


def test_new_sibling_and_scoped_prose_moved_into_code_refused() -> None:
    base = guide_snapshot("## Installation\n\nSQLite\n")
    tx, _ = plan(base, (update("SQLite", "PostgreSQL", scope=UpdateScope.PROSE),))
    with raises_conflict(Reason.AMBIGUOUS):
        tx.revalidate(
            guide_snapshot("## Installation\n\nSQLite\n\n## Installation\n\nOther.\n")
        )
    with raises_conflict(Reason.MISSING):
        tx.revalidate(guide_snapshot("## Installation\n\n```\nSQLite\n```\n"))
    committed = commit(base, tx)[0]
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(
            committed, guide_snapshot("## Installation\n\n```\nPostgreSQL\n```\n")
        )


def test_literal_crossing_section_boundary_keeps_unrelated_edits() -> None:
    path = PurePosixPath("guide.md")
    base = guide_snapshot("## Installation\n\nFirst.\n\n## Usage\n\nSecond.\n\nTail.\n")
    op = Update(
        target=path_to_vfs(path),
        scope=UpdateScope.ALL,
        old="First.\n\n## Usage\n\nSecond.",
        new="Changed first.\n\n## Usage\n\nChanged second.",
    )
    tx, _ = plan(base, (op,))
    live_in = guide_snapshot(
        "## Installation\n\nFirst.\n\n## Usage\n\nSecond.\n\nUnrelated tail.\n"
    )
    committed, live = commit(live_in, tx)
    assert live.files[path] == (
        b"## Installation\n\nChanged first.\n\n## Usage\n\nChanged second.\n\nUnrelated tail.\n"
    )
    assert publish(live, prepare_undo(committed, live).inverse).files == live_in.files


def test_retry_verifies_effect_and_undo_lifecycle() -> None:
    base = guide_snapshot(
        "## Installation\n\na blue door\n\n## Configuration\n\nKeep this.\n"
    )
    tx, _ = plan(
        base,
        (update("blue ", "", context=UpdateContext(before="a ", after="door")),),
    )
    committed, live = commit(base, tx)
    changed = guide_snapshot(
        "## Installation\n\na red door\n\n## Configuration\n\nKeep this.\n"
    )
    with raises_conflict(Reason.AMBIGUOUS):
        committed.verify_applied(changed)
    with raises_conflict(Reason.AMBIGUOUS):
        prepare_undo(committed, changed)
    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse) == base


@pytest.mark.parametrize("new", ["Rust", ""])
def test_contextual_update_refuses_an_independently_satisfied_replacement(
    new: str,
) -> None:
    base = guide_snapshot("## Installation\n\nUse Python here.\n")
    tx, _ = plan(base, (update("Python", new, context=UpdateContext()),))
    with raises_conflict(Reason.MISSING):
        tx.revalidate(guide_snapshot(f"## Installation\n\nUse {new} here.\n"))


@pytest.mark.parametrize("new", ["Rust", ""])
def test_prose_ignores_code_drift_through_apply_retry_and_undo(new: str) -> None:
    heading = "## Installation\n\n"
    base = guide_snapshot(heading + "Use Python here.\n")
    tx, tx_cand = plan(base, (update("Python", new, scope=UpdateScope.PROSE),))
    assert publish(base, tx_cand) == guide_snapshot(heading + f"Use {new} here.\n")

    code = "\n`Python Rust`\n\n~~~text\nPython Rust\n~~~\n"
    drifted = guide_snapshot(heading + "Note.\n\nUse Python here.\n" + code)
    committed, live = commit(drifted, tx)
    assert live == guide_snapshot(heading + f"Note.\n\nUse {new} here.\n" + code)

    later_code = "\n`Python Rust`\n"
    later = guide_snapshot(heading + f"Note.\n\nUse {new} here.\n" + code + later_code)
    committed.verify_applied(later)
    assert publish(later, prepare_undo(committed, later).inverse) == guide_snapshot(
        heading + "Note.\n\nUse Python here.\n" + code + later_code
    )


def test_prose_batches_separate_bodies_without_parsing_partial_replacements() -> None:
    def page(word: str) -> str:
        return (
            f"Use {word}.\n\n# Python\n\nUse {word} twice, {word}.\n\n"
            f"## More\n\nUse [{word}](Python.md) and `Python`.\n"
        )

    original, expected = page("Python"), page("`Rust`")
    base = guide_snapshot(original)
    op = Update(
        target=VfsPath.parse("guide.md"),
        scope=UpdateScope.PROSE,
        old="Python",
        new="`Rust`",
    )
    with patch.object(markdown, "parse_blocks", wraps=markdown.parse_blocks) as parse:
        tx, preview = plan(base, (op,))
    assert preview.effects.replacements == 4
    committed, applied = commit(base, tx)
    assert applied == guide_snapshot(expected)
    assert [call.args[0] for call in parse.call_args_list] == [original, expected]

    note = "\nIndependent note with `Rust`.\n"
    live = guide_snapshot(expected + note)
    committed.verify_applied(live)
    with patch.object(markdown, "parse_blocks", wraps=markdown.parse_blocks) as parse:
        restored = publish(live, prepare_undo(committed, live).inverse)
    assert restored == guide_snapshot(original + note)
    assert [call.args[0] for call in parse.call_args_list] == [
        expected + note,
        original + note,
    ]


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ("a", "x", "x`a`<b>x x<b"),
        ("a<b", "x", "a`a`<b>a x"),
    ],
)
def test_prose_exclusion_boundaries(old: str, new: str, expected: str) -> None:
    heading = "## Installation\n\n"
    base = guide_snapshot(heading + "a`a`<b>a a<b\n")
    tx, _ = plan(base, (update(old, new, scope=UpdateScope.PROSE),))
    committed, applied = commit(base, tx)
    assert applied == guide_snapshot(heading + expected + "\n")
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('[Secret](a.md "Secret")', '[public](a.md "Secret")'),
        (r'\![Secret](a.md "Secret")', r'\![public](a.md "Secret")'),
        ('> [Secret](a.md "Secret\n> title")', '> [public](a.md "Secret\n> title")'),
        ('> [Secret](a.md\n> "Secret")', '> [public](a.md\n> "Secret")'),
        ('> [Secret](a.md "Secret"\n> )', '> [public](a.md "Secret"\n> )'),
        ('> [Secret](\n> a.md "Secret")', '> [public](\n> a.md "Secret")'),
        ('- [Secret](a.md "Secret\n  title")', '- [public](a.md "Secret\n  title")'),
        (
            '![outer ![Secret](b.png "Secret")](a.png)',
            '![outer ![public](b.png "Secret")](a.png)',
        ),
    ],
)
def test_prose_protects_definitions_and_titles_but_edits_visible_labels(
    before: str, after: str
) -> None:
    definitions = '[Secret]: a.md "Secret"\n[empty]: <> "Secret"\n\n'
    heading = "## Installation\n\n"
    base = guide_snapshot(heading + definitions + before + "\n")
    tx, _ = plan(base, (update("Secret", "public", scope=UpdateScope.PROSE),))
    committed, applied = commit(base, tx)
    assert applied == guide_snapshot(heading + definitions + after + "\n")
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_prose_undo_and_retry_report_missing_document() -> None:
    base = guide_snapshot("## Installation\n\nUse Python.\n")
    tx, _ = plan(base, (update("Python", "Rust", scope=UpdateScope.PROSE),))
    committed, _ = commit(base, tx)
    for check in (partial(prepare_undo, committed), committed.verify_applied):
        with raises_conflict(Reason.MISSING):
            check(Snapshot({}))


def test_prose_retry_rejects_when_replacement_is_only_in_code() -> None:
    base = guide_snapshot("## Installation\n\nPython\n")
    tx, _ = plan(base, (update("Python", "Rust", scope=UpdateScope.PROSE),))
    committed = commit(base, tx)[0]
    with raises_conflict(Reason.MODIFIED):
        committed.verify_applied(guide_snapshot("## Installation\n\n`Rust`\n"))


def test_section_thematic_breaks_do_not_create_frontmatter() -> None:
    base = guide_snapshot("## Installation\n---\n\nFirst Python paragraph.\n\n---\n")
    expected = guide_snapshot("## Installation\n---\n\nFirst Rust paragraph.\n\n---\n")
    tx, tx_cand = plan(base, (update("Python", "Rust", scope=UpdateScope.PROSE),))
    assert publish(base, tx_cand) == expected
    committed = commit(base, tx)[0]
    committed.verify_applied(expected)
    assert publish(expected, prepare_undo(committed, expected).inverse) == base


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
    base = guide_snapshot(metadata + intro + section)
    expected = guide_snapshot(metadata + changed)
    op = Update(target=VfsPath.parse("guide.md"), scope=scope, old="Python", new="Rust")
    tx, tx_cand = plan(base, (op,))
    assert publish(base, tx_cand) == expected
    committed = commit(base, tx)[0]
    committed.verify_applied(expected)
    assert publish(expected, prepare_undo(committed, expected).inverse) == base


def test_empty_introduction_is_a_distinct_body() -> None:
    base = guide_snapshot("---\n# Metadata comment\n...\n# Visible\n\nBody.\n")
    operation = Update(
        target=VfsPath.parse("guide.md"),
        scope=UpdateScope.BODY,
        new="Intro.\n\n",
    )
    tx, _ = plan(base, (operation,))
    committed, live = commit(base, tx)
    assert live == guide_snapshot(
        "---\n# Metadata comment\n...\nIntro.\n\n# Visible\n\nBody.\n"
    )
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_contextual_eof_insert_preserves_crlf_and_shifted_undo_coordinates() -> None:
    base = guide_snapshot("## Installation\r\n\r\nCafé")
    op = update("", " ☕", context=UpdateContext(before="Café"))
    tx, tx_cand = plan(base, (op,))
    assert publish(base, tx_cand) == guide_snapshot("## Installation\r\n\r\nCafé ☕")

    live = guide_snapshot("## Installation\r\n\r\nIntro.\r\n\r\nCafé")
    committed, applied = commit(live, tx)
    assert applied == guide_snapshot("## Installation\r\n\r\nIntro.\r\n\r\nCafé ☕")
    later = guide_snapshot("## Installation\r\n\r\nA longer intro.\r\n\r\nCafé ☕")
    committed.verify_applied(later)
    assert publish(later, prepare_undo(committed, later).inverse) == guide_snapshot(
        "## Installation\r\n\r\nA longer intro.\r\n\r\nCafé"
    )


def test_prose_undo_uses_exact_owned_code_postimage_after_shift() -> None:
    base = guide_snapshot("## Installation\n\nUse Python.\n")
    tx, tx_cand = plan(base, (update("Python", "`Rust`", scope=UpdateScope.PROSE),))
    expected = guide_snapshot("## Installation\n\nUse `Rust`.\n")
    assert publish(base, tx_cand) == expected
    committed, applied = commit(base, tx)
    assert applied == expected
    committed.verify_applied(expected)
    assert publish(expected, prepare_undo(committed, expected).inverse) == base

    shifted = guide_snapshot(
        "## Installation\n\nNote.\n\nUse `Rust`.\n\nUnowned `Rust`.\n"
    )
    committed.verify_applied(shifted)
    assert publish(shifted, prepare_undo(committed, shifted).inverse) == guide_snapshot(
        "## Installation\n\nNote.\n\nUse Python.\n\nUnowned `Rust`.\n"
    )
    now_fenced = guide_snapshot("## Installation\n\n```text\nUse `Rust`.\n```\n")
    with raises_conflict(Reason.MODIFIED):
        committed.verify_applied(now_fenced)
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, now_fenced)


_GUIDE_PROSE_UPDATE = Update(
    target=VfsPath.parse("guide.md"),
    scope=UpdateScope.PROSE,
    old="Python",
    new="Rust",
)


def test_cross_fragment_collision_requires_the_exact_owned_occurrence() -> None:
    base = guide_snapshot("## Installation\n\nUse Python.\n\n### Child\n\nRust.\n")
    tx, tx_cand = plan(base, (_GUIDE_PROSE_UPDATE,))
    assert any(
        "1 existing destination occurrence" in warning
        for warning in tx_cand.effects.warnings
    )
    committed, live = commit(base, tx)
    assert live == guide_snapshot(
        "## Installation\n\nUse Rust.\n\n### Child\n\nRust.\n"
    )
    shifted = guide_snapshot(
        "## Installation\n\nNote.\n\nUse Rust.\n\n### Child\n\nRust.\n"
    )
    committed.verify_applied(shifted)
    assert publish(shifted, prepare_undo(committed, shifted).inverse) == guide_snapshot(
        "## Installation\n\nNote.\n\nUse Python.\n\n### Child\n\nRust.\n"
    )
    rewritten = guide_snapshot(
        "## Installation\n\nA Rust-inspired tool.\n\n### Child\n\nRust.\n"
    )
    with raises_conflict(Reason.MODIFIED):
        committed.verify_applied(rewritten)
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, rewritten)


@pytest.mark.parametrize("phase", ["retry", "undo"])
def test_later_cross_fragment_collision_does_not_claim_unowned_values(
    phase: str,
) -> None:
    heading = "## Installation\n\n"
    other = "\n## Other\n\n"
    reviewed = guide_snapshot(heading + "Use Python.\n" + other + "Other.\n")
    tx, _ = plan(reviewed, (_GUIDE_PROSE_UPDATE,))
    committed, applied = commit(reviewed, tx)
    assert applied == guide_snapshot(heading + "Use Rust.\n" + other + "Other.\n")

    # An independent destination is not owned, but exact undo of the actual write is safe.
    live = guide_snapshot(heading + "Note.\n\nUse Rust.\n" + other + "Use Rust.\n")
    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse) == guide_snapshot(
        heading + "Note.\n\nUse Python.\n" + other + "Use Rust.\n"
    )
    rewritten = guide_snapshot(
        heading + "A Rust-inspired tool.\n" + other + "Use Rust.\n"
    )
    verify = (
        committed.verify_applied
        if phase == "retry"
        else partial(prepare_undo, committed)
    )
    with raises_conflict(Reason.MODIFIED):
        verify(rewritten)


@pytest.mark.parametrize(
    ("first", "second"),
    [("Python", "Rust"), ("Rust", "Python")],
    ids=["second-fragment-satisfied", "first-fragment-satisfied"],
)
def test_cross_fragment_collision_supplied_before_apply_rejects(
    first: str, second: str
) -> None:
    reviewed = guide_snapshot(
        "## Installation\n\nUse Python.\n\n## Other\n\nUse Python.\n"
    )
    tx, _ = plan(reviewed, (_GUIDE_PROSE_UPDATE,))
    preapply = guide_snapshot(
        f"## Installation\n\nUse {first}.\n\n## Other\n\nUse {second}.\n"
    )
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(preapply)


def test_apply_allows_unreviewed_new_value_in_other_fragment() -> None:
    intro = "## Use Python\n\nUse Python.\n\n## Other\n\n"
    base = guide_snapshot(intro + "Other.\n")
    tx, _ = plan(base, (_GUIDE_PROSE_UPDATE,))
    other_live = guide_snapshot(intro + "Rust.\n")
    assert publish(other_live, tx.revalidate(other_live).candidate) == guide_snapshot(
        "## Use Python\n\nUse Rust.\n\n## Other\n\nRust.\n"
    )


def test_apply_allows_collision_moving_between_fragments_when_counts_match() -> None:
    base = guide_snapshot(
        "## Installation\n\nUse Python.\n\n## Known\n\nRust.\n\n## Other\n\nOther.\n"
    )
    tx, _ = plan(base, (_GUIDE_PROSE_UPDATE,))
    moved = guide_snapshot(
        "## Installation\n\nUse Python.\n\n## Known\n\nOther.\n\n## Other\n\nRust.\n"
    )
    assert publish(moved, tx.revalidate(moved).candidate) == guide_snapshot(
        "## Installation\n\nUse Rust.\n\n## Known\n\nOther.\n\n## Other\n\nRust.\n"
    )


@pytest.mark.parametrize(
    "select_document", [True, False], ids=["excluded-code", "outside-subtree"]
)
def test_scoped_unique_value_ignores_unselected_destinations(
    select_document: bool,
) -> None:
    heading = "## Installation\n\n"
    base = guide_snapshot(heading + "Use Python.\n")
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
    live = guide_snapshot(heading + "A Rust-inspired tool.\n" + trailing)
    for check in (committed.verify_applied, partial(prepare_undo, committed)):
        with raises_conflict(Reason.MODIFIED):
            check(live)


def test_scoped_reversal_rejects_rewritten_prose_even_when_both_fragments_owned() -> (
    None
):
    base = guide_snapshot("## Installation\n\nUse Python.\n\n## Other\n\nUse Python.\n")
    tx, _ = plan(base, (_GUIDE_PROSE_UPDATE,))
    committed, applied = commit(base, tx)
    assert applied == guide_snapshot(
        "## Installation\n\nUse Rust.\n\n## Other\n\nUse Rust.\n"
    )

    live = guide_snapshot(
        "## Installation\n\nA Rust-inspired tool.\n\n## Other\n\nUse Rust.\n"
    )
    for check in (committed.verify_applied, partial(prepare_undo, committed)):
        with raises_conflict(Reason.MODIFIED):
            check(live)


def test_subtree_update_tracks_renamed_ancestors_and_descendants() -> None:
    base = guide_snapshot(
        "## Old\n\nOld body.\n\n### Old child\n\nOld text.\n\n## Other\n\nOld.\n"
    )
    tx, preview = plan(
        base, (update("Old", "New", title="Old", scope=UpdateScope.ALL),)
    )
    assert preview.effects.replacements == 4
    committed, applied = commit(base, tx)
    assert applied == guide_snapshot(
        "## New\n\nNew body.\n\n### New child\n\nNew text.\n\n## Other\n\nOld.\n"
    )
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


def test_scoped_postimage_follows_the_renamed_selection() -> None:
    suffix = "\nBody.\n\n## Other\n\nOther.\n"
    base = guide_snapshot("## Python\n" + suffix)
    tx, _ = plan(
        base,
        (update("Python", "Rust", title="Python", scope=UpdateScope.ALL),),
    )
    committed, applied = commit(base, tx)
    assert applied == guide_snapshot("## Rust\n" + suffix)

    drift = "\nBody.\n\n## Other\n\nRust.\n"
    live = guide_snapshot("## Rust\n" + drift)
    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse) == guide_snapshot(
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
    base = guide_snapshot(heading + original + "\n")
    tx, _ = plan(base, (update(old, new),))
    committed, applied = commit(base, tx)
    assert applied == guide_snapshot(heading + committed_text + "\n")
    shifted = guide_snapshot(heading + "Note.\n\n" + committed_text + "\n")
    committed.verify_applied(shifted)
    assert publish(shifted, prepare_undo(committed, shifted).inverse) == guide_snapshot(
        heading + "Note.\n\n" + original + "\n"
    )
    rewritten = guide_snapshot(heading + unowned + "\n")
    with raises_conflict(Reason.MODIFIED):
        committed.verify_applied(rewritten)
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, rewritten)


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
    base = guide_snapshot(heading + before + "Delete\n" + after)
    tx, _ = plan(base, (update("Delete\n", "", context=context),))
    committed, live = commit(base, tx)
    assert live == guide_snapshot(heading + before + after)
    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse) == base
    with raises_conflict(Reason.AMBIGUOUS):
        committed.verify_applied(guide_snapshot(heading + drifted))
    with raises_conflict(Reason.AMBIGUOUS):
        prepare_undo(committed, guide_snapshot(heading + drifted))


@pytest.mark.parametrize("scope", [UpdateScope.HEADING, UpdateScope.ALL])
def test_heading_update_refuses_to_move_text_into_body(scope: UpdateScope) -> None:
    base = guide_snapshot("## Setup\n\nOriginal body.\n")
    with raises_conflict(Reason.CONSTRAINT):
        plan(
            base,
            (update("Setup", "Install\nExtra", title="Setup", scope=scope),),
        )


def test_later_source_must_resolve_after_rename() -> None:
    base = guide_snapshot("## Installation\n\nOld.\n")
    with raises_conflict(Reason.MISSING):
        plan(
            base,
            (
                move_file(PurePosixPath("guide.md"), PurePosixPath("new.md")),
                update("Old.", "New."),
            ),
        )


def test_physical_move_refuses_heading_anchor() -> None:
    base = guide_snapshot("## Installation\n\nOld.\n")
    anchored = Move(
        source=VfsPath.parse("guide.md"),
        destination=VfsDestination(
            VfsPath.parse("new.md"), before=VfsPathPart.heading("Next", 2)
        ),
    )
    with raises_conflict(Reason.CONSTRAINT):
        plan(base, (anchored,))


def test_multiline_explicit_context_remains_required() -> None:
    base = guide_snapshot("## Installation\n\nPrevious line.\nOld.\n")
    tx, _ = plan(
        base,
        (update("Old.", "New.", context=UpdateContext(before="Previous line.\n")),),
    )
    with raises_conflict(Reason.MISSING):
        tx.revalidate(guide_snapshot("## Installation\n\nChanged line.\nOld.\n"))


def test_reordered_prose_undo_normalizes_inverse_edits() -> None:
    """Reordering replaced prose lines with nonzero length delta still verifies and undoes cleanly."""
    doc = PurePosixPath("guide.md")
    base = Snapshot({doc: b"Alpha bar\nBeta bar\n"})
    tx, _ = plan(
        base,
        (
            Update(
                target=path_to_vfs(doc),
                scope=UpdateScope.PROSE,
                old="bar",
                new="quux",
            ),
        ),
    )

    committed, live = commit(base, tx)
    assert live.files[doc] == b"Alpha quux\nBeta quux\n"

    reordered = Snapshot({doc: b"Beta quux\nAlpha quux\n"})
    committed.verify_applied(reordered)
    undone = publish(reordered, prepare_undo(committed, reordered).inverse)

    assert undone.files[doc] == b"Beta bar\nAlpha bar\n"
