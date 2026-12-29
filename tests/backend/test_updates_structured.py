"""ALL scope, heading, Setext/H6, frontmatter, multi-document Update, and suggestion tests."""

from pathlib import PurePosixPath

import pytest

from mdrefit.domain.intents import (
    Insert,
    Move,
    Update,
    UpdateContext,
    UpdateScope,
)
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.errors import InputErrorCode, Reason
from mdrefit.storage.filesystem import (
    Snapshot,
    path_to_vfs,
)
from tests.assertions import raises_conflict, raises_input

from .support import commit, move_file, plan, publish
from .support import guide_snapshot as snapshot


def test_body_update_with_unclosed_fence_reports_fence_error() -> None:
    """Replacing a body before a sibling heading with an unclosed fence raises fence error."""
    base = Snapshot({PurePosixPath("doc.md"): b"# A\n\nOld.\n\n# B\n"})
    with raises_conflict(Reason.CONSTRAINT, match="unclosed code fence"):
        plan(
            base,
            (
                Update(
                    target=VfsPath.parse("doc.md/# A"),
                    scope=UpdateScope.BODY,
                    old=None,
                    new="```py\nprint(1)\n",
                ),
            ),
        )


def test_all_scope_updates_heading_and_its_body() -> None:
    path = PurePosixPath("guide.md")
    base = snapshot("# SQLite\n\nSQLite\n")
    operation = Update(
        target=path_to_vfs(path),
        scope=UpdateScope.ALL,
        old="SQLite",
        new="PostgreSQL",
    )
    tx, _ = plan(base, (operation,))
    committed, live = commit(base, tx)
    assert live.files[path] == b"# PostgreSQL\n\nPostgreSQL\n"
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files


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
    base = Snapshot({PurePosixPath("a.md"): source})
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
    assert live.files[PurePosixPath("a.md")] == expected
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files


@pytest.mark.parametrize(
    "corrupted",
    [b"\xff\xfe", b"## Dup\r\n\nBody\n"],
    ids=["invalid-utf8", "mixed-line-endings"],
)
def test_revalidate_reports_ambiguous_when_duplicate_heading_file_cannot_decode(
    corrupted: bytes,
) -> None:
    path = PurePosixPath("guide.md")
    base = Snapshot({path: b"## Dup\n\nBody\n\n## Dup\n\nOther\n"})
    op = Update(
        target=VfsPath.parse("guide.md/## Dup[1]"),
        scope=UpdateScope.BODY,
        old="Body",
        new="Changed",
    )
    tx, _ = plan(base, (op,))
    with raises_conflict(Reason.AMBIGUOUS):
        tx.revalidate(Snapshot({path: corrupted}))


def test_update_whole_body_with_old_none_replaces_and_undoes() -> None:
    guide = PurePosixPath("guide.md")
    base = Snapshot(
        {guide: b"---\ntitle: Old\n---\n\n# Guide\n\nBody text.\n\n## Sub\n"}
    )
    operation = Update(
        target=VfsPath.parse("guide.md/# Guide"),
        scope=UpdateScope.BODY,
        old=None,
        new="\nReplaced body.\n\n",
    )
    tx, _ = plan(base, (operation,))
    committed, live = commit(base, tx)
    assert (
        live.files[guide]
        == b"---\ntitle: Old\n---\n\n# Guide\n\nReplaced body.\n\n## Sub\n"
    )
    assert publish(live, committed.prepare_undo(live).inverse) == base


@pytest.mark.parametrize(
    "scope", [UpdateScope.BODY, UpdateScope.ALL], ids=["body", "all"]
)
def test_update_frontmatter_yaml_supports_body_and_all(scope: UpdateScope) -> None:
    guide = PurePosixPath("guide.md")
    base = Snapshot(
        {guide: b"---\ntitle: Old\n---\n\n# Guide\n\nBody text.\n\n## Sub\n"}
    )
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
    committed, fm_live = commit(base, fm_tx)
    assert (
        fm_live.files[guide]
        == b"---\ntitle: New\n---\n\n# Guide\n\nBody text.\n\n## Sub\n"
    )
    assert publish(fm_live, committed.prepare_undo(fm_live).inverse) == base


def test_update_heading_level_respects_hierarchy_and_h6() -> None:
    guide = PurePosixPath("guide.md")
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
    committed, lvl_live = commit(level_base, lvl_tx)
    assert lvl_live.files[guide] == b"# Top\n\n### Mid\n\n#### Leaf\n"
    assert publish(lvl_live, committed.prepare_undo(lvl_live).inverse) == level_base
    with raises_conflict(Reason.CONSTRAINT):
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


def test_full_document_insert_into_vacant_path_and_undo() -> None:
    full_doc = "---\ntitle: Created\n---\n\n# Created\n\nHello.\n"
    base = Snapshot({})
    ins_tx, _ = plan(
        base,
        (
            Insert(
                content=full_doc, destination=VfsDestination(VfsPath.parse("new.md"))
            ),
        ),
    )
    committed, ins_live = commit(base, ins_tx)
    assert ins_live.files[PurePosixPath("new.md")] == full_doc.encode()
    committed.verify_applied(ins_live)
    assert publish(ins_live, committed.prepare_undo(ins_live).inverse) == base


def test_move_merges_donor_frontmatter_and_restores_on_undo() -> None:
    donor, recv = PurePosixPath("donor.md"), PurePosixPath("recv.md")
    merge_base = Snapshot(
        {
            donor: b"---\ntitle: Guide\n---\n\n# Donor\n\nPayload.\n",
            recv: b"# Recv\n",
        }
    )
    tx, _ = plan(merge_base, (move_file(donor, recv),))
    committed, merged = commit(merge_base, tx)
    assert (
        merged.files[recv] == b"---\ntitle: Guide\n---\n# Recv\n\n# Donor\n\nPayload.\n"
    )
    restored = publish(merged, committed.prepare_undo(merged).inverse)
    assert restored.files == merge_base.files


def test_missing_heading_suggests_up_to_five_candidates() -> None:
    """ConflictError(MISSING) suggests exactly 5 candidate VfsPaths in the document."""
    guide = PurePosixPath("guide.md")
    headings = "\n\n".join(f"## Note {i}\n\nBody {i}." for i in range(1, 8))
    base = Snapshot({guide: f"# Guide\n\n{headings}\n".encode()})
    with raises_conflict(Reason.MISSING) as exc:
        plan(
            base,
            (
                Update(
                    target=VfsPath.parse("guide.md/# Guide/## Note"),
                    scope=UpdateScope.BODY,
                    old="Body",
                    new="Other",
                ),
            ),
        )
    message = str(exc.value)
    assert "Did you mean: " in message
    suggestions = message.split("Did you mean: ", 1)[1].rstrip("?").split(", ")
    assert len(suggestions) == 5
    assert all(s.startswith("guide.md/") for s in suggestions)


@pytest.mark.parametrize(
    ("old", "new"),
    [("=====", "-----"), ("Title\n=====", "Title\n-----")],
)
def test_setext_heading_level_update_and_undo(old: str, new: str) -> None:
    """R16: Update(scope=HEADING) supports Setext level changes and restores cleanly on undo."""
    doc = PurePosixPath("a.md")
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
    atx_doc = PurePosixPath("atx.md")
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

    setext_doc = PurePosixPath("setext.md")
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
    doc = PurePosixPath("doc.md")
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

    acc_base = Snapshot({doc: b"---\ntitle: Alpha\n---\n\nOld body.\n"})
    _fm_tx, fm_cand = plan(
        acc_base,
        (
            Update(
                target=VfsPath.parse("doc.md/@frontmatter.yaml"),
                scope=UpdateScope.BODY,
                old="Alpha",
                new="Beta",
            ),
        ),
    )
    assert fm_cand.effects.replacements == 1
    _body_tx, body_cand = plan(
        acc_base,
        (
            Update(
                target=VfsPath.parse("doc.md"),
                scope=UpdateScope.BODY,
                old=None,
                new="\nNew body.\n",
            ),
        ),
    )
    assert body_cand.effects.replacements == 1

    mixed_base = Snapshot(
        {
            PurePosixPath("doc.md"): b"---\ntitle: Alpha\n---\n\nOld text.\n",
            PurePosixPath("other.md"): b"# Other\n\nOld text and Old text.\n",
        }
    )
    _mixed_tx, mixed_cand = plan(
        mixed_base,
        (
            Update(
                target=VfsPath.parse("doc.md"),
                scope=UpdateScope.ALL,
                old="Old text",
                new="Old text",
            ),
            Update(
                target=VfsPath.parse("other.md"),
                scope=UpdateScope.PROSE,
                old="Old text",
                new="New text",
            ),
        ),
    )
    assert mixed_cand.effects.replacements == 2


@pytest.mark.parametrize(
    ("operation", "expected_reason"),
    [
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
    ],
    ids=[
        "empty-old",
        "metadata-prose",
        "absent-metadata",
        "opaque-file",
        "missing-link",
    ],
)
def test_update_scope_and_metadata_constraint_errors(
    operation: Update, expected_reason: Reason
) -> None:
    base = Snapshot(
        {
            PurePosixPath("doc.md"): b"# Guide\n\nBody.\n",
            PurePosixPath("fm.md"): b"---\ntitle: Hi\n---\n\nBody.\n",
            PurePosixPath("data.bin"): b"\x00\x01",
        }
    )
    with raises_conflict(expected_reason):
        plan(base, (operation,))


@pytest.mark.parametrize("scope", [UpdateScope.PROSE, UpdateScope.ALL])
def test_multi_document_update_lifecycle_counts_and_scoped_undo(
    scope: UpdateScope,
) -> None:
    a, b = PurePosixPath("docs/a.md"), PurePosixPath("docs/b.md")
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
        with raises_conflict(Reason.MODIFIED):
            check(drifted)

    # A new unowned destination collision also blocks drifted undo.
    colliding = Snapshot(
        dict(drifted.files) | {b: b"# Guide\n\nOur mdrefit-powered mdrefit workflow.\n"}
    )
    with raises_conflict(Reason.MODIFIED):
        committed.prepare_undo(colliding)


@pytest.mark.parametrize(
    ("target_a", "target_b", "scope"),
    [
        ("a.md", "a.md", UpdateScope.PROSE),
        ("a.md/# A", "b.md/# B", UpdateScope.BODY),
        ("a.md/# A", "b.md", UpdateScope.PROSE),
    ],
    ids=["duplicate-doc", "body-scope", "section-target"],
)
def test_ordered_updates_resolve_each_scope_and_own_each_match(
    target_a: str, target_b: str, scope: UpdateScope
) -> None:
    base = Snapshot(
        {
            PurePosixPath("a.md"): b"# A\n\nOld.\n",
            PurePosixPath("b.md"): b"# B\n\nOld.\n",
        }
    )
    if target_a == target_b:
        with raises_conflict(Reason.MISSING):
            plan(
                base,
                (
                    Update(
                        target=VfsPath.parse(target_a),
                        scope=scope,
                        old="Old",
                        new="New",
                    ),
                )
                * 2,
            )
        return
    tx, _ = plan(
        base,
        (
            Update(target=VfsPath.parse(target_a), scope=scope, old="Old", new="New"),
            Update(target=VfsPath.parse(target_b), scope=scope, old="Old", new="New"),
        ),
    )
    _, updated = commit(base, tx)
    assert updated.files == {
        PurePosixPath("a.md"): b"# A\n\nNew.\n",
        PurePosixPath("b.md"): b"# B\n\nNew.\n",
    }


def test_update_all_replaces_full_document_preserving_heading_keys() -> None:
    doc = PurePosixPath("guide.md")
    base = Snapshot({doc: b"# Old\n\nBody.\n"})
    operation = Update(
        target=VfsPath.parse("guide.md"),
        scope=UpdateScope.ALL,
        old=None,
        new="# Old\n\nReplaced.\n",
    )
    tx, _ = plan(base, (operation,))
    committed, live = commit(base, tx)
    assert live.files[doc] == b"# Old\n\nReplaced.\n"
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_multi_target_literal_update_fails_when_any_target_is_missing() -> None:
    multi_base = Snapshot({PurePosixPath("a.md"): b"# A\n\nhello\n"})
    operations = tuple(
        Update(
            target=VfsPath.parse(name),
            scope=UpdateScope.PROSE,
            old="hello",
            new="world",
        )
        for name in ("a.md", "missing.md")
    )
    with raises_conflict(Reason.MISSING):
        plan(multi_base, operations)


def test_insert_metadata_into_doc_with_frontmatter_is_occupied() -> None:
    base = Snapshot({PurePosixPath("doc.md"): b"---\ntitle: Hi\n---\n\n# Guide\n"})
    with raises_conflict(Reason.OCCUPIED):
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


def test_move_suggests_a_missing_parent_without_making_the_source_optional() -> None:
    base = snapshot("# Guide\n\n## Installation\n\nSteps.\n")
    move = Move(
        source=VfsPath.parse("guide.md/## Installation"),
        destination=VfsDestination(VfsPath.parse("install.md")),
    )
    with raises_conflict(Reason.MISSING) as error:
        plan(base, (move,))
    assert "Did you mean: guide.md/# Guide/## Installation?" in str(error.value)


def test_missing_heading_suggestions_rank_closest_and_preserve_duplicate_indices() -> (
    None
):
    base = Snapshot(
        {
            PurePosixPath("doc.md"): (
                b"# Guide\n\n## Installation\n\nSteps.\n\n"
                b"## Notes\n\nA.\n\n## Notes\n\nB.\n\n## Changelog\n\nC.\n"
            ),
        }
    )
    with raises_conflict(Reason.MISSING) as typo_err:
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
    assert "doc.md/# Guide/## Installation" in str(typo_err.value)
    assert "## Changelog" not in str(typo_err.value)

    with raises_conflict(Reason.MISSING) as dup_err:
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


@pytest.mark.parametrize(
    ("operation", "expected_reason"),
    [
        pytest.param(
            Update(
                target=VfsPath.parse("guide.md"),
                scope=UpdateScope.FILE_LINK,
                old="",
                new="b.md",
            ),
            InputErrorCode.INVALID_OPERATION,
            id="file-link-empty-old",
        ),
        pytest.param(
            Update(
                target=VfsPath.parse("guide.md"),
                scope=UpdateScope.FILE_LINK,
                old="a.md",
                new="",
            ),
            Reason.CONSTRAINT,
            id="file-link-root-endpoint",
        ),
        pytest.param(
            Update(
                target=VfsPath.parse("guide.md"),
                scope=UpdateScope.HEADING,
                old="Guide",
                new="Manual",
            ),
            Reason.CONSTRAINT,
            id="heading-scope-on-document",
        ),
        pytest.param(
            Update(
                target=VfsPath.parse("guide.md/@frontmatter.yaml"),
                scope=UpdateScope.BODY,
                old="",
                new="extra: 1\n",
            ),
            Reason.CONSTRAINT,
            id="metadata-empty-old-without-context",
        ),
        pytest.param(
            Update(
                target=VfsPath.parse("guide.md/# Guide"),
                scope=UpdateScope.ALL,
                old=None,
                new="# Replaced\n",
            ),
            Reason.CONSTRAINT,
            id="whole-all-on-section",
        ),
        pytest.param(
            Update(
                target=VfsPath.parse("guide.md/# Guide"),
                scope=UpdateScope.PROSE,
                old=None,
                new="Body.\n",
            ),
            Reason.CONSTRAINT,
            id="whole-prose-omitting-old",
        ),
        pytest.param(
            Update(
                target=VfsPath.parse("guide.md/@references"),
                scope=UpdateScope.PROSE,
                old="[a]: a.md",
                new="[a]: b.md",
            ),
            Reason.CONSTRAINT,
            id="references-prose-scope",
        ),
    ],
)
def test_update_validation_rejects_invalid_target_scope_combinations(
    operation: Update, expected_reason: Reason | InputErrorCode
) -> None:
    """Update rejects unsupported target/scope/empty-old combinations cleanly."""
    base = snapshot("---\ntitle: Guide\n---\n# Guide\n\nBody.\n\n[a]: a.md\n")
    if isinstance(expected_reason, InputErrorCode):
        with raises_input(expected_reason):
            plan(base, (operation,))
    else:
        with raises_conflict(expected_reason):
            plan(base, (operation,))


def test_cross_file_move_keeps_blank_line_before_donor_references() -> None:
    """Donor tail trimming preserves blank separation before closing reference definitions."""
    donor = PurePosixPath("donor.md")
    dest = PurePosixPath("dest.md")
    base = Snapshot(
        {
            donor: b"# Donor\n\n## Keep\n\nSee [r].\n\n## Move\n\nMoved.\n\n[r]: https://example.com\n",
            dest: b"# Dest\n",
        }
    )
    move = Move(
        source=VfsPath.parse("donor.md/# Donor/## Move"),
        destination=VfsDestination(VfsPath.parse("dest.md/# Dest")),
    )
    tx, _ = plan(base, (move,))
    committed, live = commit(base, tx)
    assert (
        live.files[donor]
        == b"# Donor\n\n## Keep\n\nSee [r].\n\n[r]: https://example.com\n"
    )
    assert publish(live, committed.prepare_undo(live).inverse) == base
