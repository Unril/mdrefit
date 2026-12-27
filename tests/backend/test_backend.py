"""End-to-end Backend lifecycle, workspace root resolution, and layering tests."""

import json
import os
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType

import pytest

import mdrefit.backend as backend_mod
from mdrefit.backend import (
    ApplyStatus,
    Backend,
    EditId,
    FileChangeStats,
    PreviewMode,
    PreviewOptions,
    TransactionStatus,
    WorkspaceRoots,
)
from mdrefit.common import EditRef, parse_edit_ref
from mdrefit.domain.intents import Insert, Move, Operation, Remove, Update, UpdateScope
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.domain.preview import DiffMode
from mdrefit.domain.v4a import parse_v4a
from mdrefit.engine import (
    CommitCandidate,
    PendingTransaction,
)
from mdrefit.errors import (
    InputErrorCode,
    Reason,
    StorageError,
    StorageErrorCode,
    TransactionCode,
)
from mdrefit.storage.filesystem import (
    FileBatch,
    FileSystem,
    PhysicalEvidence,
    Snapshot,
    StorageSession,
)
from mdrefit.storage.fs_staging import defer_sigint
from mdrefit.storage.locks import WorkspaceLock
from tests.assertions import (
    raises_conflict,
    raises_input,
    raises_storage,
    raises_transaction,
)

from .store_helpers import blob_count as _blob_count
from .store_helpers import body_update as _body_update
from .store_helpers import build_backend as _make_backend
from .store_helpers import build_store as _make_store
from .store_helpers import row_count as _row_count
from .store_helpers import write_text as _write_text
from .support import move_file


@pytest.mark.parametrize(
    "bad_id",
    ["", "abc", "0001", "ABCD1234", "zzzzzzzz", "../00000001"],
    ids=["empty", "short", "four-hex", "uppercase", "non-hex", "path-traversal"],
)
def test_malformed_ids_raise_invalid_operation(tmp_path: Path, bad_id: str) -> None:
    """Malformed edit IDs raise INVALID_OPERATION across apply, undo, and preview_transaction."""
    ws_a = tmp_path / "a"
    _write_text(ws_a / "doc.md", "# Guide\n\nalpha\n")
    backend_a = _make_backend(ws_a, _make_store(ws_a, ids=["deadbeef"]))
    with raises_input(InputErrorCode.INVALID_OPERATION):
        backend_a.apply(EditId(bad_id))
    with raises_input(InputErrorCode.INVALID_OPERATION):
        backend_a.undo(EditId(bad_id))
    with raises_input(InputErrorCode.INVALID_OPERATION):
        backend_a.preview_transaction(EditId(bad_id))


@pytest.mark.parametrize("method", ["apply", "undo", "preview_transaction"])
def test_wrong_workspace_id_raises_edit_expired(tmp_path: Path, method: str) -> None:
    """Valid 8-hex IDs from another workspace raise EDIT_EXPIRED."""
    ws_a = tmp_path / "a"
    ws_b = tmp_path / "b"
    _write_text(ws_a / "doc.md", "# Guide\n\nalpha\n")
    _write_text(ws_b / "doc.md", "# Guide\n\nalpha\n")
    backend_a = _make_backend(ws_a, _make_store(ws_a, ids=["deadbeef"]))
    backend_b = _make_backend(ws_b, _make_store(ws_b))
    created = backend_a.prepare(_body_update())
    with raises_transaction(TransactionCode.EDIT_EXPIRED):
        getattr(backend_b, method)(created.edit_id)


@pytest.mark.parametrize("text", ["", "a", "-01", "-x"])
def test_invalid_reference_cannot_discard_the_only_edit(
    tmp_path: Path, text: str
) -> None:
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    backend = _make_backend(ws, _make_store(ws, ids=["abc11111"]))
    edit = backend.prepare(_body_update())
    with raises_input(InputErrorCode.INVALID_OPERATION):
        backend.undo(EditRef(text))
    assert backend.preview_transaction(edit.edit_id).edit_id == edit.edit_id


def test_short_reference_is_resolved_inside_the_workspace_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    store = _make_store(ws, ids=["abc11111", "abc22222"])
    backend = _make_backend(ws, store)
    first = backend.prepare(_body_update())
    second = backend.prepare(_body_update())

    original_list = store.list_records
    list_calls: list[str | None] = []

    def list_while_locked(
        *, workspace_root: str | None = None
    ) -> tuple[backend_mod.TransactionSummary, ...]:
        with (
            raises_transaction(TransactionCode.WORKSPACE_BUSY),
            WorkspaceLock(ws, timeout=0),
        ):
            pytest.fail("Reference resolution ran outside the workspace lock")
        list_calls.append(workspace_root)
        return original_list(workspace_root=workspace_root)

    monkeypatch.setattr(store, "list_records", list_while_locked)
    assert backend.undo(EditRef("deadbeef")).status is ApplyStatus.NOOP
    assert list_calls == []
    assert backend.preview_transaction(parse_edit_ref("-2")).edit_id == first.edit_id
    assert list_calls == [store.workspace_root]
    with raises_conflict(Reason.AMBIGUOUS):
        backend.apply(parse_edit_ref("abc"))
    assert backend.undo(parse_edit_ref("abc2")).edit_id == second.edit_id
    assert (ws / "doc.md").read_bytes() == b"# Guide\n\nalpha\n"


def test_prepare_single_plan_pass_validates_before_register_and_undo_discards_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """prepare locks one plan pass, validates PreviewOptions before register, and undo discards pending rows."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    store = _make_store(ws)
    lock = WorkspaceLock(ws)
    events: list[str] = []

    orig_enter = WorkspaceLock.__enter__
    orig_exit = WorkspaceLock.__exit__

    def tracked_enter(self: WorkspaceLock) -> WorkspaceLock:
        events.append("lock_enter")
        return orig_enter(self)

    def tracked_exit(
        self: WorkspaceLock,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        events.append("lock_exit")
        orig_exit(self, exc_type, exc_val, exc_tb)

    orig_plan = backend_mod.plan
    plan_calls = 0

    def tracked_plan(
        base: Snapshot | StorageSession,
        operations: tuple[Operation, ...],
        *,
        repair_links: bool = True,
        include_ignored_glob: str | None = None,
    ) -> tuple[PendingTransaction, CommitCandidate]:
        nonlocal plan_calls
        plan_calls += 1
        events.append("plan")
        return orig_plan(
            base,
            operations,
            repair_links=repair_links,
            include_ignored_glob=include_ignored_glob,
        )

    monkeypatch.setattr(WorkspaceLock, "__enter__", tracked_enter)
    monkeypatch.setattr(WorkspaceLock, "__exit__", tracked_exit)
    monkeypatch.setattr(backend_mod, "plan", tracked_plan)

    backend = Backend(lambda: FileSystem(ws), store, lock)
    res = backend.prepare(_body_update(), preview=PreviewOptions(diff=DiffMode.FULL))
    assert plan_calls == 1
    assert events == ["lock_enter", "plan", "lock_exit"]
    assert res.replacements == 1
    assert res.diff_stats == "+1 -1 lines"
    assert not (ws / ".mdrefit").exists()

    # Zero-hit files filter rejects BEFORE registering a pending transaction.
    with raises_input(InputErrorCode.INVALID_OPERATION):
        backend.prepare(
            _body_update(),
            preview=PreviewOptions(
                diff=DiffMode.FILES, files=(VfsPath.parse("missing.md"),)
            ),
        )
    assert len(backend.list_records()) == 1

    # Undo on pending ID deletes row immediately with DISCARDED status and zero writes.
    discarded = backend.undo(res.edit_id)
    assert discarded.status is ApplyStatus.DISCARDED
    assert discarded.stats == FileChangeStats()
    assert _row_count(store.db_path, res.edit_id) == 0
    assert backend.undo(res.edit_id).status is ApplyStatus.NOOP
    with raises_transaction(TransactionCode.EDIT_EXPIRED):
        backend.apply(res.edit_id)
    assert (ws / "doc.md").read_text(encoding="utf-8") == "# Guide\n\nalpha\n"

    # Failed prepare registers nothing.
    with raises_conflict(Reason.MISSING):
        backend.prepare(_body_update("nonexistent", "gamma"))
    assert backend.list_records() == ()


def test_preview_transaction_never_resets_updated_at_and_renders_undo_preview(
    tmp_path: Path,
) -> None:
    """preview_transaction shows PREVIEW / UNDO_PREVIEW without advancing updated_at."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    now = [datetime(2026, 12, 1, 12, 0, tzinfo=UTC)]
    store = _make_store(ws, clock=lambda: now[0])
    backend = _make_backend(ws, store)

    res = backend.prepare(_body_update())
    created_updated = backend.list_records()[0].updated_at

    now[0] += timedelta(hours=3)
    re_prev = backend.preview_transaction(
        res.edit_id, preview=PreviewOptions(diff=DiffMode.FULL)
    )
    assert re_prev.mode is PreviewMode.PREVIEW
    assert "-alpha" in re_prev.diff
    assert "+beta" in re_prev.diff
    assert backend.list_records()[0].updated_at == created_updated

    backend.apply(res.edit_id)
    applied_updated = backend.list_records()[0].updated_at

    now[0] += timedelta(hours=3)
    undo_prev = backend.preview_transaction(
        res.edit_id, preview=PreviewOptions(diff=DiffMode.FULL)
    )
    assert undo_prev.mode is PreviewMode.UNDO_PREVIEW
    assert "-beta" in undo_prev.diff
    assert "+alpha" in undo_prev.diff
    assert backend.list_records()[0].updated_at == applied_updated


def test_s11_overlapping_edits_atomic_save_and_verified_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S11: overlapping edits survive atomic saves, retry with VERIFIED + zeroed stats, and undo independently."""
    ws = tmp_path / "ws"
    doc = ws / "guide.md"
    _write_text(doc, "# Guide\n\n## Installation\n\nUse SQLite with Python.\n")
    backend = _make_backend(ws, _make_store(ws))
    install = VfsPath.parse("guide.md/# Guide/## Installation")
    a = backend.prepare(
        Update(target=install, scope=UpdateScope.BODY, old="SQLite", new="PostgreSQL")
    )
    b = backend.prepare(
        Update(target=install, scope=UpdateScope.BODY, old="Python", new="Rust")
    )

    backend.apply(a.edit_id)
    replacement = ws / "guide.md.ext"
    _write_text(
        replacement,
        "# Guide\n\n## Installation\n\nUse PostgreSQL with Python.\n\nExtra note.\n",
    )
    os.replace(replacement, doc)
    backend.apply(b.edit_id)

    publish_calls = 0
    orig_publish = FileSystem.publish

    def tracked_publish(self: FileSystem, batch: FileBatch) -> PhysicalEvidence:
        nonlocal publish_calls
        publish_calls += 1
        return orig_publish(self, batch)

    monkeypatch.setattr(FileSystem, "publish", tracked_publish)
    retry_a = backend.apply(a.edit_id)
    retry_b = backend.apply(b.edit_id)
    assert publish_calls == 0
    assert retry_a.status is ApplyStatus.VERIFIED
    assert retry_a.stats == FileChangeStats()
    assert retry_b.status is ApplyStatus.VERIFIED
    assert retry_b.stats == FileChangeStats()

    assert backend.undo(a.edit_id).status is ApplyStatus.UNDONE
    assert backend.undo(b.edit_id).status is ApplyStatus.UNDONE
    assert (
        doc.read_text(encoding="utf-8")
        == "# Guide\n\n## Installation\n\nUse SQLite with Python.\n\nExtra note.\n"
    )
    assert publish_calls == 2


def test_stale_second_hunk_leaves_patch_pending_and_first_hunk_unwritten(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    guide = ws / "guide.md"
    _write_text(
        guide, "# Guide\n\n## Installation\n\nInstall using pip.\nRun python app.py.\n"
    )
    backend = _make_backend(ws, _make_store(ws))
    patch = "@@\n-Install using pip.\n+Install using uv.\n@@\n-Run python app.py.\n+Run uv run app.py.\n"
    target = VfsPath.parse("guide.md/# Guide/## Installation")
    edit = backend.prepare(*parse_v4a(target, patch))
    external = guide.read_bytes().replace(b"Run python app.py.", b"Run python demo.py.")
    guide.write_bytes(external)

    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.MISSING):
        backend.apply(edit.edit_id)
    assert guide.read_bytes() == external
    assert backend.list_records()[0].status is TransactionStatus.PENDING


def test_v4a_patch_and_binary_blobs_cascade_and_compact_jsonb(tmp_path: Path) -> None:
    """V4A patch round-trips, binary removals store in payload_blobs with cascade, and committed JSONB is compact."""
    ws = tmp_path / "ws"
    doc = ws / "guide.md"
    binary_path = ws / "assets" / "logo.bin"
    binary = b"\x00\x01\xfe\xffPNG"
    _write_text(doc, "# Guide\n\n## Install\n\nOld.\n")
    binary_path.parent.mkdir(parents=True, exist_ok=True)
    binary_path.write_bytes(binary)
    store = _make_store(ws)
    backend = _make_backend(ws, store)

    ops = parse_v4a(VfsPath.parse("guide.md/# Guide/## Install"), "@@\n-Old.\n+New.\n")
    v4a = backend.prepare(*ops)
    backend.apply(v4a.edit_id)
    assert doc.read_text(encoding="utf-8") == "# Guide\n\n## Install\n\nNew.\n"
    with closing(sqlite3.connect(store.db_path)) as conn:
        raw_json = str(
            conn.execute(
                "SELECT json(payload) FROM transactions WHERE edit_id = ?",
                (str(v4a.edit_id),),
            ).fetchone()[0]
        )
    payload = json.loads(raw_json)
    assert set(payload) == {"k", "tx", "sources"}
    assert set(payload["tx"]) == {
        "operations",
        "effects",
        "evidence",
        "include_ignored_glob",
        "repair_links",
    }
    backend.undo(v4a.edit_id)
    assert doc.read_text(encoding="utf-8") == "# Guide\n\n## Install\n\nOld.\n"

    rm = backend.prepare(Remove(target=VfsPath.parse("assets/logo.bin")))
    assert _blob_count(store.db_path, rm.edit_id) == 1
    backend.apply(rm.edit_id)
    assert not binary_path.exists()
    assert _blob_count(store.db_path, rm.edit_id) == 1
    backend.undo(rm.edit_id)
    assert binary_path.read_bytes() == binary
    assert _blob_count(store.db_path, rm.edit_id) == 0


def test_sqlite_round_trips_extract_relocation_folder_merge_and_unicode(
    tmp_path: Path,
) -> None:
    """SqliteTransactionStore round-trips structural, relocation, merge, special-dir, and non-ASCII edits."""
    ws = tmp_path / "ws"
    _write_text(ws / "guide.md", "# Café\n\n## Setup\n\nSteps — 日本語.\n")
    _write_text(ws / "index.md", "See [Setup](guide.md#setup).\n")
    _write_text(ws / "notes" / "a.md", "# A\n\nBody A.\n")
    _write_text(ws / "# notes" / "x.md", "# X\n\nBody X.\n")
    backend = _make_backend(ws, _make_store(ws))

    ext = backend.prepare(
        Move(
            source=VfsPath.parse("guide.md/# Café/## Setup"),
            destination=VfsDestination(VfsPath.parse("tutorials/setup.md")),
        )
    )
    extracted = backend.apply(ext.edit_id)
    assert extracted.edit_id == ext.edit_id
    assert extracted.stats.added == 1
    assert (ws / "tutorials" / "setup.md").is_file()
    restored = backend.undo(ext.edit_id)
    assert restored.edit_id == ext.edit_id
    assert restored.stats.deleted == 1
    assert not (ws / "tutorials").exists()

    rel = backend.prepare(
        Move(
            source=VfsPath.parse("# notes/x.md"),
            destination=VfsDestination(VfsPath.parse("moved/x.md")),
        )
    )
    applied_rel = backend.apply(rel.edit_id)
    assert applied_rel.stats == FileChangeStats(moved=1)
    assert (ws / "moved" / "x.md").is_file()
    backend.undo(rel.edit_id)
    assert (ws / "# notes" / "x.md").is_file()

    # Folder merge & apply/undo
    mrg = backend.prepare(
        Move(
            source=VfsPath.parse("notes"),
            destination=VfsDestination(VfsPath.parse("guide.md/# Café")),
        )
    )
    backend.apply(mrg.edit_id)
    assert not (ws / "notes" / "a.md").exists()
    backend.undo(mrg.edit_id)
    assert (ws / "notes" / "a.md").is_file()


def test_undo_reports_cleanup_failure_after_restoring_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    _write_text(ws / "guide.md", "# Guide\n")
    backend = _make_backend(ws, _make_store(ws))
    edit = backend.prepare(
        Move(
            source=VfsPath.parse("guide.md"),
            destination=VfsDestination(VfsPath.parse("archive/guide.md")),
        )
    )
    backend.apply(edit.edit_id)

    def deny_cleanup(path: Path) -> None:
        assert path == ws / "archive"
        raise PermissionError("directory in use")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rmdir", deny_cleanup)
        result = backend.undo(edit.edit_id)
    assert (ws / "guide.md").read_bytes() == b"# Guide\n"
    assert (ws / "archive").is_dir()
    assert any("archive" in warning for warning in result.warnings)


def test_remove_ignored_child_requires_explicit_opt_in_across_sessions(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    child = ws / "archive" / "notes.tmp"
    _write_text(ws / ".gitignore", "*.tmp\n")
    _write_text(child, "keep me\n")
    backend = _make_backend(ws, _make_store(ws))
    remove = Remove(target=VfsPath.parse("archive"))
    with raises_conflict(Reason.CONSTRAINT):
        backend.prepare(remove)
    assert child.read_bytes() == b"keep me\n"

    edit = backend.prepare(remove, include_ignored_glob="archive/*.tmp")
    _make_backend(ws, _make_store(ws)).apply(edit.edit_id)
    assert not child.parent.exists()
    _make_backend(ws, _make_store(ws)).undo(edit.edit_id)
    assert child.read_bytes() == b"keep me\n"


def test_split_repairs_mutual_links_and_undo_rejects_an_edited_receiver(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    guide = ws / "guide.md"
    _write_text(
        guide, "# Guide\n\nIntro.\n\n## One\n\n[Two](#two)\n\n## Two\n\n[One](#one)\n"
    )
    backend = _make_backend(ws, _make_store(ws))
    moves = (
        Move(
            source=VfsPath.parse(f"guide.md/# Guide/## {title}"),
            destination=VfsDestination(VfsPath.parse(f"out/{title.lower()}.md")),
        )
        for title in ("One", "Two")
    )
    edit = backend.prepare(*moves)
    backend.apply(edit.edit_id)
    one, two = ws / "out/one.md", ws / "out/two.md"
    assert b"[Two](two.md#two)" in one.read_bytes()
    assert b"[One](one.md#one)" in two.read_bytes()
    two.write_bytes(two.read_bytes().replace(b"[One]", b"See [One]"))
    before = (guide.read_bytes(), one.read_bytes(), two.read_bytes())

    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED, reason=Reason.MODIFIED):
        backend.undo(edit.edit_id)
    assert (guide.read_bytes(), one.read_bytes(), two.read_bytes()) == before
    assert backend.list_records()[0].status is TransactionStatus.COMMITTED


def test_directory_move_rejects_unreviewed_links_on_apply_and_undo(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    _write_text(ws / "docs/tutorials/guide.md", "# Guide\n")
    backend = _make_backend(ws, _make_store(ws))
    move = move_file(Path("docs/tutorials"), Path("learning"))
    pending = backend.prepare(move)
    index = ws / "index.md"
    _write_text(index, "[Guide](docs/tutorials/guide.md)\n")
    with raises_transaction(TransactionCode.FILE_CHANGED, reason=Reason.MODIFIED):
        backend.apply(pending.edit_id)
    assert index.read_bytes() == b"[Guide](docs/tutorials/guide.md)\n"
    assert (ws / "docs/tutorials/guide.md").is_file()
    assert not (ws / "learning").exists()

    reviewed = backend.prepare(move)
    backend.apply(reviewed.edit_id)
    assert index.read_bytes() == b"[Guide](learning/guide.md)\n"
    late = ws / "late.md"
    _write_text(late, "[New](learning/guide.md)\n")
    before = (index.read_bytes(), late.read_bytes())
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED, reason=Reason.MODIFIED):
        backend.preview_transaction(reviewed.edit_id)
    assert (index.read_bytes(), late.read_bytes()) == before
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED, reason=Reason.MODIFIED):
        backend.undo(reviewed.edit_id)
    assert (index.read_bytes(), late.read_bytes()) == before
    assert (ws / "learning/guide.md").is_file()
    assert not (ws / "docs/tutorials").exists()


def test_folder_merge_undo_rejects_later_insert_under_wrapper(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _write_text(ws / "notes/a.md", "# A\n")
    _write_text(ws / "notes/b.md", "# B\n")
    handbook = ws / "handbook.md"
    _write_text(handbook, "")
    backend = _make_backend(ws, _make_store(ws))
    merge = backend.prepare(move_file(Path("notes"), Path("handbook.md")))
    backend.apply(merge.edit_id)
    faq = backend.prepare(
        Insert(
            destination=VfsDestination(VfsPath.parse("handbook.md/# handbook")),
            content="## FAQ\n\nRead this first.\n",
        )
    )
    backend.apply(faq.edit_id)
    before = handbook.read_bytes()
    assert b"## FAQ" in before

    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED, reason=Reason.MODIFIED):
        backend.undo(merge.edit_id)
    assert handbook.read_bytes() == before
    assert not (ws / "notes/a.md").exists()
    assert not (ws / "notes/b.md").exists()


def test_defer_sigint_delivers_interrupt_after_block() -> None:
    """defer_sigint captures SIGINT on the main thread and raises KeyboardInterrupt on exit."""
    completed: list[str] = []

    def _run_deferred() -> None:
        with defer_sigint():
            signal.raise_signal(signal.SIGINT)
            completed.append("finished")

    with pytest.raises(KeyboardInterrupt):
        _run_deferred()
    assert completed == ["finished"]


def test_workspace_roots_precedence_and_explicit_ignored_dir_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WorkspaceRoots honors precedence and FileSystem auto-opts-in non-empty ignored root dirs."""
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.delenv("MCP_WORKSPACE_ROOT", raising=False)
    info = Backend.resolve_workspace_info(
        WorkspaceRoots(
            explicit=str(ws),
            explicit_source="argument",
            require_absolute=True,
        )
    )
    assert info.root == str(ws.resolve())
    assert info.source == "argument"

    with pytest.raises(StorageError):
        Backend.resolve_workspace_info(
            WorkspaceRoots(explicit="relative/path", require_absolute=True)
        )

    uri = ws.resolve().as_uri()
    if os.name == "nt":
        uri = uri.replace(":", "%3A", 1).replace("file%3A///", "file:///")
    client_info = Backend.resolve_workspace_info(
        WorkspaceRoots(client=uri, client_source="client")
    )
    assert client_info.root == str(ws.resolve())
    assert client_info.source == "client"

    # Explicit non-empty .gitignore'd directory auto-opts in while honoring deeper .gitignore.
    _write_text(ws / ".gitignore", "drafts/\n")
    _write_text(ws / "drafts" / "keep.md", "# Keep\n")
    _write_text(ws / "drafts" / ".gitignore", "secret.md\n")
    _write_text(ws / "drafts" / "secret.md", "# Secret\n")
    fs = FileSystem(ws)
    root_children = [e.path.as_posix() for e in fs.list_children(VfsPath())]
    assert "drafts" not in root_children
    drafts_children = [
        e.path.as_posix() for e in fs.list_children(VfsPath.parse("drafts"))
    ]
    assert "drafts/keep.md" in drafts_children
    assert "drafts/secret.md" not in drafts_children


def test_backend_import_keeps_heavy_dependencies_lazy() -> None:
    """Importing mdrefit.backend leaves heavy optional/parser dependencies unloaded."""
    script = (
        "import sys; import mdrefit.backend; "
        "loaded = [m for m in ('markdown_it', 'ruamel', 'purejq', 'rich', 'cyclopts', 'fastmcp') "
        "if any(k == m or k.startswith(m + '.') for k in sys.modules)]; "
        "assert not loaded, loaded"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_resolve_workspace_root_accepts_uppercase_file_scheme(tmp_path: Path) -> None:
    """resolve_workspace_root accepts uppercase FILE:// client URIs."""
    from mdrefit.storage.workspace import resolve_workspace_root

    uri = tmp_path.resolve().as_uri()
    upper = "FILE://" + uri[len("file://") :]
    assert resolve_workspace_root(client=upper) == tmp_path.resolve()


def test_update_context_counts_toward_undo_payload_limit() -> None:
    """UpdateContext before/after bytes count toward MAX_UNDO_PAYLOAD_BYTES via public plan()."""
    from mdrefit.domain.intents import UpdateContext
    from mdrefit.engine import plan

    before_ctx = "a" * 2_000_000
    after_ctx = "b" * 500_000
    base = Snapshot(
        {
            Path(
                f"doc{i}.md"
            ): f"# Doc\n\nid-{i} {before_ctx}alpha{after_ctx}\n".encode()
            for i in range(3)
        }
    )

    ops_without_ctx = tuple(
        Update(
            target=VfsPath.parse(f"doc{i}.md"),
            scope=UpdateScope.PROSE,
            old="alpha",
            new="beta",
        )
        for i in range(3)
    )
    plan(base, ops_without_ctx)

    ops_with_ctx = tuple(
        Update(
            target=VfsPath.parse(f"doc{i}.md"),
            scope=UpdateScope.PROSE,
            old="alpha",
            new="beta",
            context=UpdateContext(before=before_ctx, after=after_ctx),
        )
        for i in range(3)
    )
    with raises_storage(StorageErrorCode.FILE_TOO_LARGE):
        plan(base, ops_with_ctx)


@pytest.mark.parametrize(
    ("explicit", "cwd", "client_roots"),
    [
        ("ANCHOR", None, ()),
        ("bad\x00path", None, ()),
        (None, "bad\x00path", ()),
        (None, None, ("relative/path",)),
    ],
    ids=["fs-root", "explicit-nul", "cwd-nul", "relative-client-root"],
)
def test_workspace_root_rejects_invalid_inputs(
    tmp_path: Path,
    explicit: str | None,
    cwd: str | None,
    client_roots: tuple[str, ...],
) -> None:
    """resolve_workspace_root rejects root, NUL bytes, and relative client roots."""
    from mdrefit.storage.workspace import resolve_workspace_root

    resolved_explicit = tmp_path.anchor if explicit == "ANCHOR" else explicit
    with raises_storage(StorageErrorCode.INVALID_WORKSPACE):
        resolve_workspace_root(
            explicit=resolved_explicit, cwd=cwd, client_roots=client_roots
        )


def test_workspace_root_translates_resolve_value_error_and_client_cwd(
    tmp_path: Path,
) -> None:
    """POSIX Path.resolve ValueError maps to INVALID_WORKSPACE; client_cwd matches roots."""
    from mdrefit.storage.workspace import (
        resolve_workspace_detail,
        resolve_workspace_root,
    )

    def _raise_nul(_self: Path, strict: bool = False) -> Path:
        del strict
        raise ValueError("embedded null character in path")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Path, "resolve", _raise_nul)
        with raises_storage(StorageErrorCode.INVALID_WORKSPACE):
            resolve_workspace_root(explicit=str(tmp_path))

    ws = tmp_path / "client_ws"
    ws.mkdir()
    resolved, source = resolve_workspace_detail(
        client_roots=(str(ws),), client_source="client_cwd", cwd=ws
    )
    assert resolved == ws.resolve()
    assert source == "client_cwd"


def test_undo_on_surviving_crlf_file_converted_to_lf_preserves_lf(
    tmp_path: Path,
) -> None:
    """Undo on a surviving CRLF file externally converted to LF preserves LF."""
    crlf_file = tmp_path / "note.md"
    crlf_file.write_bytes(b"# Title\r\nhello world\r\n")
    backend = Backend.for_workspace(tmp_path)
    preview = backend.prepare(
        Update(
            target=VfsPath.parse("note.md"),
            scope=UpdateScope.PROSE,
            old="hello",
            new="hi",
        )
    )
    backend.apply(preview.edit_id)
    assert crlf_file.read_bytes() == b"# Title\r\nhi world\r\n"
    crlf_file.write_bytes(b"# Title\nhi world\n")
    backend.undo(preview.edit_id)
    assert crlf_file.read_bytes() == b"# Title\nhello world\n"


def test_undo_detects_kind_change_and_recreated_removed_entries(
    tmp_path: Path,
) -> None:
    """Undo refuses when a removed file is recreated as a directory or as a regular file."""
    ws = tmp_path / "undo_ws"
    ws.mkdir()
    doc = ws / "note.md"
    doc.write_text("# Note\n\nBody.\n", encoding="utf-8")
    backend = Backend.for_workspace(ws)
    rm = backend.prepare(Remove(target=VfsPath.parse("note.md")))
    backend.apply(rm.edit_id)
    assert not doc.exists()

    # Recreating removed file as a directory blocks undo with UNDO_FILE_CHANGED.
    doc.mkdir()
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED):
        backend.undo(rm.edit_id)
    assert doc.is_dir()

    # Recreating removed file as a regular file blocks undo and preserves foreign bytes.
    doc.rmdir()
    doc.write_text("# Foreign\n", encoding="utf-8")
    with raises_transaction(TransactionCode.UNDO_FILE_CHANGED):
        backend.undo(rm.edit_id)
    assert doc.read_text(encoding="utf-8") == "# Foreign\n"
