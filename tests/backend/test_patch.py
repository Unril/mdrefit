"""Exercise patch requests through the same backend as ordinary edits."""

from pathlib import Path, PurePosixPath

import pytest
from hypothesis import given
from hypothesis import strategies as st

from mdrefit.backend import Backend
from mdrefit.domain.intents import (
    Patch,
    PatchHunk,
    Update,
    UpdateContext,
    UpdateScope,
)
from mdrefit.domain.paths import VfsPath, VfsPathPart
from mdrefit.domain.v4a import parse_v4a
from mdrefit.errors import InputErrorCode, Reason, TransactionCode
from mdrefit.storage.filesystem import Snapshot
from mdrefit.storage.workspace import path_to_vfs
from tests.assertions import raises_conflict, raises_input, raises_transaction
from tests.op_strategies import PLAIN_WORD

from .support import commit, plan, prepare, prepare_undo, publish

GUIDE = PurePosixPath("guide.md")
GUIDE_VFS = path_to_vfs(GUIDE)
INSTALL = GUIDE_VFS.child(VfsPathPart.heading("Installation", 2))
PATCH = "@@\n-Install using pip.\n+Install using uv.\n@@\n-Run python.\n+Run uv.\n"
SOURCE = b"## Installation\nInstall using pip.\nRun python.\n### Advanced\nInstall using pip.\n"


@pytest.mark.parametrize(
    "hunks",
    [
        (),
        (
            PatchHunk(old="", new="Last\n", eof=True),
            PatchHunk(old="a\n", new="b\n"),
        ),
    ],
    ids=["empty", "after-eof"],
)
def test_patch_rejects_invalid_construction(hunks: tuple[PatchHunk, ...]) -> None:
    with raises_input(InputErrorCode.INVALID_OPERATION):
        Patch(target=INSTALL, hunks=hunks)


def test_patch_refuses_frontmatter() -> None:
    base = Snapshot({GUIDE: b"---\ntitle: Guide\n---\n" + SOURCE})
    with raises_conflict(Reason.CONSTRAINT, match="frontmatter"):
        plan(base, (parse_v4a(VfsPath.parse("guide.md/@frontmatter.yaml"), PATCH),))


@pytest.mark.parametrize(
    ("old", "new"),
    [("", ""), ("partial", "b\n"), ("a\n", "partial")],
    ids=["empty", "partial-old", "partial-new"],
)
def test_patch_hunk_rejects_invalid_lines(old: str, new: str) -> None:
    with raises_input(InputErrorCode.INVALID_OPERATION):
        PatchHunk(old=old, new=new)


def test_patch_changes_only_the_selected_body_and_reverses_as_one_edit() -> None:
    base = Snapshot({GUIDE: SOURCE})
    tx, _ = plan(base, (parse_v4a(INSTALL, PATCH),))
    expected = b"## Installation\nInstall using uv.\nRun uv.\n### Advanced\nInstall using pip.\n"

    committed, applied = commit(base, tx)
    assert applied.files[GUIDE] == expected
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


@pytest.mark.parametrize("header", ["@@ # Intro", "@@"])
def test_document_patch_cannot_follow_matching_lines_into_another_section(
    tmp_path: Path, header: str
) -> None:
    guide = tmp_path / GUIDE
    source = b"# Intro\nold\nTail\n# Other\nother\nTail\n"
    guide.write_bytes(source)
    backend = Backend.for_workspace(tmp_path)
    edit = prepare(backend, parse_v4a(GUIDE_VFS, f"{header}\n-old\n+new"))

    drift = b"# Intro\nchanged\nTail\n# Other\nold\nTail\n"
    guide.write_bytes(drift)
    with raises_transaction(TransactionCode.FILE_CHANGED):
        backend.apply(edit.edit_id)
    assert guide.read_bytes() == drift

    live = b"Preface\n" + source + b"More\n"
    guide.write_bytes(live)
    backend.apply(edit.edit_id)
    assert guide.read_bytes() == live.replace(b"old", b"new")


def test_document_patch_rejects_a_new_section_inside_matching_context() -> None:
    source = b"# Intro\n\n```\n# Other\nold\n```\nTail\n"
    patch = parse_v4a(GUIDE_VFS, "@@\n ```\n # Other\n-old\n+new")
    tx, _ = plan(Snapshot({GUIDE: source}), (patch,))

    # The first context line now closes a fence, exposing a real heading.
    live = b"# Intro\n```\n\n```\n# Other\nold\n```\nTail\n"
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(Snapshot({GUIDE: live}))


def test_document_patch_edits_whole_post_frontmatter_document() -> None:
    metadata = b"+++\n# Install old\n+++\n"
    body = b"Install old\n"
    section = b"\n# Installation\nInstall old\n"
    base = Snapshot({GUIDE: metadata + body + section})
    # Whole-document patch disambiguates with a heading anchor and leaves frontmatter untouched.
    op = parse_v4a(GUIDE_VFS, "@@ # Installation\n-Install old\n+Install new")
    tx, _ = plan(base, (op,))
    committed, live = commit(base, tx)
    assert live.files[GUIDE] == metadata + body + b"\n# Installation\nInstall new\n"
    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_missing_unified_anchor_suggests_v4a_syntax() -> None:
    op = parse_v4a(INSTALL, "@@ -1,1 +1,1 @@\n-Run python.\n+Run uv.")
    with raises_conflict(Reason.MISSING) as caught:
        plan(Snapshot({GUIDE: SOURCE}), (op,))
    assert "unified" in str(caught.value)


def test_undo_restores_adjacent_deletions_in_source_order() -> None:
    base = Snapshot({GUIDE: b"## Installation\nZulu\nAlpha\nKeep\n"})
    tx, _ = plan(base, (parse_v4a(INSTALL, "@@\n-Zulu\n@@\n-Alpha"),))
    committed, live = commit(base, tx)
    assert live.files[GUIDE] == b"## Installation\nKeep\n"
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_stale_second_hunk_rejects_the_entire_patch() -> None:
    tx, _ = plan(Snapshot({GUIDE: SOURCE}), (parse_v4a(INSTALL, PATCH),))
    live = SOURCE.replace(b"Run python.", b"Run demo.")
    with raises_conflict(Reason.MISSING):
        tx.revalidate(Snapshot({GUIDE: live}))


@pytest.mark.parametrize(
    ("body", "patch", "expected"),
    [
        ("A\nB\nA", "@@ B\n-A\n+C", "A\nB\nC"),
        ("A\nB\nA\n", "@@\n-A\n+C\n*** End of File", "A\nB\nC\n"),
        ("A\nB\n", "@@\n A\n+Middle\n B", "A\nMiddle\nB\n"),
        ("A\nB\n", "@@\n-B", "A\n"),
        ("A\nB", "@@\n-B\n+C\n+\n", "A\nC\n\n"),
        ("A\nB", "@@\n+\n*** End of File", "A\nB\n\n"),
        ("A\nB", "@@\n+C\n*** End of File", "A\nB\nC"),
        ("A\n", "@@\n+\n A", "\nA\n"),
        (
            "A\nGroup\nA\nTopic\nA\n",
            "@@ Group\n@@ Topic\n-A\n+C",
            "A\nGroup\nA\nTopic\nC\n",
        ),
        ("A\nB\n", "@@ A\n+Middle", "A\nMiddle\nB\n"),
        ("A\nB\n", "-B\n+C", "A\nC\n"),
        ("a\n", "@@\n-a\r+b\n", "b\n"),
        ("A\nB", "@@\n-B\n@@\n+C\n*** End of File", "A\nC"),
        (
            "Anchor\nFirst\nAnchor\nTail\n",
            "@@ Anchor\n-First\n+Changed\n@@ Anchor\n+New",
            "Anchor\nChanged\nAnchor\nNew\nTail\n",
        ),
    ],
    ids=[
        "anchored-second-match",
        "eof-single-match",
        "context-insert-middle",
        "delete-trailing-line",
        "replace-add-blank-no-lf",
        "append-blank-no-lf",
        "insert-at-eof-no-lf",
        "insert-blank-line",
        "multi-anchor-sequence",
        "insert-before-anchor",
        "bare-replace-no-header",
        "mixed-endings",
        "delete-then-insert-eof",
        "repeated-anchor-split",
    ],
)
def test_line_boundaries(body: str, patch: str, expected: str) -> None:
    base = Snapshot({GUIDE: f"## Installation\n{body}".encode()})
    _tx, tx_cand = plan(base, (parse_v4a(INSTALL, patch),))
    assert (
        publish(base, tx_cand).files[GUIDE] == f"## Installation\n{expected}".encode()
    )


@pytest.mark.parametrize(
    ("patch", "match"),
    [
        ("", None),
        ("@@\n", None),
        ("@@\r-a\r+b\r", "Bare CR"),
        ("@@\n-B\n+new\n*** Update File: other.md", None),
        ("@@\n+new\n*** End of File\n@@\n+again\n*** End of File", None),
        ("@@\n-B\n+new\n*** End Patch", None),
        ("\n", "Empty"),
        ("\r\n", "Empty"),
        ("@@ \n-old\n+new\n", "anchor"),
        ("@@ ## A\n@@\n-x\n+y\n", None),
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
        "consecutive-empty-header",
    ],
)
def test_parse_v4a_refuses_invalid_patch_syntax(patch: str, match: str | None) -> None:
    with raises_input(InputErrorCode.INVALID_OPERATION, match=match):
        parse_v4a(INSTALL, patch)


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
        ("@@ First\n@@ Missing\n-B\n+new\n", Reason.MISSING),
        ("@@ First\n+One\n@@\n+Two\n", Reason.AMBIGUOUS),
    ],
    ids=[
        "ambiguous-delete",
        "eof-not-end",
        "missing-anchor",
        "trailing-space-mismatch",
        "partial-line-mismatch",
        "unanchored-insert",
        "reused-deleted-line",
        "out-of-order-hunks",
        "ambiguous-anchor-insert",
        "reversed-multi-anchor",
        "anchor-trailing-space",
        "context-consumed-by-prev",
        "missing-second-anchor",
        "same-gap-double-insert",
    ],
)
def test_patch_refuses_ambiguous_or_unmatched_hunks(patch: str, reason: Reason) -> None:
    base = Snapshot({GUIDE: b"## Installation\nFirst\nA\nB\nA\nPartial line\n"})
    op = parse_v4a(INSTALL, patch)
    with raises_conflict(reason):
        plan(base, (op,))


def test_patch_refuses_hunk_before_next_anchor() -> None:
    base = Snapshot({GUIDE: b"## Installation\nAnchor\nFirst\nSecond\nAnchor\nTail\n"})
    op = parse_v4a(INSTALL, "@@ Anchor\n-First\n+One\n@@ Anchor\n-Second\n+Two")
    with raises_conflict(Reason.MISSING):
        plan(base, (op,))


def test_two_edits_separated_by_context_in_one_hunk_fail_together_on_drift() -> None:
    source = b"## Installation\nFirst\nContext\nSecond\nTail\n"
    base = Snapshot({GUIDE: source})
    op = parse_v4a(INSTALL, "@@\n-First\n+One\n Context\n-Second\n+Two")
    tx, _ = plan(base, (op,))
    drifted = Snapshot({GUIDE: source.replace(b"Second", b"Changed")})
    with raises_conflict(Reason.MISSING):
        tx.revalidate(drifted)

    committed, live = commit(base, tx)
    assert live.files[GUIDE] == b"## Installation\nOne\nContext\nTwo\nTail\n"
    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_bare_header_uses_cursor_and_keeps_disjoint_unicode_edits() -> None:
    base = Snapshot({GUIDE: "## Installation\nCafé\nSame\nMarker\nSame".encode()})
    op = parse_v4a(
        INSTALL,
        "@@\n-Marker\n+Marker!\n@@\n-Same\n+Different\n@@\n+☕\n*** End of File",
    )
    assert op.hunks[1] == PatchHunk(old="Same\n", new="Different\n")
    with raises_conflict(Reason.AMBIGUOUS):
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
    tx, _ = plan(base, (op,))
    committed, live = commit(base, tx)
    assert (
        live.files[GUIDE]
        == "## Installation\nCafé\nSame\nMarker!\nDifferent\n☕".encode()
    )
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_patch_eof_is_the_end_of_the_direct_body() -> None:
    base = Snapshot({GUIDE: SOURCE})
    patch = "@@\n-Run python.\n+Run uv.\n*** End of File"
    _tx, tx_cand = plan(base, (parse_v4a(INSTALL, patch),))
    assert publish(base, tx_cand).files[GUIDE] == SOURCE.replace(
        b"Run python.", b"Run uv."
    )


def test_patch_preserves_crlf_and_bom() -> None:
    source = b"\xef\xbb\xbf" + SOURCE.replace(b"\n", b"\r\n")
    base = Snapshot({GUIDE: source})
    _tx, tx_cand = plan(base, (parse_v4a(INSTALL, PATCH.replace("\n", "\r\n")),))
    expected = source.replace(
        b"Install using pip.\r\nRun python.", b"Install using uv.\r\nRun uv."
    )
    assert publish(base, tx_cand).files[GUIDE] == expected


@pytest.mark.parametrize(
    ("patch", "source", "changed"),
    [
        ("@@ Anchor\n-old\n+new", b"Anchor\nold\nTail\n", b"Changed\nold\nTail\n"),
        ("@@\n-old\n+new\n*** End of File", b"old\n", b"old\nLate\n"),
    ],
    ids=["missing-anchor", "appended-after-eof"],
)
def test_revalidation_rejects_drift_of_patch_constraints(
    patch: str, source: bytes, changed: bytes
) -> None:
    heading = b"## Installation\n"
    tx, _ = plan(Snapshot({GUIDE: heading + source}), (parse_v4a(INSTALL, patch),))
    with raises_conflict(Reason.MISSING):
        tx.revalidate(Snapshot({GUIDE: heading + changed}))


def test_revalidation_preserves_a_harmless_appended_anchor() -> None:
    source = b"## Installation\nEnv\nold\n"
    tx, _ = plan(Snapshot({GUIDE: source}), (parse_v4a(INSTALL, "@@ Env\n-old\n+new"),))
    live = Snapshot({GUIDE: source + b"Env\nUnrelated.\n"})
    committed, applied = commit(live, tx)
    assert applied.files[GUIDE] == b"## Installation\nEnv\nnew\nEnv\nUnrelated.\n"
    committed.verify_applied(applied)
    assert publish(applied, prepare_undo(committed, applied).inverse) == live


@pytest.mark.parametrize(
    ("suffix", "eof", "expected_reason"),
    [
        (b"Env\nold\n", "", Reason.AMBIGUOUS),
        (b"Env\nUnrelated.\n", "\n*** End of File", Reason.MISSING),
    ],
    ids=["duplicate-match", "eof-drifted"],
)
def test_revalidation_checks_patch_resolution_before_accepting_an_append(
    suffix: bytes, eof: str, expected_reason: Reason
) -> None:
    source = b"## Installation\nEnv\nold\n"
    op = parse_v4a(INSTALL, "@@ Env\n-old\n+new" + eof)
    tx, _ = plan(Snapshot({GUIDE: source}), (op,))
    with raises_conflict(expected_reason):
        tx.revalidate(Snapshot({GUIDE: source + suffix}))


@pytest.mark.parametrize("target", [INSTALL, GUIDE_VFS], ids=["section", "document"])
def test_revalidation_preserves_the_selected_repeated_anchor_occurrence(
    target: VfsPath,
) -> None:
    source = b"## Installation\nEnv\nold\nTail\nEnv\nother\nTail\n"
    op = parse_v4a(target, "@@ Env\n-old\n+new")
    tx, _ = plan(Snapshot({GUIDE: source}), (op,))
    switched = source.replace(b"Env\nold", b"Env\nnew").replace(
        b"Env\nother", b"Env\nold"
    )
    with raises_conflict(Reason.MODIFIED):
        tx.revalidate(Snapshot({GUIDE: switched}))
    shifted = source.replace(b"\nEnv", b"\nCaf\xc3\xa9\nEnv", 1)
    live = Snapshot({GUIDE: shifted})
    assert publish(live, tx.revalidate(live).candidate).files[GUIDE] == shifted.replace(
        b"Env\nold", b"Env\nnew"
    )


@pytest.mark.parametrize(
    "op",
    [
        parse_v4a(GUIDE_VFS, "@@\n+Inserted\n*** End of File"),
        Update(target=GUIDE_VFS, scope=UpdateScope.BODY, new="Inserted"),
        Update(target=GUIDE_VFS, scope=UpdateScope.ALL, new="Inserted"),
    ],
)
def test_terminate_frontmatter_before_inserting_body(op: Patch | Update) -> None:
    source = b"---\na: 1\n---"
    base = Snapshot({GUIDE: source})
    tx, _ = plan(base, (op,))
    committed, live = commit(base, tx)
    assert live.files[GUIDE] == source + b"\nInserted"
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_patch_add_blank_after_unterminated_metadata() -> None:
    source = b"---\na: 1\n---"
    base = Snapshot({GUIDE: source})
    op = parse_v4a(GUIDE_VFS, "@@\n+Body\n+\n*** End of File")
    tx, _ = plan(base, (op,))
    committed, live = commit(base, tx)
    assert live.files[GUIDE] == source + b"\nBody\n\n"
    assert publish(live, prepare_undo(committed, live).inverse) == base


@pytest.mark.parametrize("end", [b"", b"\n"], ids=["no-eof-lf", "eof-lf"])
def test_empty_body_eof_insertion_owns_only_a_needed_heading_separator(
    end: bytes,
) -> None:
    base = Snapshot({GUIDE: b"## Installation" + end})
    tx, _ = plan(base, (parse_v4a(INSTALL, "@@\n+Inserted\n*** End of File"),))
    committed, live = commit(base, tx)
    assert live.files[GUIDE] == b"## Installation\nInserted" + end
    assert committed.steps[0].effects.replacements == 1
    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_revalidation_preserves_unrelated_changes_outside_patch_context() -> None:
    source = b"## Installation\nAnchor\nold\nTail\n"
    tx, _ = plan(
        Snapshot({GUIDE: source}), (parse_v4a(INSTALL, "@@ Anchor\n-old\n+new"),)
    )
    live = Snapshot({GUIDE: source.replace(b"Tail", b"Changed")})
    assert publish(live, tx.revalidate(live).candidate).files[GUIDE] == live.files[
        GUIDE
    ].replace(b"old", b"new")


@st.composite
def _doc_and_v4a_patch(draw: st.DrawFn) -> tuple[str, str, str]:
    """Generate a Markdown doc, expected modified doc, and matching V4A patch."""
    base_lines = [
        f"line-{i}" for i in range(draw(st.integers(min_value=2, max_value=8)))
    ]
    modified = list(base_lines)
    start = draw(st.integers(min_value=0, max_value=len(base_lines) - 1))
    end = draw(st.integers(min_value=start + 1, max_value=len(base_lines)))
    action = draw(st.sampled_from(("replace", "insert", "delete")))
    hunk_lines: list[str] = []
    if start > 0:
        hunk_lines.append(f" {base_lines[start - 1]}")
    if action == "insert":
        added = f"inserted-{draw(PLAIN_WORD)}"
        modified.insert(start, added)
        hunk_lines.append(f"+{added}")
        hunk_lines.append(f" {base_lines[start]}")
    elif action == "delete":
        del modified[start:end]
        hunk_lines.extend(f"-{line}" for line in base_lines[start:end])
    else:
        replacement = f"updated-{draw(PLAIN_WORD)}"
        modified[start:end] = [replacement]
        hunk_lines.extend(f"-{line}" for line in base_lines[start:end])
        hunk_lines.append(f"+{replacement}")
    if end < len(base_lines) and action != "insert":
        hunk_lines.append(f" {base_lines[end]}")
    header = "# Guide\n\n"
    original_doc = header + "\n".join(base_lines) + "\n"
    modified_doc = header + ("\n".join(modified) + "\n" if modified else "")
    patch = "@@ # Guide\n" + "\n".join(hunk_lines) + "\n"
    return original_doc, modified_doc, patch


@given(case=_doc_and_v4a_patch())
def test_v4a_structured_patch_apply_and_undo_roundtrip(
    case: tuple[str, str, str],
) -> None:
    """Structured V4A patches apply cleanly to modified_doc and undo byte-for-byte."""
    original_doc, modified_doc, patch = case
    base = Snapshot({GUIDE: original_doc.encode("utf-8")})
    parsed = parse_v4a(GUIDE_VFS, patch)
    pending, _ = plan(base, (parsed,))
    committed, after = commit(base, pending)
    assert after.files[GUIDE].decode("utf-8") == modified_doc
    committed.verify_applied(after)
    restored = publish(after, prepare_undo(committed, after).inverse)
    assert restored.files == base.files
