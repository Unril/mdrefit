"""Tests for VFS addressing, path helpers, globs, and overlay resolution."""

import sys
from dataclasses import replace
from pathlib import Path

import pytest

from mdrefit.domain.changes import ChangeSet, Relocation
from mdrefit.domain.draft import VfsDraft
from mdrefit.domain.frontmatter import FrontmatterFormat
from mdrefit.domain.intents import (
    MoveKind,
    ResolvedMove,
    Update,
    UpdateContext,
    UpdateScope,
)
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart, VirtualTail
from mdrefit.domain.virtual_overlay import VirtualOverlay
from mdrefit.domain.workspace import VfsEntryKind
from mdrefit.errors import InputErrorCode, Reason
from mdrefit.query import QueryRoot, walk_vfs
from mdrefit.storage.filesystem import FileSystem, Snapshot
from tests.assertions import raises_conflict, raises_input


@pytest.mark.skipif(
    not sys.get_int_max_str_digits(), reason="integer conversion limit disabled"
)
def test_oversized_heading_occurrence_reports_invalid_path() -> None:
    digits = "1" * (sys.get_int_max_str_digits() + 1)
    with raises_input(InputErrorCode.INVALID_PATH, match="Guide"):
        QueryRoot.parse(f"doc.md/# Guide[{digits}]")


def test_virtual_address_round_trips_escapes_and_resolves_skipped_levels() -> None:
    source = b"Guide\n=====\n\n#### Input/Output [label] \\ Source\n\nDetails.\n"
    path = VfsPath.parse(
        r"docs/archive.md/guide.md/# Guide/#### Input\/Output \[label\] \\ Source"
    )
    assert VfsPath.parse(str(path)) == path
    draft = VfsDraft(
        FileSystem(Snapshot({Path("docs/archive.md/guide.md"): source})).workspace
    )
    (docs,) = draft.view.list_children(VfsPath())
    assert docs.kind is VfsEntryKind.DIRECTORY
    (archive,) = draft.view.list_children(docs.path)
    assert archive.kind is VfsEntryKind.DIRECTORY
    assert draft.read_text(path).endswith("\n\nDetails.\n")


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
        "../a.md/# H/",
        r"\/a",
        r"C:\/a",
        r"../a\/b",
    ],
)
def test_external_reads_reject_malformed_components(address: str) -> None:
    with raises_input(InputErrorCode.INVALID_PATH):
        VfsPath.parse_read(address)


def test_vfs_resolve_raises_for_missing_intermediate_heading() -> None:
    draft = VfsDraft(FileSystem(Snapshot({Path("a.md"): b"# A\n"})).workspace)
    with raises_conflict(Reason.MISSING):
        draft.resolve(VfsPath.parse("a.md/# Missing/## Sub"))
    assert draft.resolve(VfsPath.parse("a.md/# Missing")) is None


def test_unified_vfspath_handles_multiline_setext_special_disk_names_and_case() -> None:
    # Case-sensitive virtual path equality and prefix relocation even on Windows.
    upper = VfsPath.parse("Docs/a.md")
    lower = VfsPath.parse("docs/a.md")
    assert upper != lower
    assert upper.relocated({VfsPath.parse("docs"): VfsPath.parse("guides")}) == upper
    assert lower.relocated(
        {VfsPath.parse("docs"): VfsPath.parse("guides")}
    ) == VfsPath.parse("guides/a.md")

    # Physical directory named "# notes" and physical file named "@frontmatter.yaml".
    hash_doc = Path("docs/# notes/a.md")
    fm_file = Path("docs/@frontmatter.yaml")
    multiline_doc = Path("multi.md")
    base = Snapshot(
        {
            hash_doc: b"# Title\n\nBody.\n",
            fm_file: b"key: value\n",
            multiline_doc: b"Line1\nLine2\n=====\n\nOld.\n",
        }
    )
    draft = VfsDraft(FileSystem(base).workspace)
    hash_addr = VfsPath.parse("docs/# notes/a.md")
    assert draft.resolve(hash_addr) is not None
    assert draft.read_text(hash_addr) == "# Title\n\nBody.\n"
    fm_entry = draft.resolve(VfsPath.parse("docs/@frontmatter.yaml"))
    assert fm_entry is not None
    assert fm_entry.kind is VfsEntryKind.FILE

    # Multiline Setext headings normalize internal newlines in heading_key for read-only listing.
    document, heading = walk_vfs(draft.view, roots=(VfsPath.parse("multi.md"),))
    assert heading.parent == document.path
    assert heading.path.name == "# Line1 Line2"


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
    assert physical.matches_glob(r"docs\*.md")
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
        FileSystem(Snapshot({Path("old.md"): b"# Old\n\nBody.\n"})).workspace
    )
    old_path = VfsPath.parse("old.md")
    new_path = VfsPath.parse("new.md")
    assert draft.read_text(old_path) == "# Old\n\nBody.\n"
    draft.relocate(old_path, new_path)
    with raises_conflict(Reason.MISSING):
        draft.read_text(old_path)
    assert draft.read_text(new_path) == "# Old\n\nBody.\n"


def test_virtual_overlay_remaps_case_alias_under_relocated_dir() -> None:
    """occupied_entry on a relocated case alias returns the destination-space path."""
    if Path("A") != Path("a"):
        pytest.skip("Case-folding alias check applies only on case-insensitive hosts")
    base = Snapshot(
        {
            Path("old/Guide.md"): b"# Guide\n",
            Path("old/sub/Guide.md"): b"# Sub\n",
        }
    )
    overlay = VirtualOverlay(FileSystem(base).workspace)
    overlay.relocations.append(
        Relocation(source=VfsPath.parse("old"), destination=VfsPath.parse("new"))
    )
    entry = overlay.occupied_entry(VfsPath.parse("new/guide.md"))
    assert entry is not None
    assert entry.path == VfsPath.parse("new/Guide.md")

    # Unrelated case-mismatched chained move must not alter projection.
    chained = VirtualOverlay(FileSystem(base).workspace)
    chained.relocations.extend(
        (
            Relocation(source=VfsPath.parse("old"), destination=VfsPath.parse("new")),
            Relocation(
                source=VfsPath.parse("New/sub"), destination=VfsPath.parse("final")
            ),
        )
    )
    chained_entry = chained.occupied_entry(VfsPath.parse("new/sub/guide.md"))
    assert chained_entry is not None
    assert chained_entry.path == VfsPath.parse("new/sub/Guide.md")


def test_trailing_slash_normalizes_physical_paths_and_rejects_invalid_forms() -> None:
    """Single unescaped trailing '/' normalizes on physical paths; invalid forms fail."""
    assert VfsPath.parse("docs/") == VfsPath.parse("docs")
    assert VfsPath.parse("docs/guides/") == VfsPath.parse("docs/guides")
    assert VfsPath.parse(r"docs/a\/b").parts[1].name == "a/b"
    for bad in ("/", "docs//", "guide.md/# Title/", "guide.md/@frontmatter.yaml/"):
        with raises_input(InputErrorCode.INVALID_PATH):
            VfsPath.parse(bad)


def test_vfs_path_parse_rejects_windows_drive_prefix() -> None:
    """VfsPath.parse rejects drive prefixes consistently with VfsPath.from_posix."""
    with raises_input(InputErrorCode.INVALID_PATH):
        VfsPath.parse("C:foo")
