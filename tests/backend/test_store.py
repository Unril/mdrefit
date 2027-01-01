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
    require = store.require

    def load_then_collect(ref: EditId) -> object:
        loaded = require(ref)
        assert store.sweep_expired(older_than=timedelta(0)) == 1
        return loaded

    with patch.object(store, "require", side_effect=load_then_collect):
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
