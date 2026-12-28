"""Compile physical preimages directly from a storage-neutral batch."""

from pathlib import Path

import pytest

from mdrefit._compat import freeze
from mdrefit.domain.changes import Relocation
from mdrefit.domain.paths import VfsPath
from mdrefit.errors import Reason, TransactionCode
from mdrefit.storage.batch import BatchSpec, FsEntry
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

    batch = fs.compile(spec)

    assert {item.path: (item.before, item.after) for item in batch.files} == {
        Path("new/guide.md"): (b"before\r\n", b"after\r\n"),
        Path("created.md"): (None, b"created\n"),
        Path("remove.bin"): (b"\x00", None),
    }
    assert batch.guards[Path("created.md")] is None
    assert isinstance(batch.guards[Path("old/guide.md")], FileRevision)
    assert isinstance(batch.guards[Path("old/opaque.bin")], FsEntry)
    assert Path("donor.md") not in batch.guards
    fs.publish(batch)
    assert (tmp_path / "new/guide.md").read_bytes() == b"after\r\n"
    assert (tmp_path / "new/opaque.bin").read_bytes() == b"\xff"
    assert (tmp_path / "created.md").read_bytes() == b"created\n"
    assert not (tmp_path / "remove.bin").exists()


def test_compile_guards_unobserved_creation_against_late_occupancy(
    tmp_path: Path,
) -> None:
    fs = FileSystem(tmp_path)
    batch = fs.compile(
        BatchSpec(
            writes=freeze({VfsPath.parse("new.md"): "created"}),
            format_sources=freeze({}),
            restores=freeze({}),
            removals=freeze({}),
        )
    )
    (tmp_path / "new.md").write_bytes(b"foreign")

    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.OCCUPIED):
        fs.publish(batch)
    assert (tmp_path / "new.md").read_bytes() == b"foreign"
