"""Backend lifecycle tests for uniform copy across sections, documents, files, directories, and frontmatter."""

from pathlib import Path, PurePosixPath

import pytest

from mdrefit import common, engine
from mdrefit.backend import ApplyStatus, Backend
from mdrefit.domain.intents import Insert, Move, Remove, Step
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.errors import Reason, StorageErrorCode, TransactionCode
from mdrefit.query import VfsQuery
from mdrefit.storage.filesystem import Snapshot
from tests.assertions import raises_conflict, raises_storage, raises_transaction

from .pub_helpers import create_symlink_or_skip
from .store_helpers import build_backend, build_store
from .support import commit, move_file, plan, prepare, prepare_undo, publish


@pytest.mark.parametrize("absolute", [True, False])
@pytest.mark.parametrize("directory", [True, False])
def test_external_copy_rebases_only_uncopied_links(
    tmp_path: Path, *, absolute: bool, directory: bool
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    donor = tmp_path / "donor"
    donor.mkdir()
    (donor / "a.md").write_bytes(b"[B](b.md)\n")
    (donor / "b.md").write_bytes(b"# B\n")
    source = donor.as_posix() if absolute else "../donor"
    backend = build_backend(ws, build_store(ws))
    copy = Insert(
        content=VfsPath.parse_read(source if directory else source + "/a.md"),
        destination=VfsDestination(VfsPath.parse("docs" if directory else "docs/a.md")),
    )
    pending = prepare(backend, copy)
    assert not pending.warnings
    backend.apply(pending.edit_id)
    expected = b"[B](b.md)\n" if directory else b"[B](../../donor/b.md)\n"
    assert (ws / "docs/a.md").read_bytes() == expected


@pytest.mark.parametrize("spelling", ["absolute", "parent"])
def test_workspace_copy_rebases_peer_link(tmp_path: Path, spelling: str) -> None:
    donor = tmp_path / "sub"
    donor.mkdir()
    source = donor / "a.md"
    source.write_bytes(b"[B](b.md)\n")
    (donor / "b.md").write_bytes(b"# B\n")
    backend = build_backend(tmp_path, build_store(tmp_path))
    copy = Insert(
        content=VfsPath.parse_read(
            source.as_posix()
            if spelling == "absolute"
            else f"../{tmp_path.name}/sub/a.md"
        ),
        destination=VfsDestination.parse("copy.md"),
    )
    pending = prepare(backend, copy)
    assert not pending.warnings
    backend.apply(pending.edit_id)
    assert (tmp_path / "copy.md").read_bytes() == b"[B](sub/b.md)\n"
    backend.undo(pending.edit_id)
    assert source.read_bytes() == b"[B](b.md)\n"


@pytest.mark.parametrize("kind", ["relative", "absolute", "hardlink", "symlink"])
def test_copy_reads_external_content_and_undo_leaves_source_alone(
    tmp_path: Path, kind: str
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    source = tmp_path / "shared.md"
    original = b"\xef\xbb\xbf# Shared\r\nBody\r\n"
    source.write_bytes(original)
    alias = ws / "alias.md"
    if kind == "symlink":
        create_symlink_or_skip(alias, source)
    elif kind == "hardlink":
        alias.hardlink_to(source)
    address = {"relative": "../shared.md", "absolute": source.as_posix()}.get(
        kind, alias.name
    )
    backend = build_backend(ws, build_store(ws))
    copy = Insert(
        content=VfsPath.parse_read(address),
        destination=VfsDestination.parse("copy.md"),
    )
    pending = prepare(backend, copy)
    backend.apply(pending.edit_id)
    result = ws / "copy.md"
    assert result.read_bytes() == original
    assert not result.samefile(source)
    source.write_bytes(b"# Later\n")
    backend.undo(pending.edit_id)
    assert not result.exists()
    assert source.read_bytes() == b"# Later\n"


@pytest.mark.parametrize("absolute", [True, False])
def test_external_section_copy_rechecks_the_reviewed_content(
    tmp_path: Path, *, absolute: bool
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "guide.md").write_bytes(b"# Guide\n")
    shared = tmp_path / "shared.md"
    shared.write_bytes(b"# Shared\n## Install\nSkip\n## Install\nFirst\n")
    donor = shared.as_posix() if absolute else "../shared.md"
    backend = build_backend(ws, build_store(ws))
    copy = Insert(
        content=VfsPath.parse_read(f"{donor}/# Shared/## Install[2]"),
        destination=VfsDestination.parse("guide.md"),
    )
    pending = prepare(backend, copy)
    shared.write_bytes(b"# Shared\n## Install\nSkip\n## Install\nSecond\n")
    with raises_transaction(TransactionCode.FILE_CHANGED):
        backend.apply(pending.edit_id)
    assert (ws / "guide.md").read_bytes() == b"# Guide\n"
    reviewed = prepare(backend, copy)
    backend.apply(reviewed.edit_id)
    assert (ws / "guide.md").read_bytes() == b"# Guide\n## Install\nSecond\n"
    backend.undo(reviewed.edit_id)
    assert (ws / "guide.md").read_bytes() == b"# Guide\n"


@pytest.fixture
def linked_library(tmp_path: Path) -> tuple[Path, Path]:
    ws, shared = tmp_path / "workspace", tmp_path / "shared"
    ws.mkdir()
    shared.mkdir()
    create_symlink_or_skip(ws / "library", shared, is_dir=True)
    return ws, shared


def test_directory_link_is_readable_for_copy_but_never_a_write_target(
    linked_library: tuple[Path, Path],
) -> None:
    ws, shared = linked_library
    (shared / "guide.md").write_bytes(b"# Guide\n")
    backend = build_backend(ws, build_store(ws))
    source = VfsPath.parse("library")
    copy = Insert(content=source, destination=VfsDestination.parse("local"))
    pending = prepare(backend, copy)
    backend.apply(pending.edit_id)
    assert (ws / "local/guide.md").read_bytes() == b"# Guide\n"
    with raises_storage(StorageErrorCode.SYMLINK_UNSUPPORTED):
        prepare(backend, Remove(target=source.child("guide.md")))
    with raises_storage(StorageErrorCode.SYMLINK_UNSUPPORTED):
        prepare(
            backend,
            Insert(content="text", destination=VfsDestination(source.child("new.md"))),
        )
    assert [path.name for path in shared.iterdir()] == ["guide.md"]
    backend.undo(pending.edit_id)
    assert not (ws / "local").exists()


def test_later_move_repairs_the_copy_without_writing_through_the_donor_link(
    linked_library: tuple[Path, Path],
) -> None:
    ws, shared = linked_library
    donor = shared / "guide.md"
    donor.write_bytes(b"[Read](../a.md)\n")
    (ws / "a.md").write_bytes(b"# Guide\n")
    backend = build_backend(ws, build_store(ws))
    copy = Insert(
        content=VfsPath.parse("library/guide.md"),
        destination=VfsDestination.parse("copy.md"),
    )
    pending = prepare(
        backend, copy, move_file(PurePosixPath("a.md"), PurePosixPath("b.md"))
    )
    backend.apply(pending.edit_id)
    assert (ws / "copy.md").read_bytes() == b"[Read](b.md)\n"
    assert donor.read_bytes() == b"[Read](../a.md)\n"
    backend.undo(pending.edit_id)
    assert not (ws / "copy.md").exists()
    assert (ws / "a.md").read_bytes() == b"# Guide\n"
    assert donor.read_bytes() == b"[Read](../a.md)\n"


def test_copy_document_to_vacant_rebases_outbound_preserves_intra_and_undoes() -> None:
    """Copying a Markdown document clones full content, rebases external links, keeps #frag local, and undoes."""
    src = PurePosixPath("notes/decisions.md")
    dst = PurePosixPath("copy.md")
    guide = PurePosixPath("docs/guide.md")
    base = Snapshot(
        {
            src: (
                b"---\ntitle: Decisions\n---\n\n"
                b"See [Intro](#intro) and [Guide](../docs/guide.md#setup).\n\n"
                b"# Decisions\n\n## Intro\n\nDetails with [Guide](../docs/guide.md).\n"
            ),
            guide: b"# Guide\n\n## Setup\n\nSteps.\n",
        }
    )
    tx, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("notes/decisions.md"),
                destination=VfsDestination.parse("copy.md"),
            ),
        ),
    )
    committed, live = commit(base, tx)

    assert live.files[src] == base.files[src]
    copied = live.files[dst].decode("utf-8")
    assert copied.startswith("---\ntitle: Decisions\n---\n")
    assert "[Intro](#intro)" in copied
    assert "[Guide](docs/guide.md#setup)" in copied
    assert "[Guide](docs/guide.md)" in copied

    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse) == base

    # External edit to the copied file rejects undo.
    drifted = Snapshot(dict(live.files) | {dst: live.files[dst] + b"\nExtra.\n"})
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, drifted)


@pytest.mark.parametrize(
    "raw",
    [
        b"\xef\xbb\xbf# Doc\r\n\r\nSee [A](../a.md).\r\n",
        b"\xef\xbb\xbf# Doc\r\n\nSee [A](../a.md).",
    ],
    ids=["crlf", "mixed"],
)
def test_unchanged_document_copy_keeps_bytes(tmp_path: Path, raw: bytes) -> None:
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes/doc.md").write_bytes(raw)
    (tmp_path / "a.md").write_bytes(b"# A\n")
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        Insert(
            content=VfsPath.parse("notes/doc.md"),
            destination=VfsDestination.parse("sub/doc.md"),
        ),
    )
    assert not review.warnings
    path = VfsPath.parse("sub/doc.md")
    assert backend.query(review.edit_id, path=path, query=VfsQuery()).items == (
        raw.decode(),
    )
    target = tmp_path / "sub/doc.md"
    backend.apply(review.edit_id)
    assert target.read_bytes() == raw
    backend.undo(review.edit_id)
    assert not target.exists()
    assert (tmp_path / "notes/doc.md").read_bytes() == raw
    backend.apply(review.edit_id)
    assert target.read_bytes() == raw


def test_link_repair_in_a_mixed_copy_requires_approval(tmp_path: Path) -> None:
    (tmp_path / "notes").mkdir()
    source = tmp_path / "notes/doc.md"
    source.write_bytes(b"# Doc\n\nSee [A](../a.md).\n")
    (tmp_path / "a.md").write_bytes(b"# A\n")
    target = tmp_path / "deep/sub/doc.md"
    copy = Insert(
        content=VfsPath.parse("notes/doc.md"),
        destination=VfsDestination.parse("deep/sub/doc.md"),
    )
    backend = Backend.for_workspace(tmp_path)
    pending = prepare(backend, copy)
    raw = b"# Doc\r\n\nSee [A](../a.md).\n"
    source.write_bytes(raw)
    with raises_transaction(TransactionCode.FILE_CHANGED, match="deep/sub/doc.md"):
        backend.apply(pending.edit_id)
    assert not target.exists()

    review = prepare(backend, copy)
    assert review.warnings == (
        "The source for deep/sub/doc.md has mixed line endings. Applying this edit writes the copy with LF.",
    )
    reopened = Backend.for_workspace(tmp_path)
    assert reopened.query(review.edit_id, query=VfsQuery()).warnings == review.warnings
    reopened.apply(review.edit_id)
    expected = b"# Doc\n\nSee [A](../../a.md).\n"
    assert target.read_bytes() == expected
    reopened.undo(review.edit_id)
    assert not target.exists()
    assert source.read_bytes() == raw
    reopened.apply(review.edit_id)
    assert target.read_bytes() == expected


def test_copy_document_into_existing_dir_and_existing_document() -> None:
    """Copying a document nests under an existing dir or merges into an existing doc without deleting donor."""
    base = Snapshot(
        {
            PurePosixPath(
                "notes/a.md"
            ): b"---\ntitle: A\n---\n\n# Alpha\n\nSee [B](b.md).\n",
            PurePosixPath("notes/b.md"): b"# Beta\n",
            PurePosixPath("docs/handbook.md"): b"# Handbook\n\nIntro.\n",
        },
        directories=frozenset({PurePosixPath("archive")}),
    )

    # Into existing directory -> nests as archive/a.md.
    tx_dir, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("notes/a.md"),
                destination=VfsDestination.parse("archive"),
            ),
        ),
    )
    committed_dir, live_dir = commit(base, tx_dir)
    assert PurePosixPath("archive/a.md") in live_dir.files
    assert "[B](../notes/b.md)" in live_dir.files[PurePosixPath("archive/a.md")].decode(
        "utf-8"
    )
    assert publish(live_dir, prepare_undo(committed_dir, live_dir).inverse) == base

    tx_merge, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("notes/a.md"),
                destination=VfsDestination(
                    VfsPath.parse("docs/handbook.md/# Handbook")
                ),
            ),
        ),
    )
    committed_merge, live_merge = commit(base, tx_merge)
    assert PurePosixPath("notes/a.md") in live_merge.files
    handbook = live_merge.files[PurePosixPath("docs/handbook.md")].decode("utf-8")
    assert handbook.startswith("---\ntitle: A\n---\n# Handbook")
    assert "## Alpha" in handbook
    assert "[B](../notes/b.md)" in handbook
    assert (
        publish(live_merge, prepare_undo(committed_merge, live_merge).inverse) == base
    )


@pytest.mark.parametrize("move", [False, True], ids=["copy", "move"])
def test_projected_binary_read_names_the_destination(
    tmp_path: Path, *, move: bool
) -> None:
    (tmp_path / "source.bin").write_bytes(b"abc\xff")
    backend = Backend.for_workspace(tmp_path)
    target = VfsPath.parse("target.bin")
    source = VfsPath.parse("source.bin")
    destination = VfsDestination(target)
    step = (
        Move(source=source, destination=destination)
        if move
        else Insert(content=source, destination=destination)
    )
    review = prepare(backend, step)
    with raises_storage(StorageErrorCode.DECODE_ERROR, match=r"target\.bin.*byte 3"):
        backend.query(review.edit_id, path=target, query=VfsQuery(select=".n_chars"))


def test_copy_opaque_file_preserves_bytes_and_undoes() -> None:
    """Copying an opaque binary file duplicates exact bytes into a vacant path or existing dir."""
    raw = b"\x89PNG\r\n\x1a\n\x00\x01\x02"
    base = Snapshot(
        {PurePosixPath("img/logo.png"): raw},
        directories=frozenset({PurePosixPath("out")}),
    )

    tx, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("img/logo.png"),
                destination=VfsDestination.parse("out"),
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert live.files[PurePosixPath("out/logo.png")] == raw
    assert live.files[PurePosixPath("img/logo.png")] == raw
    assert publish(live, prepare_undo(committed, live).inverse) == base


def test_copy_ignored_directory_requires_matching_glob() -> None:
    base = Snapshot(
        {
            PurePosixPath(".gitignore"): b"ignored/\n",
            PurePosixPath("ignored/note.md"): b"# Note\n",
        }
    )
    copy = Insert(
        content=VfsPath.parse("ignored"),
        destination=VfsDestination.parse("backup"),
    )
    with raises_conflict(
        Reason.CONSTRAINT, match=r"ignored.*\.gitignore.*include_ignored_glob"
    ):
        plan(base, (copy,))

    tx, _ = plan(base, (copy,), include_ignored_glob="ignored/**")
    _, live = commit(base, tx)
    assert live.files[PurePosixPath("backup/note.md")] == b"# Note\n"


def test_copy_directory_rebases_external_links_preserves_internal_and_undoes() -> None:
    """Copying a directory clones discovered entries, preserves intra-copy links, rebases external links, and undoes."""
    base = Snapshot(
        {
            PurePosixPath(".gitignore"): b"*.tmp\n",
            PurePosixPath(
                "docs/tutorials/index.md"
            ): b"# Tutorials\n\n[First](first.md) and [Ref](../ref.md).\n",
            PurePosixPath("docs/tutorials/first.md"): b"# First\n\nSteps.\n",
            PurePosixPath("docs/tutorials/asset.bin"): b"\x00\xff",
            PurePosixPath("docs/tutorials/ignored.tmp"): b"skip me",
            PurePosixPath("docs/ref.md"): b"# Ref\n",
        }
    )

    tx, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("docs/tutorials"),
                destination=VfsDestination.parse("guides/tutorials"),
            ),
        ),
    )
    committed, live = commit(base, tx)

    # Original directory untouched; ignored file skipped; links inside copy preserved & external rebased.
    assert PurePosixPath("docs/tutorials/index.md") in live.files
    assert PurePosixPath("guides/tutorials/ignored.tmp") not in live.files
    assert live.files[PurePosixPath("guides/tutorials/asset.bin")] == b"\x00\xff"
    copied_index = live.files[PurePosixPath("guides/tutorials/index.md")].decode(
        "utf-8"
    )
    assert "[First](first.md)" in copied_index
    assert "[Ref](../../docs/ref.md)" in copied_index

    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse) == base

    # Adding an external file inside the copied directory rejects undo.
    drifted = Snapshot(
        dict(live.files) | {PurePosixPath("guides/tutorials/extra.md"): b"# Extra\n"}
    )
    with raises_conflict(Reason.MODIFIED):
        prepare_undo(committed, drifted)


def test_directory_copy_retains_evidence_instead_of_charging_output_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = b"x" * 2048
    guide = b"# Guide\n\n[Ref](../ref.md)\n"
    files = {
        PurePosixPath("source/0.bin"): raw,
        PurePosixPath("source/guide.md"): guide,
        PurePosixPath("ref.md"): b"# Ref\n",
    }
    copy = Insert(
        content=VfsPath.parse("source"),
        destination=VfsDestination.parse("nested/target"),
    )

    monkeypatch.setattr(common, "MAX_UNDO_PAYLOAD_BYTES", 1024)
    original = Snapshot(files)
    pending, _ = plan(original, (copy,))
    committed, live = commit(original, pending)
    assert live.files[PurePosixPath("nested/target/0.bin")] == raw
    assert live.files[PurePosixPath("nested/target/guide.md")] == (
        b"# Guide\n\n[Ref](../../ref.md)\n"
    )
    assert publish(live, prepare_undo(committed, live).inverse).files == files


def test_literal_insert_is_charged_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common, "MAX_UNDO_PAYLOAD_BYTES", 6)
    dst = VfsDestination.parse("page.md")
    plan(Snapshot({}), (Insert(content="123456", destination=dst),))
    with raises_storage(StorageErrorCode.FILE_TOO_LARGE):
        plan(Snapshot({}), (Insert(content="1234567", destination=dst),))


def test_copy_directory_into_existing_document_merges_without_removing_source() -> None:
    """Copying a directory into an existing Markdown document clones direct .md files without deleting them."""
    base = Snapshot(
        {
            PurePosixPath("notes/a.md"): b"# A\n\nBody A.\n",
            PurePosixPath("notes/b.md"): b"See [A](a.md#a).\n\n# B\n\nBody B.\n",
            PurePosixPath("handbook.md"): b"# Handbook\n\n",
        }
    )
    tx, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("notes"),
                destination=VfsDestination.parse("handbook.md/# Handbook"),
            ),
        ),
    )
    committed, live = commit(base, tx)
    for path in (PurePosixPath("notes/a.md"), PurePosixPath("notes/b.md")):
        assert live.files[path] == base.files[path]
    text = live.files[PurePosixPath("handbook.md")].decode("utf-8")
    assert "## A\n\nBody A.\n\nSee [A](notes/a.md#a).\n\n## B" in text
    committed.verify_applied(live)
    assert publish(live, prepare_undo(committed, live).inverse) == base


def _frontmatter_transfer(
    source: VfsPath, destination: VfsPath, *, move: bool
) -> Insert | Move:
    target = VfsDestination(destination)
    return (
        Move(source=source, destination=target)
        if move
        else Insert(content=source, destination=target)
    )


@pytest.mark.parametrize(
    ("move", "expected_source"),
    [(False, b"---\ntitle: Alpha\n---\n\n# A\n"), (True, b"\n# A\n")],
    ids=["copy", "move"],
)
@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"# B\n", b"---\ntitle: Alpha\n---\n# B\n"),
        (b"---\ntitle: C\n---\n\n# C\n", b"---\ntitle: Alpha\n---\n\n# C\n"),
    ],
    ids=["vacant", "occupied"],
)
def test_frontmatter_transfer_and_undo(
    move: bool, expected_source: bytes, before: bytes, after: bytes
) -> None:
    donor, receiver = PurePosixPath("a.md"), PurePosixPath("b.md")
    base = Snapshot({donor: b"---\ntitle: Alpha\n---\n\n# A\n", receiver: before})
    operation = _frontmatter_transfer(
        VfsPath.parse("a.md/@frontmatter.yaml"),
        VfsPath.parse("b.md/@frontmatter.yaml"),
        move=move,
    )
    tx, _ = plan(base, (operation,))
    committed, live = commit(base, tx)
    assert live.files == {donor: expected_source, receiver: after}
    assert publish(live, prepare_undo(committed, live).inverse) == base


@pytest.mark.parametrize("move", [False, True], ids=["copy", "move"])
def test_frontmatter_self_transfer_requires_an_existing_block(move: bool) -> None:
    path = VfsPath.parse("a.md/@frontmatter.yaml")
    step = Step(operation=_frontmatter_transfer(path, path, move=move))
    base = Snapshot({PurePosixPath("a.md"): b"---\ntitle: Alpha\n---\n"})
    assert engine.plan(base, (step,)) == engine.NoopResult(warnings=(f"{path} (noop)",))
    with raises_conflict(Reason.MISSING):
        engine.plan(Snapshot({PurePosixPath("a.md"): b"# A\n"}), (step,))


@pytest.mark.parametrize("move", [False, True], ids=["copy", "move"])
def test_frontmatter_transfer_rejects_format_mismatch(move: bool) -> None:
    base = Snapshot(
        {
            PurePosixPath("a.md"): b"---\ntitle: Alpha\n---\n\n# A\n",
            PurePosixPath("b.md"): b"# B\n",
        }
    )
    operation = _frontmatter_transfer(
        VfsPath.parse("a.md/@frontmatter.yaml"),
        VfsPath.parse("b.md/@frontmatter.toml"),
        move=move,
    )
    with raises_conflict(Reason.CONSTRAINT):
        plan(base, (operation,))


def test_copy_detects_absolute_workspace_root_after_resolution(tmp_path: Path) -> None:
    backend = build_backend(tmp_path, build_store(tmp_path))
    copy = Insert(
        content=VfsPath.parse_read(tmp_path.as_posix()),
        destination=VfsDestination.parse("backup"),
    )
    with raises_conflict(Reason.CONSTRAINT):
        prepare(backend, copy)


@pytest.mark.parametrize(
    ("source", "dest", "before", "expected_reason"),
    [
        ("docs", "docs/sub", None, Reason.CONSTRAINT),
        ("docs/a.md", "copy.md", VfsPathPart("## X"), Reason.CONSTRAINT),
        ("missing.md", "copy.md", None, Reason.MISSING),
    ],
    ids=["dir-into-self", "physical-with-before", "missing-source"],
)
def test_copy_invalid_endpoints_rejected(
    source: str, dest: str, before: VfsPathPart | None, expected_reason: Reason
) -> None:
    """Invalid uniform copy endpoints raise clear typed ConflictErrors."""
    base = Snapshot({PurePosixPath("docs/a.md"): b"# A\n"})
    with raises_conflict(expected_reason):
        plan(
            base,
            (
                Insert(
                    content=VfsPath.parse(source),
                    destination=VfsDestination(VfsPath.parse(dest), before),
                ),
            ),
        )


def test_copy_directory_sqlite_backend_round_trip(tmp_path: Path) -> None:
    """Real-disk SQLite Backend round-trips directory copy prepare -> apply -> verified -> undo."""
    ws = tmp_path / "ws"
    (ws / "docs" / "notes").mkdir(parents=True)
    (ws / "docs" / "ref.md").write_text("# Ref\n", encoding="utf-8")
    source = ws / "docs" / "notes" / "a.md"
    original = "# A\n\nSee [Ref](../ref.md).\n"
    source.write_text(original, encoding="utf-8")
    backend = Backend.for_workspace(ws)
    preview = prepare(
        backend,
        Insert(
            content=VfsPath.parse("docs/notes"),
            destination=VfsDestination.parse("copied/notes"),
        ),
    )
    applied = backend.apply(preview.edit_id)
    assert applied.status is ApplyStatus.APPLIED
    assert (ws / "copied" / "notes" / "a.md").read_text(encoding="utf-8") == (
        "# A\n\nSee [Ref](../../docs/ref.md).\n"
    )
    verified = backend.apply(preview.edit_id)
    assert verified.status is ApplyStatus.VERIFIED
    undone = backend.undo(preview.edit_id)
    assert undone.status is ApplyStatus.UNDONE
    assert not (ws / "copied").exists()
    assert source.read_text(encoding="utf-8") == original


def test_retry_detects_a_missing_empty_directory_in_an_intact_copy(
    tmp_path: Path,
) -> None:
    source = tmp_path / "guide"
    (source / "attachments").mkdir(parents=True)
    (source / "index.md").write_bytes(b"# Guide\n")
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        Insert(
            content=VfsPath.parse("guide"),
            destination=VfsDestination.parse("copy"),
        ),
    )
    backend.apply(review.edit_id)
    missing = tmp_path / "copy" / "attachments"
    missing.rmdir()
    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.MODIFIED):
        backend.apply(review.edit_id)
    assert not missing.exists()
    assert (tmp_path / "copy" / "index.md").read_bytes() == b"# Guide\n"


def test_grouped_and_mixed_copies_isolate_per_copy_link_mappings() -> None:
    """F01: Multiple physical copies and mixed physical+merge copies never cross-corrupt links."""
    base = Snapshot(
        {
            PurePosixPath(
                "docs/dir/index.md"
            ): b"# Index\n\nSee [Other](other.md) and [Ref](../ref.md).\n",
            PurePosixPath("docs/dir/other.md"): b"# Other\n",
            PurePosixPath("docs/ref.md"): b"# Ref\n",
            PurePosixPath(
                "docs/a.md"
            ): b"# A\n\n## Sub\n\nSee [Self](a.md#a) and [Sub](#sub).\n",
            PurePosixPath("docs/handbook.md"): b"# Handbook\n",
        }
    )
    # 1. Grouped directory copy to two destinations in one batch.
    tx, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("docs/dir"),
                destination=VfsDestination.parse("copy1"),
            ),
            Insert(
                content=VfsPath.parse("docs/dir"),
                destination=VfsDestination.parse("copy2"),
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert live.files[PurePosixPath("copy1/index.md")] == (
        b"# Index\n\nSee [Other](other.md) and [Ref](../docs/ref.md).\n"
    )
    assert live.files[PurePosixPath("copy2/index.md")] == (
        b"# Index\n\nSee [Other](other.md) and [Ref](../docs/ref.md).\n"
    )
    assert publish(live, prepare_undo(committed, live).inverse) == base

    # 2. Mixed physical copy + merge-copy of the same source in one batch.
    tx2, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("docs/a.md"),
                destination=VfsDestination.parse("copy/a.md"),
            ),
            Insert(
                content=VfsPath.parse("docs/a.md"),
                destination=VfsDestination(
                    VfsPath.parse("docs/handbook.md/# Handbook")
                ),
            ),
        ),
    )
    committed2, live2 = commit(base, tx2)
    assert live2.files[PurePosixPath("copy/a.md")] == (
        b"# A\n\n## Sub\n\nSee [Self](a.md#a) and [Sub](#sub).\n"
    )
    handbook = live2.files[PurePosixPath("docs/handbook.md")].decode("utf-8")
    assert "copy/a.md" not in handbook
    assert "[Self](a.md#a)" in handbook
    assert publish(live2, prepare_undo(committed2, live2).inverse) == base


def test_copy_opaque_binary_to_markdown_path_rejected() -> None:
    """F02: Copying a non-Markdown file to a vacant .md destination is rejected before commit."""
    base = Snapshot({PurePosixPath("a.bin"): b"\x00\x01\xff"})
    with raises_conflict(Reason.CONSTRAINT):
        plan(
            base,
            (
                Insert(
                    content=VfsPath.parse("a.bin"),
                    destination=VfsDestination.parse("out.md"),
                ),
            ),
        )


@pytest.mark.parametrize(
    "edited",
    [
        pytest.param(b"# Doc\r\n\r\nBody.\r\n", id="bom-removed"),
        pytest.param(b"\xef\xbb\xbf# Doc\n\nBody.\n", id="line-endings-changed"),
    ],
)
def test_copy_retry_and_undo_refuse_format_drift(
    tmp_path: Path,
    edited: bytes,
) -> None:
    ws = tmp_path / "ws"
    (ws / "docs").mkdir(parents=True)
    src = ws / "docs" / "crlf.md"
    src.write_bytes(b"\xef\xbb\xbf# Doc\r\n\r\nBody.\r\n")
    backend = Backend.for_workspace(ws)
    preview = prepare(
        backend,
        Insert(
            content=VfsPath.parse("docs/crlf.md"),
            destination=VfsDestination.parse("copy.md"),
        ),
    )
    assert backend.apply(preview.edit_id).status is ApplyStatus.APPLIED
    copied = ws / "copy.md"
    assert copied.read_bytes() == b"\xef\xbb\xbf# Doc\r\n\r\nBody.\r\n"

    copied.write_bytes(edited)
    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.MODIFIED):
        backend.apply(preview.edit_id)
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED, reason=Reason.MODIFIED):
        backend.undo(preview.edit_id)
    assert copied.read_bytes() == edited

    # Deleting the copied file also fails committed retry (never falsely reports VERIFIED).
    copied.unlink()
    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.MODIFIED):
        backend.apply(preview.edit_id)


@pytest.mark.parametrize(
    ("prior_section", "selector", "filename"),
    [
        (b"", "## Setup", "setup.md"),
        (b"## Setup\n\nEarlier.\n\n", "## Setup[2]", "setup-1.md"),
    ],
)
def test_copy_section_into_existing_directory_derives_slug_and_undoes(
    prior_section: bytes, selector: str, filename: str
) -> None:
    """G4: Copying a section into an existing directory extracts to <dir>/<slug>.md like move."""
    base = Snapshot(
        {
            PurePosixPath("docs/guide.md"): b"# Guide\n\n"
            + prior_section
            + b"## Setup\n\nSee [Ref](ref.md).\n",
            PurePosixPath("docs/ref.md"): b"# Ref\n",
            PurePosixPath("out/existing.md"): b"# Existing\n",
        }
    )
    tx, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse(f"docs/guide.md/# Guide/{selector}"),
                destination=VfsDestination.parse("out"),
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert (
        live.files[PurePosixPath("out", filename)]
        == b"## Setup\n\nSee [Ref](../docs/ref.md).\n"
    )
    assert (
        live.files[PurePosixPath("docs/guide.md")]
        == base.files[PurePosixPath("docs/guide.md")]
    )
    assert publish(live, prepare_undo(committed, live).inverse) == base
