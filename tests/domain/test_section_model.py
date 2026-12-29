"""Tests for Heading, Section, and Document invariants, nesting, and fences."""

from pathlib import PurePosixPath

import pytest

from mdrefit.domain.changes import (
    ChangeSet,
    ConsumedDocument,
    PhysicalAction,
    PhysicalChange,
    Relocation,
    RemovedFile,
    TextSlice,
    surviving_restored_files,
)
from mdrefit.domain.documents import (
    Document,
    Fragment,
    Heading,
    Section,
)
from mdrefit.domain.draft import VfsDraft
from mdrefit.domain.edits import CharOffset
from mdrefit.domain.intents import (
    Insert,
    Move,
    MoveKind,
    Patch,
    PatchHunk,
    QuerySource,
    Remove,
    Update,
    UpdateContext,
    UpdateScope,
    VfsDestination,
)
from mdrefit.domain.markdown import LineNumber, OpenFence, ParsedSource
from mdrefit.domain.matching import replacement_starts
from mdrefit.domain.paths import VfsPath, VfsPathPart, heading_key
from mdrefit.domain.virtual_overlay import VirtualOverlay
from mdrefit.domain.workspace import VacantDestination, VfsEntry, VfsEntryKind
from mdrefit.engine import Step
from mdrefit.engine import plan as plan_engine
from mdrefit.errors import Reason
from mdrefit.storage.filesystem import FileSystem, Snapshot, path_to_vfs
from tests.assertions import raises_conflict


def test_section_model_preserves_spelling_and_clone_independence() -> None:
    raw = b"Intro.\n\nGuide\n=====\n\nOverview.\n\n## Notes ##\n\nOne.\n\n## Notes\n\nTwo.\n"
    doc = Document.parse(raw.decode())
    guide = doc.children.select(VfsPathPart.heading("Guide", 1))
    first = guide.children.select(VfsPathPart.heading("Notes", 2, occurrence=1))
    second = guide.children.select(VfsPathPart.heading("Notes", 2, occurrence=2))
    assert doc.body == "Intro.\n\n"
    assert guide.heading.source == "Guide\n=====\n"
    assert guide.heading.name == "# Guide"
    assert first.heading.source == "## Notes ##\n"
    assert first.heading.name == "## Notes"
    assert doc.render() == raw.decode()

    clone = guide.clone()
    clone_first = clone.children.select(VfsPathPart.heading("Notes", 2, occurrence=1))
    clone_first.body = "\nIndependent.\n"
    assert first.body == "\nOne.\n\n"
    assert clone_first.body == "\nIndependent.\n"

    guide.children.remove(second)
    guide.children.insert(0, second)
    assert list(guide.children.addressed()) == [
        (VfsPathPart.heading("Notes", 2, occurrence=1), second),
        (VfsPathPart.heading("Notes", 2, occurrence=2), first),
    ]


def test_document_clone_shares_syntax_and_keeps_owners_independent() -> None:
    source = (
        "---\ntitle: Guide\n---\nIntro.\n\n# A\n\n## B\n\n[see][ref]\n\n[ref]: x.md\n"
    )
    original = Document.parse(source)
    copied = original.clone()

    assert copied.render() == source
    assert copied.analysis() is original.analysis()
    copied.children[0].children[0].body = "\nChanged.\n\n"
    copied.references = "[ref]: other.md\n"
    assert copied.analysis().source.text.endswith(
        "## B\n\nChanged.\n\n[ref]: other.md\n"
    )
    assert original.render() == source
    original.children.remove(original.children[0])
    assert copied.children[0].heading.title == "A"


def test_fragment_offsets_include_empty_bodies_and_exclude_frontmatter() -> None:
    doc = Document.parse("---\nk: v\n---\n# A\n## B\n\n[ref]: x.md")
    parent = doc.children[0]
    child = parent.children[0]
    assert list(doc.fragment_offsets()) == [
        (doc, Fragment.PREAMBLE, "", 0),
        (parent, Fragment.HEADING, "# A\n", 0),
        (parent, Fragment.BODY, "", 4),
        (child, Fragment.HEADING, "## B\n", 4),
        (child, Fragment.BODY, "\n", 9),
        (doc, Fragment.REFERENCES, "[ref]: x.md", 10),
    ]


def test_reparse_reuses_exact_body_analysis_but_rechecks_frontmatter() -> None:
    body = "# Guide\n\n[link](one.md)\n\n[asset]: icon.png"
    doc = Document.parse("---\ntitle: Old\n---\n" + body)
    original = doc.analysis()

    refreshed = doc.reparse("---\ntitle: New\n---\n" + body)
    assert refreshed.analysis() is original
    assert refreshed.frontmatter is not None
    assert refreshed.frontmatter.interior == "title: New\n"
    assert doc.frontmatter is not None
    assert doc.frontmatter.interior == "title: Old\n"

    doc.children[0].body = "\n[link](two.md)\n\n"
    changed = doc.reparse(doc.render())
    assert changed.analysis() is not original
    assert [link.spelling for link in changed.analysis().links] == [
        "two.md",
        "icon.png",
    ]


def test_reparse_detects_frontmatter_in_cached_markdown() -> None:
    text = "---\ntitle: Main\n---\n# Guide\n"
    draft = Document.from_markdown(text)
    validated = draft.reparse(text)
    assert validated.frontmatter is not None
    assert validated.frontmatter.interior == "title: Main\n"
    assert validated.analysis().source.text == "# Guide\n"


def test_replacing_document_preserves_nodes_and_reuses_the_checked_revision() -> None:
    doc = Document.parse("# Title\nOld\n")
    node = doc.children[0]
    changed = "# Title\nUpdated\n\n[ref]: image.png"
    doc.replace_markdown(changed)
    assert doc.children[0] is node
    revision = doc.analysis()
    doc.replace_markdown(changed)
    assert doc.reparse(changed).analysis() is revision


def test_saved_subtree_keeps_nested_definitions_without_a_final_lf() -> None:
    source = '## Guide\n\nIntro\n\n#### Note\n\n[see][a]\n\n[a]: <asset.md>\n  "title"'
    saved = Section.parse(source)
    assert saved.body == "\nIntro\n\n"
    assert saved.children[0].body == '\n[see][a]\n\n[a]: <asset.md>\n  "title"'
    assert saved.render() == source
    assert Document.parse(source).references == '[a]: <asset.md>\n  "title"'


def test_heading_keeps_commonmark_unicode_title_edges() -> None:
    title = "\xa0Hello\u3000"
    assert Heading.atx(title).title == title
    heading = Document.parse("Old\n===\n").children[0].heading
    assert heading.format_replacement(title) == f"{title}\n===\n"


@pytest.mark.parametrize(
    "source", ["Plain text\n", "Preface\n\n# Main\n", "# Main\n\n# More\n"]
)
def test_saved_subtree_rejects_source_outside_one_root(source: str) -> None:
    with raises_conflict(Reason.CONSTRAINT):
        Section.parse(source)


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
    assert doc.analysis().source.slugs == ("guide",)
    assert doc.render() == raw.decode()


def test_normalize_levels_preserves_setext_and_rejects_above_h6() -> None:
    root = Document.parse("Title\n=====\n\n#### Child\n\n###### Leaf\n").children[0]
    assert root.heading.at_level(2).source == "Title\n-----\n"
    with raises_conflict(Reason.CONSTRAINT):
        root.normalize_levels(5)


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
    with raises_conflict(Reason.CONSTRAINT):
        root.normalize_levels(7)


def test_h6_document_renders_and_rejects_normalization_past_h6() -> None:
    deep_heading_source = "".join(
        f"{'#' * level} Level {level}\n" for level in range(1, 7)
    )
    doc = Document.parse(deep_heading_source)
    assert doc.render() == deep_heading_source
    with raises_conflict(Reason.CONSTRAINT):
        doc.children[0].normalize_levels(7)


def test_section_model_rejects_cycles_without_mutating_subtrees() -> None:
    raw = b"# Guide\n\n## Notes\n"
    document = Document.parse(raw.decode())
    guide = document.children.select(VfsPathPart.heading("Guide", 1))
    notes = guide.children.select(VfsPathPart.heading("Notes", 2))
    with raises_conflict(Reason.CONSTRAINT):
        notes.children.insert(0, guide)
    assert document.render() == raw.decode()


def test_join_assigns_the_blank_separator_to_the_section_body() -> None:
    section = Document.parse("# Guide").children[0]
    section.separate_from_next()
    assert section.heading.source == "# Guide\n"
    assert section.body == "\n"
    assert section.render() == "# Guide\n\n"


def test_document_edit_preserves_list_heading_text_edits() -> None:
    original = "- Entry\n  ## Task\n\n  Details.\n"
    doc = Document.parse(original)
    doc.replace_markdown(original.replace("Entry", "Other"))
    assert doc.markdown() == original.replace("Entry", "Other")


def test_model_and_classify_invariants_reject_invalid_states() -> None:
    with raises_conflict(Reason.CONSTRAINT):
        MoveKind.for_endpoints(
            source=VfsEntry(VfsPath.parse("a.md/# A"), VfsEntryKind.SECTION),
            destination=VacantDestination(
                path_to_vfs(PurePosixPath("newdir")),
                VfsEntry(path_to_vfs(PurePosixPath()), VfsEntryKind.DIRECTORY),
                VfsEntryKind.DIRECTORY,
            ),
        )

    with raises_conflict(Reason.CONSTRAINT):
        TextSlice(
            owner=path_to_vfs(PurePosixPath("a.md")),
            fragment=Fragment.BODY,
            source="hello",
            start=CharOffset(0),
            value="WRONG",
        )

    doc = Document.parse("# Plain\n\nbody\n")
    with raises_conflict(Reason.CONSTRAINT):
        doc.children[0].set_heading(doc.children[0].heading.with_source("- # Plain\n"))

    listed = Document.parse("- # Outer\n\n  body\n")
    with raises_conflict(Reason.CONSTRAINT):
        listed.children[0].set_heading(
            Heading(source="# Outer\n", title="Outer", level=1)
        )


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
    with raises_conflict(Reason.CONSTRAINT):
        Heading.atx(title, level)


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


def test_draft_recreates_removed_raw_file_as_a_step_owned_document() -> None:
    draft = VfsDraft(FileSystem(Snapshot({})).workspace)
    path = VfsPath.parse("guide.md")
    draft.restore_physical_file(path, b"# Original\r\n")
    assert draft.view.read_bytes(path) == b"# Original\r\n"
    draft.remove_physical_file(path)
    assert draft.view.resolve(path) is None

    draft.begin_step(include_ignored_glob=None)
    draft.create_document(path, "# Replacement\n")
    assert draft.resolve_physical(path) is not None
    assert draft.created_receivers == (path,)
    assert draft.read_physical_bytes(path) == b"# Replacement\n"
    assert path not in draft.outputs().removed_files

    draft.begin_step(include_ignored_glob=None)
    assert draft.created_receivers == ()
    assert draft.resolve_physical(path) is not None


def test_draft_exports_only_net_text_writes_after_each_step() -> None:
    guide, other, empty = map(VfsPath.parse, ("guide.md", "other.md", "new.md"))
    base = Snapshot(
        {
            PurePosixPath("guide.md"): b"Original\n",
            PurePosixPath("other.md"): b"[link](guide.md)\n",
        }
    )
    draft = VfsDraft(FileSystem(base).workspace)
    draft.load_documents((guide, other), discover_links=False)
    draft.documents[guide].body = "Changed\n"
    draft.changes()
    assert draft.outputs().documents == {guide: "Changed\n"}

    draft.begin_step(include_ignored_glob=None)
    draft.documents[guide].body = "Original\n"
    draft.create_document(empty)
    draft.changes()
    assert draft.read_text(other) == "[link](guide.md)\n"
    assert draft.outputs().documents == {empty: ""}


def test_vfs_draft_outputs_excludes_cleaned_directories_from_removed_files() -> None:
    """Cleaned empty parent directories stay out of DraftOutputs.removed_files."""
    base = Snapshot({PurePosixPath("dir/a.md"): b"# A\n"})
    draft = VfsDraft(FileSystem(base).workspace)
    draft.remove_physical_file(VfsPath.parse("dir/a.md"))
    draft.view.cleanup_empty_removed_dirs((VfsPath.parse("dir"),))
    out = draft.outputs()
    assert VfsPath.parse("dir") in out.cleanup_dirs
    assert VfsPath.parse("dir") not in out.removed_files


def test_missing_intermediate_heading_suggests_intermediate_segment() -> None:
    """Missing intermediate heading hints match the missing segment, not the leaf."""
    base = Snapshot({PurePosixPath("doc.md"): b"# Alpha\n\n## Leaf\n\nBody.\n"})
    draft = VfsDraft(FileSystem(base).workspace)
    with raises_conflict(Reason.MISSING) as exc:
        draft.resolve(VfsPath.parse("doc.md/# Alpa/## Leaf"))
    assert "doc.md/# Alpha" in str(exc.value)


@pytest.mark.parametrize(
    ("source", "expected_title", "expected_marker"),
    [
        ("  \u2028Bar\n===\n", (2, 6), (7, 10)),
        ("1. 1\n   ---\n", (3, 4), (5, 11)),
        ("1. 1\n   2\n   ---\n", (3, 9), (10, 16)),
        ("1. 1  \n   2\n   ---\n", (3, 11), (12, 18)),
        ("1. foo\n   bar\n   ---\n", (3, 13), (14, 20)),
    ],
)
def test_setext_heading_regions_skip_list_marker_matching_title_text(
    source: str,
    expected_title: tuple[int, int],
    expected_marker: tuple[int, int],
) -> None:
    assert Document.parse(source).children[0].heading.regions() == (
        expected_title,
        expected_marker,
    )


def test_heading_update_targets_setext_title_not_list_marker() -> None:
    source = "1. 1\n   ---\n"
    op = Update(
        target=VfsPath.parse("doc.md/## 1"),
        scope=UpdateScope.HEADING,
        old="1",
        new="2",
    )
    assert replacement_starts(
        source, op, heading=Document.parse(source).children[0].heading
    ) == [3]


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("Line 1\\\nLine 2\n===\n", id="backslash-break"),
        pytest.param("Line 1  \nLine 2\n===\n", id="two-space-break"),
    ],
)
def test_multiline_setext_heading_at_level_preserves_key_and_slug(source: str) -> None:
    """Shifting multiline Setext headings with hard breaks to H3 keeps key and slug."""
    doc = Document.parse(source)
    section = doc.children[0]
    original_key = heading_key(section.heading.title, 3)
    original_slugs = ParsedSource(source).slugs
    shifted = section.heading.at_level(3)
    assert shifted.source == "### Line 1 Line 2\n"
    assert heading_key(shifted.title, 3) == original_key
    assert ParsedSource(shifted.source).slugs == original_slugs


def test_virtual_overlay_cleaned_directories_track_cancel_and_relocate() -> None:
    """Cleaned directories stay out of removed_files across cancel_removed_move and relocations."""
    base = Snapshot(
        {PurePosixPath("a/sub/file.md"): b"# A\n"},
        directories=frozenset({PurePosixPath("a"), PurePosixPath("a/sub")}),
    )
    overlay = VirtualOverlay(FileSystem(base).workspace)
    overlay.relocate_entries(
        Relocation(source=VfsPath.parse("a"), destination=VfsPath.parse("b"))
    )
    overlay.mark_cleaned(VfsPath.parse("b/sub"))
    overlay.cancel_removed_move(VfsPath.parse("b"))
    assert VfsPath.parse("a/sub") not in overlay.removed_files
    assert overlay.cleaned_directories == (VfsPath.parse("b/sub"),)

    overlay2 = VirtualOverlay(FileSystem(base).workspace)
    overlay2.relocate_entries(
        Relocation(source=VfsPath.parse("a"), destination=VfsPath.parse("b"))
    )
    overlay2.create_directory(VfsPath.parse("a/sub"))
    overlay2.mark_cleaned(VfsPath.parse("a/sub"))
    overlay2.relocate_entries(
        Relocation(source=VfsPath.parse("a"), destination=VfsPath.parse("c"))
    )
    assert VfsPath.parse("c/sub") not in overlay2.removed_files


def test_virtual_overlay_create_directory_clears_removed_directory() -> None:
    """Recreating a removed directory drops it from deleted_directories."""
    base = Snapshot({}, directories=frozenset({PurePosixPath("d")}))
    overlay = VirtualOverlay(FileSystem(base).workspace)
    path = VfsPath.parse("d")
    overlay.remove_directory(path)
    assert path in overlay.deleted_directories()
    overlay.create_directory(path)
    assert path not in overlay.deleted_directories()


@pytest.mark.parametrize(
    ("snapshot", "operations"),
    [
        pytest.param(
            Snapshot({}, directories=frozenset({PurePosixPath("d.md")})),
            (
                Remove(target=VfsPath.parse("d.md")),
                Insert(
                    content="# new\n", destination=VfsDestination(VfsPath.parse("d.md"))
                ),
            ),
            id="remove-empty-dir-then-insert-file",
        ),
        pytest.param(
            Snapshot(
                {},
                directories=frozenset({PurePosixPath("D.md")}),
                case_insensitive=True,
            ),
            (
                Remove(target=VfsPath.parse("D.md")),
                Insert(
                    content="# new\n", destination=VfsDestination(VfsPath.parse("d.md"))
                ),
            ),
            id="remove-alias-dir-then-insert-file",
        ),
        pytest.param(
            Snapshot(
                {PurePosixPath("a.md"): b"# a\n"},
                directories=frozenset({PurePosixPath("d.md")}),
            ),
            (
                Remove(target=VfsPath.parse("d.md")),
                Insert(
                    content=VfsPath.parse("a.md"),
                    destination=VfsDestination(VfsPath.parse("d.md")),
                ),
            ),
            id="remove-dir-then-copy-file",
        ),
        pytest.param(
            Snapshot({PurePosixPath("d"): b"raw"}),
            (
                Remove(target=VfsPath.parse("d")),
                Insert(
                    content="# a\n", destination=VfsDestination(VfsPath.parse("d/a.md"))
                ),
            ),
            id="remove-file-then-insert-nested-file",
        ),
        pytest.param(
            Snapshot({PurePosixPath("d"): b"raw", PurePosixPath("a.md"): b"# a\n"}),
            (
                Remove(target=VfsPath.parse("d")),
                Move(
                    source=VfsPath.parse("a.md"),
                    destination=VfsDestination(VfsPath.parse("d/x.md")),
                ),
            ),
            id="remove-file-then-move-under-dir",
        ),
        pytest.param(
            Snapshot(
                {PurePosixPath("d"): b"raw", PurePosixPath("src/x.md"): b"# x\n"},
                directories=frozenset({PurePosixPath("src")}),
            ),
            (
                Remove(target=VfsPath.parse("d")),
                Insert(
                    content=VfsPath.parse("src"),
                    destination=VfsDestination(VfsPath.parse("d")),
                ),
            ),
            id="remove-file-then-copy-nonempty-dir",
        ),
        pytest.param(
            Snapshot(
                {PurePosixPath("d"): b"raw"},
                directories=frozenset({PurePosixPath("src")}),
            ),
            (
                Remove(target=VfsPath.parse("d")),
                Insert(
                    content=VfsPath.parse("src"),
                    destination=VfsDestination(VfsPath.parse("d")),
                ),
            ),
            id="remove-file-then-copy-empty-dir",
        ),
    ],
)
def test_replacing_entry_kind_in_one_edit_is_rejected(
    snapshot: Snapshot, operations: tuple[Remove | Insert | Move, ...]
) -> None:
    """Removing a dir and creating a file (or vice versa) at the same path requires separate edits."""
    with raises_conflict(Reason.CONSTRAINT, match="separate edits"):
        plan_engine(
            FileSystem(snapshot), tuple(Step(operation=op) for op in operations)
        )


def test_removing_transient_opposite_kind_replacement_preserves_original_removal() -> (
    None
):
    """Remove(file d) + Copy(dir -> d) + Remove(d) yields a file deletion, not rmdir."""
    snap = Snapshot(
        {PurePosixPath("d"): b"raw"},
        directories=frozenset({PurePosixPath("src")}),
    )
    planned = plan_engine(
        FileSystem(snap),
        (
            Step(operation=Remove(target=VfsPath.parse("d"))),
            Step(
                operation=Insert(
                    content=VfsPath.parse("src"),
                    destination=VfsDestination(VfsPath.parse("d")),
                )
            ),
            Step(operation=Remove(target=VfsPath.parse("d"))),
        ),
    )
    assert isinstance(planned, tuple)
    _, cand, _ = planned
    assert [f.path for f in cand.batch.files] == [PurePosixPath("d")]
    assert cand.batch.files[0].after is None
    assert cand.batch.directories == ()

    dir_snap = Snapshot({}, directories=frozenset({PurePosixPath("d.md")}))
    dir_planned = plan_engine(
        FileSystem(dir_snap),
        (
            Step(operation=Remove(target=VfsPath.parse("d.md"))),
            Step(
                operation=Insert(
                    content="# tmp\n", destination=VfsDestination(VfsPath.parse("d.md"))
                )
            ),
            Step(operation=Remove(target=VfsPath.parse("d.md"))),
        ),
    )
    assert isinstance(dir_planned, tuple)
    _, dir_cand, _ = dir_planned
    assert dir_cand.batch.files == ()
    assert [d.path for d in dir_cand.batch.directories] == [PurePosixPath("d.md")]


def test_cancelled_move_over_removed_entry_restores_original_removal() -> None:
    """Remove(d) + Move(src -> d) + Remove(d) deletes both d and src instead of dropping d."""
    file_snap = Snapshot(
        {PurePosixPath("d"): b"raw", PurePosixPath("src/x.md"): b"# X\n"},
        directories=frozenset({PurePosixPath("src")}),
    )
    planned = plan_engine(
        FileSystem(file_snap),
        (
            Step(operation=Remove(target=VfsPath.parse("d"))),
            Step(
                operation=Move(
                    source=VfsPath.parse("src"),
                    destination=VfsDestination(VfsPath.parse("d")),
                )
            ),
            Step(operation=Remove(target=VfsPath.parse("d"))),
        ),
    )
    assert isinstance(planned, tuple)
    _, cand, _ = planned
    assert {f.path: f.after for f in cand.batch.files} == {
        PurePosixPath("d"): None,
        PurePosixPath("src/x.md"): None,
    }
    assert [d.path for d in cand.batch.directories] == [PurePosixPath("src")]
    assert cand.batch.relocations == ()

    dir_snap = Snapshot(
        {PurePosixPath("a.md"): b"# A\n"},
        directories=frozenset({PurePosixPath("d")}),
    )
    dir_planned = plan_engine(
        FileSystem(dir_snap),
        (
            Step(operation=Remove(target=VfsPath.parse("d"))),
            Step(
                operation=Move(
                    source=VfsPath.parse("a.md"),
                    destination=VfsDestination(VfsPath.parse("d")),
                )
            ),
            Step(operation=Remove(target=VfsPath.parse("d"))),
        ),
    )
    assert isinstance(dir_planned, tuple)
    _, dir_cand, _ = dir_planned
    assert {f.path: f.after for f in dir_cand.batch.files} == {
        PurePosixPath("a.md"): None
    }
    assert [d.path for d in dir_cand.batch.directories] == [PurePosixPath("d")]
    assert dir_cand.batch.relocations == ()


def test_moving_transient_opposite_kind_entry_away_preserves_original_removal() -> None:
    """Moving a staged replacement away leaves the original removal pinned at its source path."""
    file_snap = Snapshot(
        {PurePosixPath("d"): b"raw", PurePosixPath("src/x.md"): b"# X\n"},
        directories=frozenset({PurePosixPath("src")}),
    )
    planned = plan_engine(
        FileSystem(file_snap),
        (
            Step(operation=Remove(target=VfsPath.parse("d"))),
            Step(
                operation=Insert(
                    content=VfsPath.parse("src"),
                    destination=VfsDestination(VfsPath.parse("d")),
                )
            ),
            Step(
                operation=Move(
                    source=VfsPath.parse("d"),
                    destination=VfsDestination(VfsPath.parse("e")),
                )
            ),
        ),
    )
    assert isinstance(planned, tuple)
    _, cand, _ = planned
    assert {f.path: f.after for f in cand.batch.files} == {
        PurePosixPath("d"): None,
        PurePosixPath("e/x.md"): b"# X\n",
    }
    assert [d.path for d in cand.batch.directories] == [PurePosixPath("e")]
    assert cand.batch.relocations == ()

    dir_snap = Snapshot({}, directories=frozenset({PurePosixPath("d.md")}))
    dir_planned = plan_engine(
        FileSystem(dir_snap),
        (
            Step(operation=Remove(target=VfsPath.parse("d.md"))),
            Step(
                operation=Insert(
                    content="# E\n",
                    destination=VfsDestination(VfsPath.parse("d.md")),
                )
            ),
            Step(
                operation=Move(
                    source=VfsPath.parse("d.md"),
                    destination=VfsDestination(VfsPath.parse("e.md")),
                )
            ),
        ),
    )
    assert isinstance(dir_planned, tuple)
    _, dir_cand, _ = dir_planned
    assert {f.path: f.after for f in dir_cand.batch.files} == {
        PurePosixPath("e.md"): b"# E\n"
    }
    assert [d.path for d in dir_cand.batch.directories] == [PurePosixPath("d.md")]
    assert dir_cand.batch.relocations == ()


def test_transient_case_aliased_dir_over_removed_file_does_not_block_file_copy() -> (
    None
):
    """Removing a transiently created dir at d over removed file D leaves no phantom dir removal."""
    snap = Snapshot(
        {PurePosixPath("D"): b"raw", PurePosixPath("src2.md"): b"# S2\n"},
        directories=frozenset({PurePosixPath("src")}),
        case_insensitive=True,
    )
    planned = plan_engine(
        FileSystem(snap),
        (
            Step(operation=Remove(target=VfsPath.parse("D"))),
            Step(
                operation=Insert(
                    content=VfsPath.parse("src"),
                    destination=VfsDestination(VfsPath.parse("d")),
                )
            ),
            Step(operation=Remove(target=VfsPath.parse("d"))),
            Step(
                operation=Insert(
                    content=VfsPath.parse("src2.md"),
                    destination=VfsDestination(VfsPath.parse("d")),
                )
            ),
        ),
    )
    assert isinstance(planned, tuple)
    _, cand, _ = planned
    assert {f.path: f.after for f in cand.batch.files} == {
        PurePosixPath("D"): None,
        PurePosixPath("d"): b"# S2\n",
    }
    assert cand.batch.directories == ()


def test_transient_file_creation_removal_allows_directory_copy() -> None:
    """Transiently creating and removing a file does not leave a phantom file removal."""
    base_snap = Snapshot(
        {PurePosixPath("src/x.md"): b"# X\n"},
        directories=frozenset({PurePosixPath("src")}),
    )
    planned = plan_engine(
        FileSystem(base_snap),
        (
            Step(
                operation=Insert(
                    content="# tmp\n",
                    destination=VfsDestination(VfsPath.parse("new.md")),
                )
            ),
            Step(operation=Remove(target=VfsPath.parse("new.md"))),
            Step(
                operation=Insert(
                    content=VfsPath.parse("src"),
                    destination=VfsDestination(VfsPath.parse("new.md")),
                )
            ),
        ),
    )
    assert isinstance(planned, tuple)
    _, cand, _ = planned
    assert {f.path: f.after for f in cand.batch.files} == {
        PurePosixPath("new.md/x.md"): b"# X\n"
    }
    assert [d.path for d in cand.batch.directories] == [PurePosixPath("new.md")]

    folded_snap = Snapshot(
        {PurePosixPath("src/x.md"): b"# X\n"},
        directories=frozenset({PurePosixPath("D.md"), PurePosixPath("src")}),
        case_insensitive=True,
    )
    folded_planned = plan_engine(
        FileSystem(folded_snap),
        (
            Step(operation=Remove(target=VfsPath.parse("D.md"))),
            Step(
                operation=Insert(
                    content="# tmp\n",
                    destination=VfsDestination(VfsPath.parse("d.md")),
                )
            ),
            Step(operation=Remove(target=VfsPath.parse("d.md"))),
            Step(
                operation=Insert(
                    content=VfsPath.parse("src"),
                    destination=VfsDestination(VfsPath.parse("d.md")),
                )
            ),
        ),
    )
    assert isinstance(folded_planned, tuple)
    _, folded_cand, _ = folded_planned
    assert {f.path: f.after for f in folded_cand.batch.files} == {
        PurePosixPath("d.md/x.md"): b"# X\n"
    }
    assert {d.path: d.action.value for d in folded_cand.batch.directories} == {
        PurePosixPath("D.md"): "remove",
        PurePosixPath("d.md"): "create",
    }


@pytest.mark.parametrize(
    ("step", "expected"),
    [
        pytest.param(
            Step(
                operation=Insert(
                    content="héllo",
                    destination=VfsDestination(VfsPath.parse("a.md")),
                )
            ),
            6,
            id="insert-text",
        ),
        pytest.param(
            Step(
                operation=Insert(
                    content=VfsPath.parse("src.md"),
                    destination=VfsDestination(VfsPath.parse("a.md")),
                )
            ),
            0,
            id="copy-path",
        ),
        pytest.param(
            Step(
                operation=Insert(
                    content=QuerySource(root=VfsPath.parse("src.md"), select=".body"),
                    destination=VfsDestination(VfsPath.parse("a.md")),
                )
            ),
            0,
            id="insert-query",
        ),
        pytest.param(
            Step(
                operation=Update(
                    target=VfsPath.parse("a.md"),
                    scope=UpdateScope.ALL,
                    old="ab",
                    new="cde",
                    context=UpdateContext(before="f", after="gh"),
                )
            ),
            8,
            id="update-with-context",
        ),
        pytest.param(
            Step(
                operation=Update(
                    target=VfsPath.parse("a.md"),
                    scope=UpdateScope.ALL,
                    old="ab",
                    new=QuerySource(root=VfsPath.parse("src.md"), select=".body"),
                )
            ),
            2,
            id="update-query",
        ),
        pytest.param(
            Step(
                operation=Patch(
                    target=VfsPath.parse("a.md"),
                    hunks=(PatchHunk(old="ab\n", new="c\n", anchors=("de",)),),
                )
            ),
            7,
            id="patch-with-anchor",
        ),
        pytest.param(
            Step(operation=Remove(target=VfsPath.parse("a.md"))),
            0,
            id="remove",
        ),
    ],
)
def test_step_payload_bytes_counts_utf8_payloads(step: Step, expected: int) -> None:
    """Step.payload_bytes counts UTF-8 payload text across all operation variants."""
    assert step.payload_bytes() == expected


def test_surviving_restored_files_tracks_moves_removals_and_merges() -> None:
    """surviving_restored_files projects created files across relocations and removals."""
    a, b, c = map(VfsPath.parse, ("dir/a.md", "dir/b.md", "dir/c.md"))
    moved_a, moved_b, moved_c = map(VfsPath.parse, ("dst/a.md", "dst/b.md", "dst/c.md"))
    effects = (
        ChangeSet(
            write_set=(
                PhysicalChange(
                    action=PhysicalAction.RESTORE,
                    path=VfsPath.parse("dir"),
                    is_directory=True,
                    files=(
                        RemovedFile(path=a, raw=b"a"),
                        RemovedFile(path=b, raw=b"b"),
                        RemovedFile(path=c, raw=b"c"),
                    ),
                ),
                Relocation(
                    source=VfsPath.parse("dir"), destination=VfsPath.parse("dst")
                ),
            )
        ),
        ChangeSet(
            write_set=(
                PhysicalChange(
                    action=PhysicalAction.REMOVE,
                    path=moved_b,
                    is_directory=False,
                    files=(RemovedFile(path=moved_b, raw=b"b"),),
                ),
                ConsumedDocument(
                    action=PhysicalAction.REMOVE,
                    path=moved_c,
                    text="c",
                    receiver=moved_a,
                ),
            )
        ),
    )
    assert surviving_restored_files(effects) == frozenset({moved_a})
