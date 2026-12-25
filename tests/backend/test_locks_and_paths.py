"""Tests for path resolution, WorkspaceLock, Windows junctions, and FileTextFormat."""

import sys
from asyncio import CancelledError
from pathlib import Path
from typing import Literal

import pytest
from filelock import FileLock
from hypothesis import example, given
from hypothesis import strategies as st

from mdrefit.errors import (
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from mdrefit.storage import locks
from mdrefit.storage.filesystem import (
    FileTextFormat,
)
from mdrefit.storage.locks import WorkspaceLock
from mdrefit.storage.workspace import (
    LOCKS_DIR_NAME,
    global_state_dir,
    lock_file_path,
    resolve_rename_path,
)

from .pub_helpers import create_symlink_or_skip as _create_symlink_or_skip
from .pub_helpers import raise_cancelled as _raise_cancelled


@pytest.mark.parametrize(
    "bad_path", ["../escape.md", "sub/../../escape.md", "", ".", "__OUTSIDE__"]
)
def test_resolve_rename_path_rejects_outside_or_root(
    tmp_path: Path, bad_path: str
) -> None:
    root = (tmp_path / "ws").resolve()
    root.mkdir()
    target = (
        str((tmp_path / "other.md").resolve())
        if bad_path == "__OUTSIDE__"
        else bad_path
    )
    with pytest.raises(StorageError) as out_err:
        resolve_rename_path(root, target)
    assert out_err.value.code is StorageErrorCode.PATH_OUTSIDE_WORKSPACE


@pytest.mark.parametrize("reserved", ["CON", "NUL.txt", "trailing.", "space "])
def test_resolve_rename_path_rejects_reserved_names(
    tmp_path: Path, reserved: str
) -> None:
    root = tmp_path.resolve()
    with pytest.raises(StorageError) as res_err:
        resolve_rename_path(root, reserved)
    assert res_err.value.code is StorageErrorCode.PATH_RESERVED


def test_resolve_rename_path_rejects_symlink_component(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    real_dir = root / "real"
    real_dir.mkdir()
    link_dir = root / "alias"
    _create_symlink_or_skip(link_dir, real_dir, is_dir=True)
    with pytest.raises(StorageError) as sym_err:
        resolve_rename_path(root, "alias/doc.md")
    assert sym_err.value.code is StorageErrorCode.SYMLINK_UNSUPPORTED


def test_resolve_rename_path_retains_final_component_spelling(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    existing = root / "Readme.md"
    existing.write_bytes(b"# Title\n")
    resolved = resolve_rename_path(root, "readme.md")
    assert resolved.name == "readme.md"
    assert resolved.parent == root


def test_workspace_lock_uses_global_locks_dir_and_detects_contention(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    lock = WorkspaceLock(root, timeout=0)
    with lock:
        assert lock.path == lock_file_path(root)
        assert lock.path.parent == global_state_dir() / LOCKS_DIR_NAME
        assert lock.path.exists()
        assert not (root / ".mdrefit").exists()
    with lock:
        pass

    with FileLock(lock.path, preserve_lock_file=True):
        with pytest.raises(TransactionError) as exc_info, lock:
            pass
        assert exc_info.value.code is TransactionCode.WORKSPACE_BUSY

    with lock:
        pass


def test_workspace_lock_rejects_non_empty_lock_entry(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    lock_path = lock_file_path(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_bytes(b"non-empty")
    with (
        pytest.raises(StorageError, match="Unsafe workspace lock") as exc_info,
        WorkspaceLock(root, timeout=0),
    ):
        pass
    assert exc_info.value.code is StorageErrorCode.INVALID_WORKSPACE


def test_workspace_lock_rejects_symlink_lock_entry(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    lock_path = lock_file_path(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "real_lock"
    target.write_bytes(b"")
    _create_symlink_or_skip(lock_path, target)
    with (
        pytest.raises(StorageError, match="Unsafe workspace lock") as exc_info,
        WorkspaceLock(root, timeout=0),
    ):
        pass
    assert exc_info.value.code is StorageErrorCode.SYMLINK_UNSUPPORTED


def test_workspace_lock_releases_lock_when_cancelled_after_acquire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    lock = WorkspaceLock(root, timeout=0)

    with monkeypatch.context() as patch:
        patch.setattr(locks, "check_cancellation", _raise_cancelled)
        with pytest.raises(CancelledError), lock:
            pass
    # Lock must have been released so a fresh acquisition succeeds immediately.
    with lock:
        pass


@pytest.mark.skipif(sys.platform != "win32", reason="Windows NTFS junction test")
def test_windows_junction_rejected_by_resolve_state_dir_and_lock(
    tmp_path: Path,
) -> None:
    assert (
        sys.platform == "win32"
    )  # Type checkers cannot narrow through pytest markers.

    import _winapi

    root = tmp_path.resolve()
    real_dir = root / "real"
    real_dir.mkdir()
    junction = root / "alias"
    try:
        _winapi.CreateJunction(str(real_dir), str(junction))
    except OSError as error:
        pytest.skip(f"Junction creation unavailable: {error}")
    with pytest.raises(StorageError) as ren_err:
        resolve_rename_path(root, "alias/doc.md")
    assert ren_err.value.code is StorageErrorCode.SYMLINK_UNSUPPORTED

    state_target = root / "state_target"
    state_target.mkdir()
    lock_junction = lock_file_path(root)
    lock_junction.parent.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(state_target), str(lock_junction))
    with (
        pytest.raises(StorageError) as lock_err,
        WorkspaceLock(root, timeout=0),
    ):
        pass
    assert lock_err.value.code is StorageErrorCode.SYMLINK_UNSUPPORTED


def test_junction_guards_reject_reported_junctions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    alias = root / "alias"
    alias.mkdir()

    def fake_is_junction(path: Path) -> bool:
        return path == alias

    monkeypatch.setattr(Path, "is_junction", fake_is_junction)
    with pytest.raises(StorageError) as ren_err:
        resolve_rename_path(root, "alias/doc.md")
    assert ren_err.value.code is StorageErrorCode.SYMLINK_UNSUPPORTED

    lock_path = lock_file_path(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_bytes(b"")

    def fake_lock_junction(path: Path) -> bool:
        return path == lock_path

    monkeypatch.setattr(Path, "is_junction", fake_lock_junction)
    with (
        pytest.raises(StorageError) as lock_err,
        WorkspaceLock(root, timeout=0),
    ):
        pass
    assert lock_err.value.code is StorageErrorCode.SYMLINK_UNSUPPORTED


@pytest.mark.crosshair
@example(text="", bom=True, newline="\r\n")
@example(text="a\nb\n", bom=False, newline="\r\n")
@given(
    text=st.text(alphabet=st.sampled_from("abc \n\t#"), max_size=40),
    bom=st.booleans(),
    newline=st.sampled_from(("\n", "\r\n")),
)
def test_file_text_format_roundtrip(
    text: str, bom: bool, newline: Literal["\n", "\r\n"]
) -> None:
    """UTF-8 BOM and uniform LF/CRLF round-trip cleanly."""
    encoded = FileTextFormat(bom, newline).encode(text)
    decoded, fmt = FileTextFormat.decode(encoded)
    assert decoded == text
    assert fmt.bom is bom
    expected_nl = newline if "\n" in text else "\n"
    assert fmt.newline == expected_nl


@pytest.mark.parametrize(
    ("raw", "expected_code"),
    [
        (b"a\r\nb\nc", StorageErrorCode.UNSUPPORTED_LINE_ENDINGS),
        (b"a\rb", StorageErrorCode.UNSUPPORTED_LINE_ENDINGS),
        (b"\xff\xfe", StorageErrorCode.DECODE_ERROR),
    ],
    ids=["mixed-crlf-lf", "bare-cr", "invalid-utf8"],
)
def test_file_text_format_rejects_bad_eol_and_utf8(
    raw: bytes, expected_code: StorageErrorCode
) -> None:
    """FileTextFormat.decode rejects mixed/bare-CR line endings and invalid UTF-8."""
    with pytest.raises(StorageError) as exc:
        FileTextFormat.decode(raw)
    assert exc.value.code is expected_code
