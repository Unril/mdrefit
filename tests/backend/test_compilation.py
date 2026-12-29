"""Compile physical preimages directly from a storage-neutral batch."""

from pathlib import Path, PurePosixPath

import pytest

from mdrefit._compat import freeze
from mdrefit.domain.changes import Relocation
from mdrefit.domain.paths import VfsPath
from mdrefit.errors import Reason, TransactionCode
from mdrefit.storage.batch import BatchSpec, FsEntry
from mdrefit.storage.compilation import compile_batch
from mdrefit.storage.filesystem import FileSystem
from mdrefit.storage.workspace import FileRevision
from tests.assertions import raises_transaction


@pytest.mark.parametrize("read_donor", [False, True])
def test_compile_reads_changed_origins_and_guards_creations(
    tmp_path: Path, read_donor: bool
) -> None:
    (tmp_path / "old").mkdir()
    (tmp_path / "old/guide.md").write_bytes(b"before\r\n")
    (tmp_path / "old/opaque.bin").write_bytes(b"\xff")
    (tmp_path / "remove.bin").write_bytes(b"\x00")
    (tmp_path / "donor.md").write_bytes(b"donor\r\n")
    fs = FileSystem(tmp_path)
    if read_donor:
        fs.workspace.read_bytes(VfsPath.parse("donor.md"))
    fs.workspace.resolve(VfsPath.parse("remove.bin"))
    guide, created = map(VfsPath.parse, ("new/guide.md", "created.md"))
    spec = BatchSpec(
        relocations=(
            Relocation(source=VfsPath.parse("old"), destination=VfsPath.parse("new")),
        ),
        writes=freeze({guide: "after\n", created: "created\n"}),
        format_sources=freeze({}),
        restores=freeze({}),
        removals=freeze({VfsPath.parse("remove.bin"): None}),
    )

    batch = compile_batch(fs, spec)

    assert {item.path: (item.before, item.after) for item in batch.files} == {
        PurePosixPath("new/guide.md"): (b"before\r\n", b"after\r\n"),
        PurePosixPath("created.md"): (None, b"created\n"),
        PurePosixPath("remove.bin"): (b"\x00", None),
    }
    assert batch.guards[PurePosixPath("created.md")] is None
    assert isinstance(batch.guards[PurePosixPath("old/guide.md")], FileRevision)
    assert isinstance(batch.guards[PurePosixPath("old/opaque.bin")], FsEntry)
    assert PurePosixPath("donor.md") not in batch.guards
    fs.publish(batch)
    assert (tmp_path / "new/guide.md").read_bytes() == b"after\r\n"
    assert (tmp_path / "new/opaque.bin").read_bytes() == b"\xff"
    assert (tmp_path / "created.md").read_bytes() == b"created\n"
    assert not (tmp_path / "remove.bin").exists()


def test_compile_guards_unobserved_creation_against_late_occupancy(
    tmp_path: Path,
) -> None:
    fs = FileSystem(tmp_path)
    batch = compile_batch(
        fs,
        BatchSpec(
            writes=freeze({VfsPath.parse("new.md"): "created"}),
            format_sources=freeze({}),
            restores=freeze({}),
            removals=freeze({}),
        ),
    )
    (tmp_path / "new.md").write_bytes(b"foreign")

    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.OCCUPIED):
        fs.publish(batch)
    assert (tmp_path / "new.md").read_bytes() == b"foreign"


def test_guard_file_records_revision_and_markdown_deletion_captures_format(
    tmp_path: Path,
) -> None:
    """Guard tracked bytes and preserve BOM/EOL only for .md deletions. Treat .markdown as opaque."""
    from mdrefit.domain.text import FileTextFormat

    (tmp_path / "tracked.bin").write_bytes(b"abc")
    (tmp_path / "page.md").write_bytes(b"\xef\xbb\xbf# Title\r\n")
    (tmp_path / "page.markdown").write_bytes(b"\xef\xbb\xbf# Title\r\n")
    fs = FileSystem(tmp_path)
    fs.guard_file(PurePosixPath("tracked.bin"))
    guards = fs.guards({PurePosixPath("tracked.bin")})
    assert isinstance(guards[PurePosixPath("tracked.bin")], FileRevision)

    spec = BatchSpec(
        writes=freeze({}),
        format_sources=freeze({}),
        restores=freeze({}),
        removals=freeze(
            {
                VfsPath.parse("page.md"): None,
                VfsPath.parse("page.markdown"): None,
            }
        ),
    )
    batch = compile_batch(fs, spec)
    formats = {item.path: item.format for item in batch.files}
    assert formats == {
        PurePosixPath("page.md"): FileTextFormat(bom=True, newline="\r\n"),
        # VfsPath.is_markdown matches .md only; .markdown stays an opaque FILE.
        PurePosixPath("page.markdown"): FileTextFormat(),
    }


@pytest.mark.parametrize(
    ("case_insensitive", "expect_cycle"),
    [
        pytest.param(True, True, id="case-folding-rejects-cycle"),
        pytest.param(False, False, id="case-sensitive-allows"),
    ],
)
def test_compile_detects_donor_cycle_with_aliased_ancestor_dir_removal(
    case_insensitive: bool, expect_cycle: bool
) -> None:
    """Donor deletion inside a case-aliased removed ancestor dir conflicts with relocated write."""
    from mdrefit.storage.batch import WriteOrderSpec
    from mdrefit.storage.filesystem import Snapshot
    from tests.assertions import raises_conflict

    snap = Snapshot(
        {
            PurePosixPath("DST/old.md"): b"# Old\n",
            PurePosixPath("src/x.md"): b"# X\n",
        },
        directories=frozenset({PurePosixPath("DST"), PurePosixPath("src")}),
        case_insensitive=case_insensitive,
    )
    spec = BatchSpec(
        relocations=(
            Relocation(
                source=VfsPath.parse("src"), destination=VfsPath.parse("dst/sub")
            ),
        ),
        writes=freeze({VfsPath.parse("dst/sub/x.md"): "# X updated\n"}),
        format_sources=freeze({}),
        restores=freeze({}),
        removals=freeze({VfsPath.parse("DST/old.md"): None}),
        removed_directories=(VfsPath.parse("DST"),),
        write_dependencies=(
            WriteOrderSpec(
                donor=VfsPath.parse("DST/old.md"),
                receiver=VfsPath.parse("dst/sub/x.md"),
            ),
        ),
    )
    if expect_cycle:
        with raises_conflict(Reason.CONSTRAINT, match="Circular"):
            compile_batch(FileSystem(snap), spec)
    else:
        batch = compile_batch(FileSystem(snap), spec)
        assert batch.order == (
            *batch.relocations,
            next(f for f in batch.files if f.path == PurePosixPath("dst/sub/x.md")),
            next(f for f in batch.files if f.path == PurePosixPath("DST/old.md")),
            *batch.directories,
        )
