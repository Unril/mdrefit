"""SqliteTransactionStore ID generation, TTL, sweeps, schema reset, and publication guard tests."""

import json
import logging
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from mdrefit.backend import (
    ApplyStatus,
    EditId,
    FileChangeStats,
    PreviewMode,
    TransactionStatus,
)
from mdrefit.domain.intents import Remove, Update, UpdateScope
from mdrefit.domain.paths import VfsPath
from mdrefit.engine import (
    CommittedTransaction,
    PendingTransaction,
)
from mdrefit.errors import (
    CommitError,
    InputErrorCode,
    Reason,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from mdrefit.persistence import normalize_utc
from mdrefit.persistence import store as history
from mdrefit.persistence.store import (
    SCHEMA_VERSION,
    SqliteTransactionStore,
)
from mdrefit.storage.batch import FileBatch, PhysicalEvidence
from mdrefit.storage.filesystem import FileSystem
from mdrefit.storage.locks import WorkspaceLock
from mdrefit.storage.roots import state_db_path
from tests.assertions import raises_input, raises_storage, raises_transaction
from tests.backend.support import inspect_edit, plan, prepare

from .store_helpers import blob_count as _blob_count
from .store_helpers import body_update as _body_update
from .store_helpers import build_backend
from .store_helpers import build_store as _make_store
from .store_helpers import row_count as _row_count
from .store_helpers import write_text as _write_text


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    _write_text(root / "doc.md", "# Guide\n\nalpha\n")
    return root


def test_id_collision_retry_exhaustion_and_retained_undo(ws: Path) -> None:
    """IDs remain occupied after undo until collection."""
    op = _body_update()

    # Track actual ID-generator attempts to prove retries happen up to 16 times.
    generated = [
        "00000001",
        "00000001",
        "00000002",
        *(["00000001", "00000002"] * 8),
    ]
    attempts = 0

    def next_id() -> EditId:
        nonlocal attempts
        value = generated[attempts]
        attempts += 1
        return EditId(value)

    store = SqliteTransactionStore(
        ws,
        id_generator=next_id,
    )
    backend = build_backend(ws, store)

    first = prepare(backend, op)
    assert attempts == 1
    assert first.edit_id == EditId("00000001")
    assert first.mode is PreviewMode.PREVIEW
    assert not (ws / ".mdrefit").exists()
    assert store.db_path == state_db_path()

    second = prepare(backend, op)
    assert attempts == 3  # 1 colliding "00000001" + 1 fresh "00000002"
    assert second.edit_id == EditId("00000002")

    with raises_storage(StorageErrorCode.STORE_ERROR):
        prepare(backend, op)
    assert attempts == 3 + 16

    applied = backend.apply(first.edit_id)
    assert applied.status is ApplyStatus.APPLIED
    assert applied.stats == FileChangeStats(modified=1)
    assert applied.replacements == 1

    undone = backend.undo(first.edit_id)
    assert undone.status is ApplyStatus.UNDONE
    assert undone.stats == FileChangeStats(modified=1)
    assert undone.replacements == 1
    assert _row_count(store.db_path, first.edit_id) == 1
    assert isinstance(store.require(first.edit_id)[1], PendingTransaction)

    # Repeating undo keeps the same retained review.
    noop = backend.undo(first.edit_id)
    assert noop.status is ApplyStatus.NOOP
    assert noop.stats == FileChangeStats()
    assert noop.warnings == ()


def test_schema_version_reset_and_fail_closed_when_busy(
    ws: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Reset requires an available or borrowed lock for every flagged root."""
    db = tmp_path / "state.db"
    store = _make_store(ws, db_path=db)
    backend = build_backend(ws, store)
    first = prepare(backend, _body_update())

    with closing(sqlite3.connect(db)) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
        conn.commit()
    with caplog.at_level(logging.WARNING):
        reopened = _make_store(ws, db_path=db)
    assert reopened.list_records() == ()
    assert _row_count(db, first.edit_id) == 0
    assert any("mismatch" in rec.message for rec in caplog.records)

    # A live writer blocks reset. Its stale flag alone does not.
    second = prepare(build_backend(ws, reopened), _body_update())
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET busy = 1 WHERE edit_id = ?", (str(second.edit_id),)
        )
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        conn.commit()
    with (
        WorkspaceLock(ws),
        raises_storage(StorageErrorCode.STORE_ERROR, match=r"state\.db"),
    ):
        _make_store(ws, db_path=db)
    with WorkspaceLock(ws) as held:
        reset = SqliteTransactionStore(ws, db_path=db, held_lock=held)
    assert reset.list_records() == ()
    assert _row_count(db, second.edit_id) == 0


def test_corrupt_jsonb_payload_raises_store_error(ws: Path) -> None:
    """Tampered or unknown-field JSONB rows fail closed with StorageError(STORE_ERROR)."""
    store = _make_store(ws)
    res = prepare(build_backend(ws, store), _body_update())
    with closing(sqlite3.connect(store.db_path)) as conn:
        raw = json.loads(
            conn.execute(
                "SELECT json(payload) FROM transactions WHERE edit_id = ?",
                (str(res.edit_id),),
            ).fetchone()[0]
        )
        raw["unexpected_field"] = 1
        conn.execute(
            "UPDATE transactions SET payload = jsonb(?) WHERE edit_id = ?",
            (json.dumps(raw), str(res.edit_id)),
        )
        conn.commit()
    with raises_storage(StorageErrorCode.STORE_ERROR):
        store.require(res.edit_id)


def _exec_sql(db_path: Path, sql: str, *params: object) -> None:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(sql, params)
        conn.commit()


@pytest.mark.parametrize(
    ("sql", "checks_single_row"),
    [
        pytest.param(
            "UPDATE transactions SET created_at = X'deadbeef' WHERE edit_id = ?",
            False,
            id="created_at",
        ),
        pytest.param(
            "UPDATE transactions SET updated_at = X'deadbeef' WHERE edit_id = ?",
            True,
            id="updated_at",
        ),
    ],
)
def test_corrupt_blob_timestamp_raises_store_error(
    ws: Path, sql: str, checks_single_row: bool
) -> None:
    """Corrupt BLOB timestamps fail closed with StorageError(STORE_ERROR)."""
    store = _make_store(ws)
    res = prepare(build_backend(ws, store), _body_update())
    _exec_sql(store.db_path, sql, str(res.edit_id))

    if checks_single_row:
        with raises_storage(StorageErrorCode.STORE_ERROR, match="timestamp"):
            store.require(res.edit_id)
        with raises_storage(StorageErrorCode.STORE_ERROR, match="timestamp"):
            store.begin_undo(res.edit_id)

    with raises_storage(StorageErrorCode.STORE_ERROR, match="timestamp"):
        store.list_records()


@pytest.mark.parametrize(
    "sql",
    [
        pytest.param(
            "UPDATE transactions SET busy = 1, uncertain_paths = X'5b5d' WHERE edit_id = ?",
            id="uncertain-paths-blob",
        ),
        pytest.param(
            "UPDATE transactions SET busy = 1, uncertain_paths = 123 WHERE edit_id = ?",
            id="uncertain-paths-int",
        ),
    ],
)
def test_corrupt_uncertain_paths_raises_store_error(ws: Path, sql: str) -> None:
    """Non-string uncertain_paths cells fail closed in both require (when busy) and list_records."""
    store = _make_store(ws)
    res = prepare(build_backend(ws, store), _body_update())
    _exec_sql(store.db_path, sql, str(res.edit_id))

    with raises_storage(StorageErrorCode.STORE_ERROR, match="uncertain_paths"):
        store.require(res.edit_id)
    with raises_storage(StorageErrorCode.STORE_ERROR, match="uncertain_paths"):
        store.list_records()


@pytest.mark.parametrize(
    ("sql", "match"),
    [
        pytest.param(
            "UPDATE transactions SET workspace_root = X'dead' WHERE edit_id = ?",
            "workspace_root",
            id="workspace-root-blob",
        ),
        pytest.param(
            "UPDATE transactions SET busy = 2 WHERE edit_id = ?",
            "busy",
            id="busy-non-bool-int",
        ),
        pytest.param(
            "UPDATE transactions SET busy = 'yes' WHERE edit_id = ?",
            "busy",
            id="busy-string",
        ),
        pytest.param(
            "UPDATE transactions SET diff_stats = X'dead' WHERE edit_id = ?",
            "diff_stats",
            id="diff-stats-blob",
        ),
    ],
)
def test_list_records_rejects_corrupt_summary_columns(
    ws: Path, sql: str, match: str
) -> None:
    """list_records rejects non-string metadata columns and non-binary busy flags."""
    store = _make_store(ws)
    res = prepare(build_backend(ws, store), _body_update())
    _exec_sql(store.db_path, sql, str(res.edit_id))

    with raises_storage(StorageErrorCode.STORE_ERROR, match=match):
        store.list_records()


def test_store_init_translates_db_path_resolve_os_error(
    ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SqliteTransactionStore translates db_path resolution OSError to STORE_ERROR."""
    db_path = ws / "custom-state.db"
    real_resolve = Path.resolve

    def fail_resolve(self: Path, strict: bool = False) -> Path:
        if self == db_path:
            raise OSError("symlink loop on state.db")
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fail_resolve)

    with raises_storage(StorageErrorCode.STORE_ERROR, match="Invalid state database"):
        SqliteTransactionStore(ws, db_path=db_path)


def test_store_connection_translates_permission_error(
    ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Raw OSError from SQLite connect translates to StorageError(STORE_ERROR)."""
    store = _make_store(ws)
    pending, _ = plan(FileSystem(ws), (_body_update(),))

    def fail_connect(*_args: object, **_kwargs: object) -> sqlite3.Connection:
        raise PermissionError("state db denied")

    monkeypatch.setattr(sqlite3, "connect", fail_connect)

    with raises_storage(StorageErrorCode.STORE_ERROR):
        store.list_records()
    with raises_storage(StorageErrorCode.STORE_ERROR):
        store.register(pending, diff_stats="+1 -1")


def test_ttl_pure_reads_opportunistic_sweep_and_gc_guards(tmp_path: Path) -> None:
    """Old reviews stay readable until collection. Active writers protect only flagged rows."""
    ws = tmp_path / "ws"
    other = tmp_path / "other"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    _write_text(other / "doc.md", "# Guide\n\nalpha\n")
    now = [datetime(2026, 12, 1, 12, 0, tzinfo=UTC)]
    store = _make_store(ws, clock=lambda: now[0])
    backend = build_backend(ws, store)
    old = prepare(backend, _body_update())

    now[0] += timedelta(days=2)
    assert isinstance(store.require(old.edit_id)[1], PendingTransaction)
    assert store.get_if_present(old.edit_id) == store.require(old.edit_id)[1]
    assert _row_count(store.db_path, old.edit_id) == 1

    # Registration sweeps the active workspace only under normal size conditions.
    other_backend = build_backend(other, _make_store(other, clock=lambda: now[0]))
    other_edit = prepare(other_backend, _body_update())
    fresh = prepare(backend, _body_update())
    assert _row_count(store.db_path, old.edit_id) == 0
    assert [row.edit_id for row in backend.list_records()] == [fresh.edit_id]
    assert {row.edit_id for row in backend.list_records(all_workspaces=True)} == {
        fresh.edit_id,
        other_edit.edit_id,
    }

    with raises_input(InputErrorCode.INVALID_OPERATION):
        backend.sweep_expired(older_than=timedelta(seconds=-1))
    # Recent incomplete rows age like other entries. A live publisher protects them even at zero.
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute(
            "UPDATE transactions SET busy = 1 WHERE edit_id = ?", (str(fresh.edit_id),)
        )
        conn.commit()
    assert backend.sweep_expired() == 0
    with WorkspaceLock(ws):
        assert backend.sweep_expired(older_than=timedelta(0)) == 0
        assert backend.sweep_expired(older_than=timedelta(0), all_workspaces=True) == 1
        assert _row_count(store.db_path, other_edit.edit_id) == 0
    assert backend.sweep_expired(older_than=timedelta(0), compact=True) == 1
    assert _row_count(store.db_path, fresh.edit_id) == 0


def test_verified_rollback_clears_busy_before_publication(
    ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_store = _make_store(ws)
    first = prepare(build_backend(ws, raw_store), _body_update())

    def fail_publish(_self: FileSystem, _batch: FileBatch) -> PhysicalEvidence:
        raise CommitError("rolled back cleanly")

    with monkeypatch.context() as mp:
        mp.setattr(FileSystem, "publish", fail_publish)
        with pytest.raises(CommitError, match="rolled back cleanly"):
            build_backend(ws, raw_store).apply(first.edit_id)
    assert raw_store.list_records()[0].busy is False


def test_unexpected_completion_failure_retains_busy_after_publication(ws: Path) -> None:
    store = _make_store(ws)
    backend = build_backend(ws, store)
    pending = prepare(backend, _body_update())

    with (
        patch.object(
            store, "_finish_publication", side_effect=RuntimeError("completion failed")
        ),
        raises_transaction(TransactionCode.EDIT_INCOMPLETE) as failed,
    ):
        backend.apply(pending.edit_id)
    assert isinstance(failed.value.__cause__, RuntimeError)
    assert (ws / "doc.md").read_bytes() == b"# Guide\n\nbeta\n"
    (summary,) = store.list_records()
    assert summary.edit_id == pending.edit_id
    assert summary.busy is True
    assert summary.status is TransactionStatus.PENDING


def test_store_sweep_expired_ttl_none_and_zero_timedelta(
    ws: Path, tmp_path: Path
) -> None:
    """A disabled age policy keeps flagged and ordinary entries until explicit collection."""
    now = [datetime(2026, 12, 1, 12, 0, tzinfo=UTC)]
    db = tmp_path / "state" / "no_ttl.db"
    no_ttl_store = _make_store(ws, db_path=db, clock=lambda: now[0], ttl=None)
    be = build_backend(ws, no_ttl_store)
    kept = prepare(be, _body_update())
    busy_res = prepare(
        be,
        Update(
            target=VfsPath.parse("doc.md/# Guide"),
            scope=UpdateScope.HEADING,
            old="Guide",
            new="Manual",
        ),
    )
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET busy = 1 WHERE edit_id = ?",
            (str(busy_res.edit_id),),
        )
        conn.commit()
    assert no_ttl_store.sweep_expired() == 0
    assert no_ttl_store.sweep_expired(older_than=timedelta.max) == 0
    assert _row_count(db, kept.edit_id) == 1
    assert _row_count(db, busy_res.edit_id) == 1

    assert no_ttl_store.sweep_expired(older_than=timedelta(0)) == 2
    assert _row_count(db, kept.edit_id) == 0


def test_store_reset_schema_fails_closed_on_non_empty_unrecognized_table(
    ws: Path,
    tmp_path: Path,
) -> None:
    """Schema version mismatch fails closed when an unrecognized transactions table has rows."""
    legacy_db = tmp_path / "state" / "legacy.db"
    legacy_db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(legacy_db)) as conn:
        conn.execute(
            "CREATE TABLE transactions (edit_id TEXT PRIMARY KEY, is_busy INT)"
        )
        conn.execute("INSERT INTO transactions VALUES ('0123abcd', 1)")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
        conn.commit()
    with raises_storage(StorageErrorCode.STORE_ERROR):
        _make_store(ws, db_path=legacy_db)


def test_store_reset_schema_allows_empty_unrecognized_table(
    ws: Path,
    tmp_path: Path,
) -> None:
    """Empty unrecognized transactions table resets cleanly without raising OperationalError."""
    legacy_db = tmp_path / "state" / "empty_legacy.db"
    legacy_db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(legacy_db)) as conn:
        conn.execute(
            "CREATE TABLE transactions (edit_id TEXT PRIMARY KEY, is_busy INT)"
        )
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
        conn.commit()
    store = _make_store(ws, db_path=legacy_db)
    assert store.list_records() == ()


def test_store_publication_wraps_sqlite_error_on_undo(ws: Path, tmp_path: Path) -> None:
    """sqlite3.Error raised during guard.complete_undo() is wrapped as StorageError(STORE_ERROR)."""
    drop_db = tmp_path / "state" / "drop.db"
    drop_store = _make_store(ws, db_path=drop_db)
    dropped = prepare(build_backend(ws, drop_store), _body_update())
    _, pending = drop_store.require(dropped.edit_id)
    assert isinstance(pending, PendingTransaction)
    with drop_store.publication(dropped.edit_id) as guard:
        with closing(sqlite3.connect(drop_db)) as conn:
            conn.execute("DROP TABLE transactions")
            conn.commit()
        with raises_storage(StorageErrorCode.STORE_ERROR):
            guard.complete_undo(pending)


def test_failed_pre_publish_apply_preserves_updated_at(
    ws: Path, tmp_path: Path
) -> None:
    """Failed pre-publish apply restores original updated_at without extending TTL."""
    db = tmp_path / "state" / "ttl.db"
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    store = SqliteTransactionStore(ws, db_path=db, clock=lambda: now)
    backend = build_backend(ws, store)
    prepared = prepare(backend, _body_update())
    before_row = store.list_records(workspace_root=store.workspace_root)[0]

    # Advance clock and cause pre-publish FILE_CHANGED conflict.
    now = now + timedelta(hours=6)
    _write_text(ws / "doc.md", "# Guide\n\nExternal change\n")
    with raises_transaction(TransactionCode.FILE_CHANGED):
        backend.apply(prepared.edit_id)

    after_row = store.list_records(workspace_root=store.workspace_root)[0]
    assert after_row.updated_at == before_row.updated_at
    assert not after_row.busy


def test_store_register_fails_immediately_on_non_pk_integrity_error(
    ws: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected insert neither retries nor evicts recent history."""
    db = tmp_path / "state" / "integrity.db"
    calls = 0

    def counting_id() -> EditId:
        nonlocal calls
        calls += 1
        return EditId(f"{calls:08x}")

    store = SqliteTransactionStore(ws, db_path=db, id_generator=counting_id)
    backend = build_backend(ws, store)
    first = prepare(backend, _body_update())
    monkeypatch.setattr(history, "_HISTORY_TARGET_BYTES", 1)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "CREATE TRIGGER reject_insert BEFORE INSERT ON transactions "
            "BEGIN SELECT RAISE(ABORT, 'custom constraint'); END;"
        )
        conn.commit()
    with raises_storage(StorageErrorCode.STORE_ERROR):
        prepare(backend, _body_update())
    assert calls == 2
    assert inspect_edit(backend, first.edit_id).edit_id == first.edit_id


def test_commit_refreshes_status_totals_across_restart(tmp_path: Path) -> None:
    _write_text(tmp_path / "doc.md", "# Guide\n\nalpha\n")
    store = _make_store(tmp_path)
    backend = build_backend(tmp_path, store)
    review = prepare(backend, _body_update())
    _, pending = store.require(review.edit_id)
    assert isinstance(pending, PendingTransaction)
    edit_id, _ = store.register(pending, diff_stats="+0 -0")
    pending_summary = next(
        row for row in store.list_records() if row.edit_id == edit_id
    )
    assert pending_summary.status is TransactionStatus.PENDING
    assert pending_summary.diff_stats == "+0 -0"
    backend.apply(edit_id)
    reopened = _make_store(tmp_path)
    committed = next(row for row in reopened.list_records() if row.edit_id == edit_id)
    assert committed.status is TransactionStatus.COMMITTED
    assert committed.diff_stats == "+1 -1"


@pytest.mark.parametrize(
    ("ordinal", "data"),
    [(1, b"\x00"), (0, 1)],
    ids=["missing-first-ordinal", "integer-instead-of-blob"],
)
def test_invalid_blob_row_blocks_apply(
    tmp_path: Path, ordinal: int, data: bytes | int
) -> None:
    asset = tmp_path / "asset.bin"
    asset.write_bytes(b"\x00")
    store = _make_store(tmp_path)
    backend = build_backend(tmp_path, store)
    pending = prepare(backend, Remove(target=VfsPath.parse("asset.bin")))
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute(
            "UPDATE payload_blobs SET ordinal = ?, data = ? WHERE edit_id = ?",
            (ordinal, data, str(pending.edit_id)),
        )
        conn.commit()
    with raises_storage(StorageErrorCode.STORE_ERROR):
        backend.apply(pending.edit_id)
    assert asset.read_bytes() == b"\x00"


def test_query_keeps_status_when_gc_collects_a_loaded_edit(tmp_path: Path) -> None:
    """A query already in progress sees its snapshot. The next one sees expiration."""
    (tmp_path / "doc.md").write_text("# Guide\nalpha\n", encoding="utf-8")
    store = _make_store(tmp_path)
    backend = build_backend(tmp_path, store)
    edit_id = prepare(backend, _body_update()).edit_id
    backend.undo(edit_id)
    require_for_query = store.require_for_query

    def load_then_collect(ref: EditId, *, need_undo_history: bool) -> object:
        loaded = require_for_query(ref, need_undo_history=need_undo_history)
        assert store.sweep_expired(older_than=timedelta(0)) == 1
        return loaded

    with patch.object(store, "require_for_query", side_effect=load_then_collect):
        assert inspect_edit(backend, edit_id, select=".status").items == ("undone",)
    with raises_transaction(TransactionCode.EDIT_EXPIRED):
        inspect_edit(backend, edit_id, select=".status")


def test_payload_blobs_retained_on_pending_undo_until_gc(tmp_path: Path) -> None:
    """Pending and repeated undo leave the review intact without decoding it."""
    ws = tmp_path / "ws"
    ws.mkdir()
    blob_path = ws / "asset.bin"
    blob_path.write_bytes(b"\x00\x01\x02binary")
    db = tmp_path / "state" / "blobs.db"
    store = SqliteTransactionStore(ws, db_path=db)
    backend = build_backend(ws, store)

    pending = prepare(backend, Remove(target=VfsPath.parse("asset.bin")))
    _, original = store.require(pending.edit_id)
    with patch.object(history, "decode_record", wraps=history.decode_record) as decode:
        assert backend.undo(pending.edit_id).status is ApplyStatus.UNDONE
        assert backend.undo(pending.edit_id).status is ApplyStatus.NOOP
        decode.assert_not_called()
    assert store.require(pending.edit_id) == (TransactionStatus.UNDONE, original)
    assert blob_path.read_bytes() == b"\x00\x01\x02binary"
    assert _blob_count(db, pending.edit_id) == 1
    assert store.sweep_expired(older_than=timedelta(0)) == 1
    assert _blob_count(db, pending.edit_id) == 0


def test_store_ttl_none_compact_and_absent_publication_errors(
    ws: Path, tmp_path: Path
) -> None:
    """Compaction preserves retained records and only collection invalidates old IDs."""
    db = tmp_path / "state" / "edges.db"
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    store = SqliteTransactionStore(ws, db_path=db, clock=lambda: now, ttl=None)
    backend = build_backend(ws, store)
    prepared = prepare(backend, _body_update())

    now = now + timedelta(days=365)
    assert store.sweep_expired(workspace_root=store.workspace_root, compact=True) == 0
    assert store.get_if_present(prepared.edit_id) is not None

    with (
        raises_transaction(TransactionCode.EDIT_EXPIRED),
        store.publication(EditId("deadbeef")),
    ):
        pass

    with (
        raises_transaction(TransactionCode.EDIT_INCOMPLETE),
        store.publication(prepared.edit_id) as guard,
    ):
        guard.mark_published()

    with (
        raises_transaction(TransactionCode.EDIT_INCOMPLETE),
        store.publication(prepared.edit_id),
    ):
        pass

    assert (
        store.sweep_expired(
            workspace_root=store.workspace_root, older_than=timedelta(0), compact=True
        )
        == 1
    )

    ttl_store = SqliteTransactionStore(
        ws, db_path=db, clock=lambda: now, ttl=timedelta(hours=1)
    )
    ttl_backend = build_backend(ws, ttl_store)
    exp_tx = prepare(ttl_backend, _body_update())
    now = now + timedelta(hours=2)
    with ttl_store.publication(exp_tx.edit_id):
        assert ttl_store.list_records()[0].busy
    assert ttl_store.begin_undo(exp_tx.edit_id) is TransactionStatus.PENDING
    assert ttl_store.begin_undo(exp_tx.edit_id) is TransactionStatus.UNDONE


def test_store_guard_rejects_double_finish(ws: Path, tmp_path: Path) -> None:
    """Calling complete_undo / complete_commit twice on the same guard raises RuntimeError."""
    db = tmp_path / "state" / "guard.db"
    store = SqliteTransactionStore(ws, db_path=db)
    backend = build_backend(ws, store)
    fresh_tx = prepare(backend, _body_update())
    _, fresh_rec = store.require(fresh_tx.edit_id)
    assert isinstance(fresh_rec, PendingTransaction)
    with store.publication(fresh_tx.edit_id) as guard:
        guard.complete_undo(fresh_rec)
        with pytest.raises(RuntimeError, match="already completed"):
            guard.complete_undo(fresh_rec)
        with pytest.raises(RuntimeError, match="already completed"):
            guard.complete_commit(
                CommittedTransaction(
                    steps=fresh_rec.steps,
                    stats=FileChangeStats(),
                    diff_stats="+0 -0",
                    evidence=PhysicalEvidence(),
                )
            )


@pytest.mark.parametrize(
    "corruption",
    [
        "UPDATE transactions SET edit_id = 'not-an-id'",
        "UPDATE transactions SET status = 'applying'",
        "UPDATE transactions SET updated_at = 'not-a-timestamp'",
        "UPDATE transactions SET uncertain_paths = '{bad'",
        """UPDATE transactions SET uncertain_paths = '{"not": "list"}'""",
        "UPDATE transactions SET uncertain_paths = '[123]'",
    ],
)
def test_store_list_records_rejects_corrupt_metadata_columns(
    ws: Path, corruption: str
) -> None:
    """Malformed history metadata produces a typed store error."""
    store = _make_store(ws)
    prepare(build_backend(ws, store), _body_update())
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute(corruption)
        conn.commit()
    with raises_storage(StorageErrorCode.STORE_ERROR):
        store.list_records(workspace_root=store.workspace_root)


def _delete_transactions(db: Path) -> None:
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("DELETE FROM transactions")
        conn.commit()


def test_store_lost_row_on_finish_commit_and_undo(ws: Path, tmp_path: Path) -> None:
    """Deleting a transaction row mid-publication raises STORE_ERROR on commit or undo."""
    db = tmp_path / "state" / "lost.db"
    store = SqliteTransactionStore(ws, db_path=db)
    backend = build_backend(ws, store)
    prepared = prepare(backend, _body_update())
    _, record = store.require(prepared.edit_id)
    assert isinstance(record, PendingTransaction)

    with store.publication(prepared.edit_id) as guard:
        _delete_transactions(db)
        with raises_storage(StorageErrorCode.STORE_ERROR):
            guard.complete_undo(record)

    tx2 = prepare(backend, _body_update())
    committed_payload = CommittedTransaction(
        steps=record.steps,
        stats=FileChangeStats(),
        diff_stats="+0 -0",
        evidence=PhysicalEvidence(),
    )
    with store.publication(tx2.edit_id) as guard:
        _delete_transactions(db)
        with raises_storage(StorageErrorCode.STORE_ERROR):
            guard.complete_commit(committed_payload)


def test_store_diff_stats_and_list_records_ttl_and_rowid_order(
    tmp_path: Path,
) -> None:
    """list_records persists canonical +A -R diff_stats, includes old rows, and breaks ties by rowid DESC."""
    ws = tmp_path / "ws"
    lines = "\n".join(f"line-{i:02d}" for i in range(60))
    _write_text(ws / "doc.md", f"# Guide\n\n{lines}\n")
    now = [datetime(2026, 12, 1, 12, 0, tzinfo=UTC)]
    store = _make_store(
        ws, ids=["00000002", "ffffffff", "00000001"], clock=lambda: now[0]
    )
    backend = build_backend(ws, store)

    # First edit at same timestamp (truncated preview must NOT leak "\nPreview truncated." into diff_stats).
    first = prepare(
        backend,
        _body_update("line-00", "changed-00"),
        select=".changes[].trimmed",
        max_lines=1,
    )
    assert first.diff_stats == "+1 -1"
    # Non-monotonic IDs at identical timestamp must sort by rowid DESC, not edit_id lexicographically.
    second = prepare(backend, _body_update("line-01", "changed-01"))
    third = prepare(backend, _body_update("line-02", "changed-02"))
    listed = store.list_records(workspace_root=store.workspace_root)
    assert [s.edit_id for s in listed] == [
        third.edit_id,
        second.edit_id,
        first.edit_id,
    ]
    assert [str(s.edit_id) for s in listed] == ["00000001", "ffffffff", "00000002"]
    assert all(s.diff_stats == "+1 -1" for s in listed)
    assert "\n" not in listed[2].diff_stats

    # Age and publication state do not change positions.
    now[0] += timedelta(days=2)
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute(
            "UPDATE transactions SET busy = 1 WHERE edit_id = ?",
            (str(first.edit_id),),
        )
        conn.commit()
    after_ttl = store.list_records(workspace_root=store.workspace_root)
    assert [s.edit_id for s in after_ttl] == [
        third.edit_id,
        second.edit_id,
        first.edit_id,
    ]
    assert after_ttl[-1].busy is True
    # Status does not trigger collection.
    assert _row_count(store.db_path, second.edit_id) == 1


def test_backend_undo_translates_toctou_file_changed_to_undo_file_changed(
    ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R03: pre-write FILE_CHANGED during undo publication translates to UNDO_FILE_CHANGED."""
    store = _make_store(ws)
    backend = build_backend(ws, store)
    prepared = prepare(backend, _body_update())
    backend.apply(prepared.edit_id)

    applied_bytes = (ws / "doc.md").read_bytes()

    def fail_undo_publish(_self: FileSystem, _batch: FileBatch) -> PhysicalEvidence:
        raise TransactionError(
            TransactionCode.FILE_CHANGED,
            "external change right before undo write",
            reason=Reason.MODIFIED,
            uncertain_paths=("doc.md",),
        )

    with monkeypatch.context() as mp:
        mp.setattr(FileSystem, "publish", fail_undo_publish)
        with raises_transaction(
            TransactionCode.UNDO_FILE_CHANGED, reason=Reason.MODIFIED
        ) as error:
            backend.undo(prepared.edit_id)
    assert error.value.uncertain_paths == ("doc.md",)
    assert (ws / "doc.md").read_bytes() == applied_bytes
    assert store.list_records()[0].status is TransactionStatus.COMMITTED


def test_transactions_readable_view_formats_jsonb_and_timestamps(
    ws: Path,
    tmp_path: Path,
) -> None:
    """`transactions_readable` exposes pretty-printed JSONB payload and readable local timestamps."""
    store = _make_store(ws, db_path=tmp_path / "state.db")
    backend = build_backend(ws, store)
    prepared = prepare(backend, _body_update())
    with closing(sqlite3.connect(store.db_path)) as conn:
        row = conn.execute(
            "SELECT edit_id, created_at, updated_at, uncertain_paths, payload "
            "FROM transactions_readable"
        ).fetchone()
    assert row is not None
    edit_id, created_at, updated_at, uncertain_paths, payload = row
    assert edit_id == str(prepared.edit_id)
    assert len(created_at) == 19
    assert "T" not in created_at
    assert len(updated_at) == 19
    assert "T" not in updated_at
    assert uncertain_paths == "[]"
    assert "\n" in payload
    assert json.loads(payload)["k"] == "pending"


def test_transactions_readable_orders_by_raw_utc_timestamp(
    ws: Path,
    tmp_path: Path,
) -> None:
    """`transactions_readable` orders by transactions.created_at rather than the truncated local alias."""
    store = _make_store(ws, db_path=tmp_path / "state.db")
    backend = build_backend(ws, store)
    first = prepare(backend, _body_update())
    second = prepare(backend, _body_update())
    # Put an earlier sub-second timestamp on the higher rowid so ordering by
    # the truncated local-time alias (tie -> rowid DESC) would return second first.
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute(
            "UPDATE transactions SET created_at = ? WHERE edit_id = ?",
            ("2026-12-01T12:00:00.900000+00:00", str(first.edit_id)),
        )
        conn.execute(
            "UPDATE transactions SET created_at = ? WHERE edit_id = ?",
            ("2026-12-01T12:00:00.100000+00:00", str(second.edit_id)),
        )
        conn.commit()
        rows = conn.execute("SELECT edit_id FROM transactions_readable").fetchall()
    assert [row[0] for row in rows] == [str(first.edit_id), str(second.edit_id)]


def test_global_pressure_prunes_old_before_recent_and_skips_active_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    other = tmp_path / "other"
    for root in (ws, other):
        _write_text(root / "doc.md", "# Guide\n\nalpha\n")
    now = datetime(2026, 12, 1, tzinfo=UTC)
    store = _make_store(ws, clock=lambda: now)
    other_store = _make_store(other, clock=lambda: now)
    other_backend = build_backend(other, other_store)
    old = prepare(other_backend, _body_update())
    now += timedelta(days=2)
    recent = prepare(build_backend(ws, store), _body_update())
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute(
            "UPDATE transactions SET busy = 1 WHERE edit_id = ?", (old.edit_id,)
        )
        conn.commit()
    monkeypatch.setattr(history, "_HISTORY_TARGET_BYTES", 1)
    with WorkspaceLock(other):
        registered = prepare(build_backend(ws, store), _body_update())
        assert registered.warnings
        assert _row_count(store.db_path, recent.edit_id) == 0
        assert _row_count(store.db_path, old.edit_id) == 1
    monkeypatch.setattr(history, "_HISTORY_TARGET_BYTES", 1 << 30)
    assert other_store.sweep_expired(workspace_root=other_store.workspace_root) == 1
    assert _row_count(store.db_path, registered.edit_id) == 1
    assert (other / "doc.md").read_text(encoding="utf-8") == "# Guide\n\nalpha\n"


def test_old_global_history_satisfies_pressure_without_recent_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    other = tmp_path / "other"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    other.mkdir()
    (other / "asset.bin").write_bytes(b"\x00" * 100_000)
    now = datetime(2026, 12, 1, tzinfo=UTC)
    store = _make_store(ws, clock=lambda: now)
    other_store = _make_store(other, clock=lambda: now)
    old = prepare(
        build_backend(other, other_store), Remove(target=VfsPath.parse("asset.bin"))
    )
    now += timedelta(days=2)
    backend = build_backend(ws, store)
    fresh = prepare(backend, _body_update())
    assert _row_count(store.db_path, old.edit_id) == 1
    monkeypatch.setattr(history, "_HISTORY_TARGET_BYTES", 50_000)
    registered = prepare(backend, _body_update())
    assert not registered.warnings
    assert _row_count(store.db_path, old.edit_id) == 0
    assert _row_count(store.db_path, fresh.edit_id) == 1


def test_registration_borrows_lock_to_collect_incomplete_history(
    ws: Path,
) -> None:
    now = datetime(2026, 12, 1, tzinfo=UTC)
    lock = WorkspaceLock(ws)
    store = SqliteTransactionStore(ws, clock=lambda: now, held_lock=lock)
    backend = build_backend(ws, store)
    preview = prepare(backend, _body_update())
    _, pending = store.require(preview.edit_id)
    assert isinstance(pending, PendingTransaction)
    with (
        lock,
        raises_transaction(TransactionCode.EDIT_INCOMPLETE),
        store.publication(preview.edit_id) as guard,
    ):
        guard.mark_published()
    now += timedelta(days=2)
    with lock:
        edit_id, warnings = store.register(pending, diff_stats="+1 -1")
        assert store.list_records()[0].edit_id == edit_id
    assert warnings == ()
    assert store.get_if_present(preview.edit_id) is None


def test_size_collection_counts_binary_and_ignores_free_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    other = tmp_path / "other"
    for root in (ws, other):
        _write_text(root / "doc.md", "# Guide\n\nalpha\n")
    (other / "asset.bin").write_bytes(b"\x00" * 100_000)
    store = _make_store(ws)
    other_backend = build_backend(other, _make_store(other))
    old = prepare(other_backend, Remove(target=VfsPath.parse("asset.bin")))
    backend = build_backend(ws, store)
    monkeypatch.setattr(history, "_HISTORY_TARGET_BYTES", 50_000)
    fresh = prepare(backend, _body_update())
    assert fresh.warnings
    assert _row_count(store.db_path, old.edit_id) == 0
    assert store.db_path.stat().st_size > 50_000
    another = prepare(backend, _body_update())
    assert not another.warnings
    assert _row_count(store.db_path, fresh.edit_id) == 1


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(
            datetime(2026, 6, 1, 12, 0, 0),  # noqa: DTZ001
            datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC),
            id="naive",
        ),
        pytest.param(
            datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC),
            datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC),
            id="utc",
        ),
        pytest.param(
            datetime(
                2026, 6, 1, 14, 30, 0, tzinfo=timezone(timedelta(hours=2, minutes=30))
            ),
            datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC),
            id="offset",
        ),
    ],
)
def test_normalize_utc_converts_naive_and_offset_timestamps(
    value: datetime, expected: datetime
) -> None:
    """normalize_utc attaches UTC to naive timestamps and converts aware offsets to UTC."""
    result = normalize_utc(value)
    assert result == expected
    assert result.tzinfo is UTC


def test_schema_19_disposable_reset_to_schema_20(
    ws: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Opening a disposable Schema 19 DB resets cleanly to SCHEMA_VERSION 20 with applied_seq."""
    assert SCHEMA_VERSION == 20
    db = tmp_path / "schema19.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            """
            CREATE TABLE transactions (
                edit_id TEXT PRIMARY KEY,
                workspace_root TEXT NOT NULL,
                status TEXT NOT NULL,
                busy INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                uncertain_paths TEXT NOT NULL,
                diff_stats TEXT NOT NULL DEFAULT '',
                payload BLOB NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO transactions VALUES "
            "('00000001', 'ws', 'pending', 0, '2026-01-01T00:00:00+00:00', "
            "'2026-01-01T00:00:00+00:00', '[]', '+1 -1', jsonb('{}'))"
        )
        conn.execute("PRAGMA user_version = 19")
        conn.commit()

    with caplog.at_level(logging.WARNING):
        store = SqliteTransactionStore(ws, db_path=db)
    assert store.list_records() == ()
    assert any("19 != 20" in rec.message for rec in caplog.records)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        cols = {
            row[1] for row in conn.execute("PRAGMA table_info(transactions)").fetchall()
        }
    assert "applied_seq" in cols


def test_applied_seq_check_and_unique_constraints(ws: Path, tmp_path: Path) -> None:
    """SQLite enforces committed<->applied_seq CHECK, positive applied_seq CHECK, and UNIQUE(ws, seq)."""
    db = tmp_path / "constraints.db"
    store = _make_store(ws, db_path=db, ids=["00000001", "00000002"])
    backend = build_backend(ws, store)
    e1 = prepare(backend, _body_update("alpha", "beta")).edit_id
    backend.apply(e1)
    e2 = prepare(backend, _body_update("beta", "gamma")).edit_id

    with closing(sqlite3.connect(db)) as conn:
        # Committed with NULL applied_seq -> CHECK failure.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE transactions SET applied_seq = NULL WHERE edit_id = ?",
                (str(e1),),
            )
        # Non-committed with non-NULL applied_seq -> CHECK failure.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE transactions SET applied_seq = 5 WHERE edit_id = ?",
                (str(e2),),
            )
        # Non-positive applied_seq -> CHECK failure.
        for bad_seq in (0, -1):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE transactions SET applied_seq = ? WHERE edit_id = ?",
                    (bad_seq, str(e1)),
                )
        # Duplicate (workspace_root, applied_seq) -> UNIQUE failure.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE transactions SET status = 'committed', applied_seq = 1 WHERE edit_id = ?",
                (str(e2),),
            )


def _set_row(
    db: Path,
    edit_id: EditId,
    *,
    updated_at: datetime | None = None,
    busy: int | None = None,
) -> None:
    with closing(sqlite3.connect(db)) as conn:
        if updated_at is not None:
            conn.execute(
                "UPDATE transactions SET updated_at = ? WHERE edit_id = ?",
                (normalize_utc(updated_at).isoformat(), str(edit_id)),
            )
        if busy is not None:
            conn.execute(
                "UPDATE transactions SET busy = ? WHERE edit_id = ?",
                (busy, str(edit_id)),
            )
        conn.commit()


def _commit_chain(
    ws: Path,
    db: Path,
    clock_box: list[datetime],
    count: int,
    *,
    ids: list[str],
) -> tuple[SqliteTransactionStore, list[EditId]]:
    _write_text(ws / "doc.md", "# Guide\n\nstep0\n")
    store = _make_store(ws, db_path=db, ids=ids, clock=lambda: clock_box[0])
    backend = build_backend(ws, store)
    committed_ids: list[EditId] = []
    for idx in range(count):
        eid = prepare(backend, _body_update(f"step{idx}", f"step{idx + 1}")).edit_id
        backend.apply(eid)
        committed_ids.append(eid)
    return store, committed_ids


def test_r03_age_gc_suffix_closed_committed_chains_and_independent_non_committed(
    tmp_path: Path,
) -> None:
    """R03: age GC collects oldest committed prefix per workspace, stops at recent/busy-unheld, and leaves non-committed/other workspaces independent."""
    t0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    old_ts = t0 - timedelta(days=3)
    recent_ts = t0 - timedelta(hours=1)
    now = [t0]
    db = tmp_path / "r03_age.db"

    # Case 1: old [1], recent [2] -> deletes 1, keeps 2.
    ws1 = tmp_path / "ws1"
    s1, (c1, c2) = _commit_chain(ws1, db, now, 2, ids=["10000001", "10000002"])
    _set_row(db, c1, updated_at=old_ts)
    _set_row(db, c2, updated_at=recent_ts)
    assert s1.sweep_expired(workspace_root=s1.workspace_root) == 1
    assert (_row_count(db, c1), _row_count(db, c2)) == (0, 1)

    # Case 2: recent [1], old [2] -> keeps both (suffix-closed).
    ws2 = tmp_path / "ws2"
    s2, (d1, d2) = _commit_chain(ws2, db, now, 2, ids=["20000001", "20000002"])
    _set_row(db, d1, updated_at=recent_ts)
    _set_row(db, d2, updated_at=old_ts)
    assert s2.sweep_expired(workspace_root=s2.workspace_root) == 0
    assert (_row_count(db, d1), _row_count(db, d2)) == (1, 1)

    # Case 3: old [1], recent [2] (protected middle), old [3] -> deletes 1, keeps 2 & 3.
    ws3 = tmp_path / "ws3"
    s3, (m1, m2, m3) = _commit_chain(
        ws3, db, now, 3, ids=["30000001", "30000002", "30000003"]
    )
    _set_row(db, m1, updated_at=old_ts)
    _set_row(db, m2, updated_at=recent_ts)
    _set_row(db, m3, updated_at=old_ts)
    assert s3.sweep_expired(workspace_root=s3.workspace_root) == 1
    assert (_row_count(db, m1), _row_count(db, m2), _row_count(db, m3)) == (0, 1, 1)

    # Case 4: busy-unheld [1] blocks [2]; old [1] before busy-unheld [2] deletes [1] and keeps [2],[3].
    ws4 = tmp_path / "ws4"
    s4, (b1, b2, b3) = _commit_chain(
        ws4, db, now, 3, ids=["40000001", "40000002", "40000003"]
    )
    for eid in (b1, b2, b3):
        _set_row(db, eid, updated_at=old_ts)
    _set_row(db, b2, busy=1)
    with WorkspaceLock(ws4):
        assert s4.sweep_expired(workspace_root=s4.workspace_root) == 1
    assert (_row_count(db, b1), _row_count(db, b2), _row_count(db, b3)) == (0, 1, 1)
    with WorkspaceLock(ws4):
        assert s4.sweep_expired(workspace_root=s4.workspace_root) == 0
    assert (_row_count(db, b2), _row_count(db, b3)) == (1, 1)

    # Case 5: pending and undone rows collect independently while committed suffix stays protected.
    ws5 = tmp_path / "ws5"
    _write_text(ws5 / "doc.md", "# Guide\n\nstep0\n")
    s5 = _make_store(
        ws5,
        db_path=db,
        ids=["50000001", "50000002", "50000003", "50000004"],
        clock=lambda: now[0],
    )
    be5 = build_backend(ws5, s5)
    k1 = prepare(be5, _body_update("step0", "step1")).edit_id
    be5.apply(k1)
    k2 = prepare(be5, _body_update("step1", "step2")).edit_id
    be5.apply(k2)
    pend = prepare(be5, _body_update("step2", "step3")).edit_id
    undone_id = prepare(be5, _body_update("step2", "step4")).edit_id
    be5.undo(undone_id)
    _set_row(db, k1, updated_at=recent_ts)
    _set_row(db, k2, updated_at=old_ts)
    _set_row(db, pend, updated_at=old_ts)
    _set_row(db, undone_id, updated_at=old_ts)
    assert s5.sweep_expired(workspace_root=s5.workspace_root) == 2
    assert (
        _row_count(db, k1),
        _row_count(db, k2),
        _row_count(db, pend),
        _row_count(db, undone_id),
    ) == (1, 1, 0, 0)

    # Case 6: independent workspaces in global sweep (ws2 & locked ws4 stay protected while ws6 old commits sweep).
    ws6 = tmp_path / "ws6"
    s6, (g1, g2) = _commit_chain(ws6, db, now, 2, ids=["60000001", "60000002"])
    _set_row(db, g1, updated_at=old_ts)
    _set_row(db, g2, updated_at=old_ts)
    with WorkspaceLock(ws4):
        assert s6.sweep_expired(workspace_root=None) == 2
    assert (_row_count(db, g1), _row_count(db, g2)) == (0, 0)
    assert (_row_count(db, d1), _row_count(db, d2)) == (1, 1)
    assert (_row_count(db, b2), _row_count(db, b3)) == (1, 1)


def test_r03_size_pressure_gc_suffix_closed_busy_barrier_and_true_recency_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R03: size-pressure GC preserves committed suffixes, stops at busy-unheld rows, and counts true recency."""
    t0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    old_ts = t0 - timedelta(days=3)
    recent_ts = t0 - timedelta(hours=1)
    now = [t0]

    # Part A: recent [seq 1] protects old [seq 2] while another workspace's old row satisfies pressure.
    db_a = tmp_path / "size_a.db"
    ws_a = tmp_path / "ws_a"
    ws_other = tmp_path / "ws_other"
    _store_a, (a1, a2) = _commit_chain(ws_a, db_a, now, 2, ids=["a0000001", "a0000002"])
    _set_row(db_a, a1, updated_at=recent_ts)
    _set_row(db_a, a2, updated_at=old_ts)
    _write_text(ws_other / "doc.md", "# Guide\n\nalpha\n")
    (ws_other / "big.bin").write_bytes(b"\x00" * 100_000)
    s_other = _make_store(
        ws_other, db_path=db_a, ids=["b0000001", "b0000002"], clock=lambda: now[0]
    )
    be_other = build_backend(ws_other, s_other)
    big_old = prepare(be_other, Remove(target=VfsPath.parse("big.bin"))).edit_id
    _set_row(db_a, big_old, updated_at=old_ts)

    monkeypatch.setattr(history, "_HISTORY_TARGET_BYTES", 50_000)
    reg = prepare(be_other, _body_update("alpha", "beta"))
    assert reg.warnings == ()
    assert _row_count(db_a, big_old) == 0
    assert (_row_count(db_a, a1), _row_count(db_a, a2)) == (1, 1)

    # Part B: extreme pressure evicts [a1 (recent), a2 (old)] in seq order and counts ONLY 1 true recent edit.
    # Also add a locked workspace with busy [seq 1] + non-busy [seq 2]: neither may be evicted.
    ws_locked = tmp_path / "ws_locked"
    _, (l1, l2) = _commit_chain(ws_locked, db_a, now, 2, ids=["c0000001", "c0000002"])
    _set_row(db_a, l1, updated_at=old_ts, busy=1)
    _set_row(db_a, l2, updated_at=old_ts)
    monkeypatch.setattr(history, "_HISTORY_TARGET_BYTES", 1)
    with WorkspaceLock(ws_locked):
        # Register in ws_other (note reg is also recent, so expect 2 true recent: a1 and reg, NOT a2!).
        s_other_2 = _make_store(
            ws_other, db_path=db_a, ids=["b0000003"], clock=lambda: now[0]
        )
        res2 = prepare(
            build_backend(ws_other, s_other_2), _body_update("alpha", "gamma")
        )
    assert (_row_count(db_a, a1), _row_count(db_a, a2)) == (0, 0)
    assert (_row_count(db_a, l1), _row_count(db_a, l2)) == (1, 1)
    assert res2.warnings == (
        "History size limit removed 2 recent edit(s) across workspaces.",
    )


def test_corrupt_applied_seq_and_corrupt_later_payload_fail_closed_with_store_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Corrupt applied_seq or corrupt later committed payload fail closed with STORE_ERROR."""
    ws = tmp_path / "ws"
    _write_text(ws / "guide.md", "# Guide\n\n## Setup\n\nBody.\n")
    db = tmp_path / "corrupt.db"
    store = _make_store(ws, db_path=db, ids=["00000001", "00000002", "00000003"])
    backend = build_backend(ws, store)
    e1 = prepare(
        backend,
        Update(
            target=VfsPath.parse("guide.md/# Guide/## Setup"),
            scope=UpdateScope.HEADING,
            old="Setup",
            new="Install",
        ),
    ).edit_id
    backend.apply(e1)
    e2 = prepare(
        backend,
        Update(
            target=VfsPath.parse("guide.md/# Guide/## Install"),
            scope=UpdateScope.HEADING,
            old="Install",
            new="Bootstrap",
        ),
    ).edit_id
    backend.apply(e2)

    # 1. Corrupt later payload -> STORE_ERROR on require_for_query and load_for_undo.
    with closing(sqlite3.connect(db)) as conn:
        orig_payload = conn.execute(
            "SELECT payload FROM transactions WHERE edit_id = ?", (str(e2),)
        ).fetchone()[0]
        conn.execute(
            "UPDATE transactions SET payload = jsonb('{\"bad\":1}') WHERE edit_id = ?",
            (str(e2),),
        )
        conn.commit()
    with raises_storage(StorageErrorCode.STORE_ERROR):
        store.require_for_query(e1, need_undo_history=True)
    with raises_storage(StorageErrorCode.STORE_ERROR):
        store.load_for_undo(e1)

    # 2. Restore payload and corrupt applied_seq with text ('bad' passes SQLite > 0 CHECK!).
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET payload = ?, applied_seq = 'bad' WHERE edit_id = ?",
            (orig_payload, str(e2)),
        )
        conn.commit()
    with raises_storage(StorageErrorCode.STORE_ERROR, match="applied_seq"):
        store.require_for_query(e1, need_undo_history=True)
    with raises_storage(StorageErrorCode.STORE_ERROR, match="applied_seq"):
        store.load_for_undo(e1)
    with raises_storage(StorageErrorCode.STORE_ERROR, match="applied_seq"):
        store.sweep_expired(older_than=timedelta(0))
    monkeypatch.setattr(history, "_HISTORY_TARGET_BYTES", 1)
    with raises_storage(StorageErrorCode.STORE_ERROR, match="applied_seq"):
        prepare(
            backend,
            Update(
                target=VfsPath.parse("guide.md/# Guide/## Bootstrap"),
                scope=UpdateScope.BODY,
                old="Body.",
                new="Text.",
            ),
        )


def test_f04_corrupt_busy_prose_applied_seq_real_seq_and_int64_overflow(
    tmp_path: Path,
) -> None:
    """F04: _read_snapshot rejects corrupt busy and prose committed applied_seq; _finish_publication rejects REAL applied_seq and INT64_MAX overflow."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    db = tmp_path / "f04.db"
    store = _make_store(ws, db_path=db, ids=["00000001", "00000002", "00000003"])
    backend = build_backend(ws, store)

    # Prose-only committed edit (needs_later_history is False).
    e1 = prepare(backend, _body_update("alpha", "beta")).edit_id
    backend.apply(e1)

    # 1. Corrupt busy value (non-binary int or string) -> STORE_ERROR in _read_snapshot.
    for bad_busy in (2, "yes"):
        with closing(sqlite3.connect(db)) as conn:
            conn.execute(
                "UPDATE transactions SET busy = ? WHERE edit_id = ?",
                (bad_busy, str(e1)),
            )
            conn.commit()
        with raises_storage(StorageErrorCode.STORE_ERROR, match="busy"):
            store.require(e1)
        with raises_storage(StorageErrorCode.STORE_ERROR, match="busy"):
            store.require_for_query(e1, need_undo_history=True)
        with raises_storage(StorageErrorCode.STORE_ERROR, match="busy"):
            store.load_for_undo(e1)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("UPDATE transactions SET busy = 0 WHERE edit_id = ?", (str(e1),))
        conn.commit()

    # 2. Prose-only committed row with corrupt applied_seq -> STORE_ERROR even though needs_later_history is False.
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET applied_seq = 'bad' WHERE edit_id = ?", (str(e1),)
        )
        conn.commit()
    with raises_storage(StorageErrorCode.STORE_ERROR, match="applied_seq"):
        store.require(e1)
    with raises_storage(StorageErrorCode.STORE_ERROR, match="applied_seq"):
        store.require_for_query(e1, need_undo_history=True)
    with raises_storage(StorageErrorCode.STORE_ERROR, match="applied_seq"):
        store.load_for_undo(e1)

    # 3. REAL applied_seq (1.5) sitting below integer max (2) -> STORE_ERROR in _finish_publication.
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET applied_seq = 1 WHERE edit_id = ?", (str(e1),)
        )
        conn.commit()
    e2 = prepare(backend, _body_update("beta", "gamma")).edit_id
    backend.apply(e2)
    e3 = prepare(backend, _body_update("gamma", "delta")).edit_id
    _, pending_e3 = store.require(e3)
    assert isinstance(pending_e3, PendingTransaction)
    committed_e3 = CommittedTransaction(
        steps=pending_e3.steps,
        stats=FileChangeStats(),
        diff_stats="+1 -1",
        evidence=PhysicalEvidence(),
    )
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET applied_seq = 1.5 WHERE edit_id = ?", (str(e1),)
        )
        conn.commit()
    with (
        store.publication(e3) as guard,
        raises_storage(StorageErrorCode.STORE_ERROR, match="applied_seq"),
    ):
        guard.complete_commit(committed_e3)

    # 4. INT64_MAX overflow on applied_seq -> STORE_ERROR in _finish_publication (no OverflowError).
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET applied_seq = 1 WHERE edit_id = ?", (str(e1),)
        )
        conn.execute(
            "UPDATE transactions SET applied_seq = ? WHERE edit_id = ?",
            ((1 << 63) - 1, str(e2)),
        )
        conn.commit()
    with (
        store.publication(e3) as guard,
        raises_storage(StorageErrorCode.STORE_ERROR, match="overflow"),
    ):
        guard.complete_commit(committed_e3)


def test_sweep_expired_zero_timedelta_respects_busy_committed_barrier_under_lock(
    tmp_path: Path,
) -> None:
    """Direct sweep_expired(older_than=0) keeps busy committed row and suffix while locked, deletes all when unlocked."""
    t0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    now = [t0]
    ws = tmp_path / "ws"
    db = tmp_path / "zero_sweep.db"
    store, (c1, c2, c3) = _commit_chain(
        ws, db, now, 3, ids=["70000001", "70000002", "70000003"]
    )
    _set_row(db, c2, busy=1)

    with WorkspaceLock(ws):
        assert (
            store.sweep_expired(
                workspace_root=store.workspace_root, older_than=timedelta(0)
            )
            == 1
        )
    assert (_row_count(db, c1), _row_count(db, c2), _row_count(db, c3)) == (0, 1, 1)

    assert (
        store.sweep_expired(
            workspace_root=store.workspace_root, older_than=timedelta(0)
        )
        == 2
    )
    assert (_row_count(db, c1), _row_count(db, c2), _row_count(db, c3)) == (0, 0, 0)


def test_busy_edit_ids_filters_workspace_and_rejects_corrupt_ids(
    tmp_path: Path,
) -> None:
    """busy_edit_ids returns only busy=1 edit IDs for the requested workspace and validates them."""
    db = tmp_path / "busy.db"
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    _write_text(ws_a / "doc.md", "# Guide\n\nalpha\n")
    _write_text(ws_b / "doc.md", "# Guide\n\nalpha\n")
    store_a = _make_store(ws_a, db_path=db, ids=["a0000001", "a0000002"])
    store_b = _make_store(ws_b, db_path=db, ids=["b0000001"])
    be_a = build_backend(ws_a, store_a)
    be_b = build_backend(ws_b, store_b)

    e_a1 = prepare(be_a, _body_update("alpha", "beta")).edit_id
    e_a2 = prepare(be_a, _body_update("alpha", "gamma")).edit_id
    e_b1 = prepare(be_b, _body_update("alpha", "delta")).edit_id
    _set_row(db, e_a2, busy=1)
    _set_row(db, e_b1, busy=1)

    assert store_a.busy_edit_ids(store_a.workspace_root) == frozenset({e_a2})
    assert store_a.busy_edit_ids(store_b.workspace_root) == frozenset({e_b1})
    assert e_a1 not in store_a.busy_edit_ids(store_a.workspace_root)

    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET edit_id = 'bad-id' WHERE edit_id = ?",
            (str(e_a2),),
        )
        conn.commit()
    with raises_storage(StorageErrorCode.STORE_ERROR, match="Corrupt edit ID"):
        store_a.busy_edit_ids(store_a.workspace_root)
