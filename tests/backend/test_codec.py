"""Persistence codec corruption validation and Hypothesis fuzzing tests."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
from hypothesis import given
from hypothesis import strategies as st

from mdrefit.domain.intents import Remove
from mdrefit.domain.paths import VfsPath
from mdrefit.domain.v4a import parse_v4a
from mdrefit.engine import (
    PendingTransaction,
    plan,
)
from mdrefit.errors import (
    StorageError,
    StorageErrorCode,
)
from mdrefit.persistence.codec import decode_record, encode_record
from mdrefit.persistence.store import (
    SqliteTransactionStore,
)
from mdrefit.storage.filesystem import (
    Snapshot,
)
from tests.assertions import raises_storage
from tests.backend.support import commit

from .store_helpers import body_update as _body_update
from .store_helpers import build_backend as _make_backend
from .store_helpers import write_text as _write_text


def _first_op(obj: dict[str, object]) -> dict[str, object]:
    ops = obj["ops"]
    assert isinstance(ops, list)
    typed_ops = cast(list[object], ops)
    assert isinstance(typed_ops[0], dict)
    return cast(dict[str, object], typed_ops[0])


def _first_write(obj: dict[str, object]) -> dict[str, object]:
    eff = obj["eff"]
    assert isinstance(eff, dict)
    writes = cast(dict[str, object], eff)["w"]
    assert isinstance(writes, list)
    typed_writes = cast(list[object], writes)
    assert isinstance(typed_writes[0], dict)
    return cast(dict[str, object], typed_writes[0])


def _first_write_before(obj: dict[str, object]) -> dict[str, object]:
    before = _first_write(obj)["b"]
    assert isinstance(before, dict)
    return cast(dict[str, object], before)


def _fp(obj: dict[str, object]) -> dict[str, object]:
    fp = obj["fp"]
    assert isinstance(fp, dict)
    return cast(dict[str, object], fp)


_PENDING_MUTATORS: dict[str, Callable[[dict[str, object]], None]] = {
    "unknown-kind": lambda o: o.__setitem__("k", "unknown"),
    "bad-glob": lambda o: o.__setitem__("ig", "../bad"),
    "bad-repair-links": lambda o: o.__setitem__("rl", "yes"),
    "bad-src-list": lambda o: o.__setitem__("src", "not-a-list"),
    "bad-op-tag": lambda o: o.__setitem__("ops", [{"t": "bogus"}]),
    "bad-insert-content-type": lambda o: o.__setitem__(
        "ops",
        [{"t": "insert", "c": "raw", "d": {"p": cast(list[object], []), "b": None}}],
    ),
    "bad-insert-content-len": lambda o: o.__setitem__(
        "ops",
        [
            {
                "t": "insert",
                "c": {"s": "a", "p": cast(list[object], [])},
                "d": {"p": cast(list[object], []), "b": None},
            }
        ],
    ),
    "bad-part-len": lambda o: o.__setitem__(
        "ops", [{"t": "remove", "p": [["only-one"]]}]
    ),
    "unsafe-segment-dotdot": lambda o: o.__setitem__(
        "ops", [{"t": "remove", "p": [["..", None]]}]
    ),
    "empty-part-name": lambda o: o.__setitem__(
        "ops", [{"t": "remove", "p": [["", None]]}]
    ),
    "bad-vfs-virtual-physical": lambda o: o.__setitem__(
        "ops", [{"t": "remove", "p": [["..", 2]]}]
    ),
    "bad-update-scope": lambda o: _first_op(o).__setitem__("sc", "INVALID_SCOPE"),
    "bad-update-target-type": lambda o: _first_op(o).__setitem__("p", 123),
    "bad-update-new-type": lambda o: _first_op(o).__setitem__("n", 123),
    "bad-change-tag": lambda o: _first_write(o).__setitem__("t", "unknown_change"),
    "bad-source-idx": lambda o: _first_write_before(o).__setitem__("si", 999),
    "bad-span-len": lambda o: _first_write_before(o).__setitem__("ex", [[0]]),
    "bad-fp-pair-len": lambda o: _fp(o).__setitem__("ri", [["only-one"]]),
    "bad-fp-md-type": lambda o: _fp(o).__setitem__("md", "not-a-list"),
}


def _mutate_pending_record(obj: dict[str, object], case: str) -> None:
    _PENDING_MUTATORS[case](obj)


@pytest.mark.parametrize("raw", ["{bad", "[]"], ids=["invalid-json", "root-list"])
def test_codec_decode_rejects_malformed_json_roots(raw: str) -> None:
    """decode_record rejects unparseable JSON and non-object roots."""
    from mdrefit.persistence.codec import decode_record

    with pytest.raises(StorageError) as err:
        decode_record(raw, ())
    assert err.value.code is StorageErrorCode.STORE_ERROR


@pytest.mark.parametrize(
    "case",
    [
        "unknown-kind",
        "bad-glob",
        "bad-repair-links",
        "bad-src-list",
        "bad-op-tag",
        "bad-insert-content-type",
        "bad-insert-content-len",
        "bad-part-len",
        "unsafe-segment-dotdot",
        "empty-part-name",
        "bad-vfs-virtual-physical",
        "bad-update-scope",
        "bad-update-target-type",
        "bad-update-new-type",
        "bad-change-tag",
        "bad-source-idx",
        "bad-span-len",
        "bad-fp-pair-len",
        "bad-fp-md-type",
    ],
)
def test_codec_decode_rejects_corrupt_pending_payload(
    tmp_path: Path, case: str
) -> None:
    """decode_record rejects corrupted keys, types, paths, source indices, and spans."""
    from mdrefit.persistence.codec import decode_record, encode_record

    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    store = SqliteTransactionStore(ws, db_path=tmp_path / "state" / "codec.db")
    prepared = _make_backend(ws, store).prepare(_body_update())
    record = store.require(prepared.edit_id)
    assert isinstance(record, PendingTransaction)
    valid_json, valid_blobs = encode_record(record)
    mutated = json.loads(valid_json)
    assert mutated["src"]
    _mutate_pending_record(mutated, case)

    with pytest.raises(StorageError) as err:
        decode_record(json.dumps(mutated), valid_blobs)
    assert err.value.code is StorageErrorCode.STORE_ERROR


@pytest.mark.parametrize(
    "case",
    [
        "rev-abs-path",
        "rev-nul-path",
        "rev-reserved-name",
        "rev-trailing-dot",
        "rev-negative-digest-size",
        "rev-bogus-tag",
        "missing-blob",
    ],
)
def test_codec_decode_rejects_corrupt_committed_evidence_and_blobs(
    tmp_path: Path, case: str
) -> None:
    """decode_record rejects unsafe evidence paths, negative digests, bogus tags, and missing blobs."""
    from mdrefit.persistence.codec import decode_record, encode_record

    ws = tmp_path / "ws"
    _write_text(ws / "doc.md", "# Guide\n\nalpha\n")
    store = SqliteTransactionStore(ws, db_path=tmp_path / "state" / "codec_c.db")
    backend = _make_backend(ws, store)
    if case == "missing-blob":
        bin_file = ws / "asset.bin"
        bin_file.write_bytes(b"\x01\x02")
        rm_tx = backend.prepare(Remove(target=VfsPath.parse("asset.bin")))
        rm_rec = store.require(rm_tx.edit_id)
        rm_json, _ = encode_record(rm_rec)
        with pytest.raises(StorageError) as blob_err:
            decode_record(rm_json, [])
        assert blob_err.value.code is StorageErrorCode.STORE_ERROR
        return

    prepared = backend.prepare(_body_update())
    backend.apply(prepared.edit_id)
    committed = store.require(prepared.edit_id)
    valid_json, valid_blobs = encode_record(committed)
    mutated = json.loads(valid_json)
    rev_pair = mutated["ev"]["rev"][0]
    if case == "rev-abs-path":
        rev_pair[0] = "/etc/passwd"
    elif case == "rev-nul-path":
        rev_pair[0] = "a\x00b"
    elif case == "rev-reserved-name":
        rev_pair[0] = "CON"
    elif case == "rev-trailing-dot":
        rev_pair[0] = "foo."
    elif case == "rev-negative-digest-size":
        rev_pair[1]["dg"]["s"] = -1
    elif case == "rev-bogus-tag":
        rev_pair[1] = {"t": "bogus"}

    with pytest.raises(StorageError) as err:
        decode_record(json.dumps(mutated), valid_blobs)
    assert err.value.code is StorageErrorCode.STORE_ERROR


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


_ENCODED_PENDING, _ENCODED_COMMITTED = _encoded_codec_fixtures()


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
        raw_ops = mutated.get("ops")
        assert isinstance(raw_ops, list)
        assert raw_ops
        bad_op = dict(cast(dict[str, object], raw_ops[0]))
        bad_op["p"] = [["..", None]]
        mutated["ops"] = [bad_op, *raw_ops[1:]]
    return mutated


@given(payload=st.text(max_size=120) | _JSON_VALUES.map(json.dumps))
def test_codec_corrupt_json_always_raises_store_error(payload: str) -> None:
    """Corrupt JSON or arbitrary text always fails closed with STORE_ERROR."""
    with raises_storage(StorageErrorCode.STORE_ERROR):
        decode_record(payload, ())


@given(data=st.data())
def test_codec_mutated_real_record_fails_closed(data: st.DataObject) -> None:
    """Mutations to real encoded pending/committed records always raise STORE_ERROR."""
    record_json, blobs = (
        _ENCODED_PENDING if data.draw(st.booleans()) else _ENCODED_COMMITTED
    )
    decoded_dict = cast(dict[str, object], json.loads(record_json))
    mutated = _mutate_record_dict(data, decoded_dict)
    with raises_storage(StorageErrorCode.STORE_ERROR):
        decode_record(json.dumps(mutated), blobs)
