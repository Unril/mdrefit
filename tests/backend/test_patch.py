"""Exercise patch requests through the same backend as ordinary edits."""

from pathlib import Path

import pytest

from mdrefit.domain.intents import HunkConstraints, Update, UpdateContext, UpdateScope
from mdrefit.domain.paths import VfsPathPart
from mdrefit.domain.v4a import parse_v4a
from mdrefit.engine import plan
from mdrefit.errors import ConflictError, InputError, InputErrorCode, Reason
from mdrefit.storage.filesystem import Snapshot, path_to_vfs

from .support import commit, publish, snapshot_evidence

GUIDE = Path("guide.md")
GUIDE_VFS = path_to_vfs(GUIDE)
INSTALL = GUIDE_VFS.child(VfsPathPart.heading("Installation", 2))
PATCH = "@@\n-Install using pip.\n+Install using uv.\n@@\n-Run python.\n+Run uv.\n"
SOURCE = b"## Installation\nInstall using pip.\nRun python.\n### Advanced\nInstall using pip.\n"


def test_patch_changes_only_the_selected_body_and_reverses_as_one_edit() -> None:
    base = Snapshot({GUIDE: SOURCE})
    tx, tx_cand = plan(base, parse_v4a(INSTALL, PATCH))
    expected = b"## Installation\nInstall using uv.\nRun uv.\n### Advanced\nInstall using pip.\n"
    assert tx_cand.batch.files[0].after == expected

    validated = tx.revalidate(base)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    undo = committed.prepare_undo(Snapshot({GUIDE: expected})).inverse
    assert undo.batch.files[0].after == SOURCE


def test_document_patch_edits_whole_post_frontmatter_document() -> None:
    metadata = b"+++\n# Install old\n+++\n"
    body = b"Install old\n"
    section = b"\n# Installation\nInstall old\n"
    base = Snapshot({GUIDE: metadata + body + section})
    # Whole-document patch disambiguates with a heading anchor and leaves frontmatter untouched.
    ops = parse_v4a(GUIDE_VFS, "@@ # Installation\n-Install old\n+Install new")
    tx, _ = plan(base, ops)
    committed, live = commit(base, tx)
    assert live.files[GUIDE] == metadata + body + b"\n# Installation\nInstall new\n"
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_undo_restores_adjacent_deletions_in_source_order() -> None:
    base = Snapshot({GUIDE: b"## Installation\nZulu\nAlpha\nKeep\n"})
    tx, _ = plan(base, parse_v4a(INSTALL, "@@\n-Zulu\n@@\n-Alpha"))
    committed, live = commit(base, tx)
    assert live.files[GUIDE] == b"## Installation\nKeep\n"
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_stale_second_hunk_rejects_the_entire_patch() -> None:
    tx, _ = plan(Snapshot({GUIDE: SOURCE}), parse_v4a(INSTALL, PATCH))
    live = SOURCE.replace(b"Run python.", b"Run demo.")
    with pytest.raises(ConflictError) as error:
        tx.revalidate(Snapshot({GUIDE: live}))
    assert error.value.reason == Reason.MISSING


@pytest.mark.parametrize(
    ("body", "patch", "expected"),
    [
        ("A\nB\nA", "@@ B\n-A\n+C", "A\nB\nC"),
        ("A\nB\nA\n", "@@\n-A\n+C\n*** End of File", "A\nB\nC\n"),
        ("A\nB\n", "@@\n A\n+Middle\n B", "A\nMiddle\nB\n"),
        ("A\nB\n", "@@\n-B", "A\n"),
        ("A\nB", "@@\n+C\n*** End of File", "A\nB\nC"),
        ("A\n", "@@\n+\n A", "\nA\n"),
        (
            "A\nGroup\nA\nTopic\nA\n",
            "@@ Group\n@@ Topic\n-A\n+C",
            "A\nGroup\nA\nTopic\nC\n",
        ),
        ("A\nB\n", "@@ A\n+Middle", "A\nMiddle\nB\n"),
        ("A\nB\n", "-B\n+C", "A\nC\n"),
        ("A\nB", "@@\n-B\n@@\n+C\n*** End of File", "A\nC"),
        (
            "Anchor\nFirst\nAnchor\nTail\n",
            "@@ Anchor\n-First\n+Changed\n@@ Anchor\n+New",
            "Anchor\nChanged\nAnchor\nNew\nTail\n",
        ),
    ],
)
def test_line_boundaries(body: str, patch: str, expected: str) -> None:
    base = Snapshot({GUIDE: f"## Installation\n{body}".encode()})
    _tx, tx_cand = plan(base, parse_v4a(INSTALL, patch))
    assert tx_cand.batch.files[0].after == f"## Installation\n{expected}".encode()


@pytest.mark.parametrize(
    ("patch", "match"),
    [
        ("", None),
        ("@@\n", None),
        ("@@\n-a\r+b\n", None),
        ("@@\n-B\n+new\n*** Update File: other.md", None),
        ("@@\n+new\n*** End of File\n@@\n+again\n*** End of File", None),
        ("@@\n-B\n+new\n*** End Patch", None),
        ("\n", "Empty"),
        ("\r\n", "Empty"),
        ("@@ \n-old\n+new\n", "anchor"),
    ],
    ids=[
        "empty-patch",
        "empty-hunk",
        "bare-cr",
        "update-file-directive",
        "hunk-after-eof",
        "end-patch-directive",
        "lf-only",
        "crlf-only",
        "blank-anchor",
    ],
)
def test_parse_v4a_refuses_invalid_patch_syntax(patch: str, match: str | None) -> None:
    with pytest.raises(InputError, match=match) as error:
        parse_v4a(INSTALL, patch)
    assert error.value.code is InputErrorCode.INVALID_OPERATION


@pytest.mark.parametrize(
    ("patch", "reason"),
    [
        ("@@\n-A\n+new", Reason.AMBIGUOUS),
        ("@@\n-B\n+new\n*** End of File", Reason.MISSING),
        ("@@ Missing\n-B\n+new", Reason.MISSING),
        ("@@\n-B \n+new", Reason.MISSING),
        ("@@\n-Partial\n+new", Reason.MISSING),
        ("@@\n+unanchored", Reason.AMBIGUOUS),
        ("@@\n-B\n+new\n@@\n-B\n+again", Reason.MISSING),
        ("@@\n-B\n+new\n@@\n-First\n+late", Reason.MISSING),
        ("@@ A\n+unanchored", Reason.AMBIGUOUS),
        ("@@ B\n@@ First\n-A\n+new", Reason.MISSING),
        ("@@ First \n-B\n+new", Reason.MISSING),
        ("@@\n B\n@@\n-B\n+new", Reason.MISSING),
    ],
)
def test_patch_refuses_ambiguous_or_unmatched_hunks(patch: str, reason: Reason) -> None:
    base = Snapshot({GUIDE: b"## Installation\nFirst\nA\nB\nA\nPartial line\n"})
    ops = parse_v4a(INSTALL, patch)
    with pytest.raises(ConflictError) as error:
        plan(base, ops)
    assert error.value.reason == reason


def test_patch_refuses_hunk_before_next_anchor() -> None:
    base = Snapshot({GUIDE: b"## Installation\nAnchor\nFirst\nSecond\nAnchor\nTail\n"})
    ops = parse_v4a(INSTALL, "@@ Anchor\n-First\n+One\n@@ Anchor\n-Second\n+Two")
    with pytest.raises(ConflictError) as error:
        plan(base, ops)
    assert error.value.reason == Reason.MISSING


def test_two_edits_separated_by_context_in_one_hunk_fail_together_on_drift() -> None:
    source = b"## Installation\nFirst\nContext\nSecond\nTail\n"
    base = Snapshot({GUIDE: source})
    ops = parse_v4a(INSTALL, "@@\n-First\n+One\n Context\n-Second\n+Two")
    tx, _ = plan(base, ops)
    drifted = Snapshot({GUIDE: source.replace(b"Second", b"Changed")})
    with pytest.raises(ConflictError) as error:
        tx.revalidate(drifted)
    assert error.value.reason == Reason.MISSING

    committed, live = commit(base, tx)
    assert live.files[GUIDE] == b"## Installation\nOne\nContext\nTwo\nTail\n"
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_bare_header_uses_cursor_and_keeps_disjoint_unicode_edits() -> None:
    base = Snapshot({GUIDE: "## Installation\nCafé\nSame\nMarker\nSame".encode()})
    ops = parse_v4a(
        INSTALL,
        "@@\n-Marker\n+Marker!\n@@\n-Same\n+Different\n@@\n+☕\n*** End of File",
    )
    assert ops[1].context == UpdateContext(hunk=HunkConstraints())
    with pytest.raises(ConflictError) as error:
        plan(
            base,
            (
                Update(
                    target=INSTALL,
                    scope=UpdateScope.BODY,
                    old="Same",
                    new="Different",
                    context=UpdateContext(),
                ),
            ),
        )
    assert error.value.reason == Reason.AMBIGUOUS
    tx, _ = plan(base, ops)
    committed, live = commit(base, tx)
    assert (
        live.files[GUIDE]
        == "## Installation\nCafé\nSame\nMarker!\nDifferent\n☕".encode()
    )
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_patch_eof_is_the_end_of_the_direct_body() -> None:
    base = Snapshot({GUIDE: SOURCE})
    patch = "@@\n-Run python.\n+Run uv.\n*** End of File"
    _tx, tx_cand = plan(base, parse_v4a(INSTALL, patch))
    assert tx_cand.batch.files[0].after == SOURCE.replace(b"Run python.", b"Run uv.")


def test_patch_preserves_crlf_and_bom() -> None:
    source = b"\xef\xbb\xbf" + SOURCE.replace(b"\n", b"\r\n")
    _tx, tx_cand = plan(
        Snapshot({GUIDE: source}),
        parse_v4a(INSTALL, PATCH.replace("\n", "\r\n")),
    )
    expected = source.replace(
        b"Install using pip.\r\nRun python.", b"Install using uv.\r\nRun uv."
    )
    assert tx_cand.batch.files[0].after == expected


@pytest.mark.parametrize(
    ("patch", "source", "changed"),
    [
        ("@@ Anchor\n-old\n+new", b"Anchor\nold\nTail\n", b"Changed\nold\nTail\n"),
        ("@@\n-old\n+new\n*** End of File", b"old\n", b"old\nLate\n"),
    ],
)
def test_revalidation_rejects_drift_of_patch_constraints(
    patch: str, source: bytes, changed: bytes
) -> None:
    heading = b"## Installation\n"
    tx, _ = plan(Snapshot({GUIDE: heading + source}), parse_v4a(INSTALL, patch))
    with pytest.raises(ConflictError) as error:
        tx.revalidate(Snapshot({GUIDE: heading + changed}))
    assert error.value.reason == Reason.MISSING


def test_revalidation_preserves_a_harmless_appended_anchor() -> None:
    source = b"## Installation\nEnv\nold\n"
    tx, _ = plan(Snapshot({GUIDE: source}), parse_v4a(INSTALL, "@@ Env\n-old\n+new"))
    live = Snapshot({GUIDE: source + b"Env\nUnrelated.\n"})
    committed, applied = commit(live, tx)
    assert applied.files[GUIDE] == b"## Installation\nEnv\nnew\nEnv\nUnrelated.\n"
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == live


@pytest.mark.parametrize(
    ("suffix", "eof", "expected_reason", "message"),
    [
        (b"Env\nold\n", "", Reason.AMBIGUOUS, "multiple exact matches"),
        (b"Env\nUnrelated.\n", "\n*** End of File", Reason.MISSING, "no exact match"),
    ],
)
def test_revalidation_checks_patch_resolution_before_accepting_an_append(
    suffix: bytes, eof: str, expected_reason: Reason, message: str
) -> None:
    source = b"## Installation\nEnv\nold\n"
    ops = parse_v4a(INSTALL, "@@ Env\n-old\n+new" + eof)
    tx, _ = plan(Snapshot({GUIDE: source}), ops)
    with pytest.raises(ConflictError, match=message) as error:
        tx.revalidate(Snapshot({GUIDE: source + suffix}))
    assert error.value.reason == expected_reason


def test_revalidation_preserves_the_selected_repeated_anchor_occurrence() -> None:
    source = b"## Installation\nEnv\nold\nTail\nEnv\nother\nTail\n"
    ops = parse_v4a(INSTALL, "@@ Env\n-old\n+new")
    tx, _ = plan(Snapshot({GUIDE: source}), ops)
    switched = source.replace(b"Env\nold", b"Env\nnew").replace(
        b"Env\nother", b"Env\nold"
    )
    with pytest.raises(ConflictError) as error:
        tx.revalidate(Snapshot({GUIDE: switched}))
    assert error.value.reason == Reason.MODIFIED
    shifted = source.replace(b"\nEnv", b"\nCaf\xc3\xa9\nEnv", 1)
    assert tx.revalidate(Snapshot({GUIDE: shifted})).candidate.batch.files[
        0
    ].after == shifted.replace(b"Env\nold", b"Env\nnew")


@pytest.mark.parametrize("end", [b"", b"\n"])
def test_empty_body_eof_insertion_owns_only_a_needed_heading_separator(
    end: bytes,
) -> None:
    base = Snapshot({GUIDE: b"## Installation" + end})
    tx, _ = plan(base, parse_v4a(INSTALL, "@@\n+Inserted\n*** End of File"))
    committed, live = commit(base, tx)
    assert live.files[GUIDE] == b"## Installation\nInserted" + end
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_revalidation_preserves_unrelated_changes_outside_patch_context() -> None:
    source = b"## Installation\nAnchor\nold\nTail\n"
    tx, _ = plan(Snapshot({GUIDE: source}), parse_v4a(INSTALL, "@@ Anchor\n-old\n+new"))
    live = source.replace(b"Tail", b"Changed")
    assert tx.revalidate(Snapshot({GUIDE: live})).candidate.batch.files[
        0
    ].after == live.replace(b"old", b"new")


def test_patch_multi_anchor_missing_empty_hunk_and_ambiguous_gap() -> None:
    """Cover V4A bare @@ separator, missing multi-anchor sequence, and same-gap collision."""
    from mdrefit.errors import InputError, InputErrorCode

    # Consecutive bare @@ with no body raises INVALID_OPERATION.
    with pytest.raises(InputError) as empty_err:
        parse_v4a(INSTALL, "@@ ## A\n@@\n-x\n+y\n")
    assert empty_err.value.code is InputErrorCode.INVALID_OPERATION

    # Missing multi-anchor sequence raises MISSING.
    source = b"## Installation\nAlpha\nBeta\n"
    ops = parse_v4a(INSTALL, "@@ Alpha\n@@ Missing\n-Beta\n+Gamma\n")
    with pytest.raises(ConflictError) as miss_err:
        plan(Snapshot({GUIDE: source}), ops)
    assert miss_err.value.reason is Reason.MISSING

    # Two hunks inserting at the exact same gap raise AMBIGUOUS.
    dup_ops = parse_v4a(
        INSTALL,
        "@@ Alpha\n+First\n@@\n+Second\n",
    )
    with pytest.raises(ConflictError) as amb_err:
        plan(Snapshot({GUIDE: source}), dup_ops)
    assert amb_err.value.reason is Reason.AMBIGUOUS
