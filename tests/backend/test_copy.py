"""Backend lifecycle tests for uniform copy across sections, documents, files, directories, and frontmatter."""

from pathlib import Path

import pytest

from mdrefit.backend import ApplyStatus, Backend
from mdrefit.domain.intents import Insert, Move
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.engine import plan
from mdrefit.errors import Reason, TransactionCode
from mdrefit.storage.filesystem import FileSystem, Snapshot
from tests.assertions import raises_conflict, raises_transaction

from .support import commit, publish


def test_copy_document_to_vacant_rebases_outbound_preserves_intra_and_undoes() -> None:
    """Copying a Markdown document clones full content, rebases external links, keeps #frag local, and undoes."""
    src = Path("notes/decisions.md")
    dst = Path("copy.md")
    guide = Path("docs/guide.md")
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
                destination=VfsDestination(VfsPath.parse("copy.md")),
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
    assert publish(live, committed.prepare_undo(live).inverse) == base

    # External edit to the copied file rejects undo.
    drifted = Snapshot(dict(live.files) | {dst: live.files[dst] + b"\nExtra.\n"})
    with raises_conflict(Reason.MODIFIED):
        committed.prepare_undo(drifted)


def test_copy_document_to_vacant_inherits_crlf_and_undoes_cleanly() -> None:
    """Copied Markdown documents inherit donor CRLF/BOM on disk and still verify cleanly on undo."""
    src = Path("notes/doc.md")
    dst = Path("sub/doc.md")
    base = Snapshot(
        {
            src: b"\xef\xbb\xbf# Doc\r\n\r\nSee [A](../a.md).\r\n",
            Path("a.md"): b"# A\n",
        }
    )
    tx, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("notes/doc.md"),
                destination=VfsDestination(VfsPath.parse("sub/doc.md")),
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert live.files[dst] == b"\xef\xbb\xbf# Doc\r\n\r\nSee [A](../a.md).\r\n"
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_copy_document_into_existing_dir_and_existing_document() -> None:
    """Copying a document nests under an existing dir or merges into an existing doc without deleting donor."""
    base = Snapshot(
        {
            Path("notes/a.md"): b"---\ntitle: A\n---\n\n# Alpha\n\nSee [B](b.md).\n",
            Path("notes/b.md"): b"# Beta\n",
            Path("docs/handbook.md"): b"# Handbook\n\nIntro.\n",
        },
        directories=frozenset({Path("archive")}),
    )

    # Into existing directory -> nests as archive/a.md.
    tx_dir, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("notes/a.md"),
                destination=VfsDestination(VfsPath.parse("archive")),
            ),
        ),
    )
    committed_dir, live_dir = commit(base, tx_dir)
    assert Path("archive/a.md") in live_dir.files
    assert "[B](../notes/b.md)" in live_dir.files[Path("archive/a.md")].decode("utf-8")
    assert publish(live_dir, committed_dir.prepare_undo(live_dir).inverse) == base

    # Into existing document -> rejects donor frontmatter unless drop_donor_frontmatter=True.
    with raises_conflict(Reason.CONSTRAINT):
        plan(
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

    tx_merge, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("notes/a.md"),
                destination=VfsDestination(
                    VfsPath.parse("docs/handbook.md/# Handbook")
                ),
                drop_donor_frontmatter=True,
            ),
        ),
    )
    committed_merge, live_merge = commit(base, tx_merge)
    assert Path("notes/a.md") in live_merge.files
    handbook = live_merge.files[Path("docs/handbook.md")].decode("utf-8")
    assert "## Alpha" in handbook
    assert "[B](../notes/b.md)" in handbook
    assert publish(live_merge, committed_merge.prepare_undo(live_merge).inverse) == base


def test_copy_opaque_file_preserves_bytes_and_undoes() -> None:
    """Copying an opaque binary file duplicates exact bytes into a vacant path or existing dir."""
    raw = b"\x89PNG\r\n\x1a\n\x00\x01\x02"
    base = Snapshot({Path("img/logo.png"): raw}, directories=frozenset({Path("out")}))

    tx, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("img/logo.png"),
                destination=VfsDestination(VfsPath.parse("out")),
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert live.files[Path("out/logo.png")] == raw
    assert live.files[Path("img/logo.png")] == raw
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_copy_directory_rebases_external_links_preserves_internal_and_undoes() -> None:
    """Copying a directory clones discovered entries, preserves intra-copy links, rebases external links, and undoes."""
    base = Snapshot(
        {
            Path(".gitignore"): b"*.tmp\n",
            Path(
                "docs/tutorials/index.md"
            ): b"# Tutorials\n\n[First](first.md) and [Ref](../ref.md).\n",
            Path("docs/tutorials/first.md"): b"# First\n\nSteps.\n",
            Path("docs/tutorials/asset.bin"): b"\x00\xff",
            Path("docs/tutorials/ignored.tmp"): b"skip me",
            Path("docs/ref.md"): b"# Ref\n",
        }
    )

    tx, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("docs/tutorials"),
                destination=VfsDestination(VfsPath.parse("guides/tutorials")),
            ),
        ),
    )
    committed, live = commit(base, tx)

    # Original directory untouched; ignored file skipped; links inside copy preserved & external rebased.
    assert Path("docs/tutorials/index.md") in live.files
    assert Path("guides/tutorials/ignored.tmp") not in live.files
    assert live.files[Path("guides/tutorials/asset.bin")] == b"\x00\xff"
    copied_index = live.files[Path("guides/tutorials/index.md")].decode("utf-8")
    assert "[First](first.md)" in copied_index
    assert "[Ref](../../docs/ref.md)" in copied_index

    committed.verify_applied(live)
    assert publish(live, committed.prepare_undo(live).inverse) == base

    # Adding an external file inside the copied directory rejects undo.
    drifted = Snapshot(
        dict(live.files) | {Path("guides/tutorials/extra.md"): b"# Extra\n"}
    )
    with raises_conflict(Reason.MODIFIED):
        committed.prepare_undo(drifted)


def test_copy_directory_into_existing_document_merges_without_removing_source() -> None:
    """Copying a directory into an existing Markdown document clones direct .md files without deleting them."""
    base = Snapshot(
        {
            Path("notes/a.md"): b"# A\n\nBody A.\n",
            Path("notes/b.md"): b"# B\n\nBody B.\n",
            Path("handbook.md"): b"# Handbook\n\n",
        }
    )
    tx, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("notes"),
                destination=VfsDestination(VfsPath.parse("handbook.md/# Handbook")),
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert Path("notes/a.md") in live.files
    assert Path("notes/b.md") in live.files
    text = live.files[Path("handbook.md")].decode("utf-8")
    assert "## A" in text
    assert "## B" in text
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_copy_frontmatter_between_documents_and_undo() -> None:
    """Copying frontmatter clones matching-format metadata to a vacant frontmatter node and rejects mismatches."""
    base = Snapshot(
        {
            Path("a.md"): b"---\ntitle: Alpha\n---\n\n# A\n",
            Path("b.md"): b"# B\n",
            Path("c.md"): b"---\ntitle: C\n---\n\n# C\n",
        }
    )
    tx, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("a.md/@frontmatter.yaml"),
                destination=VfsDestination(VfsPath.parse("b.md/@frontmatter.yaml")),
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert live.files[Path("b.md")] == b"---\ntitle: Alpha\n---\n# B\n"
    assert publish(live, committed.prepare_undo(live).inverse) == base

    # Occupied frontmatter destination rejected.
    with raises_conflict(Reason.OCCUPIED):
        plan(
            base,
            (
                Insert(
                    content=VfsPath.parse("a.md/@frontmatter.yaml"),
                    destination=VfsDestination(VfsPath.parse("c.md/@frontmatter.yaml")),
                ),
            ),
        )

    # Format mismatch rejected.
    with raises_conflict(Reason.CONSTRAINT):
        plan(
            base,
            (
                Insert(
                    content=VfsPath.parse("a.md/@frontmatter.yaml"),
                    destination=VfsDestination(VfsPath.parse("b.md/@frontmatter.toml")),
                ),
            ),
        )


@pytest.mark.parametrize(
    ("source", "dest", "before", "expected_reason"),
    [
        ("", "backup", None, Reason.CONSTRAINT),
        ("docs", "docs/sub", None, Reason.CONSTRAINT),
        ("docs/a.md", "copy.md", VfsPathPart("## X"), Reason.CONSTRAINT),
        ("missing.md", "copy.md", None, Reason.MISSING),
    ],
    ids=["workspace-root", "dir-into-self", "physical-with-before", "missing-source"],
)
def test_copy_invalid_endpoints_rejected(
    source: str, dest: str, before: VfsPathPart | None, expected_reason: Reason
) -> None:
    """Invalid uniform copy endpoints raise clear typed ConflictErrors."""
    base = Snapshot({Path("docs/a.md"): b"# A\n"})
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
    (ws / "docs" / "notes" / "a.md").write_text(
        "# A\n\nSee [Ref](../ref.md).\n", encoding="utf-8"
    )
    backend = Backend.for_workspace(ws)
    preview = backend.prepare(
        Insert(
            content=VfsPath.parse("docs/notes"),
            destination=VfsDestination(VfsPath.parse("copied/notes")),
        )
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
    assert FileSystem(ws).resolve(VfsPath.parse("docs/notes/a.md")) is not None


def test_grouped_and_mixed_copies_isolate_per_copy_link_mappings() -> None:
    """F01: Multiple physical copies and mixed physical+merge copies never cross-corrupt links."""
    base = Snapshot(
        {
            Path(
                "docs/dir/index.md"
            ): b"# Index\n\nSee [Other](other.md) and [Ref](../ref.md).\n",
            Path("docs/dir/other.md"): b"# Other\n",
            Path("docs/ref.md"): b"# Ref\n",
            Path(
                "docs/a.md"
            ): b"# A\n\n## Sub\n\nSee [Self](a.md#a) and [Sub](#sub).\n",
            Path("docs/handbook.md"): b"# Handbook\n",
        }
    )
    # 1. Grouped directory copy to two destinations in one batch.
    tx, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("docs/dir"),
                destination=VfsDestination(VfsPath.parse("copy1")),
            ),
            Insert(
                content=VfsPath.parse("docs/dir"),
                destination=VfsDestination(VfsPath.parse("copy2")),
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert live.files[Path("copy1/index.md")] == (
        b"# Index\n\nSee [Other](other.md) and [Ref](../docs/ref.md).\n"
    )
    assert live.files[Path("copy2/index.md")] == (
        b"# Index\n\nSee [Other](other.md) and [Ref](../docs/ref.md).\n"
    )
    assert publish(live, committed.prepare_undo(live).inverse) == base

    # 2. Mixed physical copy + merge-copy of the same source in one batch.
    tx2, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("docs/a.md"),
                destination=VfsDestination(VfsPath.parse("copy/a.md")),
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
    assert live2.files[Path("copy/a.md")] == (
        b"# A\n\n## Sub\n\nSee [Self](a.md#a) and [Sub](#sub).\n"
    )
    handbook = live2.files[Path("docs/handbook.md")].decode("utf-8")
    assert "copy/a.md" not in handbook
    assert "[Self](a.md#a)" in handbook
    assert publish(live2, committed2.prepare_undo(live2).inverse) == base


def test_copy_opaque_binary_to_markdown_path_rejected() -> None:
    """F02: Copying a non-Markdown file to a vacant .md destination is rejected before commit."""
    base = Snapshot({Path("a.bin"): b"\x00\x01\xff"})
    with raises_conflict(Reason.CONSTRAINT):
        plan(
            base,
            (
                Insert(
                    content=VfsPath.parse("a.bin"),
                    destination=VfsDestination(VfsPath.parse("out.md")),
                ),
            ),
        )


def test_copy_undo_rejects_bom_or_crlf_only_drift_and_retry_rejects_missing_or_edited(
    tmp_path: Path,
) -> None:
    """F03/F04: BOM/CRLF-only external edits fail undo; deleted/edited copies fail committed retry."""
    ws = tmp_path / "ws"
    (ws / "docs").mkdir(parents=True)
    src = ws / "docs" / "crlf.md"
    src.write_bytes(b"\xef\xbb\xbf# Doc\r\n\r\nBody.\r\n")
    backend = Backend.for_workspace(ws)
    preview = backend.prepare(
        Insert(
            content=VfsPath.parse("docs/crlf.md"),
            destination=VfsDestination(VfsPath.parse("copy.md")),
        )
    )
    assert backend.apply(preview.edit_id).status is ApplyStatus.APPLIED
    copied = ws / "copy.md"
    assert copied.read_bytes() == b"\xef\xbb\xbf# Doc\r\n\r\nBody.\r\n"

    # Strip BOM and convert CRLF -> LF externally: both retry and undo must reject with MODIFIED.
    copied.write_bytes(b"# Doc\n\nBody.\n")
    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.MODIFIED):
        backend.apply(preview.edit_id)
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED, reason=Reason.MODIFIED):
        backend.undo(preview.edit_id)
    assert copied.read_bytes() == b"# Doc\n\nBody.\n"

    # Deleting the copied file also fails committed retry (never falsely reports VERIFIED).
    copied.unlink()
    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.MODIFIED):
        backend.apply(preview.edit_id)


def test_copy_section_into_existing_directory_derives_slug_and_undoes() -> None:
    """G4: Copying a section into an existing directory extracts to <dir>/<slug>.md like move."""
    base = Snapshot(
        {
            Path("docs/guide.md"): (b"# Guide\n\n## Setup\n\nSee [Ref](ref.md).\n"),
            Path("docs/ref.md"): b"# Ref\n",
            Path("out/existing.md"): b"# Existing\n",
        }
    )
    tx, _ = plan(
        base,
        (
            Insert(
                content=VfsPath.parse("docs/guide.md/# Guide/## Setup"),
                destination=VfsDestination(VfsPath.parse("out")),
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert (
        live.files[Path("out/setup.md")] == b"# Setup\n\nSee [Ref](../docs/ref.md).\n"
    )
    assert live.files[Path("docs/guide.md")] == base.files[Path("docs/guide.md")]
    assert publish(live, committed.prepare_undo(live).inverse) == base


def test_move_frontmatter_between_documents_and_undo() -> None:
    """Moving frontmatter relocates matching-format metadata to a vacant frontmatter node and undoes."""
    base = Snapshot(
        {
            Path("a.md"): b"---\ntitle: Alpha\n---\n\n# A\n",
            Path("b.md"): b"# B\n",
            Path("c.md"): b"---\ntitle: C\n---\n\n# C\n",
        }
    )
    tx, _ = plan(
        base,
        (
            Move(
                source=VfsPath.parse("a.md/@frontmatter.yaml"),
                destination=VfsDestination(VfsPath.parse("b.md/@frontmatter.yaml")),
            ),
        ),
    )
    committed, live = commit(base, tx)
    assert live.files[Path("a.md")] == b"\n# A\n"
    assert live.files[Path("b.md")] == b"---\ntitle: Alpha\n---\n# B\n"
    assert publish(live, committed.prepare_undo(live).inverse) == base

    with raises_conflict(Reason.OCCUPIED):
        plan(
            base,
            (
                Move(
                    source=VfsPath.parse("a.md/@frontmatter.yaml"),
                    destination=VfsDestination(VfsPath.parse("c.md/@frontmatter.yaml")),
                ),
            ),
        )
    with raises_conflict(Reason.CONSTRAINT):
        plan(
            base,
            (
                Move(
                    source=VfsPath.parse("a.md/@frontmatter.yaml"),
                    destination=VfsDestination(VfsPath.parse("b.md/@frontmatter.toml")),
                ),
            ),
        )
