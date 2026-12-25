"""Tests for VFS addressing, path helpers, globs, and overlay resolution."""

from dataclasses import replace
from pathlib import Path

import pytest

from mdrefit.domain.changes import ChangeSet, Relocation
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
    VfsEntryKind,
    VfsPath,
    VfsPathPart,
    VirtualTail,
)
from mdrefit.domain.vfs import VfsDraft
from mdrefit.domain.virtual_overlay import VirtualOverlay
from mdrefit.errors import ConflictError, InputError, InputErrorCode, Reason
from mdrefit.storage.filesystem import FileSystem, Snapshot


def test_virtual_address_round_trips_escapes_and_resolves_skipped_levels() -> None:
    source = b"Guide\n=====\n\n#### Input/Output [label] \\ Source\n\nDetails.\n"
    path = VfsPath.parse(
        r"docs/archive.md/guide.md/# Guide/#### Input\/Output \[label\] \\ Source"
    )
    assert VfsPath.parse(str(path)) == path
    draft = VfsDraft(FileSystem(Snapshot({Path("docs/archive.md/guide.md"): source})))
    (docs,) = draft.list_children(VfsPath.parse(""), include_ignored=True)
    assert docs.kind is VfsEntryKind.DIRECTORY
    (archive,) = draft.list_children(docs.path, include_ignored=True)
    assert archive.kind is VfsEntryKind.DIRECTORY
    assert draft.read_text(path).endswith("\n\nDetails.\n")


@pytest.mark.parametrize(
    "address",
    ["/absolute", "a/../b", "a//b", "a/# Title[0]", "a[2]", r"a/# invalid\q"],
    ids=["abs", "dotdot", "empty-seg", "zero-occ", "physical-occ", "bad-escape"],
)
def test_virtual_addresses_refuse_invalid_components(address: str) -> None:
    with pytest.raises(InputError) as exc:
        VfsPath.parse(address)
    assert exc.value.code is InputErrorCode.INVALID_PATH


def test_vfs_resolve_raises_for_missing_intermediate_heading() -> None:
    draft = VfsDraft(FileSystem(Snapshot({Path("a.md"): b"# A\n"})))
    with pytest.raises(ConflictError) as missing_parent:
        draft.resolve(VfsPath.parse("a.md/# Missing/## Sub"))
    assert missing_parent.value.reason == Reason.MISSING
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
    draft = VfsDraft(FileSystem(base))
    hash_addr = VfsPath.parse("docs/# notes/a.md")
    assert draft.resolve(hash_addr) is not None
    assert draft.read_text(hash_addr) == "# Title\n\nBody.\n"
    fm_entry = draft.resolve(VfsPath.parse("docs/@frontmatter.yaml"))
    assert fm_entry is not None
    assert fm_entry.kind is VfsEntryKind.FILE

    # Multiline Setext headings normalize internal newlines in heading_key for read-only listing.
    multi_children = draft.list_children(
        VfsPath.parse("multi.md"), include_ignored=True
    )
    assert [c.path.name for c in multi_children] == ["# Line1 Line2"]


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
    assert meta_tail.is_valid
    assert bool(meta_tail)
    assert len(meta_tail) == 1
    assert meta_tail[0] == meta

    heading_tail = VirtualTail((heading, VfsPathPart.heading("Sub", 3)))
    assert heading_tail.metadata_format is None
    assert heading_tail.is_valid
    assert heading_tail.has_prefix(VirtualTail((heading,)))
    assert heading_tail.overlaps(VirtualTail((heading,)))
    assert heading_tail[:-1] == VirtualTail((heading,))
    assert str(heading_tail) == "## Notes[2]/### Sub"
    assert not VirtualTail((meta, heading)).is_valid
    assert not VirtualTail((VfsPathPart("plain", 2),)).is_valid


def test_vfspath_split_virtual_and_file_kind() -> None:
    path = VfsPath.parse("docs/guide.md/# Guide/## Notes[2]")
    physical, tail = path.split_virtual(start=1)
    assert physical == VfsPath.parse("docs/guide.md")
    assert physical.physical_parts() == ("docs", "guide.md")
    assert physical.file_kind is VfsEntryKind.DOCUMENT
    assert VfsPath.parse("docs/logo.png").file_kind is VfsEntryKind.FILE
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
    with pytest.raises(ConflictError) as exc:
        ctx.verify("use pip later", 4, 7)
    assert exc.value.reason is Reason.MODIFIED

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


def test_draft_relocate_moves_loaded_text_away_from_old_path() -> None:
    """VfsDraft.relocate does not leak pre-move text at the old path."""
    draft = VfsDraft(FileSystem(Snapshot({Path("old.md"): b"# Old\n\nBody.\n"})))
    old_path = VfsPath.parse("old.md")
    new_path = VfsPath.parse("new.md")
    assert draft.read_text(old_path) == "# Old\n\nBody.\n"
    draft.relocate(old_path, new_path)
    with pytest.raises(ConflictError) as exc:
        draft.read_text(old_path)
    assert exc.value.reason is Reason.MISSING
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
    overlay = VirtualOverlay(FileSystem(base))
    overlay.relocations.append(
        Relocation(source=VfsPath.parse("old"), destination=VfsPath.parse("new"))
    )
    entry = overlay.occupied_entry(VfsPath.parse("new/guide.md"))
    assert entry is not None
    assert entry.path == VfsPath.parse("new/Guide.md")

    # Unrelated case-mismatched chained move must not alter projection.
    chained = VirtualOverlay(FileSystem(base))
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
        with pytest.raises(InputError) as exc:
            VfsPath.parse(bad)
        assert exc.value.code is InputErrorCode.INVALID_PATH


def test_vfs_path_parse_rejects_windows_drive_prefix() -> None:
    """VfsPath.parse rejects drive prefixes consistently with VfsPath.from_posix."""
    with pytest.raises(InputError) as exc:
        VfsPath.parse("C:foo")
    assert exc.value.code is InputErrorCode.INVALID_PATH
