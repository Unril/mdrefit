"""Check the physical read budget and transaction boundary on in-memory revisions."""

import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from mdrefit._compat import freeze
from mdrefit.common import MAX_FILE_BYTES, ContentView
from mdrefit.domain.changes import FileDigest, Relocation
from mdrefit.domain.documents import Document
from mdrefit.domain.draft import VfsDraft
from mdrefit.domain.intents import Update, UpdateScope
from mdrefit.domain.paths import VfsPath, VfsPathPart
from mdrefit.domain.workspace import ListingOptions, VfsEntryKind
from mdrefit.errors import Reason, StorageErrorCode
from mdrefit.query import VfsQuery, query_vfs, walk_vfs
from mdrefit.storage.batch import (
    BatchSpec,
    DirectoryAction,
    DirectoryChange,
    FileBatch,
    FileChange,
)
from mdrefit.storage.filesystem import (
    FileSystem,
    FsEntry,
    PhysicalEvidence,
    Snapshot,
    path_to_vfs,
    verify_physical_guards,
)
from mdrefit.storage.projection import ProjectedWorkspace
from mdrefit.storage.workspace import (
    FileIdentity,
    FileRevision,
    IgnoreCache,
    resolve_rename_path,
)
from tests.assertions import raises_conflict, raises_storage
from tests.backend.support import plan

from .pub_helpers import create_symlink_or_skip
from .support import (
    CountingReader,
    commit,
    commit_published,
    commit_validated,
    move_file,
    publish,
)
from .support import section_update as update


def test_virtual_reads_list_only_requested_dirs_and_parse_on_demand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder, guide, other, opaque = map(
        Path, ("docs", "docs/guide.md", "other/x.md", "docs/archive.md/asset.bin")
    )
    raw = b"\xef\xbb\xbf# Guide\r\n\r\nBody."
    reader = CountingReader(
        Snapshot({guide: raw, other: b"# Other\n", opaque: b"\xff"})
    )
    parsed: list[str] = []
    parse = Document.parse

    def count_parse(text: str) -> Document:
        parsed.append(text)
        return parse(text)

    monkeypatch.setattr(Document, "parse", count_parse)
    draft = VfsDraft(reader.workspace)
    assert [entry.kind for entry in draft.view.list_children(path_to_vfs(folder))] == [
        VfsEntryKind.DIRECTORY,
        VfsEntryKind.DOCUMENT,
    ]
    assert reader.listed == [folder]
    entry = draft.resolve(path_to_vfs(guide))
    assert entry is not None
    assert entry.kind is VfsEntryKind.DOCUMENT
    assert not reader.read
    assert not parsed
    assert isinstance(reader.guards()[guide], FsEntry)
    assert draft.read_text(path_to_vfs(guide)) == "# Guide\n\nBody."
    assert not parsed
    assert isinstance(reader.guards()[guide], FileRevision)
    heading = draft.resolve(VfsPath.parse("docs/guide.md/# Guide"))
    assert heading is not None
    assert heading.kind is VfsEntryKind.SECTION
    assert parsed == ["# Guide\n\nBody."]
    assert reader.read == [guide]
    assert reader.listed == [folder]
    missing = folder / "missing.md"
    assert missing not in reader.guards()
    assert draft.resolve(path_to_vfs(missing)) is None
    assert reader.guards()[missing] is None
    fresh = VfsDraft(CountingReader(Snapshot({guide: b"# Revised\n"})).workspace)
    assert fresh.read_text(path_to_vfs(guide)) == "# Revised\n"


def test_body_transaction_does_not_discover_unrelated_markdown() -> None:
    path = Path("guide.md")
    other = Path("elsewhere/unread.md")
    raw = b"# Guide\n\nBefore.\n"
    base = Snapshot({path: raw, other: b"# Invalid\r\n\nElsewhere.\n"})
    selected = path_to_vfs(path).child(VfsPathPart.heading("Guide", 1))
    reader = CountingReader(base)
    tx, _ = plan(
        reader,
        (Update(target=selected, scope=UpdateScope.BODY, old="Before.", new="After."),),
    )
    apply = CountingReader(base)
    validated = tx.revalidate(apply)
    committed, live = commit_validated(base, validated)
    retry = CountingReader(live)
    committed.verify_applied(retry)
    undo = CountingReader(live)
    assert publish(live, committed.prepare_undo(undo).inverse) == base
    assert not any(fs.listed for fs in (reader, apply, retry, undo))
    assert [fs.read for fs in (reader, apply, retry, undo)] == [[path]] * 4


def test_mixed_eol_physical_move_reads_no_text_without_link_repair() -> None:
    source, receiver, index = map(Path, ("docs/guide.md", "guide.md", "index.md"))
    raw = b"# Guide\r\n\n[Index](../index.md)\n"
    base = Snapshot({source: raw, index: b"[Guide](docs/guide.md)\n"})
    move = (move_file(source, receiver),)
    with raises_storage(StorageErrorCode.UNSUPPORTED_LINE_ENDINGS):
        plan(CountingReader(base), move, repair_links=True)
    fs = CountingReader(base)
    tx, _ = plan(fs, move, repair_links=False)
    apply = CountingReader(base)
    validated = tx.revalidate(apply)
    assert not validated.candidate.batch.files
    committed, live = commit_validated(base, validated)
    assert live.files == {receiver: raw, index: base.files[index]}
    retry = CountingReader(live)
    committed.verify_applied(retry)
    undo = CountingReader(live)
    assert publish(live, committed.prepare_undo(undo).inverse) == base
    assert not any(pass_reader.read for pass_reader in (fs, apply, retry, undo))


def test_compile_guards_relocated_donor_read_during_format_selection() -> None:
    source, moved, created = map(VfsPath.parse, ("old.md", "moved.md", "new.md"))
    raw = b"\xef\xbb\xbf# Original\r\n"
    reader = FileSystem(Snapshot({Path("old.md"): raw, Path("other.md"): b""}))
    reader.workspace.resolve(VfsPath.parse("other.md"))
    spec = BatchSpec(
        relocations=(Relocation(source=source, destination=moved),),
        writes=freeze({created: "# New\n"}),
        format_sources=freeze({created: source}),
        restores=freeze({}),
        removals=freeze({}),
    )

    batch = reader.compile(spec)

    (change,) = batch.files
    assert change.path == Path("new.md")
    assert change.after == b"\xef\xbb\xbf# New\r\n"
    assert isinstance(batch.guards[Path("old.md")], FileRevision)
    assert Path("other.md") not in batch.guards


def test_renamed_merge_donor_requires_exact_bytes_at_original_path() -> None:
    source, temporary = VfsPath.parse("source.md"), VfsPath.parse("temp.md")
    reader = FileSystem(Snapshot({Path("source.md"): b"# Guide\r\n"}))
    spec = BatchSpec(
        relocations=(Relocation(source=source, destination=temporary),),
        writes=freeze({}),
        format_sources=freeze({}),
        restores=freeze({}),
        removals=freeze({temporary: FileDigest.of(b"# Guide\n")}),
    )

    with raises_conflict(Reason.MODIFIED):
        reader.compile(spec)


def test_prefix_relocation_rewrites_destination_in_source_format_without_reading_asset() -> (
    None
):
    source, destination = Path("docs"), Path("manuals") / "docs"
    guide, asset = source / "guide.md", source / "asset.bin"
    raw = b"\xef\xbb\xbf# Guide\r\n\r\n[Parent](../index.md)"
    base = Snapshot(
        {
            guide: raw,
            asset: b"\xff",
            Path("index.md"): b"# Index\n",
            Path(".gitignore"): b"*.bin\n",
        },
        frozenset({source / "empty"}),
    )
    reader = CountingReader(base)
    tx, tx_cand = plan(reader, (move_file(source, destination),), repair_links=True)
    (move,) = tx_cand.batch.relocations
    assert move.map_path(asset) == destination / "asset.bin"
    assert path_to_vfs(asset) not in {
        entry.path for entry in reader.workspace.list_children(path_to_vfs(source))
    }
    assert asset not in reader.read
    (change,) = tx_cand.batch.files
    assert change.path == destination / "guide.md"
    assert change.after == b"\xef\xbb\xbf# Guide\r\n\r\n[Parent](../../index.md)"
    validated = tx.revalidate(FileSystem(base))
    committed, live = commit_validated(base, validated)
    committed.verify_applied(FileSystem(live))
    assert publish(live, committed.prepare_undo(FileSystem(live)).inverse) == base
    added = Snapshot(
        dict(live.files) | {destination / "late.bin": b"\xff"}, live.directories
    )
    with raises_conflict(Reason.MODIFIED):
        committed.prepare_undo(FileSystem(added))


def test_revalidation_refreshes_guards_without_mutating_the_preview() -> None:
    path = Path("guide.md")
    original = FileIdentity(1, 1)
    raw = b"## Installation\n\nUse Python.\n"
    base = Snapshot({path: raw}, identities={path: original})
    tx, preview = plan(FileSystem(base), (update("Python", "Rust"),))
    expected = raw.replace(b"Python", b"Rust")

    def assert_original_preview() -> None:
        guard = preview.batch.guards[path]
        assert isinstance(guard, FileRevision)
        assert guard.identity == original
        (change,) = preview.batch.files
        assert (change.before, change.after) == (raw, expected)

    late = Snapshot({path: raw}, identities={path: FileIdentity(1, 2)})
    # Surviving text files revalidate logically across inode changes; publish TOCTOU stays strict.
    revalidated = tx.revalidate(FileSystem(late))
    refreshed = revalidated.candidate.batch.guards[path]
    assert isinstance(refreshed, FileRevision)
    assert refreshed.identity == late.identities[path]
    assert_original_preview()
    assert revalidated.candidate.batch.files == preview.batch.files

    validated = tx.revalidate(FileSystem(base))
    with raises_conflict(Reason.MODIFIED):
        verify_physical_guards(
            FileSystem(late), validated.candidate.batch.guards, all_strict=True
        )
    assert_original_preview()
    published = Snapshot(
        publish(base, validated.candidate).files, identities={path: FileIdentity(1, 3)}
    )
    committed = commit_published(validated, published)
    assert committed.summary == validated.candidate.effects
    committed.verify_applied(FileSystem(published))
    atomically_saved = Snapshot(published.files, identities={path: FileIdentity(1, 9)})
    committed.verify_applied(FileSystem(atomically_saved))
    inverse = committed.prepare_undo(FileSystem(atomically_saved)).inverse
    restored = publish(atomically_saved, inverse)
    assert restored.files == base.files
    assert_original_preview()


def test_update_rejects_missing_targets_and_existing_case_aliases(
    tmp_path: Path,
) -> None:
    updates = tuple(
        Update(
            target=VfsPath.parse(name), scope=UpdateScope.PROSE, old="old", new="new"
        )
        for name in ("guide.md", "GUIDE.md")
    )
    with raises_conflict(Reason.MISSING):
        plan(FileSystem(tmp_path), updates)
    assert not list(tmp_path.iterdir())

    guide = tmp_path / "guide.md"
    guide.write_bytes(b"old\n")
    with raises_conflict(Reason.MISSING, match=r"GUIDE\.md.*guide\.md"):
        plan(FileSystem(tmp_path), updates)
    assert guide.read_bytes() == b"old\n"


def test_query_requires_exact_parent_and_leaf_names(tmp_path: Path) -> None:
    docs = tmp_path / "Docs"
    docs.mkdir()
    (docs / "guide.md").write_bytes(b"# Guide\n")
    (docs / "unrelated.md").touch()
    fs = FileSystem(tmp_path)
    target = VfsPath.parse("docs/GUIDE.md")
    with raises_conflict(Reason.MISSING, match=r"docs/GUIDE\.md.*Docs/guide\.md"):
        query_vfs(fs.workspace, VfsQuery(), roots=(target,))
    assert Path("Docs/unrelated.md") not in fs.guards()
    if (tmp_path / "docs/GUIDE.md").exists():
        assert fs.workspace.occupied_entry(target) == fs.workspace.resolve(
            VfsPath.parse("Docs/guide.md")
        )
    else:
        assert fs.workspace.occupied_entry(target) is None


def test_document_self_move_without_link_repair_reads_no_documents() -> None:
    guide, other = Path("guide.md"), Path("other.md")
    base = Snapshot({guide: b"# Guide\n", other: b"See [Guide](guide.md).\n"})
    reader = CountingReader(base)
    from mdrefit import engine
    from mdrefit.domain.intents import Step

    assert isinstance(
        engine.plan(
            reader, (Step(operation=move_file(guide, guide), repair_links=False),)
        ),
        engine.NoopResult,
    )
    assert reader.read == []


def test_include_ignored_glob_skips_unrelated_ignored_dirs_and_propagates_to_relocation() -> (
    None
):
    base = Snapshot(
        {
            Path(".gitignore"): b".venv/\nignored.md\n",
            Path(".venv/broken.md"): b"\xff",
            Path("guide.md"): b"# Guide\n\nBody.\n",
            Path("ignored.md"): b"See [Guide](guide.md).\n",
        }
    )
    reader = CountingReader(base)
    tx, _ = plan(
        reader,
        (move_file(Path("guide.md"), Path("manual.md")),),
        repair_links=True,
        include_ignored_glob="*",
    )
    assert Path(".venv") not in reader.listed
    committed, applied = commit(base, tx)
    assert applied.files[Path("ignored.md")] == b"See [Guide](manual.md).\n"
    committed.verify_applied(applied)
    assert publish(applied, committed.prepare_undo(applied).inverse) == base


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (b"# Guide\r\n\nBody.", StorageErrorCode.UNSUPPORTED_LINE_ENDINGS),
        (b"# Guide\n\xff", StorageErrorCode.DECODE_ERROR),
    ],
)
def test_invalid_text_is_refused_only_when_read(
    raw: bytes, code: StorageErrorCode
) -> None:
    path = Path("guide.md")
    draft = VfsDraft(FileSystem(Snapshot({path: raw})).workspace)
    assert draft.resolve(path_to_vfs(path)) is not None
    with raises_storage(code):
        draft.read_text(path_to_vfs(path))


@pytest.mark.parametrize("first", ["bytes", "text"])
def test_bytes_and_text_share_one_revision_across_a_disk_edit(
    tmp_path: Path, first: str
) -> None:
    path = Path("guide.md")
    target = tmp_path / path
    raw = b"\xef\xbb\xbf# Guide\r\n"
    target.write_bytes(raw)
    fs = FileSystem(tmp_path)
    if first == "bytes":
        assert fs.read_physical_bytes(path) == raw
    else:
        assert fs.read_physical_text(path) == "# Guide\n"
    observed = fs.guards()

    target.write_bytes(b"# Changed\n")

    assert fs.read_physical_text(path) == "# Guide\n"
    assert fs.read_physical_bytes(path) == raw
    assert fs.text_format(path).encode("# Guide\n") == raw
    assert fs.guards() == observed
    assert FileSystem(tmp_path).read_physical_text(path) == "# Changed\n"


def test_changed_identity_cannot_upgrade_the_observed_entry(tmp_path: Path) -> None:
    path = Path("guide.md")
    target = tmp_path / path
    target.write_bytes(b"# Guide\n")
    fs = FileSystem(tmp_path)
    (entry,) = fs.list_physical_directory(Path())
    staged = tmp_path / ".guide.tmp"
    staged.write_bytes(b"# Guide\n")
    os.replace(staged, target)
    with raises_storage(StorageErrorCode.INVALID_WORKSPACE):
        fs.read_physical_text(path)
    assert fs.guards()[path] == entry


def test_list_directory_skips_symlinks_while_resolve_rejects_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "guide.md").write_bytes(b"# Guide\n")
    alias = tmp_path / "alias.md"
    alias.write_bytes(b"# Alias\n")
    original_is_symlink = Path.is_symlink

    def fake_is_symlink(path: Path) -> bool:
        return path == alias or original_is_symlink(path)

    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
    fs = FileSystem(tmp_path)
    assert [entry.path for entry in fs.list_physical_directory(Path())] == [
        Path("guide.md")
    ]
    with raises_storage(StorageErrorCode.SYMLINK_UNSUPPORTED):
        fs.resolve_physical(Path("alias.md"))


def test_move_records_verified_physical_evidence_on_commit() -> None:
    old, new = Path("asset.bin"), Path("docs/asset.bin")
    identity = FileIdentity(1, 17)
    base = Snapshot({old: b"\xff"}, identities={old: identity})
    tx, _ = plan(CountingReader(base), (move_file(old, new),))
    validated = tx.revalidate(CountingReader(base))
    result = PhysicalEvidence(
        revisions={old: None, new: FsEntry(new, identity, False)},
        relocations=validated.candidate.batch.relocations,
    )
    committed = validated.commit(result)
    published = Snapshot({new: b"\xff"}, identities={new: identity})
    live = CountingReader(published)
    committed.verify_applied(live)
    assert not live.read
    replaced = Snapshot({new: b"\xff"}, identities={new: FileIdentity(1, 18)})
    with raises_conflict(Reason.MODIFIED):
        committed.prepare_undo(CountingReader(replaced))


def test_rename_checks_an_occupied_exact_destination_and_late_guard() -> None:
    source, occupied = Path("source.md"), Path("guide.md")
    vacancy = Snapshot({source: b"# Source\n"})
    occupied_snap = Snapshot({source: b"# Source\n", occupied: b"# Occupied\n"})
    moves = (move_file(source, occupied),)
    tx, _ = plan(FileSystem(vacancy), moves)
    with raises_conflict(Reason.OCCUPIED):
        tx.revalidate(FileSystem(occupied_snap))
    validated = tx.revalidate(vacancy)
    with raises_conflict(Reason.OCCUPIED):
        verify_physical_guards(
            FileSystem(occupied_snap), validated.candidate.batch.guards
        )


@pytest.mark.skipif(
    Path("A") != Path("a"),
    reason="Case-folding alias check requires a case-insensitive host",
)
def test_rename_checks_an_occupied_destination_with_different_spelling() -> None:
    source, occupied, spelled = map(Path, ("source.md", "guide.md", "GUIDE.md"))
    base = Snapshot({source: b"# Source\n", occupied: b"# Occupied\n"})
    moves = (move_file(source, spelled),)
    with raises_conflict(Reason.OCCUPIED):
        plan(FileSystem(base), moves)
    vacancy = Snapshot({source: b"# Source\n"})
    validated = plan(FileSystem(vacancy), moves)[0].revalidate(vacancy)
    with raises_conflict(Reason.OCCUPIED):
        verify_physical_guards(FileSystem(base), validated.candidate.batch.guards)


def test_moved_unloaded_descendant_keeps_its_physical_origin() -> None:
    source, destination = Path("docs"), Path("manual")
    old = source / "deeper" / "guide.md"
    reader = CountingReader(Snapshot({old: b"# Guide\n"}))
    _, candidate = plan(reader, (move_file(source, destination),), repair_links=False)
    draft = ProjectedWorkspace(reader.workspace, candidate.batch)
    assert isinstance(reader.guards()[old], FsEntry)
    moved = path_to_vfs(destination / "deeper" / "guide.md")
    assert draft.resolve(path_to_vfs(old)) is None
    assert draft.read_text(moved) == "# Guide\n"
    revision = reader.guards()[old]
    assert isinstance(revision, FileRevision)
    assert revision.raw == b"# Guide\n"
    assert destination / "deeper" / "guide.md" not in reader.guards()


def test_physical_guards_reject_paths_outside_workspace_before_reading_gitignore(
    tmp_path: Path,
) -> None:
    (tmp_path / ".gitignore").write_text("foo/\n", encoding="utf-8")
    ws = tmp_path / "ws"
    ws.mkdir()
    fs = FileSystem(ws)
    with raises_storage(StorageErrorCode.PATH_OUTSIDE_WORKSPACE):
        fs.resolve_physical(Path("../foo/bar.md"))
    (tmp_path / ".gitignore").write_bytes(b"\xff\xfe")
    with raises_storage(StorageErrorCode.PATH_OUTSIDE_WORKSPACE):
        fs.read_physical_bytes(Path("../outside.md"))


def test_filesystem_caches_and_guards_distinguish_case_only_paths() -> None:
    fs = FileSystem(Snapshot({Path("docs/Guide.md"): b"# Guide\n"}))
    assert fs.read_physical_text(Path("docs/Guide.md")) == "# Guide\n"
    with raises_storage(StorageErrorCode.IO_ERROR):
        fs.read_physical_text(Path("docs/guide.md"))
    assert fs.list_physical_directory(Path("docs"))
    with raises_storage(StorageErrorCode.INVALID_WORKSPACE):
        fs.list_physical_directory(Path("DOCS"))

    guarded = FileSystem(Snapshot({Path("docs/guide.md"): b"# Guide\n"}))
    assert guarded.resolve_physical(Path("docs/Guide.md")) is None
    entry = guarded.resolve_physical(Path("docs/guide.md"))
    assert entry is not None
    # A case-alias lookup must not overwrite a known entry's exact spelling or identity.
    assert guarded.resolve_physical(Path("docs/Guide.md")) is None
    guard_parts = {p.parts: v for p, v in guarded.guards().items()}
    assert guard_parts[("docs", "guide.md")] == entry


@pytest.mark.parametrize("raw", [b"foo\\\n", b"\xff\xfe"], ids=["escape", "utf8"])
def test_snapshot_listing_validates_gitignore_rules(raw: bytes) -> None:
    fs = FileSystem(Snapshot({Path(".gitignore"): raw, Path("guide.md"): b"# Guide\n"}))
    with raises_storage(StorageErrorCode.IO_ERROR):
        fs.workspace.list_children(VfsPath())


def test_overlapping_text_edits_succeed_across_inode_changes_without_guard_refresh() -> (
    None
):
    path = Path("guide.md")
    initial = Snapshot(
        {path: b"## Installation\n\nUse Python.\n\nStore data in SQLite.\n"},
        identities={path: FileIdentity(1, 1)},
    )
    first, _ = plan(FileSystem(initial), (update("Python", "Rust"),))
    second, _ = plan(FileSystem(initial), (update("SQLite", "PostgreSQL"),))

    first_cand = first.revalidate(FileSystem(initial))
    after_first = Snapshot(
        publish(initial, first_cand.candidate).files,
        identities={path: FileIdentity(1, 2)},
    )
    first_committed = commit_published(first_cand, after_first)

    second_cand = second.revalidate(FileSystem(after_first))
    after_both = Snapshot(
        publish(after_first, second_cand.candidate).files,
        identities={path: FileIdentity(1, 3)},
    )
    second_committed = commit_published(second_cand, after_both)

    first_committed.verify_applied(FileSystem(after_both))
    second_committed.verify_applied(FileSystem(after_both))

    first_inv = first_committed.prepare_undo(FileSystem(after_both)).inverse
    after_undo_first = Snapshot(
        publish(after_both, first_inv).files, identities={path: FileIdentity(1, 4)}
    )
    assert after_undo_first.files[path] == (
        b"## Installation\n\nUse Python.\n\nStore data in PostgreSQL.\n"
    )

    second_inv = second_committed.prepare_undo(FileSystem(after_undo_first)).inverse
    restored = Snapshot(
        publish(after_undo_first, second_inv).files,
        identities={path: FileIdentity(1, 5)},
    )
    assert restored.files == initial.files


def test_moved_and_rewritten_file_refreshes_relocation_identity_for_undo() -> None:
    source, destination, index = (
        Path("docs/guide.md"),
        Path("guide.md"),
        Path("index.md"),
    )
    base = Snapshot(
        {
            source: b"# Guide\n\n[Index](../index.md)\n",
            index: b"# Index\n",
        },
        identities={source: FileIdentity(1, 10), index: FileIdentity(1, 20)},
    )
    tx, _ = plan(FileSystem(base), (move_file(source, destination),), repair_links=True)
    validated = tx.revalidate(FileSystem(base))
    assert [change.path for change in validated.candidate.batch.files] == [destination]
    published_files = publish(base, validated.candidate).files
    assert published_files[destination] == b"# Guide\n\n[Index](index.md)\n"
    # Publication renames docs/guide.md then replaces guide.md with a new inode.
    published = Snapshot(
        published_files,
        identities={destination: FileIdentity(1, 99), index: FileIdentity(1, 20)},
    )
    assert source not in published.files
    committed = commit_published(validated, published)

    committed.verify_applied(FileSystem(published))
    inverse = committed.prepare_undo(FileSystem(published)).inverse
    assert publish(published, inverse).files == base.files

    # An external replacement of the relocated member must still fail retry and undo.
    replaced = Snapshot(
        published_files,
        identities={destination: FileIdentity(1, 100), index: FileIdentity(1, 20)},
    )
    for check in (committed.verify_applied, committed.prepare_undo):
        with raises_conflict(Reason.MODIFIED):
            check(FileSystem(replaced))


def test_workspace_dot_mdrefit_is_treated_as_regular_directory(
    tmp_path: Path,
) -> None:
    (tmp_path / "guide.md").write_bytes(b"# Guide\n")
    (tmp_path / ".mdrefit-notes.md").write_bytes(b"# Notes\n")
    (tmp_path / "docs" / ".mdrefit").mkdir(parents=True)
    (tmp_path / "docs" / ".mdrefit" / "ok.md").write_bytes(b"# Nested\n")
    (tmp_path / ".mdrefit" / "transactions").mkdir(parents=True)
    (tmp_path / ".mdrefit" / "lock").write_bytes(b"")
    (tmp_path / ".mdrefit" / "transactions" / "abcd.json").write_bytes(b"{}")

    snap = Snapshot(
        {
            Path("guide.md"): b"# Guide\n",
            Path(".mdrefit-notes.md"): b"# Notes\n",
            Path("docs/.mdrefit/ok.md"): b"# Nested\n",
            Path(".mdrefit/lock"): b"",
            Path(".mdrefit/transactions/abcd.json"): b"{}",
        },
        frozenset({Path(".mdrefit"), Path(".mdrefit/transactions")}),
    )
    for fs in (FileSystem(tmp_path), FileSystem(snap)):
        root_names = {entry.path for entry in fs.list_physical_directory(Path())}
        assert root_names == {
            Path(".mdrefit"),
            Path(".mdrefit-notes.md"),
            Path("docs"),
            Path("guide.md"),
        }
        assert fs.read_physical_text(Path("docs/.mdrefit/ok.md")) == "# Nested\n"
        assert fs.read_physical_text(Path(".mdrefit-notes.md")) == "# Notes\n"
        assert fs.resolve_physical(Path(".mdrefit")) is not None
        assert any(
            entry.path == VfsPath.parse(".mdrefit/lock")
            for entry in fs.workspace.list_children(VfsPath.parse(".mdrefit"))
        )

    root = tmp_path.resolve()
    assert resolve_rename_path(root, ".mdrefit") == root / ".mdrefit"
    assert (
        resolve_rename_path(root, "docs/.mdrefit/ok.md")
        == root / "docs" / ".mdrefit" / "ok.md"
    )


def test_ignore_cache_reads_gitignore_once_per_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FileSystem reuses cached IgnoreParsers across sibling files instead of rereading disk."""
    (tmp_path / ".git").mkdir()
    (tmp_path / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / ".gitignore").write_text("draft-*.md\n", encoding="utf-8")
    for name in ("a.md", "b.md", "c.md", "draft-1.md", "note.tmp"):
        (docs / name).write_text("# Doc\n", encoding="utf-8")

    reads: list[Path] = []
    orig_read_bytes = Path.read_bytes

    def tracked_read_bytes(self: Path) -> bytes:
        if self.name == ".gitignore":
            reads.append(self)
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", tracked_read_bytes)

    fs = FileSystem(tmp_path)
    visible = fs.workspace.list_children(VfsPath.parse("docs"))
    assert [entry.path.as_posix() for entry in visible] == [
        "docs/.gitignore",
        "docs/a.md",
        "docs/b.md",
        "docs/c.md",
    ]
    assert fs.workspace.list_children(VfsPath.parse("docs")) == visible
    assert len(reads) == 2

    # Exact-name glob matches an ignored directory via the unified segment matcher.
    snap = Snapshot(
        {
            Path(".gitignore"): b"ignored_dir/\n",
            Path("ignored_dir/note.md"): b"# Note\n",
            Path("guide.md"): b"# Guide\n",
        }
    )
    snap_fs = FileSystem(snap)
    listed = snap_fs.workspace.list_children(
        VfsPath(), ListingOptions(include_ignored_glob="ignored_dir")
    )
    assert [entry.path.as_posix() for entry in listed] == [
        ".gitignore",
        "guide.md",
        "ignored_dir",
    ]


@pytest.mark.parametrize("absolute", [True, False], ids=["absolute", "parent"])
def test_known_external_file_does_not_require_directory_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, absolute: bool
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    (tmp_path / "guide.md").write_bytes(b"# Guide\n")
    (tmp_path / ".gitignore").write_bytes(b"guide.md\n")
    fs = FileSystem(ws)
    target = VfsPath.parse_read(
        (tmp_path / "guide.md").as_posix() if absolute else "../guide.md"
    )
    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", Mock(side_effect=PermissionError))
        assert fs.workspace.read_text(target) == "# Guide\n"
        assert fs.workspace.is_read_only_input(target)
        assert fs.workspace.is_ignored(target)


def test_linked_ignore_rules_apply_to_live_and_projected_reads(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    rules = tmp_path / "rules"
    rules.write_bytes(b"hidden.md\n")
    create_symlink_or_skip(ws / ".gitignore", rules)
    fs = FileSystem(ws)
    target = VfsPath.parse("hidden.md")
    assert fs.workspace.is_ignored(target)
    assert ProjectedWorkspace(fs.workspace, FileBatch(files=())).is_ignored(target)


@pytest.mark.parametrize("name", [".gitignore", ".GITIGNORE"])
@pytest.mark.parametrize("on_disk", [True, False], ids=["disk", "snapshot"])
def test_ignore_file_discovery_uses_exact_spelling_in_live_and_projected_views(
    tmp_path: Path, name: str, on_disk: bool
) -> None:
    files = {Path(name): b"hidden.md\n", Path("hidden.md"): b"# Hidden\n"}
    if on_disk:
        for path, contents in files.items():
            (tmp_path / path).write_bytes(contents)
        fs = FileSystem(tmp_path)
    else:
        fs = FileSystem(Snapshot(files))

    target = VfsPath.parse("hidden.md")
    draft = VfsDraft(fs.workspace)
    projected = ProjectedWorkspace(fs.workspace, FileBatch(files=()))
    expected = name == ".gitignore"
    assert fs.workspace.is_ignored(target) is expected
    assert draft.view.is_ignored(target) is expected
    assert projected.is_ignored(target) is expected


def test_projected_ignore_rules_are_local_to_each_view() -> None:
    rules = Path(".gitignore")
    fs = FileSystem(
        Snapshot({rules: b"old.md\n", Path("old.md"): b"", Path("new.md"): b""})
    )
    old, new = VfsPath.parse("old.md"), VfsPath.parse("new.md")
    before = ProjectedWorkspace(fs.workspace, FileBatch())
    after = ProjectedWorkspace(
        fs.workspace,
        FileBatch(
            files=(FileChange(path=rules, before=b"old.md\n", after=b"new.md\n"),)
        ),
    )

    assert after.is_ignored(new)
    assert not after.is_ignored(old)
    assert before.is_ignored(old)
    assert not before.is_ignored(new)
    assert fs.workspace.is_ignored(old)
    assert not fs.workspace.is_ignored(new)


def test_projected_ignore_check_preserves_inherited_rules() -> None:
    fs = FileSystem(
        Snapshot(
            {Path(".gitignore"): b"ignored/\n", Path("ignored/note.md"): b"# Note\n"}
        )
    )
    note = VfsPath.parse("ignored/note.md")

    assert VfsDraft(fs.workspace).view.is_ignored(note)
    assert fs.workspace.is_ignored(note, is_dir=False)
    assert fs.workspace.is_ignored(note)


def test_projected_directory_replacing_file_obeys_directory_ignore_rule() -> None:
    fs = FileSystem(
        Snapshot({Path(".gitignore"): b"drafts/\n", Path("drafts"): b"old"})
    )
    path = VfsPath.parse("drafts")
    draft = VfsDraft(fs.workspace)
    draft.remove_physical_file(path)
    draft.restore_physical_directory(path)
    batch = FileBatch(
        vacate=(Path("drafts"),),
        directories=(
            DirectoryChange(path=Path("drafts"), action=DirectoryAction.CREATE),
        ),
    )

    for view in (draft.view, ProjectedWorkspace(fs.workspace, batch)):
        assert [entry.path for entry in view.list_children(VfsPath())] == [
            VfsPath.parse(".gitignore")
        ]


def test_projected_audit_only_counts_exclusions_that_still_exist() -> None:
    fs = FileSystem(
        Snapshot(
            {Path(".gitignore"): b"*/\n"},
            directories=frozenset({Path("drafts.md"), Path("gone"), Path("kept")}),
        )
    )
    draft = VfsDraft(fs.workspace)
    draft.remove_physical_directory(VfsPath.parse("gone"))
    draft.remove_physical_directory(VfsPath.parse("drafts.md"))
    draft.restore_physical_file(VfsPath.parse("drafts.md"), b"# Drafts\n")
    batch = FileBatch(
        directories=tuple(
            DirectoryChange(path=Path(name), action=DirectoryAction.REMOVE)
            for name in ("gone", "drafts.md")
        ),
        files=(FileChange(path=Path("drafts.md"), before=None, after=b"# Drafts\n"),),
    )

    for view in (draft.view, ProjectedWorkspace(fs.workspace, batch)):
        audit = query_vfs(view, VfsQuery(view=ContentView.BROKEN_LINKS))
        assert audit.meta is not None
        assert audit.meta.scanned == 1
        assert audit.meta.excluded == (VfsPath.parse("kept"),)


def test_ignored_query_root_scopes_live_and_staged_children_across_depths() -> None:
    fs = FileSystem(
        Snapshot(
            {
                Path(".gitignore"): b"ignored/\n",
                Path("ignored/.gitignore"): b"secret.md\n",
                Path("ignored/sub/live.md"): b"# Live\n",
                Path("ignored/sub/secret.md"): b"# Secret\n",
                Path("note.md"): b"# Note\n",
            }
        )
    )
    root = VfsPath.parse("ignored")
    note = VfsPath.parse("ignored/sub/note.md")
    draft = VfsDraft(fs.workspace)
    draft.relocate(VfsPath.parse("note.md"), note)
    batch = FileBatch(
        files=(FileChange(path=Path(str(note)), before=None, after=b"# Note\n"),)
    )

    for view in (draft.view, ProjectedWorkspace(fs.workspace, batch)):
        paths = {
            node.path
            for node in walk_vfs(view, VfsQuery(heading_depth=0), roots=(root,))
        }
        assert paths == {
            root,
            VfsPath.parse("ignored/.gitignore"),
            VfsPath.parse("ignored/sub"),
            VfsPath.parse("ignored/sub/live.md"),
            note,
        }
        assert view.is_ignored(note)
        assert not view.list_children(VfsPath.parse("ignored/sub"))


def test_ignored_dir_opt_in_does_not_leak_to_root_listing(tmp_path: Path) -> None:
    """TR-F14: listing an ignored directory explicitly does not un-ignore it on root walks."""
    (tmp_path / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    (tmp_path / "visible.md").write_text("# Visible\n", encoding="utf-8")
    ignored = tmp_path / "ignored"
    ignored.mkdir()
    (ignored / "note.md").write_text("# Ignored\n", encoding="utf-8")

    fs = FileSystem(tmp_path)
    root = VfsPath.parse("ignored")
    opted_in = fs.workspace.list_children(root, ListingOptions(opt_in=root))
    assert [entry.path for entry in opted_in] == [VfsPath.parse("ignored/note.md")]

    root_entries = fs.workspace.list_children(VfsPath())
    assert [entry.path for entry in root_entries] == [
        VfsPath.parse(".gitignore"),
        VfsPath.parse("visible.md"),
    ]


def test_verify_evidence_rejects_symlink_added_in_relocated_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """QR-F21: verify_evidence rejects a symlink added inside a relocated directory."""
    src_dir = tmp_path / "old_dir"
    src_dir.mkdir()
    (src_dir / "note.md").write_text("# Note\n", encoding="utf-8")

    fs_before = FileSystem(tmp_path)
    tx, _ = plan(
        fs_before,
        (move_file(Path("old_dir"), Path("new_dir")),),
        repair_links=False,
    )
    validated = tx.revalidate(fs_before)
    evidence = FileSystem(tmp_path).publish(validated.candidate.batch)
    committed = validated.commit(evidence)

    sneaky = tmp_path / "new_dir" / "link.md"
    sneaky.write_text("# Link\n", encoding="utf-8")
    original_is_symlink = Path.is_symlink

    def fake_is_symlink(path: Path) -> bool:
        return path == sneaky or original_is_symlink(path)

    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
    with raises_storage(StorageErrorCode.SYMLINK_UNSUPPORTED):
        committed.verify_applied(FileSystem(tmp_path))


def test_nested_git_dir_excluded_and_opt_in_scoped_to_listing(
    tmp_path: Path,
) -> None:
    """A direct listing can opt in without changing later physical checks."""
    (tmp_path / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    git_dir = tmp_path / "sub" / (".GiT" if os.name == "nt" else ".git")
    git_dir.mkdir(parents=True)
    (git_dir / "config").write_text("[core]\n", encoding="utf-8")
    (tmp_path / "sub" / "ok.md").write_text("# OK\n", encoding="utf-8")
    (tmp_path / "ignored").mkdir()
    (tmp_path / "ignored" / "note.md").write_text("# Ignored Note\n", encoding="utf-8")

    fs = FileSystem(tmp_path)
    sub_children = [
        e.path.as_posix() for e in fs.workspace.list_children(VfsPath.parse("sub"))
    ]
    assert sub_children == ["sub/ok.md"]
    excluded: list[VfsPath] = []
    assert not fs.workspace.list_children(
        VfsPath.parse("sub"),
        ListingOptions(
            include_ignored=True,
            exclude_globs=("sub/*",),
            on_excluded=excluded.append,
        ),
    )
    assert excluded == [VfsPath.parse("sub/ok.md")]

    root = VfsPath.parse("ignored")
    assert not fs.workspace.list_children(root)
    listed = fs.workspace.list_children(root, ListingOptions(opt_in=root))
    assert [e.path.as_posix() for e in listed] == ["ignored/note.md"]
    assert not fs.workspace.list_children(root)


def test_rename_path_gitignore_inheritance_and_file_limits(tmp_path: Path) -> None:
    """Writes reject traversal, malformed/parent .gitignore works, and size/dir reads fail cleanly."""
    ws = tmp_path / "ws"
    ws.mkdir()
    with raises_storage(StorageErrorCode.PATH_OUTSIDE_WORKSPACE):
        resolve_rename_path(ws.resolve(), "../outside.md")

    bad_ign_ws = tmp_path / "bad_ign"
    bad_ign_ws.mkdir()
    (bad_ign_ws / ".gitignore").write_text("trailing\\\n", encoding="utf-8")
    with raises_storage(StorageErrorCode.IO_ERROR):
        IgnoreCache(bad_ign_ws.resolve()).is_ignored(Path("a.md"), is_dir=False)

    parent = tmp_path / "repo"
    nested = parent / "ignored_sub" / "nested"
    nested.mkdir(parents=True)
    (parent / ".gitignore").write_text("ignored_sub/\n*.log\n", encoding="utf-8")
    (nested / "app.log").write_text("log", encoding="utf-8")
    assert IgnoreCache(nested.resolve()).is_ignored(Path("app.log"), is_dir=False)

    real_ws = tmp_path / "limits_ws"
    (real_ws / "sub").mkdir(parents=True)
    (real_ws / "huge.bin").write_bytes(b"a" * (MAX_FILE_BYTES + 1))
    fs = FileSystem(real_ws)
    with raises_storage(StorageErrorCode.FILE_TOO_LARGE):
        fs.workspace.read_bytes(VfsPath.parse("huge.bin"))
    with pytest.raises(ValueError, match="Cannot read directory"):
        fs.workspace.read_text(VfsPath.parse("sub"))
