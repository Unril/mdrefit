"""SqliteTransactionStore ID generation, TTL, sweeps, schema reset, and publication guard tests."""

import json
import logging
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mdrefit.backend import (
    ApplyStatus,
    DiffMode,
    EditId,
    FileChangeStats,
    PreviewMode,
    PreviewOptions,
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
from mdrefit.persistence.store import (
    SCHEMA_VERSION,
    SqliteTransactionStore,
)
from mdrefit.storage.filesystem import (
    FileBatch,
    FileSystem,
    PhysicalEvidence,
)
from mdrefit.storage.workspace import state_db_path
from tests.assertions import raises_input, raises_storage, raises_transaction

from .store_helpers import DelegatingStore as _DelegatingStore
from .store_helpers import body_update as _body_update
from .store_helpers import build_backend as _make_backend
from .store_helpers import build_store as _make_store
from .store_helpers import row_count as _row_count
from .store_helpers import write_text as _write_text


def test_id_collision_retry_exhaustion_and_immediate_delete(tmp_path: Path) -> None:
    """SqliteTransactionStore retries colliding 8-hex IDs up to 16 times and deletes rows immediately."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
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
    backend = _make_backend(ws, store)

    first = backend.prepare(op)
    assert attempts == 1
    assert first.edit_id == EditId("00000001")
    assert first.mode is PreviewMode.PREVIEW
    assert not (ws / ".mdrefit").exists()
    assert store.db_path == state_db_path()

    second = backend.prepare(op)
    assert attempts == 3  # 1 colliding "00000001" + 1 fresh "00000002"
    assert second.edit_id == EditId("00000002")

    with raises_storage(StorageErrorCode.STORE_ERROR):
        backend.prepare(op)
    assert attempts == 3 + 16

    applied = backend.apply(first.edit_id)
    assert applied.status is ApplyStatus.APPLIED
    assert applied.stats == FileChangeStats(modified=1)
    assert applied.replacements == 1

    undone = backend.undo(first.edit_id)
    assert undone.status is ApplyStatus.UNDONE
    assert undone.stats == FileChangeStats(modified=1)
    assert undone.replacements == 1
    assert _row_count(store.db_path, first.edit_id) == 0

    with raises_transaction(TransactionCode.EDIT_EXPIRED):
        store.require(first.edit_id)

    # Undo on genuinely absent valid 8-hex ID returns NOOP idempotently.
    noop = backend.undo(first.edit_id)
    assert noop.status is ApplyStatus.NOOP
    assert noop.stats == FileChangeStats()
    assert noop.warnings == ()


def test_schema_version_reset_and_fail_closed_when_busy(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """PRAGMA user_version mismatch resets non-busy DBs with warning and fails closed if busy=1 exists."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    db = tmp_path / "state.db"
    store = _make_store(ws, db_path=db)
    backend = _make_backend(ws, store)
    first = backend.prepare(_body_update())

    with closing(sqlite3.connect(db)) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
        conn.commit()
    with caplog.at_level(logging.WARNING):
        reopened = _make_store(ws, db_path=db)
    assert reopened.list_records() == ()
    assert any("mismatch" in rec.message for rec in caplog.records)

    # Busy row blocks schema reset with StorageError(STORE_ERROR) naming state.db.
    second = _make_backend(ws, reopened).prepare(_body_update())
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET busy = 1 WHERE edit_id = ?", (str(second.edit_id),)
        )
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        conn.commit()
    with raises_storage(StorageErrorCode.STORE_ERROR, match=r"state\.db"):
        _make_store(ws, db_path=db)
    del first


def test_corrupt_jsonb_payload_raises_store_error(tmp_path: Path) -> None:
    """Tampered or unknown-field JSONB rows fail closed with StorageError(STORE_ERROR)."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    store = _make_store(ws)
    res = _make_backend(ws, store).prepare(_body_update())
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


def test_ttl_pure_reads_opportunistic_sweep_and_gc_guards(tmp_path: Path) -> None:
    """require/get_if_present are pure reads; sweep_expired enforces negative/all+busy guards and locks busy cleanup."""
    ws = tmp_path / "ws"
    other = tmp_path / "other"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    _write_text(other / "doc.md", "# Guide\n\nalpha\n")
    now = [datetime(2026, 12, 1, 12, 0, tzinfo=UTC)]
    store = _make_store(ws, clock=lambda: now[0])
    backend = _make_backend(ws, store)
    old = backend.prepare(_body_update())

    now[0] += timedelta(days=2)
    # Pure read treats expired row as expired/absent WITHOUT deleting it from SQLite.
    with raises_transaction(TransactionCode.EDIT_EXPIRED):
        store.require(old.edit_id)
    assert store.get_if_present(old.edit_id) is None
    assert _row_count(store.db_path, old.edit_id) == 1

    # Registering a new edit opportunistically sweeps expired non-busy rows in the active workspace only.
    other_backend = _make_backend(other, _make_store(other, clock=lambda: now[0]))
    other_edit = other_backend.prepare(_body_update())
    fresh = backend.prepare(_body_update())
    assert _row_count(store.db_path, old.edit_id) == 0
    assert [row.edit_id for row in backend.list_records()] == [fresh.edit_id]
    assert {row.edit_id for row in backend.list_records(all_workspaces=True)} == {
        fresh.edit_id,
        other_edit.edit_id,
    }

    # Validation guards on sweep_expired.
    with raises_input(InputErrorCode.INVALID_OPERATION):
        backend.sweep_expired(older_than=timedelta(seconds=-1))
    with raises_input(InputErrorCode.INVALID_OPERATION):
        backend.sweep_expired(include_busy=True, all_workspaces=True)

    # Mark fresh busy=1 -> exempt from normal sweep, cleared by single-workspace include_busy=True + compact=True.
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute(
            "UPDATE transactions SET busy = 1 WHERE edit_id = ?", (str(fresh.edit_id),)
        )
        conn.commit()
    assert backend.sweep_expired(older_than=timedelta(0), include_busy=False) == 0
    assert backend.sweep_expired(include_busy=True, compact=True) == 1
    assert _row_count(store.db_path, fresh.edit_id) == 0


def test_publication_guard_clears_busy_pre_publish_and_retains_post_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verified non-destructive failures clear busy=0; post-mark_published failures retain busy=1."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    raw_store = _make_store(ws)
    first = _make_backend(ws, raw_store).prepare(_body_update())

    def fail_publish(_self: FileSystem, _batch: FileBatch) -> PhysicalEvidence:
        raise CommitError("rolled back cleanly")

    with monkeypatch.context() as mp:
        mp.setattr(FileSystem, "publish", fail_publish)
        with pytest.raises(CommitError):
            _make_backend(ws, raw_store).apply(first.edit_id)
    assert raw_store.list_records()[0].busy is False

    # Post-mark_published failure leaves busy=1 persisted.
    second = _make_backend(ws, raw_store).prepare(_body_update())

    def fail_complete(_phase: str) -> None:
        raise RuntimeError("sqlite down after publish")

    delegating = _DelegatingStore(raw_store, on_complete=fail_complete)
    with raises_transaction(TransactionCode.EDIT_INCOMPLETE):
        _make_backend(ws, delegating).apply(second.edit_id)
    summary = raw_store.list_records()[0]
    assert summary.edit_id == second.edit_id
    assert summary.busy is True
    assert summary.status is TransactionStatus.PENDING


def test_store_sweep_expired_ttl_none_and_zero_timedelta(tmp_path: Path) -> None:
    """sweep_expired(include_busy=True, older_than=None) on ttl=None preserves non-busy rows; 0 sweeps same instant."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    now = [datetime(2026, 12, 1, 12, 0, tzinfo=UTC)]
    db = tmp_path / "state" / "no_ttl.db"
    no_ttl_store = _make_store(ws, db_path=db, clock=lambda: now[0], ttl=None)
    be = _make_backend(ws, no_ttl_store)
    kept = be.prepare(_body_update())
    busy_res = be.prepare(
        Update(
            target=VfsPath.parse("doc.md/# Guide"),
            scope=UpdateScope.HEADING,
            old="Guide",
            new="Manual",
        )
    )
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET busy = 1 WHERE edit_id = ?",
            (str(busy_res.edit_id),),
        )
        conn.commit()
    assert no_ttl_store.sweep_expired(include_busy=True, older_than=None) == 1
    assert _row_count(db, kept.edit_id) == 1
    assert _row_count(db, busy_res.edit_id) == 0

    assert no_ttl_store.sweep_expired(older_than=timedelta(0)) == 1
    assert _row_count(db, kept.edit_id) == 0


def test_store_reset_schema_fails_closed_on_non_empty_unrecognized_table(
    tmp_path: Path,
) -> None:
    """Schema version mismatch fails closed when an unrecognized transactions table has rows."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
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


def test_store_publication_wraps_sqlite_error_on_undo(tmp_path: Path) -> None:
    """sqlite3.Error raised during guard.complete_undo() is wrapped as StorageError(STORE_ERROR)."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    drop_db = tmp_path / "state" / "drop.db"
    drop_store = _make_store(ws, db_path=drop_db)
    dropped = _make_backend(ws, drop_store).prepare(_body_update())
    with drop_store.publication(dropped.edit_id) as guard:
        with closing(sqlite3.connect(drop_db)) as conn:
            conn.execute("DROP TABLE transactions")
            conn.commit()
        with raises_storage(StorageErrorCode.STORE_ERROR):
            guard.complete_undo()


def test_failed_pre_publish_apply_preserves_updated_at(tmp_path: Path) -> None:
    """Failed pre-publish apply restores original updated_at without extending TTL."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    db = tmp_path / "state" / "ttl.db"
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    store = SqliteTransactionStore(ws, db_path=db, clock=lambda: now)
    backend = _make_backend(ws, store)
    prepared = backend.prepare(_body_update())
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
    tmp_path: Path,
) -> None:
    """F16: Non-PK IntegrityError raises STORE_ERROR instead of retrying 16 times."""
    import sqlite3
    from contextlib import closing

    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    db = tmp_path / "state" / "integrity.db"
    calls = 0

    def counting_id() -> EditId:
        nonlocal calls
        calls += 1
        return EditId(f"{calls:08x}")

    store = SqliteTransactionStore(ws, db_path=db, id_generator=counting_id)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "CREATE TRIGGER reject_insert BEFORE INSERT ON transactions "
            "BEGIN SELECT RAISE(ABORT, 'custom constraint'); END;"
        )
        conn.commit()
    backend = _make_backend(ws, store)
    with raises_storage(StorageErrorCode.STORE_ERROR):
        backend.prepare(_body_update())
    assert calls == 1


def test_payload_blobs_cascade_deleted_on_pending_discard(tmp_path: Path) -> None:
    """Binary payload_blobs rows are deleted via ON DELETE CASCADE on pending discard."""
    ws = tmp_path / "ws"
    ws.mkdir()
    blob_path = ws / "asset.bin"
    blob_path.write_bytes(b"\x00\x01\x02binary")
    db = tmp_path / "state" / "blobs.db"
    store = SqliteTransactionStore(ws, db_path=db)
    backend = _make_backend(ws, store)

    pending_discard = backend.prepare(Remove(target=VfsPath.parse("asset.bin")))
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM payload_blobs").fetchone() == (1,)
    backend.undo(pending_discard.edit_id)
    assert blob_path.read_bytes() == b"\x00\x01\x02binary"
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM payload_blobs").fetchone() == (0,)


def test_store_ttl_none_compact_and_absent_publication_errors(tmp_path: Path) -> None:
    """ttl=None preserves rows across compact sweeps; absent/busy/expired publications fail cleanly."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    db = tmp_path / "state" / "edges.db"
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    store = SqliteTransactionStore(ws, db_path=db, clock=lambda: now, ttl=None)
    backend = _make_backend(ws, store)
    prepared = backend.prepare(_body_update())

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
            workspace_root=store.workspace_root, include_busy=True, compact=True
        )
        == 1
    )

    ttl_store = SqliteTransactionStore(
        ws, db_path=db, clock=lambda: now, ttl=timedelta(hours=1)
    )
    ttl_backend = _make_backend(ws, ttl_store)
    exp_tx = ttl_backend.prepare(_body_update())
    now = now + timedelta(hours=2)
    with (
        raises_transaction(TransactionCode.EDIT_EXPIRED),
        ttl_store.publication(exp_tx.edit_id),
    ):
        pass


def test_store_guard_rejects_double_finish(tmp_path: Path) -> None:
    """Calling complete_undo / complete_commit twice on the same guard raises RuntimeError."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    db = tmp_path / "state" / "guard.db"
    store = SqliteTransactionStore(ws, db_path=db)
    backend = _make_backend(ws, store)
    fresh_tx = backend.prepare(_body_update())
    fresh_rec = store.require(fresh_tx.edit_id)
    with store.publication(fresh_tx.edit_id) as guard:
        guard.complete_undo()
        with pytest.raises(RuntimeError, match="already completed"):
            guard.complete_undo()
        with pytest.raises(RuntimeError, match="already completed"):
            guard.complete_commit(
                CommittedTransaction(
                    operations=fresh_rec.operations,
                    effects=fresh_rec.effects,
                    evidence=PhysicalEvidence(),
                )
            )


@pytest.mark.parametrize(
    ("updated_at_val", "uncertain_raw"),
    [
        ("not-a-timestamp", "[]"),
        (None, "{bad"),
        (None, '{"not": "list"}'),
        (None, "[123]"),
    ],
    ids=["bad-timestamp", "bad-json", "uncertain-dict", "uncertain-int"],
)
def test_store_list_records_rejects_corrupt_metadata_columns(
    tmp_path: Path, updated_at_val: str | None, uncertain_raw: str
) -> None:
    """Corrupt SQLite updated_at or uncertain_paths columns raise StorageError(STORE_ERROR)."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    db = tmp_path / "state" / "corrupt_meta.db"
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    store = SqliteTransactionStore(ws, db_path=db, clock=lambda: now)
    corrupt_tx = _make_backend(ws, store).prepare(_body_update())
    ts_value = updated_at_val if updated_at_val is not None else now.isoformat()
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE transactions SET updated_at = ?, uncertain_paths = ? "
            "WHERE edit_id = ?",
            (ts_value, uncertain_raw, str(corrupt_tx.edit_id)),
        )
        conn.commit()
    with raises_storage(StorageErrorCode.STORE_ERROR):
        store.list_records(workspace_root=store.workspace_root)


def test_store_lost_row_on_finish_commit_and_undo(tmp_path: Path) -> None:
    """Deleting a transaction row mid-publication raises STORE_ERROR on commit or undo."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    db = tmp_path / "state" / "lost.db"
    store = SqliteTransactionStore(ws, db_path=db)
    backend = _make_backend(ws, store)
    prepared = backend.prepare(_body_update())
    record = store.require(prepared.edit_id)
    assert isinstance(record, PendingTransaction)

    from mdrefit.storage.filesystem import PhysicalEvidence

    with store.publication(prepared.edit_id) as guard:
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("DELETE FROM transactions")
            conn.commit()
        with raises_storage(StorageErrorCode.STORE_ERROR):
            guard.complete_undo()

    tx2 = backend.prepare(_body_update())
    committed_payload = CommittedTransaction(
        operations=record.operations,
        effects=record.effects,
        evidence=PhysicalEvidence(),
    )
    with store.publication(tx2.edit_id) as guard:
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("DELETE FROM transactions")
            conn.commit()
        with raises_storage(StorageErrorCode.STORE_ERROR):
            guard.complete_commit(committed_payload)


def test_store_diff_stats_and_list_records_ttl_and_rowid_order(
    tmp_path: Path,
) -> None:
    """list_records persists canonical +A -R diff_stats, filters expired non-busy rows, and breaks ties by rowid DESC."""
    ws = tmp_path / "ws"
    lines = "\n".join(f"line-{i:02d}" for i in range(60))
    _write_text(ws / "doc.md", f"# Guide\n\n{lines}\n")
    now = [datetime(2026, 12, 1, 12, 0, tzinfo=UTC)]
    store = _make_store(
        ws, ids=["00000002", "ffffffff", "00000001"], clock=lambda: now[0]
    )
    backend = _make_backend(ws, store)

    # First edit at same timestamp (truncated preview must NOT leak "\nPreview truncated." into diff_stats).
    first = backend.prepare(
        _body_update("line-00", "changed-00"),
        preview=PreviewOptions(diff=DiffMode.FULL, max_lines=1),
    )
    assert "Preview truncated." in first.diff_stats
    # Non-monotonic IDs at identical timestamp must sort by rowid DESC, not edit_id lexicographically.
    second = backend.prepare(_body_update("line-01", "changed-01"))
    third = backend.prepare(_body_update("line-02", "changed-02"))
    listed = store.list_records(workspace_root=store.workspace_root)
    assert [s.edit_id for s in listed] == [
        third.edit_id,
        second.edit_id,
        first.edit_id,
    ]
    assert [str(s.edit_id) for s in listed] == ["00000001", "ffffffff", "00000002"]
    assert all(s.diff_stats == "+1 -1" for s in listed)
    assert "\n" not in listed[2].diff_stats

    # Advance past TTL and mark the older first row busy=1: list_records omits expired non-busy without deleting.
    now[0] += timedelta(days=2)
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute(
            "UPDATE transactions SET busy = 1 WHERE edit_id = ?",
            (str(first.edit_id),),
        )
        conn.commit()
    after_ttl = store.list_records(workspace_root=store.workspace_root)
    assert [s.edit_id for s in after_ttl] == [first.edit_id]
    assert after_ttl[0].busy is True
    # Pure read: expired non-busy row remains in SQLite until swept.
    assert _row_count(store.db_path, second.edit_id) == 1


def test_backend_undo_translates_toctou_file_changed_to_undo_file_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R03: pre-write FILE_CHANGED during undo publication translates to UNDO_FILE_CHANGED."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    store = _make_store(ws)
    backend = _make_backend(ws, store)
    prepared = backend.prepare(_body_update())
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
    tmp_path: Path,
) -> None:
    """`transactions_readable` exposes pretty-printed JSONB payload and readable local timestamps."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    store = _make_store(ws, db_path=tmp_path / "state.db")
    backend = _make_backend(ws, store)
    prepared = backend.prepare(_body_update())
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
