"""Tests for VFS addressing, path helpers, globs, and overlay resolution."""

from dataclasses import replace
from pathlib import PurePosixPath

import pytest

from mdrefit.domain.changes import ChangeSet, Relocation, ReplayMode
from mdrefit.domain.draft import VfsDraft
from mdrefit.domain.frontmatter import FrontmatterFormat
from mdrefit.domain.intents import (
    MoveKind,
    ResolvedMove,
    Update,
    UpdateContext,
    UpdateScope,
)
from mdrefit.domain.paths import (
    VfsDestination,
    VfsPath,
    VfsPathPart,
    VirtualTail,
    glob_matches_parts,
)
from mdrefit.domain.virtual_overlay import VirtualOverlay
from mdrefit.domain.workspace import VfsEntryKind
from mdrefit.errors import InputErrorCode, Reason
from mdrefit.storage.filesystem import FileSystem, Snapshot
from tests.assertions import raises_conflict, raises_input


def test_destination_accepts_indexed_heading_sibling() -> None:
    dest = VfsDestination.parse("doc.md", before="## Setup[2]")
    assert dest.before == VfsPathPart.heading("Setup", 2, occurrence=2)


@pytest.mark.parametrize("before", ["notes.md/", ".", "..", "/", "a/b", "", "a[2]"])
def test_invalid_sibling_anchor(before: str) -> None:
    with raises_input(InputErrorCode.INVALID_PATH):
        VfsDestination.parse("doc.md", before=before)


@pytest.mark.parametrize(
    "address", ["docs/guide.md[2]", "guide.md/@references[1]", "guide.md/Setup[1]"]
)
def test_occurrences_require_headings(address: str) -> None:
    with raises_input(InputErrorCode.INVALID_PATH):
        VfsPath.parse(address)


@pytest.mark.parametrize(
    "root", ["# Notes.md", "../# Notes.md", "/# Notes.md", "../../# Notes.md"]
)
def test_first_filename_can_look_like_a_heading(root: str) -> None:
    path = VfsPath.parse_read(f"{root}/## Intro")
    assert path.physical_prefix == path.split_virtual()[0] == VfsPath.parse_read(root)


def test_virtual_address_round_trips_escapes_and_resolves_skipped_levels() -> None:
    source = b"Guide\n=====\n\n#### Input/Output [label] \\ Source\n\nDetails.\n"
    path = VfsPath.parse(
        r"docs/archive.md/guide.md/# Guide/#### Input\/Output \[label\] \\ Source"
    )
    assert VfsPath.parse(str(path)) == path
    draft = VfsDraft(
        FileSystem(
            Snapshot({PurePosixPath("docs/archive.md/guide.md"): source})
        ).workspace
    )
    (docs,) = draft.view.list_children(VfsPath())
    assert docs.kind is VfsEntryKind.DIRECTORY
    (archive,) = draft.view.list_children(docs.path)
    assert archive.kind is VfsEntryKind.DIRECTORY
    assert draft.bindings.read_text(path).endswith("\n\nDetails.\n")


@pytest.mark.parametrize(
    "address",
    ["/absolute", "a/../b", "a//b", "a/# Title[0]", "a[2]", r"a/# invalid\q"],
    ids=["abs", "dotdot", "empty-seg", "zero-occ", "physical-occ", "bad-escape"],
)
def test_virtual_addresses_refuse_invalid_components(address: str) -> None:
    with raises_input(InputErrorCode.INVALID_PATH):
        VfsPath.parse(address)


@pytest.mark.parametrize(
    ("address", "components"),
    [
        ("..", ("..",)),
        ("../../guide.md", ("..", "..", "guide.md")),
        ("/", ("/",)),
        ("/docs/guide.md", ("/", "docs", "guide.md")),
        ("C:/", ("C:/",)),
        ("C:/docs/guide.md", ("C:/", "docs", "guide.md")),
    ],
)
def test_external_read_addresses_preserve_the_anchor(
    address: str, components: tuple[str, ...]
) -> None:
    path = VfsPath.parse_read(address)
    assert path.is_external
    assert path.physical_parts() == components
    assert path.as_posix() == str(path) == address
    with raises_input(InputErrorCode.INVALID_PATH):
        VfsPath.parse(address)
    with raises_input(InputErrorCode.INVALID_PATH):
        VfsPath.from_posix(address)


@pytest.mark.parametrize("address", [".//etc/passwd", "./C:/docs/a.md", "././abc"])
def test_live_prefix_cannot_create_an_absolute_address(address: str) -> None:
    with raises_input(InputErrorCode.INVALID_PATH):
        VfsPath.parse_operation(address, read_only=True)


@pytest.mark.parametrize(
    "address", ["../guide.md", "/docs/guide.md", "C:/docs/guide.md"]
)
def test_external_sections_keep_escaped_titles_and_occurrences(address: str) -> None:
    section = address + r"/# Input\/Output[2]"
    selected = VfsPath.parse_read(section)
    assert str(selected) == section
    physical, tail = selected.split_virtual()
    assert str(physical) == address
    assert tail == VirtualTail((VfsPathPart("# Input/Output", 2),))


@pytest.mark.parametrize(
    "address",
    [
        "../a/../b",
        "/a/..",
        "C:/../a",
        "C:foo",
        "//a",
        "..//a",
        ".././b",
        r"\/a",
        r"C:\/a",
        r"../a\/b",
    ],
)
def test_external_reads_reject_malformed_components(address: str) -> None:
    with raises_input(InputErrorCode.INVALID_PATH):
        VfsPath.parse_read(address)


def test_vfs_resolve_raises_for_missing_intermediate_heading() -> None:
    draft = VfsDraft(FileSystem(Snapshot({PurePosixPath("a.md"): b"# A\n"})).workspace)
    with raises_conflict(Reason.MISSING):
        draft.bindings.resolve(VfsPath.parse("a.md/# Missing/## Sub"))
    assert draft.bindings.resolve(VfsPath.parse("a.md/# Missing")) is None


def test_vfspath_handles_special_disk_names_and_case() -> None:
    # Case-sensitive virtual path equality and prefix relocation even on Windows.
    upper = VfsPath.parse("Docs/a.md")
    lower = VfsPath.parse("docs/a.md")
    assert upper != lower
    assert upper.relocated({VfsPath.parse("docs"): VfsPath.parse("guides")}) == upper
    assert lower.relocated(
        {VfsPath.parse("docs"): VfsPath.parse("guides")}
    ) == VfsPath.parse("guides/a.md")

    # Physical directory named "# notes" and physical file named "@frontmatter.yaml".
    hash_doc = PurePosixPath("docs/# notes/a.md")
    fm_file = PurePosixPath("docs/@frontmatter.yaml")
    base = Snapshot(
        {
            hash_doc: b"# Title\n\nBody.\n",
            fm_file: b"key: value\n",
        }
    )
    draft = VfsDraft(FileSystem(base).workspace)
    hash_addr = VfsPath.parse("docs/# notes/a.md")
    assert draft.bindings.resolve(hash_addr) is not None
    assert draft.bindings.read_text(hash_addr) == "# Title\n\nBody.\n"
    fm_entry = draft.bindings.resolve(VfsPath.parse("docs/@frontmatter.yaml"))
    assert fm_entry is not None
    assert fm_entry.kind is VfsEntryKind.FILE


def test_vfspath_part_and_virtual_tail_classification() -> None:
    disk = VfsPathPart("guide.md")
    heading = VfsPathPart.heading("Notes", 2, occurrence=2)
    meta = VfsPathPart("@frontmatter.yaml")
    assert disk.is_physical
    assert not disk.is_virtual
    assert heading.is_virtual
    assert not heading.is_physical
    assert meta.is_virtual
    assert meta.is_physical

    meta_tail = VirtualTail((meta,))
    assert meta_tail.metadata_format is FrontmatterFormat.YAML
    assert meta_tail.is_metadata
    assert bool(meta_tail)

    heading_tail = VirtualTail((heading, VfsPathPart.heading("Sub", 3)))
    assert heading_tail.metadata_format is None
    assert not heading_tail.is_references
    assert VirtualTail((VfsPathPart("@references"),)).is_references
    assert not VirtualTail()


def test_vfspath_split_virtual_and_file_kind() -> None:
    path = VfsPath.parse("docs/guide.md/# Guide/## Notes[2]")
    physical, tail = path.split_virtual(start=1)
    assert physical == VfsPath.parse("docs/guide.md")
    assert physical.physical_parts() == ("docs", "guide.md")
    assert VfsEntryKind.for_file(physical) is VfsEntryKind.DOCUMENT
    assert VfsEntryKind.for_file(VfsPath.parse("docs/logo.png")) is VfsEntryKind.FILE
    assert tail == VirtualTail(
        (VfsPathPart.heading("Guide", 1), VfsPathPart.heading("Notes", 2, occurrence=2))
    )


def test_vfspath_glob_matching_and_pruning() -> None:
    physical = VfsPath.parse("docs/guide.md")
    assert physical.matches_glob("docs/*.md")
    assert physical.matches_glob("**/*.md")
    assert not physical.matches_glob("guides/*.md")
    assert physical.matches_glob("docs/**")
    assert VfsPath.parse("docs/sub/guide.md").matches_glob("docs/**")
    assert not VfsPath.parse("docs").matches_glob("docs/**")
    assert VfsPath.parse("docs").glob_may_match_under("docs/**")
    assert VfsPath.parse(".hidden/a.md").matches_glob("**/*.md")
    assert not physical.matches_glob(r"docs\*.md")
    assert not VfsPath.parse("\u017f/a.md").matches_glob("s/*.md")
    assert not VfsPath.parse("\u017f").glob_may_match_under("s/*.md")
    assert VfsPath.parse("docs").glob_may_match_under("docs/**/*.md")
    assert not VfsPath.parse("other").glob_may_match_under("docs/**/*.md")


def test_vfspath_glob_matching_avoids_catastrophic_backtracking() -> None:
    deep = VfsPath.parse("/".join(["a"] * 20))
    assert not deep.matches_glob("**/" * 15 + "z")
    assert deep.matches_glob("**/**/**/a")


def test_update_context_and_changeset_domain_predicates() -> None:
    """UpdateContext.verify, Update.is_trackable, and ChangeSet predicates live on domain types."""
    ctx = UpdateContext(before="use ", after=" now")
    ctx.verify("use uv now", 4, 6)
    with raises_conflict(Reason.MODIFIED):
        ctx.verify("use pip later", 4, 7)

    body_update = Update(
        target=VfsPath.parse("guide.md/# Guide"),
        scope=UpdateScope.BODY,
        old="a",
        new="b",
    )
    heading_update = replace(body_update, scope=UpdateScope.HEADING)
    meta_update = replace(
        body_update,
        target=VfsPath.parse("guide.md/@frontmatter.yaml"),
        scope=UpdateScope.ALL,
    )
    assert body_update.is_trackable
    assert not heading_update.is_trackable
    assert not meta_update.is_trackable

    reloc_move = ResolvedMove(
        kind=MoveKind.RELOCATE,
        source=VfsPath.parse("a.md"),
        destination=VfsDestination(VfsPath.parse("b.md")),
    )
    assert ChangeSet(write_set=(), resolved_moves=(reloc_move,)).resolved_moves == (
        reloc_move,
    )
    assert not ChangeSet(write_set=()).edits_heading


def test_changeset_snapshots_reviewed_match_counts() -> None:
    path = VfsPath.parse("guide.md")
    counts = {path: 2}
    changes = ChangeSet(write_set=(), target_counts=counts)

    counts[path] = 3

    assert changes.target_counts == {path: 2}


def test_cleanup_follows_owned_empty_parents_through_successive_renames() -> None:
    draft = VfsDraft(FileSystem(Snapshot({})).workspace)
    owned = VfsPath.parse("new/deep/empty")
    foreign = VfsPath.parse("new/preexisting")
    unrelated = VfsPath.parse("newer/empty")
    intermediate = VfsPath.parse("staging")
    outputs = replace(
        draft.outputs(),
        cleanup_dirs=(foreign, owned, unrelated),
        relocations=(
            Relocation(source=VfsPath.parse("new"), destination=intermediate),
            Relocation(source=intermediate, destination=VfsPath.parse("docs/original")),
        ),
    )
    assert outputs.moved_cleanup_dirs((owned, unrelated)) == (
        VfsPath.parse("docs/original/deep/empty"),
    )


def test_draft_relocate_moves_loaded_text_away_from_old_path() -> None:
    """VfsDraft.relocate does not leak pre-move text at the old path."""
    draft = VfsDraft(
        FileSystem(Snapshot({PurePosixPath("old.md"): b"# Old\n\nBody.\n"})).workspace
    )
    old_path = VfsPath.parse("old.md")
    new_path = VfsPath.parse("new.md")
    assert draft.bindings.read_text(old_path) == "# Old\n\nBody.\n"
    draft.relocate(old_path, new_path)
    with raises_conflict(Reason.MISSING):
        draft.bindings.read_text(old_path)
    assert draft.bindings.read_text(new_path) == "# Old\n\nBody.\n"


def test_created_overlay_entries_have_distinct_identities() -> None:
    overlay = VirtualOverlay(
        FileSystem(Snapshot({PurePosixPath("keep.md"): b"# Keep\n"})).workspace
    )
    created = VfsPath.parse("fresh.md")
    overlay.create_file(created)
    assert overlay.is_same_entry(created, created)
    assert not overlay.is_same_entry(created, VfsPath.parse("keep.md"))
    created_dir = VfsPath.parse("fresh_dir")
    overlay.create_directory(created_dir)
    assert overlay.is_same_entry(created_dir, created_dir)
    assert not overlay.is_same_entry(created_dir, created)


def test_virtual_overlay_remaps_case_alias_under_relocated_dir() -> None:
    """occupied_entry on a relocated case alias returns the destination-space path."""
    base = Snapshot(
        {
            PurePosixPath("old/Guide.md"): b"# Guide\n",
            PurePosixPath("old/sub/Guide.md"): b"# Sub\n",
        },
        case_insensitive=True,
    )
    overlay = VirtualOverlay(FileSystem(base).workspace)
    overlay.relocate_entries(
        Relocation(source=VfsPath.parse("old"), destination=VfsPath.parse("new"))
    )
    entry = overlay.occupied_entry(VfsPath.parse("new/guide.md"))
    assert entry is not None
    assert entry.path == VfsPath.parse("new/Guide.md")

    # Unrelated case-mismatched chained move must not alter projection.
    chained = VirtualOverlay(FileSystem(base).workspace)
    chained.relocate_entries(
        Relocation(source=VfsPath.parse("old"), destination=VfsPath.parse("new"))
    )
    chained.relocate_entries(
        Relocation(source=VfsPath.parse("New/sub"), destination=VfsPath.parse("final"))
    )
    chained_entry = chained.occupied_entry(VfsPath.parse("new/sub/guide.md"))
    assert chained_entry is not None
    assert chained_entry.path == VfsPath.parse("new/sub/Guide.md")


def test_trailing_slash_normalizes_universally_and_rejects_invalid_forms() -> None:
    """Single unescaped trailing '/' normalizes away universally; double slashes and escaped slashes keep distinct meaning."""
    for raw, expected in (
        ("docs/", "docs"),
        ("docs/guides/", "docs/guides"),
        ("# Notes/", "# Notes"),
        ("docs/# Notes/", "docs/# Notes"),
        ("docs/sub/# Notes/", "docs/sub/# Notes"),
        ("docs/@references/", "docs/@references"),
        ("guide.md/", "guide.md"),
        ("guide.md/# Installation/", "guide.md/# Installation"),
        ("guide.md/@references/", "guide.md/@references"),
        ("guide.md/@frontmatter.yaml/", "guide.md/@frontmatter.yaml"),
    ):
        assert VfsPath.parse(raw) == VfsPath.parse(expected)
    assert VfsPath.parse_read("C:/# Notes/") == VfsPath.parse_read("C:/# Notes")
    assert VfsPath.parse_read("../a.md/# H/") == VfsPath.parse_read("../a.md/# H")
    assert VfsPath.parse(r"docs/guide.md/# a\/b").parts[2].name == "# a/b"
    assert VfsPath.parse(r"docs/guide.md/# a\/").parts[2].name == "# a/"
    assert VfsPath.parse(r"# Title\/").parts[0].name == "# Title/"
    assert VfsPath.parse(r"# Title\\/").parts[0].name == "# Title\\"
    for bad in (
        "/",
        "docs//",
        r"docs/a\/b",
        r"docs/a\\b",
    ):
        with raises_input(InputErrorCode.INVALID_PATH):
            VfsPath.parse(bad)


@pytest.mark.parametrize(
    ("before", "expected_part", "expected_fragment"),
    [
        ("## Setup", VfsPathPart.heading("Setup", 2), None),
        ("## Setup[2]", VfsPathPart.heading("Setup", 2, occurrence=2), None),
        (r"## Setup\[2\]", VfsPathPart.heading("Setup[2]", 2), None),
        (r"## C:\Tools", VfsPathPart.heading(r"C:\Tools", 2), None),
        (r"## C:\\Tools", VfsPathPart.heading(r"C:\Tools", 2), None),
        (r"## C:\notes.md#tip", VfsPathPart.heading(r"C:\notes.md#tip", 2), None),
        (r"## API\/CLI", VfsPathPart.heading("API/CLI", 2), None),
        (r"## Title\\", VfsPathPart.heading("Title\\", 2), None),
        ("## Title\\", VfsPathPart.heading("Title\\", 2), None),
        (r"## Title\\[2]", VfsPathPart.heading("Title\\", 2, occurrence=2), None),
        ("## guide.md#tip", VfsPathPart.heading("guide.md#tip", 2), None),
        ("./docs/guide.md#setup", None, VfsPath.parse("docs/guide.md#setup")),
        ("# Notes/guide.md#setup", None, VfsPath.parse("# Notes/guide.md#setup")),
    ],
)
def test_destination_before_handles_sibling_escapes_and_fragments(
    before: str,
    expected_part: VfsPathPart | None,
    expected_fragment: VfsPath | None,
) -> None:
    dest = VfsDestination.parse("doc.md", before=before)
    assert dest.before == expected_part
    assert dest.before_fragment == expected_fragment


def test_destination_before_rejects_backslash_in_physical_sibling() -> None:
    for before in (r"file\name.md", r"## Title\[2]"):
        with raises_input(InputErrorCode.INVALID_PATH):
            VfsDestination.parse("docs", before=before)


def test_glob_matches_parts_keeps_posix_separators() -> None:
    """Unvalidated glob helper does not silently treat backslashes as POSIX separators."""
    assert glob_matches_parts(("a", "b"), "a/b")
    assert not glob_matches_parts(("a", "b"), r"a\b")


def test_staged_alias_reclassifies_cross_extension_rename() -> None:
    """Case-alias lookup classifies a relocated .txt -> .md file as DOCUMENT."""
    base = Snapshot({PurePosixPath("a.txt"): b"# Title\n"}, case_insensitive=True)
    overlay = VirtualOverlay(FileSystem(base).workspace)
    overlay.relocate_entries(
        Relocation(source=VfsPath.parse("a.txt"), destination=VfsPath.parse("b.md"))
    )
    exact = overlay.occupied_entry(VfsPath.parse("b.md"))
    alias = overlay.occupied_entry(VfsPath.parse("B.MD"))
    assert exact is not None
    assert alias is not None
    assert exact.kind is VfsEntryKind.DOCUMENT
    assert alias.kind is VfsEntryKind.DOCUMENT
    assert alias.path == VfsPath.parse("b.md")


def test_vfs_path_parse_rejects_windows_drive_prefix() -> None:
    """VfsPath.parse rejects drive prefixes consistently with VfsPath.from_posix."""
    with raises_input(InputErrorCode.INVALID_PATH):
        VfsPath.parse("C:foo")


def test_from_posix_rejects_backslashes_and_newlines() -> None:
    """VfsPath.from_posix rejects embedded backslashes and CR/LF control chars."""
    for bad in (r"a\b.md", "a\nb.md", "a\rb.md"):
        with raises_input(InputErrorCode.INVALID_PATH):
            VfsPath.from_posix(bad)


def test_heading_key_ignores_unicode_line_separator() -> None:
    """CommonMark §2.2 treats U+2028 as content, not a line break."""
    from mdrefit.domain.paths import heading_key

    assert heading_key("a\u2028b\nc", 1) != heading_key("a\nb\nc", 1)


def test_validate_glob_rejects_newlines() -> None:
    """Globs reject CR/LF characters while preserving existing pattern validation."""
    from mdrefit.domain.paths import validate_glob

    for bad in ("docs/*.md\n", "docs/*.md\r"):
        with raises_input(InputErrorCode.INVALID_GLOB):
            validate_glob(bad)


def test_text_change_rejects_invalid_and_duplicate_insert_edits() -> None:
    """TextChange.__post_init__ rejects out-of-bounds, inverted, and duplicate zero-width edits."""
    from mdrefit.domain.changes import Fragment, FragmentSource, TextChange
    from mdrefit.domain.edits import CharOffset, Edit

    owner = VfsPath.parse("a.md")
    source = FragmentSource("abc")
    for bad_edits, pattern in (
        ((Edit(start=CharOffset(0), end=CharOffset(10), text="x"),), "invalid edit"),
        ((Edit(start=CharOffset(2), end=CharOffset(1), text="x"),), "invalid edit"),
        (
            (
                Edit(start=CharOffset(1), end=CharOffset(1), text="x"),
                Edit(start=CharOffset(1), end=CharOffset(1), text="y"),
            ),
            "Combine insertions",
        ),
    ):
        with pytest.raises(ValueError, match=pattern):
            TextChange(
                owner=owner,
                final_owner=owner,
                fragment=Fragment.BODY,
                source=source,
                edits=bad_edits,
                replay_mode=ReplayMode.EXACT,
            )
