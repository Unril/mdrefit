"""Compile physical preimages directly from a storage-neutral batch."""

from pathlib import Path, PurePosixPath

import pytest

from mdrefit._compat import freeze
from mdrefit.domain.changes import Relocation
from mdrefit.domain.paths import VfsPath
from mdrefit.errors import Reason, TransactionCode
from mdrefit.storage.batch import (
    BatchSpec,
    DirectoryAction,
    DirectoryChange,
    FileBatch,
    FileChange,
    FsEntry,
    FsMove,
    PhysicalEvidence,
    WriteDependency,
    WriteOrderSpec,
)
from mdrefit.storage.compilation import compile_batch
from mdrefit.storage.filesystem import FileSystem, Snapshot
from mdrefit.storage.workspace import FileIdentity, FileRevision
from tests.assertions import raises_conflict, raises_transaction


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


def test_file_batch_is_empty_accounts_for_cleanup_and_directories() -> None:
    assert FileBatch(()).is_empty()
    assert not FileBatch(
        (), cleanup={PurePosixPath("docs"): FileIdentity(device=1, inode=2)}
    ).is_empty()
    assert not FileBatch(
        (),
        directories=(
            DirectoryChange(path=PurePosixPath("docs"), action=DirectoryAction.CREATE),
        ),
    ).is_empty()


def test_directory_replacement_precedes_receiver_and_then_donor() -> None:
    """Receiver-before-donor ordering holds across directory removal barriers."""
    batch = FileBatch(
        files=(
            FileChange(path=PurePosixPath("other.md"), before=b"old", after=b"trimmed"),
            FileChange(path=PurePosixPath("DOCS/new.md"), before=None, after=b"new"),
            FileChange(path=PurePosixPath("docs/old.md"), before=b"old", after=None),
        ),
        relocations=(),
        dependencies=(
            WriteDependency(
                donor=PurePosixPath("other.md"),
                receiver=PurePosixPath("DOCS/new.md"),
            ),
        ),
        guards={},
        directories=(
            DirectoryChange(path=PurePosixPath("docs"), action=DirectoryAction.REMOVE),
        ),
        path_key=FileSystem(Snapshot({}, case_insensitive=True)).path_key,
    )
    donor, receiver, old = batch.files
    assert batch.order == (old, *batch.directories, receiver, donor)


def test_redirected_removal_preserves_write_dependency_edge() -> None:
    """Deleting a moved file redirects both removal and donor WriteDependency edge."""
    base = Snapshot(
        {
            PurePosixPath("donor.md"): b"# Donor\n",
            PurePosixPath("recv.md"): b"# Recv\n",
        }
    )
    spec = BatchSpec(
        writes=freeze({VfsPath.parse("recv.md"): "# Recv\n\n# Donor\n"}),
        format_sources=freeze({}),
        removals=freeze({VfsPath.parse("moved.md"): None}),
        restores=freeze({}),
        relocations=(
            Relocation(
                source=VfsPath.parse("donor.md"),
                destination=VfsPath.parse("moved.md"),
            ),
        ),
        write_dependencies=(
            WriteOrderSpec(
                donor=VfsPath.parse("moved.md"),
                receiver=VfsPath.parse("recv.md"),
            ),
        ),
    )
    batch = compile_batch(FileSystem(base), spec)
    assert (
        WriteDependency(
            donor=PurePosixPath("donor.md"), receiver=PurePosixPath("recv.md")
        )
        in batch.dependencies
    )


def test_reusing_move_source_cannot_bypass_a_donor_cycle() -> None:
    """The receiver needs A vacated, but moving A to B needs the donor gone first."""
    donor = PurePosixPath("b/old.md")
    receiver = PurePosixPath("a/new.md")
    with raises_conflict(Reason.CONSTRAINT, match="Circular"):
        FileBatch(
            files=(
                FileChange(path=donor, before=b"old", after=None),
                FileChange(path=receiver, before=None, after=b"new"),
            ),
            directories=(
                DirectoryChange(path=donor.parent, action=DirectoryAction.REMOVE),
            ),
            relocations=(
                FsMove(
                    source=PurePosixPath("A"),
                    destination=PurePosixPath("B"),
                    members=(),
                ),
            ),
            dependencies=(WriteDependency(donor=donor, receiver=receiver),),
            path_key=FileSystem(Snapshot({}, case_insensitive=True)).path_key,
        )


def test_compile_batch_rejects_circular_directory_removal_and_write_dependency() -> (
    None
):
    """Deleting donor inside removed dir while creating receiver under its case alias fails only when folding."""
    spec = BatchSpec(
        writes=freeze({VfsPath.parse("DOCS/receiver.md"): "# Donor\n"}),
        format_sources=freeze({}),
        removals=freeze({VfsPath.parse("docs/donor.md"): None}),
        restores=freeze({}),
        removed_directories=(VfsPath.parse("docs"),),
        write_dependencies=(
            WriteOrderSpec(
                donor=VfsPath.parse("docs/donor.md"),
                receiver=VfsPath.parse("DOCS/receiver.md"),
            ),
        ),
    )
    folding_fs = FileSystem(
        Snapshot(
            {PurePosixPath("docs/donor.md"): b"# Donor\n"},
            directories=frozenset({PurePosixPath("docs")}),
            case_insensitive=True,
        )
    )
    with raises_conflict(Reason.CONSTRAINT, match="Circular file write"):
        compile_batch(folding_fs, spec, prior=None)

    exact_fs = FileSystem(
        Snapshot(
            {PurePosixPath("docs/donor.md"): b"# Donor\n"},
            directories=frozenset({PurePosixPath("docs")}),
            case_insensitive=False,
        )
    )
    batch = compile_batch(exact_fs, spec, prior=None)
    assert [
        action.path for action in batch.order if not isinstance(action, FsMove)
    ] == [
        PurePosixPath("DOCS/receiver.md"),
        PurePosixPath("docs/donor.md"),
        PurePosixPath("docs"),
    ]


def test_compile_batch_does_not_promote_same_case_cleanup_directory() -> None:
    """Same-case creation under an owned cleanup directory is not treated as a case alias."""
    dir_id = FileIdentity(device=1, inode=55)
    fs = FileSystem(
        Snapshot(
            {PurePosixPath("docs/other.md"): b"# Keep\n"},
            directories=frozenset({PurePosixPath("docs")}),
            identities={PurePosixPath("docs"): dir_id},
            case_insensitive=True,
        )
    )
    prior = PhysicalEvidence(
        files=(),
        relocations=(),
        created=freeze({PurePosixPath("docs"): dir_id}),
    )
    spec = BatchSpec(
        writes=freeze({VfsPath.parse("docs/new.md"): "# New\n"}),
        format_sources=freeze({}),
        removals=freeze({}),
        restores=freeze({}),
        cleanup_dirs=(VfsPath.parse("docs"),),
    )
    batch = compile_batch(fs, spec, prior=prior)
    assert batch.directories == ()
    assert batch.cleanup == {PurePosixPath("docs"): dir_id}


def test_moved_receiver_precedes_transitive_donors_and_parent_removal() -> None:
    """A differently spelled parent on a sensitive volume does not force a cycle."""
    two_hop_snap = Snapshot(
        {
            PurePosixPath("src/x.md"): b"# X\n",
            PurePosixPath("mid.md"): b"# Mid\n",
            PurePosixPath("DST/old.md"): b"# Old\n",
        },
        directories=frozenset(
            {PurePosixPath("src"), PurePosixPath("dst"), PurePosixPath("DST")}
        ),
        case_insensitive=False,
    )
    two_hop_spec = BatchSpec(
        writes=freeze(
            {
                VfsPath.parse("dst/sub/x.md"): "# X\n\n# Mid\n",
                VfsPath.parse("mid.md"): "# Mid\n\n# Old\n",
            }
        ),
        format_sources=freeze({}),
        removals=freeze({VfsPath.parse("DST/old.md"): None}),
        restores=freeze({}),
        relocations=(
            Relocation(
                source=VfsPath.parse("src"), destination=VfsPath.parse("dst/sub")
            ),
        ),
        removed_directories=(VfsPath.parse("DST"),),
        write_dependencies=(
            WriteOrderSpec(
                donor=VfsPath.parse("mid.md"), receiver=VfsPath.parse("dst/sub/x.md")
            ),
            WriteOrderSpec(
                donor=VfsPath.parse("DST/old.md"), receiver=VfsPath.parse("mid.md")
            ),
        ),
    )
    batch = compile_batch(FileSystem(two_hop_snap), two_hop_spec)
    assert batch.order[0] == batch.relocations[0]
    assert [
        action.path for action in batch.order if not isinstance(action, FsMove)
    ] == [
        PurePosixPath("dst/sub/x.md"),
        PurePosixPath("mid.md"),
        PurePosixPath("DST/old.md"),
        PurePosixPath("DST"),
    ]


def test_redirected_removal_redirects_receiver_write_dependency() -> None:
    """Redirecting an intermediate moved receiver preserves the donor -> origin edge."""
    base = Snapshot(
        {
            PurePosixPath("0_donor.md"): b"# D\n\n## Sec\n\nBody.\n",
            PurePosixPath("a.md"): b"# A\n",
            PurePosixPath("z_final.md"): b"# Z\n",
        }
    )
    spec = BatchSpec(
        writes=freeze(
            {
                VfsPath.parse("0_donor.md"): "# D\n",
                VfsPath.parse("z_final.md"): "# Z\n\n## Sec\n\nBody.\n",
            }
        ),
        format_sources=freeze({}),
        removals=freeze({VfsPath.parse("b.md"): None}),
        restores=freeze({}),
        relocations=(
            Relocation(source=VfsPath.parse("a.md"), destination=VfsPath.parse("b.md")),
        ),
        write_dependencies=(
            WriteOrderSpec(
                donor=VfsPath.parse("0_donor.md"), receiver=VfsPath.parse("b.md")
            ),
            WriteOrderSpec(
                donor=VfsPath.parse("a.md"), receiver=VfsPath.parse("z_final.md")
            ),
        ),
    )
    batch = compile_batch(FileSystem(base), spec)
    assert (
        WriteDependency(
            donor=PurePosixPath("0_donor.md"), receiver=PurePosixPath("a.md")
        )
        in batch.dependencies
    )
