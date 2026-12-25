"""Tests for Heading, Section, and Document invariants, nesting, and fences."""

from pathlib import Path

import pytest

from mdrefit.domain.changes import TextSlice
from mdrefit.domain.documents import (
    Document,
    Fragment,
    Heading,
    MarkdownText,
    equivalent,
    replace_document,
)
from mdrefit.domain.edits import CharOffset
from mdrefit.domain.intents import Move
from mdrefit.domain.markdown import LineNumber, OpenFence
from mdrefit.domain.paths import (
    VacantDestination,
    VfsDestination,
    VfsEntry,
    VfsEntryKind,
    VfsPath,
    VfsPathPart,
)
from mdrefit.domain.vfs import VfsDraft
from mdrefit.errors import ConflictError, Reason
from mdrefit.storage.filesystem import FileSystem, Snapshot, path_to_vfs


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
    with pytest.raises(ConflictError) as exc:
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
    with pytest.raises(ConflictError) as exc:
        root.normalize_levels(7)
    assert exc.value.reason == Reason.CONSTRAINT


def test_h6_document_renders_and_rejects_normalization_past_h6() -> None:
    deep_heading_source = "".join(
        f"{'#' * level} Level {level}\n" for level in range(1, 7)
    )
    doc = Document.parse(deep_heading_source)
    assert doc.render() == deep_heading_source
    with pytest.raises(ConflictError) as exc:
        doc.children[0].normalize_levels(7)
    assert exc.value.reason == Reason.CONSTRAINT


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


def test_document_edit_preserves_list_heading_text_edits() -> None:
    original = "- Entry\n  ## Task\n\n  Details.\n"
    doc = Document.parse(original)
    replace_document(doc, original.replace("Entry", "Other"))
    assert doc.markdown() == original.replace("Entry", "Other")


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
    """equivalent does not strip spaces before Unicode/control line breaks."""
    assert equivalent("hello \nworld\n", "hello\nworld\n") is True
    assert equivalent("hello \u2028world\n", "hello\u2028world\n") is False
    assert equivalent("hello \fworld\n", "hello\fworld\n") is False


def test_vfs_draft_outputs_excludes_cleaned_directories_from_removed_files() -> None:
    """Cleaned empty parent directories stay out of DraftOutputs.removed_files."""
    base = Snapshot({Path("dir/a.md"): b"# A\n"})
    draft = VfsDraft(FileSystem(base))
    draft.remove_physical_file(VfsPath.parse("dir/a.md"))
    draft.cleanup_empty_removed_dirs((VfsPath.parse("dir"),))
    out = draft.outputs()
    assert VfsPath.parse("dir") in out.cleanup_dirs
    assert VfsPath.parse("dir") not in out.removed_files


def test_missing_intermediate_heading_suggests_intermediate_segment() -> None:
    """Missing intermediate heading hints match the missing segment, not the leaf."""
    base = Snapshot({Path("doc.md"): b"# Alpha\n\n## Leaf\n\nBody.\n"})
    draft = VfsDraft(FileSystem(base))
    with pytest.raises(ConflictError) as exc:
        draft.resolve(VfsPath.parse("doc.md/# Alpa/## Leaf"))
    assert exc.value.reason is Reason.MISSING
    assert "doc.md/# Alpha" in str(exc.value)
