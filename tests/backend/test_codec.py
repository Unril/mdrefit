"""Persistence codec corruption validation and Hypothesis fuzzing tests."""

import json
from collections.abc import Callable
from dataclasses import replace
from functools import cache
from pathlib import Path, PurePosixPath
from typing import cast

import pytest
from hypothesis import given
from hypothesis import strategies as st

from mdrefit.domain.intents import (
    Insert,
    QuerySource,
    Remove,
    Step,
    Update,
    UpdateScope,
)
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.domain.v4a import parse_v4a
from mdrefit.engine import CommittedTransaction, PendingTransaction
from mdrefit.errors import Reason, StorageErrorCode
from mdrefit.persistence.codec import decode_record, encode_record
from mdrefit.storage.filesystem import FileSystem, Snapshot
from tests.assertions import raises_conflict, raises_storage
from tests.backend.support import commit, move_file, plan, prepare_undo, publish

from .store_helpers import body_update as _body_update


@pytest.mark.parametrize(
    ("name", "raw", "changed"),
    [
        ("asset.bin", b"\x00\xff", b"\x00\xfe"),
        ("guide.md", b"\xef\xbb\xbf# Title\r\n", b"# Title\n"),
    ],
)
def test_copy_checks_exact_repaired_bytes_without_retaining_a_blob(
    name: str, raw: bytes, changed: bytes
) -> None:
    path = PurePosixPath(name)
    original = Snapshot({path: raw})
    copy = Insert(
        content=VfsPath.parse(name), destination=VfsDestination.parse("new/" + name)
    )
    pending, _ = plan(original, (copy,))
    encoded, blobs = encode_record(pending)
    assert not blobs
    restored = decode_record(encoded, blobs)
    assert isinstance(restored, PendingTransaction)
    with raises_conflict(Reason.MODIFIED):
        restored.revalidate(Snapshot({path: changed}))
    committed, live = commit(original, restored)
    assert live.files[PurePosixPath("new") / name] == raw
    assert not encode_record(committed)[1]
    assert publish(live, prepare_undo(committed, live).inverse).files == original.files


def test_saved_move_undo_distinguishes_prior_and_repaired_duplicate_headings() -> None:
    old, new, page = (
        PurePosixPath("old.md"),
        PurePosixPath("new.md"),
        PurePosixPath("page.md"),
    )
    base = Snapshot(
        {
            old: b"# Guide\n",
            page: b"# [Go](new.md)\n\n[First](old.md)\n\n# [Go](old.md)\n\n[Second](old.md)\n",
        }
    )
    pending, _ = plan(base, (move_file(old, new),))
    committed, live = commit(base, pending)
    record = decode_record(*encode_record(committed))
    assert isinstance(record, CommittedTransaction)
    record.verify_applied(live)
    assert publish(live, prepare_undo(record, live).inverse).files == base.files


def _record(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return cast(dict[str, object], value)


def _tx(obj: dict[str, object]) -> dict[str, object]:
    return _record(obj["tx"])


def _first_record(items: object) -> dict[str, object]:
    assert isinstance(items, list)
    return _record(cast(list[object], items)[0])


def _review(obj: dict[str, object]) -> dict[str, object]:
    return _first_record(_tx(obj)["steps"])


def _step(obj: dict[str, object]) -> dict[str, object]:
    return _record(_review(obj)["step"])


def _first_op_val(obj: dict[str, object]) -> dict[str, object]:
    value = _record(_step(obj)["operation"])["v"]
    if isinstance(value, list):
        return _first_record(cast(list[object], value))
    return _record(value)


def _first_write(obj: dict[str, object]) -> dict[str, object]:
    return _first_record(_record(_review(obj)["effects"])["write_set"])


def _first_batch(obj: dict[str, object]) -> dict[str, object]:
    return _record(_first_write(obj)["v"])


def _fp(obj: dict[str, object]) -> dict[str, object]:
    return _record(_review(obj)["fingerprint"])


_PENDING_MUTATORS: dict[str, Callable[[dict[str, object]], None]] = {
    "unknown-kind": lambda o: o.__setitem__("k", "unknown"),
    "bad-glob": lambda o: _step(o).__setitem__("include_ignored_glob", "../bad"),
    "bad-root-occurrence": lambda o: _first_batch(o).__setitem__(
        "owner", [["# Heading", 2]]
    ),
    "external-owner": lambda o: _first_batch(o).__setitem__(
        "owner", [["..", None], ["other.md", None]]
    ),
    "reserved-owner": lambda o: _first_batch(o).__setitem__(
        "owner", [["NUL.md", None]]
    ),
    "bad-span-bounds": lambda o: _first_batch(o).__setitem__("excluded", [[0, 999999]]),
    "negative-span-start": lambda o: _first_batch(o).__setitem__("excluded", [[-1, 2]]),
    "reversed-span": lambda o: _first_batch(o).__setitem__("excluded", [[3, 2]]),
    "bad-repair-links": lambda o: _step(o).__setitem__("repair_links", "yes"),
    "bad-src-list": lambda o: o.__setitem__("sources", "not-a-list"),
    "bad-op-tag": lambda o: _step(o).__setitem__("operation", {"t": "Bogus", "v": {}}),
    "bad-insert-content-type": lambda o: _step(o).__setitem__(
        "operation",
        {
            "t": "Insert",
            "v": {"content": "raw", "destination": {"path": [], "before": None}},
        },
    ),
    "bad-insert-content-tag": lambda o: _step(o).__setitem__(
        "operation",
        {
            "t": "Insert",
            "v": {
                "content": {"t": "Unknown", "v": "a"},
                "destination": {"path": [], "before": None},
            },
        },
    ),
    "bad-part-len": lambda o: _first_op_val(o).__setitem__("target", [["only-one"]]),
    "unsafe-segment-dotdot": lambda o: _first_op_val(o).__setitem__(
        "target", [["..", None]]
    ),
    "empty-part-name": lambda o: _first_op_val(o).__setitem__("target", [["", None]]),
    "bad-vfs-virtual-physical": lambda o: _first_op_val(o).__setitem__(
        "target", [["..", 2]]
    ),
    "missing-effects": lambda o: _review(o).__delitem__("effects"),
    "missing-fingerprint": lambda o: _review(o).__delitem__("fingerprint"),
    "missing-step": lambda o: _review(o).__delitem__("step"),
    "empty-steps": lambda o: _tx(o).__setitem__("steps", []),
    "bad-update-scope": lambda o: _first_op_val(o).__setitem__(
        "scope", "INVALID_SCOPE"
    ),
    "bad-update-target-type": lambda o: _first_op_val(o).__setitem__("target", 123),
    "bad-update-new-type": lambda o: _first_op_val(o).__setitem__("new", 123),
    "bad-change-tag": lambda o: _first_write(o).__setitem__("t", "UnknownChange"),
    "bad-source-idx": lambda o: _first_batch(o).__setitem__("source", 999),
    "negative-source-idx": lambda o: _first_batch(o).__setitem__("source", -1),
    "boolean-source-idx": lambda o: _first_batch(o).__setitem__("source", False),
    "bad-span-len": lambda o: _first_batch(o).__setitem__("excluded", [[0]]),
    "bad-result-span": lambda o: _first_batch(o).__setitem__(
        "final_excluded", [[0, 999999]]
    ),
    "empty-edits": lambda o: _first_batch(o).__setitem__("edits", []),
    "overlap": lambda o: _first_batch(o).__setitem__(
        "edits",
        [{"start": 1, "end": 3, "text": "ab"}, {"start": 2, "end": 4, "text": "b"}],
    ),
    "unordered": lambda o: _first_batch(o).__setitem__(
        "edits",
        [{"start": 2, "end": 3, "text": "a"}, {"start": 0, "end": 1, "text": "b"}],
    ),
    "insertion-after-same-start-replacement": lambda o: _first_batch(o).__setitem__(
        "edits",
        [{"start": 0, "end": 1, "text": "b"}, {"start": 0, "end": 0, "text": "a"}],
    ),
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
def test_codec_decode_rejects_corrupt_pending_payload(case: str) -> None:
    """decode_record rejects corrupted keys, types, paths, source indices, and spans."""
    (valid_json, valid_blobs), _ = _encoded_codec_fixtures()
    mutated = json.loads(valid_json)
    assert mutated["sources"]
    _PENDING_MUTATORS[case](mutated)

    with raises_storage(StorageErrorCode.STORE_ERROR):
        decode_record(json.dumps(mutated), valid_blobs)


@pytest.mark.parametrize(
    ("location", "field", "value"),
    [
        ("patch", "scope", "heading"),
        ("patch", "hunks", []),
        ("hunk", "old", None),
        ("hunk", "old", "partial"),
        ("hunk", "eof", "yes"),
    ],
)
def test_codec_rejects_invalid_patch(location: str, field: str, value: object) -> None:
    base = Snapshot({PurePosixPath("doc.md"): b"one\ntwo\n"})
    patch = parse_v4a(VfsPath.parse("doc.md"), "@@\n-one\n+1\n@@\n-two\n+2\n")
    pending, _ = plan(base, (patch,))
    encoded, blobs = encode_record(pending)
    payload = json.loads(encoded)
    body = _record(_record(_step(payload)["operation"])["v"])
    if location == "patch":
        body[field] = value
    else:
        hunks = body["hunks"]
        assert isinstance(hunks, list)
        _record(cast(list[object], hunks)[1])[field] = value
    with raises_storage(StorageErrorCode.STORE_ERROR):
        decode_record(json.dumps(payload), blobs)


@pytest.mark.parametrize("index", [False, -1, 1])
def test_codec_decode_rejects_invalid_blob_index(index: int) -> None:
    """Reject invalid references to a single binary blob."""
    rm_json, blobs = _encoded_removal()
    assert blobs == (b"\x01\x02",)
    payload = json.loads(rm_json)
    _record(_first_record(_first_batch(payload)["files"])["v"])["blob_idx"] = index
    with raises_storage(StorageErrorCode.STORE_ERROR):
        decode_record(json.dumps(payload), blobs)


def test_codec_preserves_case_distinct_rel_path_keys() -> None:
    _, (valid_json, valid_blobs) = _encoded_codec_fixtures()
    payload = json.loads(valid_json)
    revisions = payload["tx"]["evidence"]["revisions"]
    revisions.extend([["docs/A.md", None], ["docs/a.md", None]])
    decoded = decode_record(json.dumps(payload), valid_blobs)
    assert isinstance(decoded, CommittedTransaction)
    assert PurePosixPath("docs/A.md") in decoded.evidence.revisions
    assert PurePosixPath("docs/a.md") in decoded.evidence.revisions
    assert decoded.evidence.revisions[PurePosixPath("docs/A.md")] is None
    assert decoded.evidence.revisions[PurePosixPath("docs/a.md")] is None


def test_codec_rejects_duplicate_revision_path() -> None:
    _, (valid_json, valid_blobs) = _encoded_codec_fixtures()
    mutated = json.loads(valid_json)
    revisions = mutated["tx"]["evidence"]["revisions"]
    revisions.append(revisions[0])

    with raises_storage(StorageErrorCode.STORE_ERROR):
        decode_record(json.dumps(mutated), valid_blobs)


@pytest.mark.parametrize(
    "path",
    ["/etc/passwd", "a\x00b", "CON", "foo."],
    ids=["rev-abs-path", "rev-nul-path", "rev-reserved-name", "rev-trailing-dot"],
)
def test_codec_rejects_invalid_revision_path(path: str) -> None:
    _, (valid_json, valid_blobs) = _encoded_codec_fixtures()
    mutated = json.loads(valid_json)
    mutated["tx"]["evidence"]["revisions"][0][0] = path

    with raises_storage(StorageErrorCode.STORE_ERROR):
        decode_record(json.dumps(mutated), valid_blobs)


def _negative_digest_size(revision: dict[str, object]) -> None:
    _record(_record(revision["v"])["digest"])["size"] = -1


def _invalid_inode(revision: dict[str, object]) -> None:
    _record(_record(revision["v"])["identity"])["inode"] = True


def _bogus_tag(revision: dict[str, object]) -> None:
    revision.update(t="Bogus", v={})


@pytest.mark.parametrize("mutate", [_negative_digest_size, _invalid_inode, _bogus_tag])
def test_codec_rejects_invalid_revision(
    mutate: Callable[[dict[str, object]], None],
) -> None:
    _, (valid_json, valid_blobs) = _encoded_codec_fixtures()
    mutated = json.loads(valid_json)
    mutate(mutated["tx"]["evidence"]["revisions"][0][1])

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


type _EncodedRecord = tuple[str, tuple[bytes, ...]]


def _encode(tx: PendingTransaction | CommittedTransaction) -> _EncodedRecord:
    raw, blobs = encode_record(tx)
    return raw, tuple(blobs)


@cache
def _encoded_removal() -> _EncodedRecord:
    base = Snapshot({PurePosixPath("asset.bin"): b"\x01\x02"})
    pending, _ = plan(base, (Remove(target=VfsPath.parse("asset.bin")),))
    return _encode(pending)


@cache
def _encoded_codec_fixtures() -> tuple[_EncodedRecord, _EncodedRecord]:
    base = Snapshot({PurePosixPath("doc.md"): b"# Guide\n\nalpha\n"})
    pending, _ = plan(base, (_body_update(),))
    committed, _ = commit(base, pending)
    return _encode(pending), _encode(committed)


@pytest.mark.parametrize("generated", [False, True], ids=["copy", "query"])
def test_codec_preserves_external_copy_and_query_sources(
    tmp_path: Path, generated: bool
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "doc.md").write_bytes(b"# Guide\n\nalpha\n")
    (tmp_path / "guide.md").write_bytes(b"# External\n")
    fs = FileSystem(ws)
    donor = VfsPath.parse_read("../guide.md")
    destination = VfsDestination.parse("doc.md")
    if generated:
        pending, _ = plan(fs, (_body_update(),))
        source = QuerySource(root=donor, select=".body")
        fp = replace(pending.steps[0].fingerprint, source=source)
        pending = replace(pending, steps=(replace(pending.steps[0], fingerprint=fp),))
    else:
        pending, _ = plan(fs, (Insert(content=donor, destination=destination),))
    assert decode_record(*encode_record(pending)) == pending


@pytest.mark.parametrize("kind", ["insert", "update"])
def test_reviewed_step_rejects_unresolved_query_source(kind: str) -> None:
    """ReviewedStep construction refuses unresolved QuerySource operations."""
    base = Snapshot({PurePosixPath("doc.md"): b"# Guide\n\nalpha\n"})
    resolved_op = (
        Insert(content="x", destination=VfsDestination.parse("new.md"))
        if kind == "insert"
        else _body_update()
    )
    pending, _ = plan(base, (resolved_op,))
    source = QuerySource(root=VfsPath.parse("doc.md"), select=".body")
    unresolved_op = (
        Insert(content=source, destination=VfsDestination.parse("new.md"))
        if kind == "insert"
        else Update(target=VfsPath.parse("doc.md"), scope=UpdateScope.BODY, new=source)
    )

    with pytest.raises(ValueError, match="QuerySource"):
        replace(pending.steps[0], step=Step(operation=unresolved_op))


@pytest.mark.parametrize("kind", ["insert", "update"])
def test_codec_rejects_unresolved_query_source_in_reviewed_step(kind: str) -> None:
    """Tampered JSON placing QuerySource inside step.operation fails decode with STORE_ERROR."""
    base = Snapshot({PurePosixPath("doc.md"): b"# Guide\n\nalpha\n"})
    resolved_op = (
        Insert(content="x", destination=VfsDestination.parse("new.md"))
        if kind == "insert"
        else _body_update()
    )
    pending, _ = plan(base, (resolved_op,))
    source = QuerySource(root=VfsPath.parse("doc.md"), select=".body")
    fp = replace(pending.steps[0].fingerprint, source=source)
    valid = replace(pending, steps=(replace(pending.steps[0], fingerprint=fp),))
    encoded_json, blobs = encode_record(valid)
    payload = _record(json.loads(encoded_json))
    encoded_source = _fp(payload)["source"]
    op_body = _record(_record(_step(payload)["operation"])["v"])
    op_body["content" if kind == "insert" else "new"] = {
        "t": "QuerySource",
        "v": encoded_source,
    }

    with raises_storage(StorageErrorCode.STORE_ERROR, match="QuerySource"):
        decode_record(json.dumps(payload), blobs)


@pytest.mark.parametrize("field", ["steps", "stats", "diff_stats"])
def test_codec_rejects_missing_committed_review_fields(field: str) -> None:
    _, (committed, blobs) = _encoded_codec_fixtures()
    payload = json.loads(committed)
    del payload["tx"][field]
    with raises_storage(StorageErrorCode.STORE_ERROR):
        decode_record(json.dumps(payload), blobs)


def test_committed_round_trip_retains_forward_review_for_reapplication() -> None:
    donor, receiver = PurePosixPath("notes.md"), PurePosixPath("guide.md")
    base = Snapshot({donor: b"Donor text.", receiver: b"# Guide\n\nBefore.\n\n"})
    pending, _ = plan(
        base,
        (move_file(donor, receiver),),
        repair_links=False,
        include_ignored_glob="*.md",
    )
    committed, applied = commit(base, pending)

    record = decode_record(*encode_record(committed))
    assert isinstance(record, CommittedTransaction)
    assert record.stats.to_dict() == {
        "modified": 1,
        "deleted": 1,
        "added": 0,
        "moved": 0,
    }
    assert record.diff_stats == "+1 -1"
    assert record.steps[0].fingerprint == pending.steps[0].fingerprint
    assert record.steps[0].fingerprint.merge_donor_digests
    restored = publish(applied, prepare_undo(record, applied).inverse)
    forward = decode_record(*encode_record(record.as_pending()))
    assert isinstance(forward, PendingTransaction)
    assert forward.steps == pending.steps
    assert forward.steps == committed.steps
    assert forward.steps[0].step.include_ignored_glob == "*.md"
    assert not forward.steps[0].step.repair_links
    _, reapplied = commit(restored, forward)
    assert reapplied.files == applied.files
    drifted = Snapshot(dict(restored.files) | {donor: b"Donor text.\n"})
    with raises_conflict(Reason.MODIFIED):
        forward.revalidate(drifted)


def test_prose_batch_shares_protection_and_keeps_each_replacement_on_disk() -> None:
    path = PurePosixPath("guide.md")
    source = b"# Guide\n\n" + b"Old and `Old`.\n" * 16
    base = Snapshot({path: source})
    op = Update(
        target=VfsPath.parse("guide.md"),
        scope=UpdateScope.PROSE,
        old="Old",
        new="Longer",
    )
    pending, preview = plan(base, (op,))
    assert preview.effects.replacements == 16
    encoded, blobs = encode_record(pending)
    (batch,) = json.loads(encoded)["tx"]["steps"][0]["effects"]["write_set"]
    assert len(batch["v"]["edits"]) == len(batch["v"]["excluded"]) == 16
    restored = decode_record(encoded, blobs)
    assert isinstance(restored, PendingTransaction)
    committed, applied = commit(base, restored)
    assert applied.files[path] == source.replace(b"Old and", b"Longer and")
    saved = decode_record(*encode_record(committed))
    assert isinstance(saved, CommittedTransaction)
    saved.verify_applied(applied)
    assert publish(applied, prepare_undo(saved, applied).inverse) == base


def test_codec_preserves_span_covering_the_entire_source() -> None:
    (pending, blobs), _ = _encoded_codec_fixtures()
    payload = json.loads(pending)
    before = _first_batch(payload)
    index = before["source"]
    assert isinstance(index, int)
    source = payload["sources"][index]
    before["excluded"] = [[0, len(source)]]

    decoded = decode_record(json.dumps(payload), blobs)
    encoded, _ = encode_record(decoded)
    assert _first_batch(json.loads(encoded))["excluded"] == before["excluded"]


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
        _first_op_val(mutated)["target"] = [["..", None]]
    return mutated


@given(payload=st.text(max_size=120) | _JSON_VALUES.map(json.dumps))
def test_codec_corrupt_json_always_raises_store_error(payload: str) -> None:
    """Corrupt JSON or arbitrary text always fails closed with STORE_ERROR."""
    with raises_storage(StorageErrorCode.STORE_ERROR):
        decode_record(payload, ())


@given(data=st.data())
def test_codec_mutated_real_record_fails_closed(data: st.DataObject) -> None:
    """Top-level key/type mutations or bad op.target paths on real records raise STORE_ERROR."""
    encoded_pending, encoded_committed = _encoded_codec_fixtures()
    record_json, blobs = (
        encoded_pending if data.draw(st.booleans()) else encoded_committed
    )
    decoded_dict = cast(dict[str, object], json.loads(record_json))
    mutated = _mutate_record_dict(data, decoded_dict)
    with raises_storage(StorageErrorCode.STORE_ERROR):
        decode_record(json.dumps(mutated), blobs)
