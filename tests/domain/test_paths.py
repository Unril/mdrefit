"""Tests for VFS addressing, metadata leaves, destination pinning, and path resolution."""

from dataclasses import replace
from pathlib import Path

import pytest

from mdrefit.domain.changes import ChangeSet
from mdrefit.domain.frontmatter import FrontmatterFormat
from mdrefit.domain.intents import (
    Insert,
    Move,
    MoveKind,
    Remove,
    ResolvedMove,
    Update,
    UpdateContext,
    UpdateScope,
)
from mdrefit.domain.paths import (
    VacantDestination,
    VfsDestination,
    VfsEntryKind,
    VfsPath,
    VfsPathPart,
    VirtualTail,
)
from mdrefit.domain.vfs import VfsDraft
from mdrefit.domain.virtual_overlay import VirtualOverlay
from mdrefit.engine import plan
from mdrefit.errors import ConflictError, InputError, InputErrorCode, Reason
from mdrefit.storage.filesystem import FileSystem, Snapshot, path_to_vfs
from tests.backend.support import commit, publish, snapshot_evidence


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
    "address", ["/absolute", "a/../b", "a//b", "a/# Title[0]", "a[2]", r"a/# invalid\q"]
)
def test_virtual_addresses_refuse_invalid_components(address: str) -> None:
    with pytest.raises(InputError) as exc:
        VfsPath.parse(address)
    assert exc.value.code is InputErrorCode.INVALID_PATH


@pytest.mark.parametrize(
    ("format_name", "delimiter"), [("yaml", b"---"), ("toml", b"+++")]
)
def test_metadata_leaf_owns_only_its_block_across_insert_update_and_remove(
    format_name: str, delimiter: bytes
) -> None:
    physical = Path("guide.md")
    document = VfsPath.parse("guide.md")
    metadata = VfsPath.parse(f"guide.md/@frontmatter.{format_name}")
    base = Snapshot({physical: b"# Guide\n\nOriginal body.\n"})
    draft = VfsDraft(FileSystem(base))
    vacancy = draft.resolve_destination(metadata)
    assert isinstance(vacancy, VacantDestination)
    assert vacancy.ancestor == draft.resolve(document)
    insert = Insert(content="key = 'Before'", destination=VfsDestination(metadata))
    update = Update(target=metadata, scope=UpdateScope.ALL, old="Before", new="After")
    after_insert = delimiter + b"\nkey = 'Before'\n" + delimiter + b"\n"
    after_update = after_insert.replace(b"Before", b"After")
    cases = (
        (insert, after_insert),
        (update, after_update),
        (Remove(target=metadata), b""),
    )
    for operation, expected in cases:
        tx, _ = plan(base, (operation,))
        validated = tx.revalidate(base)
        assert len(validated.candidate.batch.files) == 1
        committed = validated.commit(snapshot_evidence(base, validated.candidate))
        live = publish(base, validated.candidate)
        assert live.files[physical] == expected + b"# Guide\n\nOriginal body.\n"
        committed.verify_applied(live)
        draft = VfsDraft(FileSystem(live))
        children = draft.list_children(document, include_ignored=True)
        if expected:
            assert children[0].kind is VfsEntryKind.FRONTMATTER
            assert children[0].path == metadata
            assert draft.read_text(metadata) == expected.split(b"\n")[1].decode() + "\n"
            with pytest.raises(ConflictError) as exc:
                plan(live, (insert,))
            assert exc.value.reason == Reason.OCCUPIED
        else:
            assert not any(entry.kind is VfsEntryKind.FRONTMATTER for entry in children)
        independent = Snapshot(
            {physical: live.files[physical].replace(b"Original", b"Changed")}
        )
        restored = publish(independent, committed.prepare_undo(independent).inverse)
        assert restored.files[physical] == base.files[physical].replace(
            b"Original", b"Changed"
        )
        base = live


@pytest.mark.parametrize("container", ["absent", "directory", "opaque"])
def test_metadata_destination_needs_an_existing_document(container: str) -> None:
    path = Path("guide.bin" if container == "opaque" else "guide.md")
    base = Snapshot(
        {path: b"\xff"} if container == "opaque" else {},
        frozenset({path}) if container == "directory" else frozenset(),
    )
    metadata = VfsPath.parse(f"{path}/@frontmatter.yaml")
    draft = VfsDraft(FileSystem(base))
    if container == "opaque":
        with pytest.raises(ConflictError) as resolve_error:
            draft.resolve(metadata)
        assert resolve_error.value.reason == Reason.MISSING
    else:
        assert draft.resolve(metadata) is None
    with pytest.raises(ConflictError) as error:
        draft.resolve_destination(metadata)
    assert error.value.reason == Reason.MISSING
    with pytest.raises(ConflictError) as error:
        plan(
            base, (Insert(content="key: value", destination=VfsDestination(metadata)),)
        )
    assert error.value.reason == Reason.MISSING


@pytest.mark.parametrize(
    ("existing", "attempted"), [("yaml", "toml"), ("toml", "yaml")]
)
def test_metadata_destination_does_not_offer_a_second_format(
    existing: str, attempted: str
) -> None:
    delimiter = "---" if existing == "yaml" else "+++"
    base = Snapshot(
        {Path("guide.md"): f"{delimiter}\nkey = 1\n{delimiter}\n# Guide\n".encode()}
    )
    metadata = VfsPath.parse(f"guide.md/@frontmatter.{attempted}")
    draft = VfsDraft(FileSystem(base))
    assert draft.resolve(metadata) is None
    with pytest.raises(ConflictError) as error:
        draft.resolve_destination(metadata)
    assert error.value.reason == Reason.OCCUPIED
    with pytest.raises(ConflictError) as error:
        plan(base, (Insert(content="key = 2", destination=VfsDestination(metadata)),))
    assert error.value.reason == Reason.OCCUPIED


def test_metadata_insert_cannot_select_a_sibling() -> None:
    base = Snapshot({Path("guide.md"): b"# Guide\n"})
    metadata = VfsPath.parse("guide.md/@frontmatter.yaml")
    with pytest.raises(ConflictError) as error:
        plan(
            base,
            (
                Insert(
                    content="key: value",
                    destination=VfsDestination(
                        metadata, VfsPathPart.heading("Guide", 1)
                    ),
                ),
            ),
        )
    assert error.value.reason == Reason.CONSTRAINT


@pytest.mark.parametrize("moving", [True, False], ids=["move", "insert"])
def test_destination_uses_the_reviewed_third_same_name_sibling(moving: bool) -> None:
    path = Path("guide.md")
    intro, first, second, third = (
        b"# Guide\n\n",
        b"## Notes\n\nFirst.\n\n",
        b"## Notes\n\nSecond.\n\n",
        b"## Notes\n\nThird.\n",
    )
    base = Snapshot({path: intro + first + second + third})
    parent = path_to_vfs(path).child(VfsPathPart.heading("Guide", 1))
    source = parent.child(VfsPathPart.heading("Notes", 2, occurrence=1))
    destination = VfsDestination(parent, VfsPathPart.heading("Notes", 2, occurrence=3))
    inserted = b"## Added\n\nNew.\n\n"
    operation = (
        Move(source=source, destination=destination)
        if moving
        else Insert(content=inserted.decode(), destination=destination)
    )
    tx, tx_cand = plan(base, (operation,))
    if moving:
        assert tx_cand.effects.resolved_moves == (
            ResolvedMove(
                kind=MoveKind.MOVE_SECTION, source=source, destination=destination
            ),
        )
    committed, live = commit(base, tx)
    assert (
        live.files[path]
        == intro + (second + first if moving else first + second + inserted) + third
    )
    assert publish(live, committed.prepare_undo(live).inverse) == base


@pytest.mark.parametrize(
    ("occurrence", "reason"), [(None, Reason.AMBIGUOUS), (4, Reason.MISSING)]
)
def test_insert_refuses_unproven_sibling(
    occurrence: int | None, reason: Reason
) -> None:
    path = Path("guide.md")
    base = Snapshot(
        {
            path: b"# Guide\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n\n## Notes\n\nThird.\n"
        }
    )
    destination = VfsDestination(
        path_to_vfs(path).child(VfsPathPart.heading("Guide", 1)),
        VfsPathPart.heading("Notes", 2, occurrence=occurrence),
    )
    with pytest.raises(ConflictError) as error:
        plan(base, (Insert(content="## Added\n", destination=destination),))
    assert error.value.reason == reason


def test_group_move_keeps_the_original_numbered_sibling_after_detach() -> None:
    path, receiver = Path("guide.md"), Path("first.md")
    heading = b"# Guide\n\n"
    first = b"## Notes\n\nFirst.\n\n"
    second = b"## Notes\n\nSecond.\n\n"
    third = b"## Notes\n\nThird.\n\n"
    setup = b"## Setup\n\nConfigure.\n"
    base = Snapshot({path: heading + first + second + third + setup})
    operations = (
        Move(
            source=VfsPath.parse("guide.md/# Guide/## Notes[1]"),
            destination=VfsDestination(path_to_vfs(receiver)),
        ),
        Move(
            source=VfsPath.parse("guide.md/# Guide/## Setup"),
            destination=VfsDestination(
                VfsPath.parse("guide.md/# Guide"),
                VfsPathPart.heading("Notes", 2, occurrence=2),
            ),
        ),
    )
    tx, tx_cand = plan(base, operations)
    reviewed = tx_cand
    move = reviewed.effects.resolved_moves[1]
    assert isinstance(move, ResolvedMove)
    assert move.destination.before == VfsPathPart.heading("Notes", 2, occurrence=1)
    assert move.original_anchor == VfsPath.parse("guide.md/# Guide/## Notes[2]")
    with pytest.raises(ConflictError) as error:
        tx.revalidate(Snapshot({path: heading + first + third + setup}))
    assert error.value.reason == Reason.AMBIGUOUS
    validated = tx.revalidate(base)
    assert tx_cand is reviewed
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    live = publish(base, validated.candidate)
    assert live.files[path].index(b"Configure.") < live.files[path].index(b"Second.")
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base


@pytest.mark.parametrize(
    "placement", ["append", "repeated-ancestor", "new-sibling", "now-unique"]
)
def test_group_move_keeps_original_parent_after_renumbering(placement: str) -> None:
    guide = Path("guide.md")
    nested = placement == "repeated-ancestor"
    parent_suffix = "/## Details" if nested else ""
    heading = b"# Guide\n\n## Details\n\n" if nested else b"# Guide\n\n"
    first, second, third = (
        heading + body + b"\n\n" for body in (b"First.", b"Second.", b"Third.")
    )
    setup_heading = "### Setup" if nested else "## Setup"
    donor = f"# Donor\n\n{setup_heading}\n\nConfigure.\n\n## Later\n\nLand first.\n".encode()
    base = Snapshot({guide: first + second + third + donor})
    original = VfsPath.parse(f"guide.md/# Guide[2]{parent_suffix}")
    moves = [
        Move(
            source=VfsPath.parse("guide.md/# Guide[1]"),
            destination=VfsDestination(VfsPath.parse("first.md")),
        )
    ]
    if placement == "new-sibling":
        moves.append(
            Move(
                source=VfsPath.parse("guide.md/# Donor/## Later"),
                destination=VfsDestination(original),
            )
        )
    if placement == "now-unique":
        moves.append(
            Move(
                source=VfsPath.parse("guide.md/# Guide[3]"),
                destination=VfsDestination(VfsPath.parse("third.md")),
            )
        )
    moves.append(
        Move(
            source=VfsPath.parse(f"guide.md/# Donor/{setup_heading}"),
            destination=VfsDestination(
                original,
                VfsPathPart.heading("Later", 2) if placement == "new-sibling" else None,
            ),
        )
    )
    tx, tx_cand = plan(base, tuple(moves))
    reviewed = tx_cand
    resolved = reviewed.effects.resolved_moves[len(moves) - 1]
    assert isinstance(resolved, ResolvedMove)
    ordinal = "" if placement == "now-unique" else "[1]"
    assert resolved.destination.path == VfsPath.parse(
        f"guide.md/# Guide{ordinal}{parent_suffix}"
    )
    assert resolved.original_anchor == original
    with pytest.raises(ConflictError) as error:
        tx.revalidate(Snapshot({guide: first + third + second + donor}))
    assert error.value.reason == Reason.AMBIGUOUS
    assert tx_cand is reviewed
    committed, live = commit(base, tx)
    original_second = VfsDraft(FileSystem(live)).read_text(resolved.destination.path)
    assert "Configure." in original_second
    if placement == "new-sibling":
        assert original_second.index("Configure.") < original_second.index(
            "Land first."
        )
    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base


@pytest.mark.parametrize("before", [False, True], ids=["append", "missing-sibling"])
def test_group_move_refuses_explicit_parent_moved_out_of_file(before: bool) -> None:
    guide = Path("guide.md")
    base = Snapshot(
        {
            guide: b"# Guide\n\nFirst.\n\n# Guide\n\nSecond.\n\n## Later\n\nStays.\n\n# Donor\n\n## Setup\n"
        }
    )
    parent = VfsPath.parse("guide.md/# Guide[1]")
    moves = (
        Move(source=parent, destination=VfsDestination(VfsPath.parse("first.md"))),
        Move(
            source=VfsPath.parse("guide.md/# Donor/## Setup"),
            destination=VfsDestination(
                parent, VfsPathPart.heading("Later", 2) if before else None
            ),
        ),
    )
    with pytest.raises(ConflictError) as error:
        plan(base, moves)
    assert error.value.reason == Reason.MODIFIED


@pytest.mark.parametrize(
    ("anchor", "reason"), [("Notes[2]", Reason.MODIFIED), ("Notes", Reason.AMBIGUOUS)]
)
def test_group_move_does_not_reinterpret_a_lost_or_ambiguous_anchor(
    anchor: str, reason: Reason
) -> None:
    guide = Path("guide.md")
    notes = b"# Guide\n\n## Notes\n\nFirst.\n\n## Notes\n\nSecond.\n\n## Setup\n"
    if anchor == "Notes[2]":
        notes = notes.replace(b"## Setup", b"## Notes\n\nThird.\n\n## Setup")
    operations = (
        Move(
            source=VfsPath.parse("guide.md/# Guide/## Notes[2]"),
            destination=VfsDestination(VfsPath.parse("second.md")),
        ),
        Move(
            source=VfsPath.parse("guide.md/# Guide/## Setup"),
            destination=VfsDestination(
                VfsPath.parse("guide.md/# Guide"),
                VfsPath.parse(f"guide.md/## {anchor}").parts[-1],
            ),
        ),
    )
    with pytest.raises(ConflictError) as error:
        plan(Snapshot({guide: notes}), operations)
    assert error.value.reason == reason


def test_group_move_can_anchor_before_an_earlier_insertion() -> None:
    donor, receiver = Path("donor.md"), Path("guide.md")
    base = Snapshot(
        {
            donor: b"## Notes\n\nNotes body.\n\n## Setup\n\nConfigure.\n",
            receiver: b"# Guide\n",
        }
    )
    parent = VfsPath.parse("guide.md/# Guide")
    moves = (
        Move(
            source=VfsPath.parse("donor.md/## Notes"),
            destination=VfsDestination(parent),
        ),
        Move(
            source=VfsPath.parse("donor.md/## Setup"),
            destination=VfsDestination(parent, VfsPathPart.heading("Notes", 2)),
        ),
    )
    tx, _ = plan(base, moves)
    committed, live = commit(base, tx)
    assert live.files[receiver].index(b"## Setup") < live.files[receiver].index(
        b"## Notes"
    )
    assert publish(live, committed.prepare_undo(live).inverse) == base


@pytest.mark.parametrize(
    ("format_name", "delimiter"), [("yaml", b"---"), ("toml", b"+++")]
)
def test_metadata_update_reports_each_occurrence_but_owns_the_block(
    format_name: str, delimiter: bytes
) -> None:
    path = Path("guide.md")
    operator = b": " if format_name == "yaml" else b" = "
    body = b"# Guide\n\nOriginal.\n"
    block = (
        delimiter
        + b"\nfirst"
        + operator
        + b'"A"\nsecond'
        + operator
        + b'"A"\n'
        + delimiter
        + b"\n"
    )
    base = Snapshot({path: block + body})
    update = Update(
        target=VfsPath.parse(f"guide.md/@frontmatter.{format_name}"),
        scope=UpdateScope.ALL,
        old='"A"',
        new='"B"',
    )
    expected = 2
    tx, tx_cand = plan(base, (update,))
    reviewed = tx_cand
    assert reviewed.effects.replacements == expected
    with pytest.raises(ConflictError) as error:
        tx.revalidate(Snapshot({path: block.replace(b'"A"', b'"B"', 1) + body}))
    assert error.value.reason == Reason.MODIFIED
    assert tx_cand is reviewed
    with pytest.raises(ConflictError) as error:
        plan(base, (replace(update, new=f'"B"\n{delimiter.decode()}\n'),))
    assert error.value.reason == Reason.CONSTRAINT
    validated = tx.revalidate(base)
    assert validated.candidate.effects.replacements == expected
    assert len(validated.candidate.effects.write_set) == 1
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    live = publish(base, validated.candidate)
    assert live.files[path] == block.replace(b'"A"', b'"B"') + body
    independent = Snapshot(
        {path: live.files[path].replace(b"Original.", b"Independent.")}
    )
    assert publish(independent, committed.prepare_undo(independent).inverse).files[
        path
    ] == block + body.replace(b"Original.", b"Independent.")


def test_virtual_move_pins_the_basename_inside_an_existing_directory() -> None:
    source, folder = Path("guide.md"), Path("archive.md")
    raw = b"# Guide\n"
    base = Snapshot({source: raw}, frozenset({folder}))
    operation = Move(
        source=VfsPath.parse("guide.md"),
        destination=VfsDestination(VfsPath.parse("archive.md")),
    )
    tx, tx_cand = plan(base, (operation,))
    assert tx_cand.effects.resolved_moves == (
        ResolvedMove(
            kind=MoveKind.RELOCATE,
            source=operation.source,
            destination=VfsDestination(VfsPath.parse("archive.md/guide.md")),
        ),
    )
    occupied = Snapshot(dict(base.files) | {folder / source.name: b"# Already there\n"})
    with pytest.raises(ConflictError) as error:
        tx.revalidate(occupied)
    assert error.value.reason == Reason.OCCUPIED
    committed, live = commit(base, tx)
    assert live.files == {folder / source.name: raw}
    assert publish(live, committed.prepare_undo(live).inverse) == base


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


def test_vfspath_part_virtual_tail_and_glob_helpers() -> None:
    """Public VfsPathPart, VirtualTail, and VfsPath helpers classify, split, and match paths."""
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

    path = VfsPath.parse("docs/guide.md/# Guide/## Notes[2]")
    physical, tail = path.split_virtual(start=1)
    assert physical == VfsPath.parse("docs/guide.md")
    assert physical.physical_parts() == ("docs", "guide.md")
    assert physical.file_kind is VfsEntryKind.DOCUMENT
    assert VfsPath.parse("docs/logo.png").file_kind is VfsEntryKind.FILE
    assert tail == VirtualTail(
        (VfsPathPart.heading("Guide", 1), VfsPathPart.heading("Notes", 2, occurrence=2))
    )

    assert physical.matches_glob("docs/*.md")
    assert physical.matches_glob("**/*.md")
    assert not physical.matches_glob("guides/*.md")
    assert VfsPath.parse("docs/guide.md").matches_glob("docs/**")
    assert VfsPath.parse("docs/sub/guide.md").matches_glob("docs/**")
    assert not VfsPath.parse("docs").matches_glob("docs/**")
    assert VfsPath.parse("docs").glob_may_match_under("docs/**")
    assert VfsPath.parse(".hidden/a.md").matches_glob("**/*.md")
    assert VfsPath.parse("docs/guide.md").matches_glob(r"docs\*.md")
    assert not VfsPath.parse("\u017f/a.md").matches_glob("s/*.md")
    assert not VfsPath.parse("\u017f").glob_may_match_under("s/*.md")
    assert VfsPath.parse("docs").glob_may_match_under("docs/**/*.md")
    assert not VfsPath.parse("other").glob_may_match_under("docs/**/*.md")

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


def test_virtual_overlay_cached_text_returns_none_after_relocation_away() -> None:
    """VirtualOverlay.cached_text_for does not leak pre-move text once a path is moved away."""
    fs = FileSystem(Snapshot({Path("old.md"): b"# Old\n\nBody.\n"}))
    overlay = VirtualOverlay(fs)
    old_path = VfsPath.parse("old.md")
    new_path = VfsPath.parse("new.md")
    assert overlay.read_workspace_text(old_path) == "# Old\n\nBody.\n"
    from mdrefit.domain.changes import Relocation

    overlay.relocations.append(Relocation(source=old_path, destination=new_path))
    assert overlay.cached_text_for(old_path) is None
    assert overlay.cached_text_for(new_path) == "# Old\n\nBody.\n"


def test_trailing_slash_normalizes_physical_paths_and_rejects_invalid_forms() -> None:
    """F01: Single unescaped trailing '/' normalizes on physical paths; invalid forms fail."""
    assert VfsPath.parse("docs/") == VfsPath.parse("docs")
    assert VfsPath.parse("docs/guides/") == VfsPath.parse("docs/guides")
    assert VfsPath.parse(r"docs/a\/b").parts[1].name == "a/b"
    for bad in ("/", "docs//", "guide.md/# Title/", "guide.md/@frontmatter.yaml/"):
        with pytest.raises(InputError) as exc:
            VfsPath.parse(bad)
        assert exc.value.code is InputErrorCode.INVALID_PATH


def test_virtual_preview_verification_and_engine_never_import_pathlib() -> None:
    """F04: Enforce zero pathlib imports across domain/, engine, query, operations, mcp, cli/commands, and errors."""
    import ast

    src_root = Path(__file__).resolve().parents[2] / "src" / "mdrefit"
    pure_files = sorted((src_root / "domain").glob("*.py")) + [
        src_root / name
        for name in (
            "errors.py",
            "engine.py",
            "query.py",
            "operations.py",
            "mcp.py",
            "cli/commands.py",
        )
    ]
    offenders: list[str] = []
    for path in pure_files:
        name = path.relative_to(src_root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=name)
        offenders.extend(
            f"{name}:{node.lineno}"
            for node in ast.walk(tree)
            if (
                isinstance(node, ast.Import)
                and any(
                    alias.name == "pathlib" or alias.name.startswith("pathlib.")
                    for alias in node.names
                )
            )
            or (
                isinstance(node, ast.ImportFrom)
                and node.module is not None
                and (node.module == "pathlib" or node.module.startswith("pathlib."))
            )
        )
    assert offenders == []


def test_vfs_path_parse_rejects_windows_drive_prefix() -> None:
    """R05: VfsPath.parse rejects drive prefixes consistently with VfsPath.from_posix."""
    with pytest.raises(InputError) as exc:
        VfsPath.parse("C:foo")
    assert exc.value.code is InputErrorCode.INVALID_PATH
