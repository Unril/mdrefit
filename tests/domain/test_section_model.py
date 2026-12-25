"""Tests for Heading, Section, and Document invariants, nesting, lists, and fences."""

from pathlib import Path

import pytest

from mdrefit.domain.changes import TextSlice
from mdrefit.domain.documents import Document, Fragment, Heading, MarkdownText
from mdrefit.domain.edits import CharOffset
from mdrefit.domain.intents import (
    Insert,
    Move,
    Remove,
    Update,
    UpdateContext,
    UpdateScope,
)
from mdrefit.domain.markdown import LineNumber, OpenFence
from mdrefit.domain.paths import (
    VacantDestination,
    VfsDestination,
    VfsEntry,
    VfsEntryKind,
    VfsPath,
    VfsPathPart,
)
from mdrefit.engine import plan
from mdrefit.errors import ConflictError, Reason
from mdrefit.storage.filesystem import Snapshot, path_to_vfs
from tests.backend.support import commit, publish, snapshot_evidence


def test_section_model_preserves_spelling_and_clone_independence() -> None:
    raw = b"Intro.\n\nGuide\n=====\n\nOverview.\n\n## Notes ##\n\nOne.\n\n## Notes\n\nTwo.\n"
    doc = Document.parse(raw.decode())
    guide = doc.children.select(VfsPathPart.heading("Guide", 1))
    first = guide.children.select(VfsPathPart.heading("Notes", 2, occurrence=1))
    second = guide.children.select(VfsPathPart.heading("Notes", 2, occurrence=2))
    assert doc.body.source == "Intro.\n\n"
    assert guide.heading.source == "Guide\n=====\n"
    assert guide.heading.name == "# Guide"
    assert first.heading.source == "## Notes ##\n"
    assert first.heading.name == "## Notes"
    assert doc.render() == raw.decode()

    clone = guide.clone()
    clone_first = clone.children.select(VfsPathPart.heading("Notes", 2, occurrence=1))
    clone_first.body = MarkdownText("\nIndependent.\n")
    assert first.body.source == "\nOne.\n\n"
    assert clone_first.body.source == "\nIndependent.\n"

    guide.children.remove(second)
    guide.children.insert(second, before=first)
    assert list(guide.children.addressed()) == [
        (VfsPathPart.heading("Notes", 2, occurrence=1), second),
        (VfsPathPart.heading("Notes", 2, occurrence=2), first),
    ]


def test_extended_headings_are_treated_as_body_text() -> None:
    raw = (
        b"# Guide\n\n\\####### Escaped\n\n#######\n\n####### ###\n\n"
        b"#######No space\n\n    ####### Indented code\n\n"
        b"```md\n####### Fenced\n```\n\n> ####### Quoted\n\n"
        b"#######\tDeep *Title* ###\n\n############ Leaf\n\n############ Leaf\n"
    )
    doc = Document.parse(raw.decode())
    guide = doc.children.select(VfsPathPart.heading("Guide", 1))
    assert not guide.children
    assert doc.parsed_markdown().slugs == ("guide",)
    assert doc.render() == raw.decode()


def test_normalize_levels_preserves_setext_and_rejects_above_h6() -> None:
    root = Document.parse("Title\n=====\n\n#### Child\n\n###### Leaf\n").children[0]
    assert root.heading.at_level(2).source == "Title\n-----\n"
    with pytest.raises(ConflictError, match=r"Leaf.*H7") as exc:
        root.normalize_levels(5)
    assert exc.value.reason == Reason.CONSTRAINT


@pytest.mark.parametrize(
    ("source", "title", "spelling"),
    [
        (b"Title ###\n=========\n", "Title ###", "###### Title ### #\n"),
        (b"Title ###\n---------\n", "Title ###", "###### Title ### #\n"),
        (b"Title#\n======\n", "Title#", "###### Title#\n"),
        (b"## Title ###\n", "Title", "###### Title ###\n"),
    ],
    ids=["setext-h1", "setext-h2", "attached-hash", "atx-closing-marker"],
)
def test_normalize_heading_preserves_literal_title_on_reload(
    source: bytes, title: str, spelling: str
) -> None:
    root = Document.parse(source.decode()).children[0]
    root.normalize_levels(6)
    assert root.heading_key == (title, 6)
    assert root.heading.source == spelling
    assert Document.parse(root.render()).children[0].heading_key == (title, 6)
    with pytest.raises(ConflictError, match="H7") as exc:
        root.normalize_levels(7)
    assert exc.value.reason == Reason.CONSTRAINT


@pytest.fixture
def deep_heading_source() -> bytes:
    return "".join(f"{'#' * level} Level {level}\n" for level in range(1, 7)).encode()


def test_h6_document_renders_and_rejects_normalization_past_h6(
    deep_heading_source: bytes,
) -> None:
    doc = Document.parse(deep_heading_source.decode())
    assert doc.render() == deep_heading_source.decode()
    with pytest.raises(ConflictError, match=r"Level 1.*H7") as exc:
        doc.children[0].normalize_levels(7)
    assert exc.value.reason == Reason.CONSTRAINT


@pytest.mark.parametrize("copy", [False, True], ids=["move", "copy"])
def test_h6_section_survives_preview_apply_retry_and_undo(
    deep_heading_source: bytes, copy: bool
) -> None:
    source, receiver, index = map(Path, ("deep.md", "docs/deep.md", "index.md"))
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
    validated = tx.revalidate(base)
    live = publish(base, validated.candidate)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    assert live.files[receiver] == deep_heading_source
    assert live.files[source] == (deep_heading_source if copy else b"")
    assert live.files[index] == (link if copy else b"[Deep](docs/deep.md#level-6)\n")
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_section_model_rejects_cycles_without_mutating_subtrees() -> None:
    raw = b"# Guide\n\n## Notes\n"
    document = Document.parse(raw.decode())
    guide = document.children.select(VfsPathPart.heading("Guide", 1))
    notes = guide.children.select(VfsPathPart.heading("Notes", 2))
    with pytest.raises(ConflictError) as exc:
        notes.children.insert(guide)
    assert exc.value.reason == Reason.CONSTRAINT
    assert document.render() == raw.decode()


def test_join_assigns_the_blank_separator_to_the_section_body() -> None:
    section = Document.parse("# Guide").children[0]
    section.separate_from_next()
    assert section.heading.source == "# Guide\n"
    assert section.body.source == "\n"
    assert section.render() == "# Guide\n\n"


@pytest.mark.parametrize("delimiter", [b"---", b"+++"])
def test_append_to_metadata_only_document_reverses_separator(delimiter: bytes) -> None:
    path = Path("guide.md")
    raw = delimiter + b"\nlabel: Guide\n" + delimiter
    base = Snapshot({path: raw})
    tx, _ = plan(
        base,
        (
            Insert(
                content="# Intro\n",
                destination=VfsDestination(path_to_vfs(path)),
            ),
        ),
    )
    validated = tx.revalidate(base)
    live = publish(base, validated.candidate)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    assert live.files[path] == raw + b"\n# Intro\n"
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_nested_selection_remove_and_insert() -> None:
    path = Path("guide.md")
    raw = (
        b"## Installation\n\n### Notes\n\nFirst.\n\n## Usage\n\n### Notes\n\nSecond.\n"
    )
    base = Snapshot({path: raw})
    usage = VfsPathPart.heading("Usage", 2)
    target = VfsPath((*path_to_vfs(path).parts, usage, VfsPathPart.heading("Notes", 3)))
    tx, tx_cand = plan(base, (Remove(target=target),))
    committed, live = commit(base, tx)
    assert live.files[path] == b"## Installation\n\n### Notes\n\nFirst.\n\n## Usage\n\n"
    assert publish(live, committed.prepare_undo(live).inverse).files == base.files

    new = "### FAQ\n\nAnswers.\n"
    tx, tx_cand = plan(
        live,
        (
            Insert(
                content=new,
                destination=VfsDestination(path_to_vfs(path).child(usage)),
            ),
        ),
    )
    assert publish(live, tx_cand).files[path] == live.files[path] + new.encode()


@pytest.mark.parametrize("scope_name", ["body", "heading"])
@pytest.mark.parametrize(
    "opener",
    [b"- Different\n", b"- First\n\n- First\n"],
    ids=["renamed-opener", "duplicated-opener"],
)
def test_list_text_edits_check_enclosing_opener_through_lifecycle(
    scope_name: str, opener: bytes
) -> None:
    path = Path("list.md")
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
    # List opener text drift is permitted after list_owners removal (Section.in_list is structural only).
    intro = b"Unrelated introduction.\n\n"
    safe = Snapshot({path: intro + original})
    validated = tx.revalidate(safe)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    expected = (intro + original).replace(old.encode(), new.encode())
    applied = publish(safe, validated.candidate)
    assert applied.files[path] == expected
    committed.verify_applied(applied)
    drifted_postimage = Snapshot({path: expected.replace(b"- First\n", opener)})
    committed.verify_applied(drifted_postimage)
    undone_drifted = publish(
        drifted_postimage, committed.prepare_undo(drifted_postimage).inverse
    )
    assert undone_drifted.files[path] == (intro + original).replace(
        b"- First\n", opener
    )
    assert publish(applied, committed.prepare_undo(applied).inverse) == safe


@pytest.mark.parametrize(
    ("replacement", "indent"),
    [("Details. ", b""), ("Details.\n  ", b""), ("Details. ", b"  ")],
)
def test_list_body_update_does_not_absorb_or_nest_untouched_sibling(
    replacement: str, indent: bytes
) -> None:
    path = Path("list.md")
    original = b"- ## Task\n\n  Details.\n" + indent + b"- Neighbor\n"
    base = Snapshot({path: original})
    section = path_to_vfs(path).child(VfsPathPart.heading("Task", 2))
    unsafe = Update(
        target=section, scope=UpdateScope.BODY, old="Details.\n", new=replacement
    )
    with pytest.raises(ConflictError) as exc:
        plan(base, (unsafe,))
    assert exc.value.reason == Reason.CONSTRAINT
    safe = Update(
        target=section, scope=UpdateScope.BODY, old="Details.\n", new="Edited.\n"
    )
    tx, _ = plan(base, (safe,))
    committed, live = commit(base, tx)
    assert live.files[path] == original.replace(b"Details.", b"Edited.")
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_list_body_update_can_intentionally_replace_nested_item() -> None:
    path = Path("list.md")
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
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_list_body_update_cannot_move_replacement_outside_its_item() -> None:
    path = Path("list.md")
    base = Snapshot({path: b"---\n# Comment\n...\n- ## Task\n\n  Details.\n\n# Tail\n"})
    section = path_to_vfs(path).child(VfsPathPart.heading("Task", 2))
    update = Update(
        target=section, scope=UpdateScope.BODY, old="  Details.", new="Outside."
    )
    with pytest.raises(ConflictError, match="line 4") as exc:
        plan(base, (update,))
    assert exc.value.reason == Reason.CONSTRAINT


def test_list_title_edit_preserves_sibling_that_cannot_be_removed_with_section() -> (
    None
):
    path, target = Path("list.md"), Path("target.md")
    section = path_to_vfs(path).child(VfsPathPart.heading("Task", 2))
    slot = VfsDestination(path_to_vfs(target))
    base = Snapshot({path: b"- ## Task\n- Sibling\n"})
    for operation in (
        Remove(target=section),
        Insert(content=section, destination=slot),
        Move(source=section, destination=slot),
        Update(target=section, scope=UpdateScope.BODY, old="Sibling", new="Other"),
    ):
        with pytest.raises(ConflictError) as exc:
            plan(base, (operation,))
        assert exc.value.reason == Reason.CONSTRAINT
    title = Update(target=section, scope=UpdateScope.HEADING, old="Task", new="Renamed")
    tx, _ = plan(base, (title,))
    committed, live = commit(base, tx)
    assert live.files[path] == b"- ## Renamed\n- Sibling\n"
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_delete_list_embedded_heading_is_rejected() -> None:
    path = Path("list.md")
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
    with pytest.raises(ConflictError, match="list-embedded heading") as exc:
        plan(base, (operation,))
    assert exc.value.reason is Reason.CONSTRAINT


@pytest.mark.parametrize("position", ["before", "eof"])
def test_carried_open_fence_refuses_before_heading_and_allows_eof(
    position: str,
) -> None:
    source, dest = Path("source.md"), Path("dest.md")
    original = b"## Move\n\n```py\nx\n\n"
    root = b"# Target\n\n"
    sibling = b"## Tail\n"
    base = Snapshot(
        {source: original, dest: root + (sibling if position == "before" else b"")}
    )
    move = Move(
        source=path_to_vfs(source).child(VfsPathPart.heading("Move", 2)),
        destination=VfsDestination(
            path_to_vfs(dest).child(VfsPathPart.heading("Target", 1)),
            before=VfsPathPart.heading("Tail", 2) if position == "before" else None,
        ),
    )
    if position == "before":
        with pytest.raises(ConflictError, match="unclosed code fence") as exc:
            plan(base, (move,))
        assert exc.value.reason is Reason.CONSTRAINT
        return
    tx, tx_cand = plan(base, (move,))
    assert tx_cand.effects.warnings == ()
    committed, live = commit(base, tx)
    assert live.files[dest] == root + original
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_nested_open_fence_is_rejected_without_writing() -> None:
    path = Path("guide.md")
    base = Snapshot({path: b"# Guide\n\n> ```py\n> code\n"})
    insert = Insert(
        destination=VfsDestination(path_to_vfs(path)),
        content="## Next\n\nBody.\n",
    )
    with pytest.raises(ConflictError) as exc:
        plan(base, (insert,))
    assert exc.value.reason == Reason.CONSTRAINT
    assert "unclosed code fence" in str(exc.value)


def test_trim_donor_tails_preserves_trailing_blank_line_inside_open_fence() -> None:
    source, dest = Path("guide.md"), Path("out.md")
    original = b"- ## Keep\n\n  ```text\n  code\n\n## Move\n\nBody.\n"
    base = Snapshot({source: original})
    move = Move(
        source=path_to_vfs(source).child(VfsPathPart.heading("Move", 2)),
        destination=VfsDestination(path_to_vfs(dest)),
    )
    tx, _ = plan(base, (move,))
    committed, live = commit(base, tx)
    assert live.files[source] == b"- ## Keep\n\n  ```text\n  code\n\n"
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_model_and_classify_invariants_reject_invalid_states() -> None:
    move = Move(
        source=VfsPath.parse("a.md/# A"),
        destination=VfsDestination(path_to_vfs(Path("newdir"))),
    )
    with pytest.raises(ConflictError) as exc_dir:
        move.classify(
            source=VfsEntry(VfsPath.parse("a.md/# A"), VfsEntryKind.SECTION),
            destination=VacantDestination(
                path_to_vfs(Path("newdir")),
                VfsEntry(path_to_vfs(Path()), VfsEntryKind.DIRECTORY),
                VfsEntryKind.DIRECTORY,
            ),
        )
    assert exc_dir.value.reason == Reason.CONSTRAINT

    with pytest.raises(ConflictError) as exc_slice:
        TextSlice(
            owner=path_to_vfs(Path("a.md")),
            fragment=Fragment.BODY,
            source="hello",
            start=CharOffset(0),
            value="WRONG",
        )
    assert exc_slice.value.reason == Reason.CONSTRAINT

    doc = Document.parse("# Plain\n\nbody\n")
    with pytest.raises(ConflictError) as exc_meta:
        doc.metadata_lines()
    assert exc_meta.value.reason == Reason.MISSING

    with pytest.raises(ConflictError) as exc_gain:
        doc.set_heading(
            doc.children[0], doc.children[0].heading.with_source("- # Plain\n")
        )
    assert exc_gain.value.reason == Reason.CONSTRAINT

    listed = Document.parse("- # Outer\n\n  body\n")
    with pytest.raises(ConflictError) as exc_drop:
        listed.set_heading(
            listed.children[0], Heading(source="# Outer\n", title="Outer", level=1)
        )
    assert exc_drop.value.reason == Reason.CONSTRAINT


@pytest.mark.parametrize(
    ("raw_title", "level", "expected_source", "expected_title"),
    [
        ("Title", 2, "## Title\n", "Title"),
        ("Title ###", 3, "### Title ### #\n", "Title ###"),
        ("Title#", 2, "## Title#\n", "Title#"),
        ("#", 1, "# # #\n", "#"),
        ("##", 1, "# ## #\n", "##"),
        ("Title ## ", 1, "# Title ##  #\n", "Title ##"),
    ],
)
def test_heading_atx_preserves_trailing_hashes(
    raw_title: str, level: int, expected_source: str, expected_title: str
) -> None:
    built = Heading.atx(raw_title, level)
    assert (built.source, built.title, built.level) == (
        expected_source,
        expected_title,
        level,
    )


@pytest.mark.parametrize(
    ("title", "level"),
    [
        ("", 1),
        ("   ", 2),
        ("Title", 0),
        ("Title", -1),
        ("Line 1\nLine 2", 1),
    ],
)
def test_heading_atx_rejects_invalid_inputs(title: str, level: int) -> None:
    with pytest.raises(ConflictError) as exc:
        Heading.atx(title, level)
    assert exc.value.reason == Reason.CONSTRAINT


def test_document_open_fence_tracks_closure_prefix_end_and_frontmatter() -> None:
    unclosed = Document.parse("# Title\n\n```py\nx = 1\n")
    assert unclosed.open_fence() == OpenFence(
        markup="```", nested=False, line=LineNumber(3)
    )

    closed = Document.parse("# Title\n\n```py\nx = 1\n```\n\nAfter.\n")
    assert closed.open_fence() is None
    mid = CharOffset(closed.markdown().index("x = 1"))
    assert closed.open_fence(mid) == OpenFence(
        markup="```", nested=False, line=LineNumber(3)
    )

    with_frontmatter = Document.parse("---\ntitle: T\n---\n\n```md\nhello\n")
    assert with_frontmatter.open_fence() == OpenFence(
        markup="```", nested=False, line=LineNumber(2)
    )


def test_equivalent_treats_only_lf_as_line_break() -> None:
    """F13: equivalent does not strip spaces before Unicode/control line breaks."""
    from mdrefit.domain.documents import equivalent

    assert equivalent("hello \nworld\n", "hello\nworld\n") is True
    assert equivalent("hello \u2028world\n", "hello\u2028world\n") is False
    assert equivalent("hello \fworld\n", "hello\fworld\n") is False


def test_vfs_draft_outputs_excludes_cleaned_directories_from_removed_files() -> None:
    """F02: Cleaned empty parent directories stay out of DraftOutputs.removed_files."""
    from mdrefit.domain.paths import VfsPath
    from mdrefit.domain.vfs import VfsDraft
    from mdrefit.storage.filesystem import FileSystem

    base = Snapshot({Path("dir/a.md"): b"# A\n"})
    draft = VfsDraft(FileSystem(base))
    draft.remove_physical_file(VfsPath.parse("dir/a.md"))
    draft.cleanup_empty_removed_dirs((VfsPath.parse("dir"),))
    out = draft.outputs()
    assert VfsPath.parse("dir") in out.cleanup_dirs
    assert VfsPath.parse("dir") not in out.removed_files


def test_missing_intermediate_heading_suggests_intermediate_segment() -> None:
    """F03: Missing intermediate heading hints match the missing segment, not the leaf."""
    from mdrefit.domain.paths import VfsPath
    from mdrefit.domain.vfs import VfsDraft
    from mdrefit.storage.filesystem import FileSystem

    base = Snapshot({Path("doc.md"): b"# Alpha\n\n## Leaf\n\nBody.\n"})
    draft = VfsDraft(FileSystem(base))
    with pytest.raises(ConflictError) as exc:
        draft.resolve(VfsPath.parse("doc.md/# Alpa/## Leaf"))
    assert exc.value.reason is Reason.MISSING
    assert "doc.md/# Alpha" in str(exc.value)


def test_scan_links_keeps_query_only_inline_link() -> None:
    """F13: scan_links preserves query-only links such as [x](?a=1)."""
    from mdrefit.domain.links import scan_links

    links = scan_links("[Filter](?a=1)\n")
    assert len(links) == 1
    assert links[0].query == "?a=1"
