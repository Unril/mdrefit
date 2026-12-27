"""Persistence codec corruption validation and Hypothesis fuzzing tests."""

import json
from collections.abc import Callable
from functools import cache
from pathlib import Path
from typing import cast

import pytest
from hypothesis import given
from hypothesis import strategies as st

from mdrefit.domain.intents import Remove
from mdrefit.domain.paths import VfsPath
from mdrefit.domain.v4a import parse_v4a
from mdrefit.engine import PendingTransaction, plan
from mdrefit.errors import StorageErrorCode
from mdrefit.persistence.codec import decode_record, encode_record
from mdrefit.persistence.store import SqliteTransactionStore
from mdrefit.storage.filesystem import Snapshot
from tests.assertions import raises_storage
from tests.backend.support import commit

from .store_helpers import body_update as _body_update
from .store_helpers import build_backend as _make_backend
from .store_helpers import write_text as _write_text


def _tx(obj: dict[str, object]) -> dict[str, object]:
    tx = obj["tx"]
    assert isinstance(tx, dict)
    return cast(dict[str, object], tx)


def _first_op(obj: dict[str, object]) -> dict[str, object]:
    ops = _tx(obj)["operations"]
    assert isinstance(ops, list)
    first = cast(list[object], ops)[0]
    assert isinstance(first, dict)
    return cast(dict[str, object], first)


def _first_op_val(obj: dict[str, object]) -> dict[str, object]:
    val = _first_op(obj)["v"]
    assert isinstance(val, dict)
    return cast(dict[str, object], val)


def _first_write(obj: dict[str, object]) -> dict[str, object]:
    eff = _tx(obj)["effects"]
    assert isinstance(eff, dict)
    writes = cast(dict[str, object], eff)["write_set"]
    assert isinstance(writes, list)
    first = cast(list[object], writes)[0]
    assert isinstance(first, dict)
    return cast(dict[str, object], first)


def _first_write_before(obj: dict[str, object]) -> dict[str, object]:
    val = _first_write(obj)["v"]
    assert isinstance(val, dict)
    before = cast(dict[str, object], val)["before"]
    assert isinstance(before, dict)
    return cast(dict[str, object], before)


def _fp(obj: dict[str, object]) -> dict[str, object]:
    fp = _tx(obj)["fingerprint"]
    assert isinstance(fp, dict)
    return cast(dict[str, object], fp)


_PENDING_MUTATORS: dict[str, Callable[[dict[str, object]], None]] = {
    "unknown-kind": lambda o: o.__setitem__("k", "unknown"),
    "bad-glob": lambda o: _tx(o).__setitem__("include_ignored_glob", "../bad"),
    "bad-root-occurrence": lambda o: _first_write_before(o).__setitem__(
        "owner", [["# Heading", 2]]
    ),
    "bad-span-bounds": lambda o: _first_write_before(o).__setitem__(
        "excluded", [[0, 999999]]
    ),
    "negative-span-start": lambda o: _first_write_before(o).__setitem__(
        "excluded", [[-1, 2]]
    ),
    "reversed-span": lambda o: _first_write_before(o).__setitem__("excluded", [[3, 2]]),
    "bad-repair-links": lambda o: _tx(o).__setitem__("repair_links", "yes"),
    "bad-src-list": lambda o: o.__setitem__("sources", "not-a-list"),
    "bad-op-tag": lambda o: _tx(o).__setitem__(
        "operations", [{"t": "Bogus", "v": cast(dict[str, object], {})}]
    ),
    "bad-insert-content-type": lambda o: _tx(o).__setitem__(
        "operations",
        [
            {
                "t": "Insert",
                "v": {
                    "content": "raw",
                    "destination": {"path": cast(list[object], []), "before": None},
                },
            }
        ],
    ),
    "bad-insert-content-tag": lambda o: _tx(o).__setitem__(
        "operations",
        [
            {
                "t": "Insert",
                "v": {
                    "content": {"t": "Unknown", "v": "a"},
                    "destination": {"path": cast(list[object], []), "before": None},
                },
            }
        ],
    ),
    "bad-part-len": lambda o: _tx(o).__setitem__(
        "operations", [{"t": "Remove", "v": {"target": [["only-one"]]}}]
    ),
    "unsafe-segment-dotdot": lambda o: _tx(o).__setitem__(
        "operations", [{"t": "Remove", "v": {"target": [["..", None]]}}]
    ),
    "empty-part-name": lambda o: _tx(o).__setitem__(
        "operations", [{"t": "Remove", "v": {"target": [["", None]]}}]
    ),
    "bad-vfs-virtual-physical": lambda o: _tx(o).__setitem__(
        "operations", [{"t": "Remove", "v": {"target": [["..", 2]]}}]
    ),
    "bad-update-scope": lambda o: _first_op_val(o).__setitem__(
        "scope", "INVALID_SCOPE"
    ),
    "bad-update-target-type": lambda o: _first_op_val(o).__setitem__("target", 123),
    "bad-update-new-type": lambda o: _first_op_val(o).__setitem__("new", 123),
    "bad-change-tag": lambda o: _first_write(o).__setitem__("t", "UnknownChange"),
    "bad-source-idx": lambda o: _first_write_before(o).__setitem__("source_idx", 999),
    "bad-span-len": lambda o: _first_write_before(o).__setitem__("excluded", [[0]]),
    "bad-fp-pair-len": lambda o: _fp(o).__setitem__(
        "relocation_inventories", [["only-one"]]
    ),
    "bad-fp-md-type": lambda o: _fp(o).__setitem__("merge_donor_digests", "not-a-list"),
}


@pytest.mark.parametrize("raw", ["{bad", "[]"], ids=["invalid-json", "root-list"])
def test_codec_decode_rejects_malformed_json_roots(raw: str) -> None:
    """decode_record rejects unparseable JSON and non-object roots."""
    with raises_storage(StorageErrorCode.STORE_ERROR):
        decode_record(raw, ())


@pytest.mark.parametrize("case", sorted(_PENDING_MUTATORS))
def test_codec_decode_rejects_corrupt_pending_payload(
    tmp_path: Path, case: str
) -> None:
    """decode_record rejects corrupted keys, types, paths, source indices, and spans."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    store = SqliteTransactionStore(ws, db_path=tmp_path / "state" / "codec.db")
    prepared = _make_backend(ws, store).prepare(_body_update())
    record = store.require(prepared.edit_id)
    assert isinstance(record, PendingTransaction)
    valid_json, valid_blobs = encode_record(record)
    mutated = json.loads(valid_json)
    assert mutated["sources"]
    _PENDING_MUTATORS[case](mutated)

    with raises_storage(StorageErrorCode.STORE_ERROR):
        decode_record(json.dumps(mutated), valid_blobs)


def test_codec_decode_rejects_missing_blob(tmp_path: Path) -> None:
    """decode_record rejects pending records referencing missing binary blobs."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "asset.bin").write_bytes(b"\x01\x02")
    store = SqliteTransactionStore(ws, db_path=tmp_path / "state" / "codec_b.db")
    backend = _make_backend(ws, store)
    rm_tx = backend.prepare(Remove(target=VfsPath.parse("asset.bin")))
    rm_rec = store.require(rm_tx.edit_id)
    rm_json, _ = encode_record(rm_rec)
    with raises_storage(StorageErrorCode.STORE_ERROR):
        decode_record(rm_json, [])


@pytest.mark.parametrize(
    "case",
    [
        "rev-abs-path",
        "rev-nul-path",
        "rev-reserved-name",
        "rev-trailing-dot",
        "rev-negative-digest-size",
        "rev-bogus-tag",
    ],
)
def test_codec_decode_rejects_corrupt_committed_evidence(
    tmp_path: Path, case: str
) -> None:
    """decode_record rejects unsafe evidence paths, negative digests, and bogus tags."""
    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    store = SqliteTransactionStore(ws, db_path=tmp_path / "state" / "codec_c.db")
    backend = _make_backend(ws, store)
    prepared = backend.prepare(_body_update())
    backend.apply(prepared.edit_id)
    committed = store.require(prepared.edit_id)
    valid_json, valid_blobs = encode_record(committed)
    mutated = json.loads(valid_json)
    rev_pair = mutated["tx"]["evidence"]["revisions"][0]
    if case == "rev-abs-path":
        rev_pair[0] = "/etc/passwd"
    elif case == "rev-nul-path":
        rev_pair[0] = "a\x00b"
    elif case == "rev-reserved-name":
        rev_pair[0] = "CON"
    elif case == "rev-trailing-dot":
        rev_pair[0] = "foo."
    elif case == "rev-negative-digest-size":
        rev_pair[1]["v"]["digest"]["size"] = -1
    elif case == "rev-bogus-tag":
        rev_pair[1] = {"t": "Bogus", "v": {}}

    with raises_storage(StorageErrorCode.STORE_ERROR):
        decode_record(json.dumps(mutated), valid_blobs)


_JSON_SCALARS = (
    st.none() | st.booleans() | st.integers(-(2**53), 2**53) | st.text(max_size=10)
)

_JSON_VALUES = st.recursive(
    _JSON_SCALARS,
    lambda children: (
        st.lists(children, max_size=3)
        | st.dictionaries(st.text(max_size=6), children, max_size=3)
    ),
    max_leaves=15,
)


@cache
def _encoded_codec_fixtures() -> tuple[
    tuple[str, list[bytes]], tuple[str, list[bytes]]
]:
    base = Snapshot({Path("guide.md"): b"# Guide\n\nBody text.\n"})
    pending, _ = plan(
        base,
        parse_v4a(VfsPath.parse("guide.md"), "@@ # Guide\n-Body text.\n+New text.\n"),
    )
    committed, _ = commit(base, pending)
    return encode_record(pending), encode_record(committed)


def test_codec_preserves_span_covering_the_entire_source() -> None:
    (pending, blobs), _ = _encoded_codec_fixtures()
    payload = json.loads(pending)
    before = _first_write_before(payload)
    index = before["source_idx"]
    assert isinstance(index, int)
    source = payload["sources"][index]
    before["excluded"] = [[0, len(source)]]

    decoded = decode_record(json.dumps(payload), blobs)
    encoded, _ = encode_record(decoded)
    assert _first_write_before(json.loads(encoded))["excluded"] == before["excluded"]


def _mutate_record_dict(
    data: st.DataObject, record: dict[str, object]
) -> dict[str, object]:
    mutated = dict(record)
    keys = list(mutated)
    kind = data.draw(
        st.sampled_from(("drop_key", "extra_key", "flip_type", "bad_nested_path"))
    )
    if kind == "drop_key" and keys:
        mutated.pop(data.draw(st.sampled_from(keys)))
    elif kind == "extra_key":
        mutated["__unexpected__"] = True
    elif kind == "flip_type" and keys:
        target_key = data.draw(st.sampled_from(keys))
        mutated[target_key] = 999999 if not isinstance(mutated[target_key], int) else []
    else:
        tx = dict(cast(dict[str, object], mutated["tx"]))
        raw_ops = cast(list[object], tx["operations"])
        assert raw_ops
        bad_op = dict(cast(dict[str, object], raw_ops[0]))
        bad_val = dict(cast(dict[str, object], bad_op["v"]))
        bad_val["target"] = [["..", None]]
        bad_op["v"] = bad_val
        tx["operations"] = [bad_op, *raw_ops[1:]]
        mutated["tx"] = tx
    return mutated


@given(payload=st.text(max_size=120) | _JSON_VALUES.map(json.dumps))
def test_codec_corrupt_json_always_raises_store_error(payload: str) -> None:
    """Corrupt JSON or arbitrary text always fails closed with STORE_ERROR."""
    with raises_storage(StorageErrorCode.STORE_ERROR):
        decode_record(payload, ())


@given(data=st.data())
def test_codec_mutated_real_record_fails_closed(data: st.DataObject) -> None:
    """Mutations to real encoded pending/committed records always raise STORE_ERROR."""
    encoded_pending, encoded_committed = _encoded_codec_fixtures()
    record_json, blobs = (
        encoded_pending if data.draw(st.booleans()) else encoded_committed
    )
    decoded_dict = cast(dict[str, object], json.loads(record_json))
    mutated = _mutate_record_dict(data, decoded_dict)
    with raises_storage(StorageErrorCode.STORE_ERROR):
        decode_record(json.dumps(mutated), blobs)
