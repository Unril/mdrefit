"""Tests for WriteDependency ordering, reverse-order compensation, and EDIT_INCOMPLETE."""

import os
from asyncio import CancelledError
from collections.abc import Callable
from pathlib import Path, PurePosixPath

import pytest

from mdrefit.backend import Backend, TransactionStatus
from mdrefit.domain.intents import Insert, Move, Remove
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.errors import CommitError, TransactionCode
from mdrefit.storage import compensation, publication
from mdrefit.storage.batch import (
    DirectoryAction,
    DirectoryChange,
    FileBatch,
    FileChange,
    FsEntry,
    FsMove,
    WriteDependency,
)
from mdrefit.storage.filesystem import FileSystem
from mdrefit.storage.workspace import (
    FileIdentity,
    FileRevision,
)
from tests.assertions import raises_transaction
from tests.backend.support import move_file, plan, prepare

from .pub_helpers import dir_entry as _dir_entry
from .pub_helpers import (
    disable_hard_links,
    fail_replace_once,
    replacement_batch,
    tamper_after_replace_once,
)
from .pub_helpers import file_entry as _file_entry
from .pub_helpers import moved_referrer_batch as _moved_referrer_batch
from .pub_helpers import raise_cancelled as _raise_cancelled
from .pub_helpers import rev as _rev
from .store_helpers import build_backend, build_store


def test_reciprocal_section_swap_compensates_then_round_trips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = tmp_path / "a.md", tmp_path / "b.md"
    original = b"# A\n\n## One\n", b"# B\n\n## Two\n"
    a.write_bytes(original[0])
    b.write_bytes(original[1])
    backend = Backend.for_workspace(tmp_path)
    review = prepare(
        backend,
        Move(
            source=VfsPath.parse("a.md/# A/## One"),
            destination=VfsDestination(VfsPath.parse("b.md")),
        ),
        Move(
            source=VfsPath.parse("b.md/# B/## Two"),
            destination=VfsDestination(VfsPath.parse("a.md")),
        ),
    )

    def fail_second() -> OSError:
        assert b"## One" not in a.read_bytes()
        return OSError("second write")

    fail_replace_once(monkeypatch, b, fail_second, after_replace=False)
    with raises_transaction(TransactionCode.WRITE_FAILED):
        backend.apply(review.edit_id)
    assert (a.read_bytes(), b.read_bytes()) == original
    backend.apply(review.edit_id)
    assert (a.read_bytes(), b.read_bytes()) == (b"# A\n\n## Two\n", b"# B\n\n## One\n")
    backend.undo(review.edit_id)
    assert (a.read_bytes(), b.read_bytes()) == original


def test_s15_write_dependency_publishes_receiver_before_donor_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    donor_rel = PurePosixPath("a_donor.md")
    receiver_rel = PurePosixPath("tutorials/z_receiver.md")
    (root / donor_rel).write_bytes(b"# Guide\n\n## Setup\n\nBody.\n")
    donor_before = _rev(root, donor_rel)

    # Deliberately list donor before receiver in batch.files to verify topological ordering.
    batch = FileBatch(
        files=(
            FileChange(path=donor_rel, before=donor_before.raw, after=b"# Guide\n"),
            FileChange(path=receiver_rel, before=None, after=b"# Setup\n\nBody.\n"),
        ),
        dependencies=(WriteDependency(donor=donor_rel, receiver=receiver_rel),),
        guards={
            donor_rel: donor_before,
            receiver_rel: None,
            PurePosixPath("tutorials"): None,
            PurePosixPath(): _dir_entry(root, PurePosixPath()),
        },
    )

    receiver_present_before_donor: list[bytes] = []

    def fail_donor() -> OSError:
        receiver_present_before_donor.append((root / receiver_rel).read_bytes())
        return OSError("donor write failed")

    fail_replace_once(monkeypatch, root / donor_rel, fail_donor, after_replace=False)
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)

    assert receiver_present_before_donor == [b"# Setup\n\nBody.\n"]
    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == donor_rel.as_posix()
    assert (root / donor_rel).read_bytes() == donor_before.raw
    assert not (root / receiver_rel).exists()
    assert not (root / "tutorials").exists()


def test_forward_guard_blocks_donor_mutation_when_receiver_drifts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    donor_rel = PurePosixPath("donor.md")
    receiver_rel = PurePosixPath("receiver.md")
    (root / donor_rel).write_bytes(b"section\n")
    (root / receiver_rel).write_bytes(b"existing\n")
    guards = {
        donor_rel: _rev(root, donor_rel),
        receiver_rel: _rev(root, receiver_rel),
    }
    batch = FileBatch(
        files=(
            FileChange(path=donor_rel, before=b"section\n", after=b""),
            FileChange(
                path=receiver_rel,
                before=b"existing\n",
                after=b"existing\nsection\n",
            ),
        ),
        dependencies=(WriteDependency(donor=donor_rel, receiver=receiver_rel),),
        guards=guards,
    )
    tamper_after_replace_once(
        monkeypatch,
        root / receiver_rel,
        lambda: (root / receiver_rel).write_bytes(b"foreign-edit\n"),
    )
    with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as exc_info:
        FileSystem(root).publish(batch)

    assert receiver_rel.as_posix() in exc_info.value.uncertain_paths
    assert (root / donor_rel).read_bytes() == b"section\n"
    assert (root / receiver_rel).read_bytes() == b"foreign-edit\n"


def _two_donor_batch(
    root: Path, *, first_after: bytes | None
) -> tuple[FileBatch, PurePosixPath, PurePosixPath, PurePosixPath]:
    a_rel, b_rel, merged_rel = (
        PurePosixPath("a.md"),
        PurePosixPath("b.md"),
        PurePosixPath("merged.md"),
    )
    (root / a_rel).write_bytes(b"one\n")
    (root / b_rel).write_bytes(b"two\n")
    (root / merged_rel).write_bytes(b"intro\n")
    guards = {rel: _rev(root, rel) for rel in (a_rel, b_rel, merged_rel)}
    batch = FileBatch(
        files=(
            FileChange(path=a_rel, before=b"one\n", after=first_after),
            FileChange(path=b_rel, before=b"two\n", after=b""),
            FileChange(path=merged_rel, before=b"intro\n", after=b"intro\none\ntwo\n"),
        ),
        dependencies=(
            WriteDependency(donor=a_rel, receiver=merged_rel),
            WriteDependency(donor=b_rel, receiver=merged_rel),
        ),
        guards=guards,
    )
    return batch, a_rel, b_rel, merged_rel


def test_compensation_restores_receiver_and_preserves_external_donor_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    batch, a_rel, b_rel, merged_rel = _two_donor_batch(root, first_after=b"")

    def tamper_b_when_a_fails() -> OSError:
        (root / b_rel).write_bytes(b"external\n")
        return OSError("a failed")

    fail_replace_once(
        monkeypatch, root / a_rel, tamper_b_when_a_fails, after_replace=False
    )
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)

    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert (root / a_rel).read_bytes() == b"one\n"
    assert (root / b_rel).read_bytes() == b"external\n"
    assert (root / merged_rel).read_bytes() == b"intro\n"


@pytest.mark.parametrize(
    "exc_factory",
    [
        pytest.param(lambda: KeyboardInterrupt("ctrl-c"), id="keyboard-interrupt"),
        pytest.param(lambda: CancelledError("anyio-cancel"), id="cancelled-error"),
    ],
)
@pytest.mark.parametrize("after_replace", [False, True], ids=["before", "after"])
def test_mid_batch_interrupt_or_cancellation_compensates_in_reverse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc_factory: Callable[[], BaseException],
    after_replace: bool,
) -> None:
    root = tmp_path.resolve()
    names = ("a.md", "b.md", "c.md")
    batch = replacement_batch(root, names, "before-", "after-")
    fail_replace_once(
        monkeypatch, root / "b.md", exc_factory, after_replace=after_replace
    )
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)

    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == "b.md"
    assert isinstance(exc_info.value.__cause__, (KeyboardInterrupt, CancelledError))
    for name in names:
        assert (root / name).read_bytes() == f"before-{name}\n".encode()


def test_pre_write_cancellation_propagates_without_touching_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    dest_rel = PurePosixPath("new/doc.md")
    batch = FileBatch(
        files=(FileChange(path=dest_rel, before=None, after=b"new\n"),),
        guards={
            dest_rel: None,
            PurePosixPath("new"): None,
            PurePosixPath(): _dir_entry(root, PurePosixPath()),
        },
    )

    monkeypatch.setattr(publication, "check_cancellation", _raise_cancelled)
    with pytest.raises(CancelledError):
        FileSystem(root).publish(batch)
    assert not (root / "new").exists()


def test_moved_and_rewritten_orders_referrer_then_rename_then_moved_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    batch, src_rel, dst_rel, ref_rel = _moved_referrer_batch(root)

    events: list[str] = []
    real_replace = os.replace
    real_rename = os.rename

    def record_replace(
        source: str | os.PathLike[str], dest: str | os.PathLike[str]
    ) -> None:
        events.append(f"replace:{Path(dest).relative_to(root).as_posix()}")
        real_replace(source, dest)

    def record_rename(
        source: str | os.PathLike[str], dest: str | os.PathLike[str]
    ) -> None:
        events.append(
            f"rename:{Path(source).relative_to(root).as_posix()}->"
            f"{Path(dest).relative_to(root).as_posix()}"
        )
        real_rename(source, dest)

    monkeypatch.setattr(os, "replace", record_replace)
    monkeypatch.setattr(os, "rename", record_rename)

    result = FileSystem(root).publish(batch)
    assert events == [
        "replace:ref.md",
        "rename:old.md->nested/new.md",
        "replace:nested/new.md",
    ]
    assert not (root / src_rel).exists()
    assert (root / dst_rel).read_bytes() == b"[img](../asset.png)\n"
    assert (root / ref_rel).read_bytes() == b"[doc](nested/new.md)\n"
    assert set(result.created) == {PurePosixPath("nested")}


def test_moved_file_rewrite_failure_reverses_rename_and_referrer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    batch, src_rel, dst_rel, ref_rel = _moved_referrer_batch(root)

    fail_replace_once(
        monkeypatch,
        root / dst_rel,
        lambda: OSError("moved rewrite failed"),
        after_replace=False,
    )
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)

    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == dst_rel.as_posix()
    assert (root / src_rel).read_bytes() == b"[img](asset.png)\n"
    assert (root / ref_rel).read_bytes() == b"[doc](old.md)\n"
    assert not (root / "nested").exists()


def test_moved_file_foreign_bytes_block_reverse_rename_with_edit_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    batch, src_rel, dst_rel, _ref_rel = _moved_referrer_batch(root)

    tamper_after_replace_once(
        monkeypatch,
        root / dst_rel,
        lambda: (root / dst_rel).write_bytes(b"foreign\n"),
    )
    with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as exc_info:
        FileSystem(root).publish(batch)

    assert dst_rel.as_posix() in exc_info.value.uncertain_paths
    assert not (root / src_rel).exists()
    assert (root / dst_rel).read_bytes() == b"foreign\n"


def test_end_to_end_s15_extract_and_dir_cleanup_on_real_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    guide = root / "guide.md"
    index = root / "index.md"
    guide_raw = (
        b"# Guide\n\n## Installation\n\n### Linux\n\nRun uv.\n\n![Logo](logo.png)\n"
    )
    (root / "logo.png").write_bytes(b"logo")
    index_raw = b"[Linux](guide.md#linux)\n"
    guide.write_bytes(guide_raw)
    index.write_bytes(index_raw)

    move = Move(
        source=VfsPath.parse("guide.md/# Guide/## Installation"),
        destination=VfsDestination(VfsPath.parse("tutorials/setup.md")),
    )
    tx, _ = plan(FileSystem(root), (move,), repair_links=True)
    candidate = tx.revalidate(FileSystem(root))

    # Inject S15 failure on donor write after receiver & tutorials/ were created.
    seen_receiver: list[bool] = []

    def fail_donor() -> OSError:
        seen_receiver.append((root / "tutorials/setup.md").exists())
        return OSError("S15 donor write failure")

    fail_replace_once(monkeypatch, guide, fail_donor, after_replace=False)
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(candidate.candidate.batch)
    assert seen_receiver == [True]
    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == "guide.md"
    assert guide.read_bytes() == guide_raw
    assert index.read_bytes() == index_raw
    assert not (root / "tutorials").exists()

    # Apply cleanly now.
    validated = tx.revalidate(FileSystem(root))
    result = FileSystem(root).publish(validated.candidate.batch)
    committed = validated.commit(result)
    assert set(result.created) == {PurePosixPath("tutorials")}
    assert b"![Logo](../logo.png)" in (root / "tutorials/setup.md").read_bytes()
    assert b"tutorials/setup.md#linux" in index.read_bytes()

    # Adding a new link to the extracted receiver warns on undo rather than blocking it.
    extra = root / "extra.md"
    extra.write_bytes(b"See [Setup](tutorials/setup.md).\n")
    warned_inv = committed.prepare_undo(FileSystem(root))
    assert any("tutorials/setup.md" in w for w in warned_inv.inverse.effects.warnings)
    assert (root / "tutorials/setup.md").exists()
    extra.unlink()

    # Undo cleanly removes receiver and tracked empty tutorials/ parent.
    inverse = committed.prepare_undo(FileSystem(root))
    FileSystem(root).publish(inverse.inverse.batch)
    assert guide.read_bytes() == guide_raw
    assert index.read_bytes() == index_raw
    assert not (root / "tutorials").exists()


@pytest.mark.parametrize(
    "after_replace", [False, True], ids=["before-replace", "after-replace"]
)
def test_two_donor_merge_second_donor_failure_restores_all_with_refreshed_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_replace: bool
) -> None:
    root = tmp_path.resolve()
    batch, a_rel, b_rel, merged_rel = _two_donor_batch(root, first_after=None)
    observations: list[tuple[bool, bytes]] = []

    def fail_b() -> OSError:
        observations.append(((root / a_rel).exists(), (root / merged_rel).read_bytes()))
        return OSError("b failed")

    fail_replace_once(monkeypatch, root / b_rel, fail_b, after_replace=after_replace)
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)
    assert observations == [(False, b"intro\none\ntwo\n")]
    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == b_rel.as_posix()
    assert (root / a_rel).read_bytes() == b"one\n"
    assert (root / b_rel).read_bytes() == b"two\n"
    assert (root / merged_rel).read_bytes() == b"intro\n"


def _directory_rewrite_batch(root: Path) -> FileBatch:
    src_dir = root / "docs"
    src_dir.mkdir()
    (src_dir / "a.md").write_bytes(b"[img](x.png)\n")
    (src_dir / "b.md").write_bytes(b"[img](y.png)\n")
    (src_dir / "asset.png").write_bytes(b"PNG")
    ref_rel = PurePosixPath("ref.md")
    (root / ref_rel).write_bytes(b"[a](docs/a.md)\n")
    move = FsMove(
        source=PurePosixPath("docs"),
        destination=PurePosixPath("learning"),
        members=(
            _dir_entry(root, PurePosixPath("docs")),
            _file_entry(root, PurePosixPath("docs/a.md")),
            _file_entry(root, PurePosixPath("docs/b.md")),
            _file_entry(root, PurePosixPath("docs/asset.png")),
        ),
    )
    return FileBatch(
        files=(
            FileChange(
                path=ref_rel,
                before=b"[a](docs/a.md)\n",
                after=b"[a](learning/a.md)\n",
            ),
            FileChange(
                path=PurePosixPath("learning/a.md"),
                before=b"[img](x.png)\n",
                after=b"[img](../x.png)\n",
            ),
            FileChange(
                path=PurePosixPath("learning/b.md"),
                before=b"[img](y.png)\n",
                after=b"[img](../y.png)\n",
            ),
        ),
        relocations=(move,),
        guards={
            ref_rel: _rev(root, ref_rel),
            PurePosixPath("docs/a.md"): _rev(root, PurePosixPath("docs/a.md")),
            PurePosixPath("docs/b.md"): _rev(root, PurePosixPath("docs/b.md")),
            PurePosixPath("docs/asset.png"): _file_entry(
                root, PurePosixPath("docs/asset.png")
            ),
            PurePosixPath("docs"): _dir_entry(root, PurePosixPath("docs")),
            PurePosixPath("learning"): None,
            PurePosixPath(): _dir_entry(root, PurePosixPath()),
        },
    )


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(Remove(target=VfsPath.parse("e/sub")), id="removed-subdirectory"),
        pytest.param(
            Insert(
                content="new\n", destination=VfsDestination(VfsPath.parse("e/new.md"))
            ),
            id="created-file",
        ),
        pytest.param(
            Insert(
                content="new\n",
                destination=VfsDestination(VfsPath.parse("e/nested/new.md")),
            ),
            id="created-parents",
        ),
    ],
)
def test_rollback_restores_moved_tree_after_member_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: Remove | Insert
) -> None:
    original = tmp_path / "d/sub/old.md"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"old\n")
    backend = build_backend(tmp_path, build_store(tmp_path))
    edit = prepare(backend, move_file(PurePosixPath("d"), PurePosixPath("e")), change)

    def fail_assembly(_publisher: publication.BatchPublisher) -> None:
        raise OSError("revision assembly failed")

    monkeypatch.setattr(
        publication.BatchPublisher, "_assemble_revisions", fail_assembly
    )
    with pytest.raises(CommitError) as failed:
        backend.apply(edit.edit_id)

    assert isinstance(failed.value.__cause__, OSError)
    assert original.read_bytes() == b"old\n"
    assert not (tmp_path / "d/new.md").exists()
    assert not (tmp_path / "d/nested").exists()
    assert not (tmp_path / "e").exists()
    (record,) = backend.list_records()
    assert record.status is TransactionStatus.PENDING
    assert not record.busy


def test_renamed_directory_with_a_new_member_cannot_claim_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    batch = _directory_rewrite_batch(root)
    rename = os.rename
    foreign = root / "learning/new.md"

    def add_member(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        rename(src, dst)
        if Path(dst) == foreign.parent:
            foreign.write_bytes(b"foreign\n")

    monkeypatch.setattr(os, "rename", add_member)
    with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as incomplete:
        FileSystem(root).publish(batch)
    assert "docs" in incomplete.value.uncertain_paths
    assert not (root / "docs").exists()
    assert foreign.read_bytes() == b"foreign\n"
    assert (root / "ref.md").read_bytes() == b"[a](docs/a.md)\n"


def test_moved_rewrites_verify_all_members_before_first_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    batch = _directory_rewrite_batch(root)
    rename = os.rename
    replace = os.replace
    writes: list[Path] = []

    def edit_after_rename(
        src: str | os.PathLike[str], dst: str | os.PathLike[str]
    ) -> None:
        rename(src, dst)
        if Path(dst) == root / "learning":
            (root / "learning/b.md").write_bytes(b"foreign\n")

    def record_replace(
        src: str | os.PathLike[str], dst: str | os.PathLike[str]
    ) -> None:
        if Path(dst).parent == root / "learning":
            writes.append(Path(dst))
        replace(src, dst)

    monkeypatch.setattr(os, "rename", edit_after_rename)
    monkeypatch.setattr(os, "replace", record_replace)
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)
    assert exc_info.value.path == "learning/b.md"
    assert writes == []
    assert (root / "docs/b.md").read_bytes() == b"foreign\n"
    assert (root / "ref.md").read_bytes() == b"[a](docs/a.md)\n"


def test_moved_file_rewrite_failure_after_replace_reverses_directory_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    batch = _directory_rewrite_batch(root)
    fail_replace_once(
        monkeypatch,
        root / "learning/b.md",
        lambda: OSError("b post-replace failed"),
        after_replace=True,
    )
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)
    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == "learning/b.md"
    assert not (root / "learning").exists()
    assert (root / "docs/a.md").read_bytes() == b"[img](x.png)\n"
    assert (root / "docs/b.md").read_bytes() == b"[img](y.png)\n"
    assert (root / "docs/asset.png").read_bytes() == b"PNG"
    assert (root / "ref.md").read_bytes() == b"[a](docs/a.md)\n"


@pytest.mark.parametrize("after_rename", [False, True], ids=["before", "after"])
def test_grouped_relocations_compensate_when_second_rename_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_rename: bool
) -> None:
    root = tmp_path.resolve()
    (root / "a.md").write_bytes(b"A\n")
    (root / "b.md").write_bytes(b"B\n")
    move_a = FsMove(
        source=PurePosixPath("a.md"),
        destination=PurePosixPath("learning/a.md"),
        members=(_file_entry(root, PurePosixPath("a.md")),),
    )
    move_b = FsMove(
        source=PurePosixPath("b.md"),
        destination=PurePosixPath("learning/b.md"),
        members=(_file_entry(root, PurePosixPath("b.md")),),
    )
    batch = FileBatch(
        files=(),
        relocations=(move_a, move_b),
        guards={
            PurePosixPath("a.md"): _file_entry(root, PurePosixPath("a.md")),
            PurePosixPath("b.md"): _file_entry(root, PurePosixPath("b.md")),
            PurePosixPath("learning"): None,
            PurePosixPath("learning/a.md"): None,
            PurePosixPath("learning/b.md"): None,
            PurePosixPath(): _dir_entry(root, PurePosixPath()),
        },
    )
    real_rename = os.rename
    moved_first: list[bytes] = []

    def fail_second_move(
        src: str | os.PathLike[str], dst: str | os.PathLike[str]
    ) -> None:
        if Path(src) == root / "b.md":
            moved_first.append((root / "learning/a.md").read_bytes())
            if after_rename:
                real_rename(src, dst)
            raise OSError("second rename failed")
        real_rename(src, dst)

    monkeypatch.setattr(os, "rename", fail_second_move)
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(batch)
    assert moved_first == [b"A\n"]
    assert exc_info.value.code is TransactionCode.WRITE_FAILED
    assert exc_info.value.path == "b.md"
    assert (root / "a.md").read_bytes() == b"A\n"
    assert (root / "b.md").read_bytes() == b"B\n"
    assert not (root / "learning").exists()


def test_rename_destination_replaced_before_acknowledgement_preserves_foreign_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    batch, source, destination, referrer = _moved_referrer_batch(root)
    rename = os.rename

    def replace_destination(
        src: str | os.PathLike[str], dst: str | os.PathLike[str]
    ) -> None:
        rename(src, dst)
        if Path(dst) == root / destination:
            foreign = root / "foreign.md"
            foreign.write_bytes(b"foreign\n")
            foreign.replace(dst)

    monkeypatch.setattr(os, "rename", replace_destination)
    with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as incomplete:
        FileSystem(root).publish(batch)
    assert source.as_posix() in incomplete.value.uncertain_paths
    assert not (root / source).exists()
    assert (root / destination).read_bytes() == b"foreign\n"
    assert (root / referrer).read_bytes() == b"[doc](old.md)\n"


@pytest.mark.parametrize("outcome", ["denied", "removed", "reoccupied"])
def test_donor_unlink_failure_rolls_back_receiver_without_overwriting_other_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    root = tmp_path.resolve()
    batch, donor, other, receiver = _two_donor_batch(root, first_after=None)
    unlink = Path.unlink

    def interrupt_removal(path: Path, *, missing_ok: bool = False) -> None:
        if path != root / donor:
            unlink(path, missing_ok=missing_ok)
            return
        if outcome == "denied":
            raise PermissionError("donor in use")
        unlink(path)
        if outcome == "removed":
            raise OSError("lost deletion acknowledgement")
        path.write_bytes(b"foreign\n")

    monkeypatch.setattr(Path, "unlink", interrupt_removal)
    if outcome == "denied":
        with pytest.raises(CommitError) as failure:
            FileSystem(root).publish(batch)
        assert failure.value.code is TransactionCode.WRITE_FAILED
        assert failure.value.path == donor.as_posix()
        assert (root / donor).read_bytes() == b"one\n"
    else:
        with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as incomplete:
            FileSystem(root).publish(batch)
        assert donor.as_posix() in incomplete.value.uncertain_paths
        if outcome == "removed":
            assert not (root / donor).exists()
        else:
            assert (root / donor).read_bytes() == b"foreign\n"
    assert (root / other).read_bytes() == b"two\n"
    assert (root / receiver).read_bytes() == b"intro\n"


def test_foreign_replacement_before_compensation_raises_edit_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    batch = replacement_batch(root, ("first.md", "second.md"), "old-", "new-")

    def tamper_first_and_fail_second() -> OSError:
        (root / "first.md").write_bytes(b"foreign-writer\n")
        return OSError("second write failed")

    fail_replace_once(
        monkeypatch,
        root / "second.md",
        tamper_first_and_fail_second,
        after_replace=False,
    )
    with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as exc_info:
        FileSystem(root).publish(batch)
    assert "first.md" in exc_info.value.uncertain_paths
    assert (root / "first.md").read_bytes() == b"foreign-writer\n"
    assert (root / "second.md").read_bytes() == b"old-second.md\n"


def _s01_transfer_fixture(
    root: Path,
) -> tuple[PurePosixPath, PurePosixPath, PurePosixPath, bytes, bytes, FileBatch]:
    guide_rel = PurePosixPath("guide.md")
    index_rel = PurePosixPath("index.md")
    receiver_rel = PurePosixPath("tutorials/setup.md")
    guide_raw = b"# Guide\n\n## Install\n\nBody.\n"
    index_raw = b"[Install](guide.md#install)\n"
    (root / guide_rel).write_bytes(guide_raw)
    (root / index_rel).write_bytes(index_raw)
    batch = FileBatch(
        files=(
            FileChange(path=guide_rel, before=guide_raw, after=b"# Guide\n"),
            FileChange(
                path=index_rel,
                before=index_raw,
                after=b"[Install](tutorials/setup.md#install)\n",
            ),
            FileChange(path=receiver_rel, before=None, after=b"# Install\n\nBody.\n"),
        ),
        dependencies=(WriteDependency(donor=guide_rel, receiver=receiver_rel),),
        guards={
            guide_rel: _rev(root, guide_rel),
            index_rel: _rev(root, index_rel),
            receiver_rel: None,
            PurePosixPath("tutorials"): None,
            PurePosixPath(): _dir_entry(root, PurePosixPath()),
        },
    )
    return guide_rel, index_rel, receiver_rel, guide_raw, index_raw, batch


def test_s01_transfer_succeeds_when_receiver_edited_after_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    guide_rel, index_rel, receiver_rel, _, _, batch = _s01_transfer_fixture(root)
    tamper_after_replace_once(
        monkeypatch,
        root / index_rel,
        lambda: (root / receiver_rel).write_bytes(b"foreign-receiver\n"),
    )
    FileSystem(root).publish(batch)
    assert (root / receiver_rel).read_bytes() == b"foreign-receiver\n"
    assert (root / guide_rel).read_bytes() == b"# Guide\n"
    assert (root / index_rel).read_bytes() == b"[Install](tutorials/setup.md#install)\n"


def test_s01_transfer_donor_edit_incomplete_rolls_back_referrer_and_receiver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    guide_rel, index_rel, receiver_rel, _, index_raw, batch = _s01_transfer_fixture(
        root
    )
    tamper_after_replace_once(
        monkeypatch,
        root / guide_rel,
        lambda: (root / guide_rel).write_bytes(b"foreign-donor\n"),
        error=OSError("donor replace failed"),
    )
    with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as exc_info:
        FileSystem(root).publish(batch)

    assert (root / index_rel).read_bytes() == index_raw
    assert not (root / receiver_rel).exists()
    assert guide_rel.as_posix() in exc_info.value.uncertain_paths
    assert (root / guide_rel).read_bytes() == b"foreign-donor\n"


@pytest.mark.parametrize(
    "verification_fault", ["mismatch", "oserror"], ids=["drift", "oserror"]
)
def test_post_rollback_verification_failure_records_uncertain_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verification_fault: str
) -> None:
    root = tmp_path.resolve()
    batch = replacement_batch(root, ("first.md", "second.md"), "old-", "new-")
    first_rel, second_rel = PurePosixPath("first.md"), PurePosixPath("second.md")
    real_replace = os.replace
    real_read_opt = compensation.read_optional_current
    rolled_back_first = False

    def fail_second(
        source: str | os.PathLike[str], dest: str | os.PathLike[str]
    ) -> None:
        nonlocal rolled_back_first
        if Path(dest) == root / second_rel:
            raise OSError("second write failed")
        real_replace(source, dest)
        if (
            Path(dest) == root / first_rel
            and (root / first_rel).read_bytes() == b"old-first.md\n"
        ):
            rolled_back_first = True

    def disrupt_verify(
        base: Path, target: Path, *, check_casing: bool = False
    ) -> FileRevision | None:
        if rolled_back_first and target == root / first_rel:
            if verification_fault == "oserror":
                raise OSError("cannot stat rolled-back file")
            target.write_bytes(b"late-drift\n")
        return real_read_opt(base, target, check_casing=check_casing)

    monkeypatch.setattr(os, "replace", fail_second)
    monkeypatch.setattr(compensation, "read_optional_current", disrupt_verify)
    with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as exc_info:
        FileSystem(root).publish(batch)
    assert first_rel.as_posix() in exc_info.value.uncertain_paths


def test_compensation_rolls_back_earlier_write_when_move_resolution_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attempted move resolution errors still roll back completed earlier writes."""
    root = tmp_path.resolve()
    a_rel, b_rel = PurePosixPath("a.md"), PurePosixPath("b.md")
    (root / a_rel).write_bytes(b"before-a\n")
    (root / b_rel).write_bytes(b"before-b\n")
    batch = FileBatch(
        files=(FileChange(path=a_rel, before=b"before-a\n", after=b"after-a\n"),),
        relocations=(
            FsMove(
                source=b_rel,
                destination=PurePosixPath("moved.md"),
                members=(_file_entry(root, b_rel),),
            ),
        ),
        guards={
            a_rel: _rev(root, a_rel),
            b_rel: _file_entry(root, b_rel),
            PurePosixPath("moved.md"): None,
            PurePosixPath(): _dir_entry(root, PurePosixPath()),
        },
    )
    real_rename = os.rename
    real_lstat = Path.lstat
    rename_failed = False

    def fail_rename(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        nonlocal rename_failed
        if Path(src) == root / b_rel:
            rename_failed = True
            raise OSError("rename failed")
        real_rename(src, dst)

    def fail_lstat(self: Path) -> os.stat_result:
        if rename_failed and self in {root / b_rel, root / "moved.md"}:
            raise OSError("cannot inspect attempted move")
        return real_lstat(self)

    monkeypatch.setattr(os, "rename", fail_rename)
    monkeypatch.setattr(Path, "lstat", fail_lstat)
    with raises_transaction(TransactionCode.EDIT_INCOMPLETE):
        FileSystem(root).publish(batch)
    assert (root / a_rel).read_bytes() == b"before-a\n"


def test_publication_compensates_created_dirs_on_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit directory creation rolls back cleanly after a subsequent file write fails."""
    root = tmp_path.resolve()
    new_dir = PurePosixPath("created_dir")
    blocker = root / "blocker"
    blocker.write_bytes(b"not-a-dir")
    bad_rel = PurePosixPath("blocker/file.md")
    rollback_batch = FileBatch(
        files=(FileChange(path=bad_rel, before=None, after=b"x\n"),),
        directories=(DirectoryChange(path=new_dir, action=DirectoryAction.CREATE),),
        guards={new_dir: None, bad_rel: None},
    )
    created_seen = False
    real_mkdir = Path.mkdir

    def track_mkdir(
        self: Path,
        mode: int = 0o777,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        nonlocal created_seen
        real_mkdir(self, mode=mode, parents=parents, exist_ok=exist_ok)
        if self == root / new_dir:
            created_seen = True

    monkeypatch.setattr(Path, "mkdir", track_mkdir)
    with pytest.raises(CommitError) as exc:
        FileSystem(root).publish(rollback_batch)
    assert exc.value.code is TransactionCode.WRITE_FAILED
    assert exc.value.path == "blocker/file.md"
    assert created_seen
    assert not (root / new_dir).exists()


def test_staged_file_create_records_unbuffered_bytes_and_post_chmod_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """StagedFile.create uses unbuffered writes and refreshes mode after chmod on failure."""
    from mdrefit.storage import fs_staging
    from mdrefit.storage.workspace import FilePermissions, read_revision

    root = tmp_path.resolve()
    staged_path = root / "staged.bin"
    raw = b"hello world\n"
    staged_path.write_bytes(raw)
    staged = fs_staging.StagedFile(staged_path, read_revision(staged_path))
    target = root / "dest.bin"

    disable_hard_links(monkeypatch)
    if os.name == "posix":
        real_fchmod = os.fchmod

        def fail_after_fchmod(fd: int, mode: int) -> None:
            real_fchmod(fd, mode)
            raise OSError("boom after chmod")

        monkeypatch.setattr(os, "fchmod", fail_after_fchmod)
    else:
        real_chmod = os.chmod

        def fail_after_chmod(
            path: int | str | bytes | os.PathLike[str] | os.PathLike[bytes],
            mode: int,
        ) -> None:
            real_chmod(path, mode)
            raise OSError("boom after chmod")

        monkeypatch.setattr(os, "chmod", fail_after_chmod)
    with pytest.raises(OSError, match="boom after chmod"):
        staged.create(root, target, FilePermissions(0o644))
    assert staged.created_revision is not None
    assert staged.created_revision.raw == raw
    assert target.read_bytes() == raw
    if os.name == "posix":
        assert staged.created_revision.mode == FilePermissions(0o644)


def test_rollback_verification_rejects_restored_directory_replaced_by_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rollback verification detects kind mismatch when a restored directory becomes a file."""
    root = tmp_path.resolve()
    old_dir = root / "old_dir"
    old_dir.mkdir()
    blocker = old_dir / "new.md"
    rel_dir = PurePosixPath("old_dir")
    rel_blocker = PurePosixPath("old_dir/new.md")
    batch = FileBatch(
        files=(FileChange(path=rel_blocker, before=None, after=b"new\n"),),
        directories=(DirectoryChange(path=rel_dir, action=DirectoryAction.REMOVE),),
        guards={
            rel_dir: FsEntry(
                rel_dir,
                FileIdentity.from_stat(old_dir.lstat()),
                True,
            ),
            rel_blocker: None,
            PurePosixPath(): _dir_entry(root, PurePosixPath()),
        },
    )
    real_link = os.link
    real_open = os.open
    real_mkdir = Path.mkdir

    def fail_blocker_link(
        src: str | os.PathLike[str], dst: str | os.PathLike[str]
    ) -> None:
        if Path(dst) == blocker:
            raise OSError("simulated create failure")
        real_link(src, dst)

    def fail_blocker_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
    ) -> int:
        if (
            isinstance(path, (str, os.PathLike))
            and isinstance(resolved := os.fspath(path), str)
            and Path(resolved) == blocker
        ):
            raise OSError("simulated create failure")
        return real_open(path, flags, mode)

    def swap_dir_for_file(
        self: Path,
        mode: int = 0o777,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        real_mkdir(self, mode=mode, parents=parents, exist_ok=exist_ok)
        if self == old_dir:
            self.rmdir()
            self.write_bytes(b"not a dir\n")

    monkeypatch.setattr(os, "link", fail_blocker_link)
    monkeypatch.setattr(os, "open", fail_blocker_open)
    monkeypatch.setattr(Path, "mkdir", swap_dir_for_file)
    with raises_transaction(TransactionCode.EDIT_INCOMPLETE) as exc_info:
        FileSystem(root).publish(batch)
    assert rel_dir.as_posix() in exc_info.value.uncertain_paths
