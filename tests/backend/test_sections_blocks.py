"""Setext, H6, metadata-only, nested selection, list-embedded headings, and open-fence rules."""

from pathlib import Path, PurePosixPath

import pytest

from mdrefit.backend import Backend
from mdrefit.domain.intents import (
    Insert,
    Move,
    Remove,
    Step,
    Update,
    UpdateContext,
    UpdateScope,
)
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.errors import Reason
from mdrefit.storage.filesystem import Snapshot
from mdrefit.storage.workspace import path_to_vfs
from tests.assertions import raises_conflict
from tests.backend.support import plan

from .support import commit, prepare_undo, publish


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (b"# Doc\n\nIntro.\n", b"# Doc\n\nIntro.\n\nTwo\n---\n\nBody.\n"),
        (b"# Doc\n", b"# Doc\n\nTwo\n---\n\nBody.\n"),
        (b"# Doc", b"# Doc\n\nTwo\n---\n\nBody.\n"),
        (b"One\n===\n", b"One\n===\n\nTwo\n---\n\nBody.\n"),
        (b"# Doc\n\n## One\n", b"# Doc\n\n## One\n\nTwo\n---\n\nBody.\n"),
    ],
    ids=["with-intro", "atx-eol", "atx-no-eol", "setext", "nested-empty"],
)
def test_insert_setext_heading_after_empty_body_heading(
    source: bytes, expected: bytes
) -> None:
    """Setext blank-line separation routes to BODY instead of crossing HEADING bounds."""
    doc = PurePosixPath("a.md")
    base = Snapshot({doc: source})
    tx, _ = plan(
        base,
        (
            Insert(
                content="Two\n---\n\nBody.\n",
                destination=VfsDestination(path_to_vfs(doc)),
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert live.files[doc] == expected
    undone = publish(live, prepare_undo(committed, live).inverse)
    assert undone.files[doc] == base.files[doc]


def test_insert_subtree_with_leading_blank_line_explains_separator() -> None:
    path = PurePosixPath("guide.md")
    base = Snapshot({path: b"# Guide\n\nBody.\n"})
    insert = Insert(
        content="\n## Next\n\nDetails.\n",
        destination=VfsDestination(path_to_vfs(path)),
    )

    with raises_conflict(
        Reason.CONSTRAINT,
        match="Start the section with its heading.*blank line.*preceding body",
    ):
        plan(base, (insert,))


def test_insert_full_document_with_leading_blank_line_at_vacant_path() -> None:
    path = PurePosixPath("new.md")
    base = Snapshot({})
    content = "\n# Guide\n\nBody.\n"
    tx, _ = plan(
        base, (Insert(content=content, destination=VfsDestination(path_to_vfs(path))),)
    )

    committed, live = commit(base, tx)
    assert live.files[path] == content.encode()
    assert publish(live, prepare_undo(committed, live).inverse) == base


@pytest.mark.parametrize("copy", [False, True], ids=["move", "copy"])
def test_h6_section_survives_preview_apply_retry_and_undo(copy: bool) -> None:
    deep_heading_source = "".join(
        f"{'#' * level} Level {level}\n" for level in range(1, 7)
    ).encode()
    source, receiver, index = map(
        PurePosixPath, ("deep.md", "docs/deep.md", "index.md")
    )
    link = b"[Deep](deep.md#level-6)\n"
    base = Snapshot({source: deep_heading_source, index: link})
    donor = path_to_vfs(source).child(VfsPathPart.heading("Level 1", 1))
    slot = VfsDestination(path_to_vfs(receiver))
    operation = (
        Insert(content=donor, destination=slot)
        if copy
        else Move(source=donor, destination=slot)
    )
    tx, tx_cand = plan(base, (operation,), repair_links=True)
    assert not any("reaches H" in warning for warning in tx_cand.effects.warnings)
    committed, live = commit(base, tx)
    assert live.files[receiver] == deep_heading_source
    assert live.files[source] == (deep_heading_source if copy else b"")
    assert live.files[index] == (link if copy else b"[Deep](docs/deep.md#level-6)\n")
    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse) == base


@pytest.mark.parametrize(
    ("destination", "content", "expected"),
    [
        ("a.md", "Two\n---\n\nBody.\n", b"---\ntitle: Hi\n---\nTwo\n---\n\nBody.\n"),
        (
            "a.md/@references",
            "[r]: https://example.com\n",
            b"---\ntitle: Hi\n---\n[r]: https://example.com\n",
        ),
    ],
    ids=["setext-heading", "references"],
)
def test_unterminated_frontmatter_insert_round_trips(
    destination: str, content: str, expected: bytes
) -> None:
    """Unterminated frontmatter receives only one terminator LF, never two."""
    doc = PurePosixPath("a.md")
    base = Snapshot({doc: b"---\ntitle: Hi\n---"})
    tx, _ = plan(
        base,
        (Insert(content=content, destination=VfsDestination.parse(destination)),),
    )

    committed, live = commit(base, tx)
    committed.verify_applied(live)

    assert live.files[doc] == expected
    assert publish(live, prepare_undo(committed, live).inverse) == base


@pytest.mark.parametrize("delimiter", [b"---", b"+++"], ids=["yaml", "toml"])
def test_append_to_metadata_only_document_reverses_separator(delimiter: bytes) -> None:
    path = PurePosixPath("guide.md")
    raw = delimiter + b"\nlabel: Guide\n" + delimiter
    base = Snapshot({path: raw})
    tx, _ = plan(
        base,
        (Insert(content="# Intro\n", destination=VfsDestination(path_to_vfs(path))),),
    )
    committed, live = commit(base, tx)
    assert live.files[path] == raw + b"\n# Intro\n"
    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_nested_selection_remove_and_insert() -> None:
    path = PurePosixPath("guide.md")
    raw = (
        b"## Installation\n\n### Notes\n\nFirst.\n\n## Usage\n\n### Notes\n\nSecond.\n"
    )
    base = Snapshot({path: raw})
    usage = VfsPathPart.heading("Usage", 2)
    target = VfsPath((*path_to_vfs(path).parts, usage, VfsPathPart.heading("Notes", 3)))
    tx, _ = plan(base, (Remove(target=target),))
    committed, live = commit(base, tx)
    assert live.files[path] == b"## Installation\n\n### Notes\n\nFirst.\n\n## Usage\n\n"
    assert publish(live, prepare_undo(committed, live).inverse).files == base.files

    new = "### FAQ\n\nAnswers.\n"
    tx_ins, _ = plan(
        live,
        (
            Insert(
                content=new,
                destination=VfsDestination(path_to_vfs(path).child(usage)),
            ),
        ),
    )
    committed_ins, after_ins = commit(live, tx_ins)
    assert after_ins.files[path] == live.files[path] + new.encode()
    assert publish(after_ins, prepare_undo(committed_ins, after_ins).inverse) == live


@pytest.mark.parametrize("scope_name", ["body", "heading"])
@pytest.mark.parametrize(
    "opener",
    [b"- Different\n", b"- First\n\n- First\n"],
    ids=["renamed-opener", "duplicated-opener"],
)
def test_list_text_edits_tolerate_enclosing_opener_drift(
    scope_name: str, opener: bytes
) -> None:
    path = PurePosixPath("list.md")
    original = b"- First\n\n  ## Task\n\n  Details.\n\n# Tail\n"
    old, new = ("Details", "Edited") if scope_name == "body" else ("Task", "Renamed")
    operation = Update(
        target=path_to_vfs(path).child(VfsPathPart.heading("Task", 2)),
        scope=UpdateScope(scope_name),
        old=old,
        new=new,
        context=UpdateContext(),
    )
    base = Snapshot({path: original})
    tx, _ = plan(base, (operation,))
    intro = b"Unrelated introduction.\n\n"
    safe = Snapshot({path: intro + original})
    committed, applied = commit(safe, tx)
    expected = (intro + original).replace(old.encode(), new.encode())
    assert applied.files[path] == expected
    committed.verify_applied(applied)
    drifted_postimage = Snapshot({path: expected.replace(b"- First\n", opener)})
    committed.verify_applied(drifted_postimage)
    undone_drifted = publish(
        drifted_postimage, prepare_undo(committed, drifted_postimage).inverse
    )
    assert undone_drifted.files[path] == (intro + original).replace(
        b"- First\n", opener
    )
    assert publish(applied, prepare_undo(committed, applied).inverse) == safe


@pytest.mark.parametrize(
    ("replacement", "indent"),
    [("Details. ", b""), ("Details.\n  ", b""), ("Details. ", b"  ")],
    ids=["trailing-space-dedented", "indented-continuation", "trailing-space-nested"],
)
def test_list_body_update_does_not_absorb_or_nest_untouched_sibling(
    replacement: str, indent: bytes
) -> None:
    path = PurePosixPath("list.md")
    original = b"- ## Task\n\n  Details.\n" + indent + b"- Neighbor\n"
    base = Snapshot({path: original})
    section = path_to_vfs(path).child(VfsPathPart.heading("Task", 2))
    unsafe = Update(
        target=section, scope=UpdateScope.BODY, old="Details.\n", new=replacement
    )
    with raises_conflict(Reason.CONSTRAINT):
        plan(base, (unsafe,))
    safe = Update(
        target=section, scope=UpdateScope.BODY, old="Details.\n", new="Edited.\n"
    )
    tx, _ = plan(base, (safe,))
    committed, live = commit(base, tx)
    assert live.files[path] == original.replace(b"Details.", b"Edited.")
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_list_body_update_can_intentionally_replace_nested_item() -> None:
    path = PurePosixPath("list.md")
    original = b"- ## Task\n\n  Details.\n  - Nested\n- Neighbor\n"
    base = Snapshot({path: original})
    section = path_to_vfs(path).child(VfsPathPart.heading("Task", 2))
    operation = Update(
        target=section,
        scope=UpdateScope.BODY,
        old="  - Nested",
        new="  Continuation.",
    )
    tx, _ = plan(base, (operation,))
    committed, live = commit(base, tx)
    assert live.files[path] == original.replace(b"  - Nested", b"  Continuation.")
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_list_body_update_cannot_move_replacement_outside_its_item() -> None:
    path = PurePosixPath("list.md")
    base = Snapshot({path: b"---\n# Comment\n...\n- ## Task\n\n  Details.\n\n# Tail\n"})
    section = path_to_vfs(path).child(VfsPathPart.heading("Task", 2))
    update = Update(
        target=section, scope=UpdateScope.BODY, old="  Details.", new="Outside."
    )
    with raises_conflict(Reason.CONSTRAINT, match="line 4"):
        plan(base, (update,))


@pytest.mark.parametrize("op_kind", ["remove", "copy", "move", "update-sibling"])
def test_list_embedded_section_refuses_sibling_spanning_operations(
    op_kind: str,
) -> None:
    path, target = PurePosixPath("list.md"), PurePosixPath("target.md")
    section = path_to_vfs(path).child(VfsPathPart.heading("Task", 2))
    slot = VfsDestination(path_to_vfs(target))
    base = Snapshot({path: b"- ## Task\n- Sibling\n"})
    ops = {
        "remove": Remove(target=section),
        "copy": Insert(content=section, destination=slot),
        "move": Move(source=section, destination=slot),
        "update-sibling": Update(
            target=section, scope=UpdateScope.BODY, old="Sibling", new="Other"
        ),
    }
    with raises_conflict(Reason.CONSTRAINT):
        plan(base, (ops[op_kind],))


def test_list_title_edit_preserves_sibling_that_cannot_be_removed_with_section() -> (
    None
):
    path = PurePosixPath("list.md")
    section = path_to_vfs(path).child(VfsPathPart.heading("Task", 2))
    base = Snapshot({path: b"- ## Task\n- Sibling\n"})
    title = Update(target=section, scope=UpdateScope.HEADING, old="Task", new="Renamed")
    tx, _ = plan(base, (title,))
    committed, live = commit(base, tx)
    assert live.files[path] == b"- ## Renamed\n- Sibling\n"
    assert publish(live, prepare_undo(committed, live).inverse) == base


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (b"- ## Task\n", b"- ## Renamed\n"),
        (b"1. ## Task\n", b"1. ## Renamed\n"),
        (b"  ## Task\n", b"  ## Renamed\n"),
        (b"- Task\n  ---\n", b"- Renamed\n  ---\n"),
        (b"  Task\n  ---\n", b"  Renamed\n  ---\n"),
    ],
    ids=["ul-atx", "ol-atx", "indented-atx", "ul-setext", "indented-setext"],
)
def test_plain_heading_update_preserves_list_marker_and_indentation(
    source: bytes, expected: bytes
) -> None:
    """Whole-heading plain-title replacement keeps indentation and list markers."""
    doc = PurePosixPath("doc.md")
    base = Snapshot({doc: source})
    target = VfsPath.parse("doc.md/## Task")
    tx, _ = plan(
        base,
        (Update(target=target, scope=UpdateScope.HEADING, old=None, new="Renamed"),),
    )

    committed, live = commit(base, tx)
    committed.verify_applied(live)

    assert live.files[doc] == expected
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_delete_list_embedded_heading_is_rejected() -> None:
    path = PurePosixPath("list.md")
    prefix = b"# Root\n\n- first\n\n  filler\n\n"
    task = b"  ## Task\n\n  Details.\n\n  - Nested item\n\n"
    tail = b"# Tail\n"
    base = Snapshot({path: prefix + task + tail})
    operation = Remove(
        target=VfsPath(
            (
                *path_to_vfs(path).parts,
                VfsPathPart.heading("Root", 1),
                VfsPathPart.heading("Task", 2),
            )
        )
    )
    with raises_conflict(Reason.CONSTRAINT):
        plan(base, (operation,))


def test_carried_open_fence_refuses_before_heading() -> None:
    source, dest = PurePosixPath("source.md"), PurePosixPath("dest.md")
    base = Snapshot(
        {source: b"## Move\n\n```py\nx\n\n", dest: b"# Target\n\n## Tail\n"}
    )
    move = Move(
        source=path_to_vfs(source).child(VfsPathPart.heading("Move", 2)),
        destination=VfsDestination(
            path_to_vfs(dest).child(VfsPathPart.heading("Target", 1)),
            before=VfsPathPart.heading("Tail", 2),
        ),
    )
    with raises_conflict(Reason.CONSTRAINT):
        plan(base, (move,))


def test_carried_open_fence_allows_eof() -> None:
    source, dest = PurePosixPath("source.md"), PurePosixPath("dest.md")
    original = b"## Move\n\n```py\nx\n\n"
    root = b"# Target\n\n"
    base = Snapshot({source: original, dest: root})
    move = Move(
        source=path_to_vfs(source).child(VfsPathPart.heading("Move", 2)),
        destination=VfsDestination(
            path_to_vfs(dest).child(VfsPathPart.heading("Target", 1)),
        ),
    )
    tx, tx_cand = plan(base, (move,))
    assert tx_cand.effects.warnings == ()
    committed, live = commit(base, tx)
    assert live.files[dest] == root + original
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_nested_open_fence_is_rejected_without_writing() -> None:
    path = PurePosixPath("guide.md")
    base = Snapshot({path: b"# Guide\n\n> ```py\n> code\n"})
    insert = Insert(
        destination=VfsDestination(path_to_vfs(path)),
        content="## Next\n\nBody.\n",
    )
    with raises_conflict(Reason.CONSTRAINT):
        plan(base, (insert,))


def test_trim_donor_tails_preserves_trailing_blank_line_inside_open_fence() -> None:
    source, dest = PurePosixPath("guide.md"), PurePosixPath("out.md")
    original = b"- ## Keep\n\n  ```text\n  code\n\n## Move\n\nBody.\n"
    base = Snapshot({source: original})
    move = Move(
        source=path_to_vfs(source).child(VfsPathPart.heading("Move", 2)),
        destination=VfsDestination(path_to_vfs(dest)),
    )
    tx, _ = plan(base, (move,))
    committed, live = commit(base, tx)
    assert live.files[source] == b"- ## Keep\n\n  ```text\n  code\n\n"
    assert publish(live, prepare_undo(committed, live).inverse) == base


@pytest.mark.parametrize(
    "content",
    ["- # Item\n", "# Parent\n\n- ## Child\n"],
    ids=["root-list-heading", "nested-list-heading"],
)
def test_insert_list_embedded_section_rejected_without_registering(
    tmp_path: Path, content: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Structural insertion of list-embedded headings fails during prepare and leaves history empty."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "doc.md").write_bytes(b"# Doc\n")
    monkeypatch.setenv("MDREFIT_STATE_DIR", str(tmp_path / "state"))
    backend = Backend.for_workspace(ws)
    op = Insert(content=content, destination=VfsDestination.parse("doc.md"))

    with raises_conflict(Reason.CONSTRAINT, match="list-embedded"):
        backend.prepare((Step(operation=op),))

    assert backend.list_records() == ()


def test_insert_full_document_with_list_heading_remains_supported() -> None:
    """Full-document creation at a vacant path still accepts frontmatter with a list heading."""
    path = PurePosixPath("new.md")
    base = Snapshot({})
    content = "---\ntitle: New\n---\n- # Item\n"
    tx, _ = plan(
        base, (Insert(content=content, destination=VfsDestination(path_to_vfs(path))),)
    )

    committed, live = commit(base, tx)
    committed.verify_applied(live)

    assert live.files[path] == content.encode()
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_insert_vacant_markdown_accepts_single_list_embedded_heading() -> None:
    """Vacant Markdown file creation uses physical ownership even for a single list-embedded heading."""
    path = PurePosixPath("new.md")
    base = Snapshot({})
    content = "- # Task\n"
    tx, _ = plan(
        base, (Insert(content=content, destination=VfsDestination(path_to_vfs(path))),)
    )

    committed, live = commit(base, tx)
    committed.verify_applied(live)

    assert live.files[path] == content.encode()
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_literal_single_section_insert_into_vacant_uses_whole_document_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Literal single-section insert into a vacant file owns the whole document and blocks undo on external additions."""
    from mdrefit.errors import TransactionCode
    from tests.assertions import raises_transaction

    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("MDREFIT_STATE_DIR", str(tmp_path / "state"))
    backend = Backend.for_workspace(ws)
    prepared = backend.prepare(
        (
            Step(
                operation=Insert(
                    content="# New\n\nBody.\n",
                    destination=VfsDestination.parse("new.md"),
                )
            ),
        )
    )
    assert not isinstance(prepared, type(None))
    from mdrefit.backend import PreparedEdit

    assert isinstance(prepared, PreparedEdit)
    backend.apply(prepared.edit_id)
    target = ws / "new.md"
    assert target.read_bytes() == b"# New\n\nBody.\n"

    target.write_bytes(b"# New\n\nBody.\n\n# External\n\nAdded.\n")
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED):
        backend.undo(prepared.edit_id)


def test_move_section_with_nested_list_embedded_child_to_same_slot_still_rejects() -> (
    None
):
    """_move_section runs node.check_subtree() before skipping a no-op same-slot move."""
    doc = PurePosixPath("doc.md")
    base = Snapshot({doc: b"# Parent\n\n- ## Child\n\n  Item.\n"})
    op = Move(
        source=VfsPath.parse("doc.md/# Parent"),
        destination=VfsDestination.parse("doc.md"),
    )
    with raises_conflict(Reason.CONSTRAINT, match="list-embedded"):
        plan(base, (op,))
