"""Verify D2 physical-identity and logical-survival boundaries on real disk publication."""

import os
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from typing import Never

import pytest

from mdrefit.domain.intents import Move
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.engine import CommittedTransaction, PendingTransaction
from mdrefit.errors import CommitError, Reason, TransactionCode
from mdrefit.storage.filesystem import FileSystem
from mdrefit.storage.workspace import FileRevision, read_revision
from tests.assertions import raises_conflict, raises_transaction

from .pub_helpers import fail_replace_once
from .support import move_file, plan
from .support import section_update as _update

_FILE = Path("guide.md")
_BASE = b"## Installation\n\nUse Python.\n\nStore data in SQLite.\n"
_FIRST = b"## Installation\n\nUse Rust.\n\nStore data in SQLite.\n"
_BOTH = b"## Installation\n\nUse Rust.\n\nStore data in PostgreSQL.\n"
_SECOND = b"## Installation\n\nUse Python.\n\nStore data in PostgreSQL.\n"


def _seed(tmp_path: Path) -> tuple[Path, Path, FileRevision]:
    """Create guide.md in resolved tmp_path and return root, file path, and initial revision."""
    root = tmp_path.resolve()
    path = root / _FILE
    path.write_bytes(_BASE)
    return root, path, read_revision(path)


def _commit_on_disk(root: Path, tx: PendingTransaction) -> CommittedTransaction:
    """Open a fresh filesystem at each phase, as separate commands do."""
    validated = tx.revalidate(FileSystem(root))
    return validated.commit(FileSystem(root).publish(validated.candidate.batch))


def _move_linked_page(root: Path) -> CommittedTransaction:
    (root / "old.md").write_bytes(b"[img](asset.png)\n")
    (root / "ref.md").write_bytes(b"[doc](old.md)\n")
    tx, _ = plan(
        FileSystem(root),
        (move_file(PurePosixPath("old.md"), PurePosixPath("nested/new.md")),),
    )
    return _commit_on_disk(root, tx)


def _plan_extraction(root: Path) -> PendingTransaction:
    (root / "guide.md").write_bytes(b"# Guide\n\n## Setup\n\nBody.\n")
    move = Move(
        source=VfsPath.parse("guide.md/# Guide/## Setup"),
        destination=VfsDestination(VfsPath.parse("tutorials/setup.md")),
    )
    tx, _ = plan(FileSystem(root), (move,))
    return tx


def _atomic_external_replace(path: Path, raw: bytes) -> FileRevision:
    """Replace path atomically via os.replace so its physical FileIdentity changes."""
    prior = read_revision(path)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stage = Path(stream.name)
        stream.write(raw)
    try:
        os.replace(stage, path)
        replaced = read_revision(path)
        assert replaced.identity != prior.identity
        assert replaced.raw == raw
        return replaced
    finally:
        stage.unlink(missing_ok=True)


def _unexpected_replace(*_args: object, **_kwargs: object) -> Never:
    """Fail immediately if verification or refusal attempts a disk replacement."""
    pytest.fail("A verification or refusal attempted publication")


def test_independent_edits_survive_real_publication_without_guard_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, path, initial = _seed(tmp_path)
    first, _ = plan(FileSystem(root), (_update("Python", "Rust"),))
    second, _ = plan(FileSystem(root), (_update("SQLite", "PostgreSQL"),))
    assert read_revision(path) == initial

    committed1 = _commit_on_disk(root, first)
    assert path.read_bytes() == _FIRST

    # Second transaction applies cleanly despite os.replace changing guide.md's inode (D2).
    committed2 = _commit_on_disk(root, second)
    assert path.read_bytes() == _BOTH

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", _unexpected_replace)
        committed1.verify_applied(FileSystem(root))
        committed2.verify_applied(FileSystem(root))

    u1 = committed1.prepare_undo(FileSystem(root))
    FileSystem(root).publish(u1.inverse.batch)
    assert path.read_bytes() == _SECOND

    u2 = committed2.prepare_undo(FileSystem(root))
    FileSystem(root).publish(u2.inverse.batch)
    assert path.read_bytes() == _BASE
    assert list(root.iterdir()) == [path]


def test_verify_applied_accepts_external_atomic_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, path, _ = _seed(tmp_path)
    tx, _ = plan(FileSystem(root), (_update("Python", "Rust"),))
    committed = _commit_on_disk(root, tx)
    assert path.read_bytes() == _FIRST

    external = _atomic_external_replace(path, path.read_bytes())
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", _unexpected_replace)
        committed.verify_applied(FileSystem(root))
    assert read_revision(path) == external


@pytest.mark.parametrize("phase", ["apply", "undo"])
def test_surviving_text_accepts_external_atomic_save_while_publish_enforces_toctou(
    tmp_path: Path, phase: str
) -> None:
    root, path, _ = _seed(tmp_path)
    tx, _ = plan(FileSystem(root), (_update("Python", "Rust"),))
    committed = None
    if phase == "undo":
        committed = _commit_on_disk(root, tx)
        assert path.read_bytes() == _FIRST

    # External atomic same-byte save (new inode) does not invalidate logical validation.
    current_raw = path.read_bytes()
    _atomic_external_replace(path, current_raw)
    if phase == "apply":
        batch = tx.revalidate(FileSystem(root)).candidate.batch
    else:
        assert committed is not None
        batch = committed.prepare_undo(FileSystem(root)).inverse.batch

    # Strict TOCTOU: another atomic save between validation and publish MUST be rejected.
    drifted = _atomic_external_replace(path, current_raw)
    with raises_transaction(TransactionCode.FILE_CHANGED):
        FileSystem(root).publish(batch)
    assert read_revision(path) == drifted

    # Fresh revalidation succeeds and publishes cleanly.
    if phase == "apply":
        fresh = tx.revalidate(FileSystem(root))
        published = FileSystem(root).publish(fresh.candidate.batch)
        fresh.commit(published)
        assert path.read_bytes() == _FIRST
    else:
        assert committed is not None
        fresh_undo = committed.prepare_undo(FileSystem(root))
        FileSystem(root).publish(fresh_undo.inverse.batch)
        assert path.read_bytes() == _BASE


def test_compensated_undo_failure_retains_commit_and_retries_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, path, _ = _seed(tmp_path)
    tx, _ = plan(FileSystem(root), (_update("Python", "Rust"),))
    committed = _commit_on_disk(root, tx)
    assert path.read_bytes() == _FIRST

    inverse = committed.prepare_undo(FileSystem(root))
    fail_replace_once(
        monkeypatch,
        path,
        lambda: OSError("injected failure after undo write"),
        after_replace=True,
    )
    with pytest.raises(CommitError) as exc_info:
        FileSystem(root).publish(inverse.inverse.batch)
    assert exc_info.value.path == _FILE.as_posix()
    assert path.read_bytes() == _FIRST

    # D2: verified rollback changed guide.md's inode; retry still succeeds with no refresh_guards.
    committed.verify_applied(FileSystem(root))
    retry_inverse = committed.prepare_undo(FileSystem(root))
    FileSystem(root).publish(retry_inverse.inverse.batch)
    assert path.read_bytes() == _BASE
    assert list(root.iterdir()) == [path]


def test_relocation_refreshes_rewritten_member_identity_for_undo(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    committed = _move_linked_page(root)
    dst = root / "nested/new.md"
    src = root / "old.md"
    ref = root / "ref.md"
    assert dst.read_bytes() == b"[img](../asset.png)\n"
    assert ref.read_bytes() == b"[doc](nested/new.md)\n"
    assert set(committed.evidence.created) == {PurePosixPath("nested")}

    inverse = committed.prepare_undo(FileSystem(root))
    FileSystem(root).publish(inverse.inverse.batch)
    assert src.read_bytes() == b"[img](asset.png)\n"
    assert ref.read_bytes() == b"[doc](old.md)\n"
    assert not (root / "nested").exists()

    fresh = _commit_on_disk(root, committed.as_pending())
    assert dst.read_bytes() == b"[img](../asset.png)\n"
    FileSystem(root).publish(fresh.prepare_undo(FileSystem(root)).inverse.batch)
    assert src.read_bytes() == b"[img](asset.png)\n"
    assert ref.read_bytes() == b"[doc](old.md)\n"


def test_relocation_undo_rejects_externally_replaced_member(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    committed = _move_linked_page(root)
    dst = root / "nested/new.md"
    _atomic_external_replace(dst, dst.read_bytes())
    with raises_conflict(Reason.MODIFIED):
        committed.prepare_undo(FileSystem(root))


def test_absent_destination_claimed_externally_is_rejected(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    tx = _plan_extraction(root)

    tutorials = root / "tutorials"
    tutorials.mkdir()
    (tutorials / "setup.md").write_bytes(b"foreign\n")
    with raises_conflict(Reason.OCCUPIED):
        tx.revalidate(FileSystem(root))


def test_created_directory_identity_guard_blocks_undo_after_replace(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    tx = _plan_extraction(root)
    committed = _commit_on_disk(root, tx)
    assert set(committed.evidence.created) == {PurePosixPath("tutorials")}

    tutorials = root / "tutorials"
    extracted_bytes = (tutorials / "setup.md").read_bytes()
    other = root / "other_dir"
    other.mkdir()
    (tutorials / "setup.md").unlink()
    tutorials.rmdir()
    os.rename(other, tutorials)
    (tutorials / "setup.md").write_bytes(extracted_bytes)

    with raises_conflict(Reason.MODIFIED):
        committed.prepare_undo(FileSystem(root))
    assert tutorials.is_dir()
