"""Check the physical read budget and transaction boundary on in-memory revisions."""

import os
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

import pytest

from mdrefit.domain.changes import FileDigest, UndoScope
from mdrefit.domain.documents import Document
from mdrefit.domain.intents import Insert, Update, UpdateScope
from mdrefit.domain.paths import (
    VfsDestination,
    VfsEntry,
    VfsEntryKind,
    VfsPath,
    VfsPathPart,
)
from mdrefit.domain.staging import stage_draft
from mdrefit.domain.vfs import VfsDraft
from mdrefit.engine import plan
from mdrefit.errors import (
    MAX_FILE_BYTES,
    ConflictError,
    Reason,
    StorageError,
    StorageErrorCode,
)
from mdrefit.storage.batch import BatchSpec, finalize_batch_evidence
from mdrefit.storage.filesystem import (
    FileBatch,
    FileSystem,
    FsEntry,
    PhysicalEvidence,
    Snapshot,
    StorageSession,
    path_to_vfs,
    verify_physical_guards,
)
from mdrefit.storage.workspace import (
    FileIdentity,
    FileRevision,
    IgnoreCache,
    resolve_path,
)

from .support import CountingReader, commit, move_file, publish, snapshot_evidence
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
    draft = VfsDraft(reader)
    assert [
        entry.kind
        for entry in draft.list_children(path_to_vfs(folder), include_ignored=True)
    ] == [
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
    roots = draft.list_children(path_to_vfs(guide), include_ignored=True)
    assert len(roots) == 1
    assert draft.resolve(roots[0].path) == roots[0]
    assert parsed == ["# Guide\n\nBody."]
    assert reader.read == [guide]
    assert reader.listed == [folder]
    missing = folder / "missing.md"
    assert missing not in reader.guards()
    assert draft.resolve(path_to_vfs(missing)) is None
    assert reader.guards()[missing] is None
    fresh = VfsDraft(CountingReader(Snapshot({guide: b"# Revised\n"})))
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
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    live = publish(base, validated.candidate)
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
    with pytest.raises(StorageError) as failure:
        plan(CountingReader(base), move, repair_links=True)
    assert failure.value.code is StorageErrorCode.UNSUPPORTED_LINE_ENDINGS
    fs = CountingReader(base)
    tx, _ = plan(fs, move, repair_links=False)
    apply = CountingReader(base)
    validated = tx.revalidate(apply)
    assert not validated.candidate.batch.files
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    live = publish(base, validated.candidate)
    assert live.files == {receiver: raw, index: base.files[index]}
    retry = CountingReader(live)
    committed.verify_applied(retry)
    undo = CountingReader(live)
    assert publish(live, committed.prepare_undo(undo).inverse) == base
    assert not any(pass_reader.read for pass_reader in (fs, apply, retry, undo))


def test_equivalent_copy_inserts_duplicate_section() -> None:
    donor, receiver = Path("donor.md"), Path("receiver.md")
    raw = b"## FAQ\n\nAnswers.\n"
    identities = {donor: FileIdentity(1, 1), receiver: FileIdentity(1, 2)}
    base = Snapshot({donor: raw, receiver: raw}, identities=identities)
    copy = Insert(
        content=path_to_vfs(donor).child(VfsPathPart.heading("FAQ", 2)),
        destination=VfsDestination(path_to_vfs(receiver)),
    )
    tx, cand = plan(CountingReader(base), (copy,))
    assert len(cand.batch.files) == 1
    assert cand.batch.files[0].after == raw + raw
    validated = tx.revalidate(base)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    committed.verify_applied(publish(base, validated.candidate))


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
    assert reader.is_physical_ignored(asset)
    assert asset not in reader.read
    (change,) = tx_cand.batch.files
    assert change.path == destination / "guide.md"
    assert change.after == b"\xef\xbb\xbf# Guide\r\n\r\n[Parent](../../index.md)"
    validated = tx.revalidate(FileSystem(base))
    live = publish(base, validated.candidate)
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    committed.verify_applied(FileSystem(live))
    assert publish(live, committed.prepare_undo(FileSystem(live)).inverse) == base
    added = Snapshot(
        dict(live.files) | {destination / "late.bin": b"\xff"}, live.directories
    )
    with pytest.raises(ConflictError) as error:
        committed.prepare_undo(FileSystem(added))
    assert error.value.reason == Reason.MODIFIED


def test_late_physical_replacement_leaves_preview_and_validated_result_replaces_it() -> (
    None
):
    path = Path("guide.md")
    original = FileIdentity(1, 1)
    raw = b"## Installation\n\nUse Python.\n"
    base = Snapshot({path: raw}, identities={path: original})
    tx, tx_cand = plan(FileSystem(base), (update("Python", "Rust"),))
    preview = tx_cand
    late = Snapshot({path: raw}, identities={path: FileIdentity(1, 2)})
    # Surviving text files revalidate logically across inode changes; publish TOCTOU stays strict.
    revalidated = tx.revalidate(FileSystem(late))
    assert tx_cand is preview
    assert revalidated.candidate.batch.files == preview.batch.files

    validated = tx.revalidate(FileSystem(base))
    assert tx_cand is preview
    with pytest.raises(ConflictError) as guard_error:
        verify_physical_guards(
            FileSystem(late), validated.candidate.batch.guards, all_strict=True
        )
    assert guard_error.value.reason == Reason.MODIFIED
    assert tx_cand is preview
    published = Snapshot(
        publish(base, validated.candidate).files, identities={path: FileIdentity(1, 3)}
    )
    result_reader = FileSystem(published)
    result_reader.read_physical_text(path)
    committed = validated.commit(
        finalize_batch_evidence(
            validated.candidate.batch,
            result_reader.guards(),
            created={},
            cleanup_warnings=(),
        )
    )
    assert committed.effects == validated.candidate.effects
    committed.verify_applied(FileSystem(published))
    atomically_saved = Snapshot(published.files, identities={path: FileIdentity(1, 9)})
    committed.verify_applied(FileSystem(atomically_saved))
    inverse = committed.prepare_undo(FileSystem(atomically_saved)).inverse
    restored = publish(published, inverse)
    assert restored.files == base.files
    # Original PendingTransaction remains unchanged (immutable type-state).
    assert tx_cand is preview


def test_self_move_is_rejected_with_constraint() -> None:
    path = Path("guide.md")
    base = Snapshot({path: b"# Guide\n"}, identities={path: FileIdentity(1, 1)})
    with pytest.raises(ConflictError) as error:
        plan(FileSystem(base), (move_file(path, path),))
    assert error.value.reason is Reason.CONSTRAINT


def test_document_self_move_without_link_repair_reads_no_documents() -> None:
    guide, other = Path("guide.md"), Path("other.md")
    base = Snapshot({guide: b"# Guide\n", other: b"See [Guide](guide.md).\n"})
    reader = CountingReader(base)
    with pytest.raises(ConflictError) as error:
        plan(reader, (move_file(guide, guide),), repair_links=False)
    assert error.value.reason is Reason.CONSTRAINT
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
    draft = VfsDraft(FileSystem(Snapshot({path: raw})))
    assert draft.resolve(path_to_vfs(path)) is not None
    with pytest.raises(StorageError) as failure:
        draft.read_text(path_to_vfs(path))
    assert failure.value.code is code


def test_changed_identity_cannot_upgrade_the_observed_entry(tmp_path: Path) -> None:
    path = Path("guide.md")
    target = tmp_path / path
    target.write_bytes(b"# Guide\n")
    fs = FileSystem(tmp_path)
    (entry,) = fs.list_physical_directory(Path())
    staged = tmp_path / ".guide.tmp"
    staged.write_bytes(b"# Guide\n")
    os.replace(staged, target)
    with pytest.raises(StorageError) as failure:
        fs.read_physical_text(path)
    assert failure.value.code is StorageErrorCode.INVALID_WORKSPACE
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
    with pytest.raises(StorageError) as sym_err:
        fs.resolve_physical(Path("alias.md"))
    assert sym_err.value.code is StorageErrorCode.SYMLINK_UNSUPPORTED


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
    with pytest.raises(ConflictError) as undo_error:
        committed.prepare_undo(CountingReader(replaced))
    assert undo_error.value.reason == Reason.MODIFIED


def test_rename_checks_an_occupied_exact_destination_and_late_guard() -> None:
    source, occupied = Path("source.md"), Path("guide.md")
    vacancy = Snapshot({source: b"# Source\n"})
    occupied_snap = Snapshot({source: b"# Source\n", occupied: b"# Occupied\n"})
    moves = (move_file(source, occupied),)
    tx, _ = plan(FileSystem(vacancy), moves)
    with pytest.raises(ConflictError) as revalidate_error:
        tx.revalidate(FileSystem(occupied_snap))
    assert revalidate_error.value.reason == Reason.OCCUPIED
    validated = tx.revalidate(vacancy)
    with pytest.raises(ConflictError) as guard_error:
        verify_physical_guards(
            FileSystem(occupied_snap), validated.candidate.batch.guards
        )
    assert guard_error.value.reason == Reason.OCCUPIED


@pytest.mark.skipif(
    Path("A") != Path("a"),
    reason="Case-folding alias check requires a case-insensitive host",
)
def test_rename_checks_an_occupied_destination_with_different_spelling() -> None:
    source, occupied, spelled = map(Path, ("source.md", "guide.md", "GUIDE.md"))
    base = Snapshot({source: b"# Source\n", occupied: b"# Occupied\n"})
    moves = (move_file(source, spelled),)
    with pytest.raises(ConflictError) as preview_error:
        plan(FileSystem(base), moves)
    assert preview_error.value.reason == Reason.OCCUPIED
    vacancy = Snapshot({source: b"# Source\n"})
    validated = plan(FileSystem(vacancy), moves)[0].revalidate(vacancy)
    with pytest.raises(ConflictError) as guard_error:
        verify_physical_guards(FileSystem(base), validated.candidate.batch.guards)
    assert guard_error.value.reason == Reason.OCCUPIED


def test_moved_unloaded_descendant_keeps_its_physical_origin() -> None:
    source, destination = Path("docs"), Path("manual")
    old = source / "deeper" / "guide.md"
    reader = CountingReader(Snapshot({old: b"# Guide\n"}))
    draft = stage_draft(reader, move_file(source, destination), repair_links=False)
    assert not reader.read
    moved = path_to_vfs(destination / "deeper" / "guide.md")
    assert draft.resolve(path_to_vfs(old)) is None
    assert draft.read_text(moved) == "# Guide\n"
    assert reader.read == [old]


def test_is_ignored_rejects_paths_outside_workspace_before_reading_gitignore(
    tmp_path: Path,
) -> None:
    (tmp_path / ".gitignore").write_text("foo/\n", encoding="utf-8")
    ws = tmp_path / "ws"
    ws.mkdir()
    fs = FileSystem(ws)
    with pytest.raises(StorageError) as outside_err:
        fs.is_physical_ignored(Path("../foo/bar.md"))
    assert outside_err.value.code is StorageErrorCode.PATH_OUTSIDE_WORKSPACE
    (tmp_path / ".gitignore").write_bytes(b"\xff\xfe")
    with pytest.raises(StorageError) as outside_err2:
        fs.is_physical_ignored(Path("../outside.md"))
    assert outside_err2.value.code is StorageErrorCode.PATH_OUTSIDE_WORKSPACE


def test_filesystem_caches_and_guards_distinguish_case_only_paths() -> None:
    fs = FileSystem(Snapshot({Path("docs/Guide.md"): b"# Guide\n"}))
    assert fs.read_physical_text(Path("docs/Guide.md")) == "# Guide\n"
    with pytest.raises(StorageError) as text_err:
        fs.read_physical_text(Path("docs/guide.md"))
    assert text_err.value.code is StorageErrorCode.IO_ERROR
    assert fs.list_physical_directory(Path("docs"))
    with pytest.raises(StorageError) as dir_err:
        fs.list_physical_directory(Path("DOCS"))
    assert dir_err.value.code is StorageErrorCode.INVALID_WORKSPACE

    guarded = FileSystem(Snapshot({Path("docs/guide.md"): b"# Guide\n"}))
    assert guarded.resolve_physical(Path("docs/Guide.md")) is None
    entry = guarded.resolve_physical(Path("docs/guide.md"))
    assert entry is not None
    # A case-alias lookup must not overwrite a known entry's exact spelling or identity.
    assert guarded.resolve_physical(Path("docs/Guide.md")) is None
    guard_parts = {p.parts: v for p, v in guarded.guards().items()}
    assert guard_parts[("docs", "guide.md")] == entry


@pytest.mark.parametrize("raw", [b"foo\\\n", b"\xff\xfe"], ids=["escape", "utf8"])
def test_snapshot_is_ignored_validates_gitignore_rules(raw: bytes) -> None:
    fs = FileSystem(Snapshot({Path(".gitignore"): raw, Path("guide.md"): b"# Guide\n"}))
    with pytest.raises(StorageError) as ign_err:
        fs.is_physical_ignored(Path("guide.md"))
    assert ign_err.value.code is StorageErrorCode.IO_ERROR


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
    first_obs = FileSystem(after_first)
    first_obs.read_physical_text(path)
    first_committed = first_cand.commit(
        finalize_batch_evidence(
            first_cand.candidate.batch,
            first_obs.guards(),
            created={},
            cleanup_warnings=(),
        )
    )

    second_cand = second.revalidate(FileSystem(after_first))
    after_both = Snapshot(
        publish(after_first, second_cand.candidate).files,
        identities={path: FileIdentity(1, 3)},
    )
    second_obs = FileSystem(after_both)
    second_obs.read_physical_text(path)
    second_committed = second_cand.commit(
        finalize_batch_evidence(
            second_cand.candidate.batch,
            second_obs.guards(),
            created={},
            cleanup_warnings=(),
        )
    )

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
    obs = FileSystem(published)
    assert obs.resolve_physical(source) is None
    obs.read_physical_text(destination)
    committed = validated.commit(
        finalize_batch_evidence(
            validated.candidate.batch,
            obs.guards(),
            created={},
            cleanup_warnings=(),
        )
    )

    committed.verify_applied(FileSystem(published))
    inverse = committed.prepare_undo(FileSystem(published)).inverse
    assert publish(published, inverse).files == base.files

    # An external replacement of the relocated member must still fail retry and undo.
    replaced = Snapshot(
        published_files,
        identities={destination: FileIdentity(1, 100), index: FileIdentity(1, 20)},
    )
    for check in (committed.verify_applied, committed.prepare_undo):
        with pytest.raises(ConflictError) as error:
            check(FileSystem(replaced))
        assert error.value.reason == Reason.MODIFIED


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
        assert not fs.is_physical_ignored(Path(".mdrefit/notes.md"))

    root = tmp_path.resolve()
    assert resolve_path(root, ".mdrefit") == root / ".mdrefit"
    assert (
        resolve_path(root, "docs/.mdrefit/ok.md")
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
    visible = fs.list_children(VfsPath.parse("docs"))
    assert [entry.path.as_posix() for entry in visible] == [
        "docs/.gitignore",
        "docs/a.md",
        "docs/b.md",
        "docs/c.md",
    ]
    assert fs.is_physical_ignored(Path("docs/draft-1.md"))
    assert fs.is_physical_ignored(Path("docs/note.tmp"))
    assert not fs.is_physical_ignored(Path("docs/a.md"))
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
    listed = snap_fs.list_children(VfsPath(), include_ignored_glob="ignored_dir")
    assert [entry.path.as_posix() for entry in listed] == [
        ".gitignore",
        "guide.md",
        "ignored_dir",
    ]


class _StorageSessionProxy:
    """Non-FileSystem StorageSession implementation verifying engine protocol decoupling."""

    def __init__(self, inner: FileSystem) -> None:
        self._inner = inner

    def resolve(
        self,
        path: VfsPath,
        *,
        on_skipped: Callable[[VfsPath, str], None] | None = None,
    ) -> VfsEntry | None:
        return self._inner.resolve(path, on_skipped=on_skipped)

    def list_children(
        self,
        path: VfsPath,
        *,
        include_ignored: bool = False,
        include_ignored_glob: str | None = None,
        exclude_globs: tuple[str, ...] = (),
        on_skipped: Callable[[VfsPath, str], None] | None = None,
        on_excluded: Callable[[VfsPath], None] | None = None,
    ) -> tuple[VfsEntry, ...]:
        return self._inner.list_children(
            path,
            include_ignored=include_ignored,
            include_ignored_glob=include_ignored_glob,
            exclude_globs=exclude_globs,
            on_skipped=on_skipped,
            on_excluded=on_excluded,
        )

    @property
    def case_insensitive(self) -> bool:
        return self._inner.case_insensitive

    def is_ignored(self, path: VfsPath) -> bool:
        return self._inner.is_ignored(path)

    def read_text(self, path: VfsPath) -> str:
        return self._inner.read_text(path)

    def read_bytes(self, path: VfsPath) -> bytes:
        return self._inner.read_bytes(path)

    def is_same_entry(self, first: VfsPath, second: VfsPath) -> bool:
        return self._inner.is_same_entry(first, second)

    def occupied_entry(self, path: VfsPath) -> VfsEntry | None:
        return self._inner.occupied_entry(path)

    def paths_overlap(self, first: VfsPath, second: VfsPath) -> bool:
        return self._inner.paths_overlap(first, second)

    def validate_relocations(self, pairs: tuple[tuple[VfsPath, VfsPath], ...]) -> None:
        self._inner.validate_relocations(pairs)

    def compile(
        self,
        spec: BatchSpec,
        *,
        prior: PhysicalEvidence | None = None,
    ) -> FileBatch:
        return self._inner.compile(spec, prior=prior)

    def publish(self, batch: FileBatch) -> PhysicalEvidence:
        return self._inner.publish(batch)

    def verify_evidence(self, evidence: PhysicalEvidence) -> None:
        self._inner.verify_evidence(evidence)

    def capture_exact_files(
        self, paths: Iterable[VfsPath]
    ) -> frozendict[VfsPath, FileDigest]:
        return self._inner.capture_exact_files(paths)

    def verify_exact_files(
        self,
        expected: Mapping[VfsPath, FileDigest],
        *,
        reason: Reason = Reason.MODIFIED,
    ) -> None:
        self._inner.verify_exact_files(expected, reason=reason)

    def verify_evidence_postimages(
        self, evidence: PhysicalEvidence, paths: Iterable[VfsPath]
    ) -> None:
        self._inner.verify_evidence_postimages(evidence, paths)

    def undo_scope(self, prior: PhysicalEvidence) -> UndoScope:
        return self._inner.undo_scope(prior)


def test_engine_accepts_non_filesystem_storage_session() -> None:
    """Engine plan, revalidate, verify_applied, and prepare_undo work on any StorageSession."""
    base = Snapshot({Path("guide.md"): b"# Guide\n\nOld text.\n"})
    proxy: StorageSession = _StorageSessionProxy(FileSystem(base))
    assert not isinstance(proxy, FileSystem)

    tx, _ = plan(
        proxy,
        (
            Update(
                target=VfsPath.parse("guide.md/# Guide"),
                scope=UpdateScope.BODY,
                old="Old",
                new="New",
            ),
        ),
    )
    validated = tx.revalidate(_StorageSessionProxy(FileSystem(base)))
    applied = Snapshot({Path("guide.md"): b"# Guide\n\nNew text.\n"})
    committed = validated.commit(snapshot_evidence(base, validated.candidate))
    committed.verify_applied(_StorageSessionProxy(FileSystem(applied)))
    undo = committed.prepare_undo(_StorageSessionProxy(FileSystem(applied)))
    assert publish(applied, undo.inverse) == base


def test_ignored_dir_opt_in_does_not_leak_to_root_listing(tmp_path: Path) -> None:
    """TR-F14: listing an ignored directory explicitly does not un-ignore it on root walks."""
    (tmp_path / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    (tmp_path / "visible.md").write_text("# Visible\n", encoding="utf-8")
    ignored = tmp_path / "ignored"
    ignored.mkdir()
    (ignored / "note.md").write_text("# Ignored\n", encoding="utf-8")

    fs = FileSystem(tmp_path)
    opted_in = fs.list_children(VfsPath.parse("ignored"), include_ignored=False)
    assert [entry.path for entry in opted_in] == [VfsPath.parse("ignored/note.md")]

    root_entries = fs.list_children(VfsPath(), include_ignored=False)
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
    with pytest.raises(StorageError) as err:
        committed.verify_applied(FileSystem(tmp_path))
    assert err.value.code is StorageErrorCode.SYMLINK_UNSUPPORTED


def test_nested_git_dir_excluded_and_opted_in_root_honored_by_is_physical_ignored(
    tmp_path: Path,
) -> None:
    """F07: Nested .git segments are excluded and is_physical_ignored honors opted-in roots."""
    (tmp_path / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    (tmp_path / "sub" / ".git").mkdir(parents=True)
    (tmp_path / "sub" / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (tmp_path / "sub" / "ok.md").write_text("# OK\n", encoding="utf-8")
    (tmp_path / "ignored").mkdir()
    (tmp_path / "ignored" / "note.md").write_text("# Ignored Note\n", encoding="utf-8")

    fs = FileSystem(tmp_path)
    sub_children = [e.path.as_posix() for e in fs.list_children(VfsPath.parse("sub"))]
    assert sub_children == ["sub/ok.md"]

    assert fs.is_physical_ignored(Path("ignored/note.md")) is True
    listed = fs.list_children(VfsPath.parse("ignored"))
    assert [e.path.as_posix() for e in listed] == ["ignored/note.md"]
    assert fs.is_physical_ignored(Path("ignored/note.md")) is False


def test_resolve_path_gitignore_inheritance_and_file_limits(tmp_path: Path) -> None:
    """resolve_path blocks .., malformed/parent .gitignore works, and size/dir reads fail cleanly."""
    ws = tmp_path / "ws"
    ws.mkdir()
    with pytest.raises(StorageError) as out_err:
        resolve_path(ws.resolve(), "../outside.md")
    assert out_err.value.code is StorageErrorCode.PATH_OUTSIDE_WORKSPACE

    bad_ign_ws = tmp_path / "bad_ign"
    bad_ign_ws.mkdir()
    (bad_ign_ws / ".gitignore").write_text("trailing\\\n", encoding="utf-8")
    with pytest.raises(StorageError) as ign_err:
        IgnoreCache(bad_ign_ws.resolve()).is_ignored(Path("a.md"), is_dir=False)
    assert ign_err.value.code is StorageErrorCode.IO_ERROR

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
    with pytest.raises(StorageError) as big_err:
        fs.read_bytes(VfsPath.parse("huge.bin"))
    assert big_err.value.code is StorageErrorCode.FILE_TOO_LARGE
    with pytest.raises(ValueError, match="Cannot read directory"):
        fs.read_text(VfsPath.parse("sub"))
