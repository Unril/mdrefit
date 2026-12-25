"""Compact type-introspected JSONB serializer/deserializer for TransactionRecord."""

import json
import types
from collections.abc import Mapping, Sequence
from dataclasses import fields, is_dataclass
from enum import Enum
from functools import cache
from ntpath import isreserved
from pathlib import Path
from typing import (
    Any,
    Literal,
    TypeAliasType,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
)

from .._compat import freeze
from ..domain.changes import FileDigest, RemovedFile, TextSlice
from ..domain.paths import VfsPath, VfsPathPart, has_drive_prefix, validate_glob
from ..engine import CommittedTransaction, PendingTransaction, TransactionRecord
from ..errors import ConflictError, InputError, StorageError, StorageErrorCode

__all__ = [
    "decode_record",
    "encode_record",
]

_ROOT_KEYS = frozenset({"k", "tx", "sources"})
_TAG_KEYS = frozenset({"t", "v"})
_TEXT_SLICE_KEYS = frozenset(
    {"owner", "fragment", "source_idx", "start", "value", "excluded"}
)
_REMOVED_FILE_KEYS = frozenset({"path", "blob_idx"})
_RECORD_TYPES: dict[str, type[PendingTransaction] | type[CommittedTransaction]] = {
    "pending": PendingTransaction,
    "committed": CommittedTransaction,
}


def _corrupt(message: str) -> StorageError:
    """Construct a STORE_ERROR StorageError for invalid persisted records."""
    return StorageError(
        StorageErrorCode.STORE_ERROR, f"Corrupt transaction record: {message}"
    )


def _expect_dict(raw: object, keys: frozenset[str], label: str) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise _corrupt(f"{label} must be an object")
    obj = cast(dict[object, object], raw)
    if not all(isinstance(k, str) for k in obj):
        raise _corrupt(f"{label} keys must be strings")
    typed = cast(dict[str, object], obj)
    actual = frozenset(typed)
    if actual != keys:
        raise _corrupt(f"{label} keys mismatch: {sorted(actual)}")
    return typed


def _expect_list(raw: object, label: str) -> list[object]:
    if not isinstance(raw, list):
        raise _corrupt(f"{label} must be a list")
    return cast(list[object], raw)


def _expect_int(raw: object, label: str) -> int:
    if not isinstance(raw, int) or isinstance(raw, bool):
        raise _corrupt(f"{label} must be an integer")
    return raw


def _expect_str(raw: object, label: str) -> str:
    if not isinstance(raw, str):
        raise _corrupt(f"{label} must be a string")
    return raw


def _expect_rel_path(raw: object, label: str) -> Path:
    text = _expect_str(raw, label)
    if text == "":
        return Path()
    if (
        "\x00" in text
        or text.startswith(("/", "\\"))
        or "\\" in text
        or has_drive_prefix(text)
    ):
        raise _corrupt(f"unsafe workspace path in {label}: {text!r}")
    path = Path(text)
    if path.is_absolute() or path.anchor or path.drive:
        raise _corrupt(f"unsafe workspace path in {label}: {text!r}")
    for part in path.parts:
        if part in (".", "..") or isreserved(part) or part.endswith((".", " ")):
            raise _corrupt(f"unsafe workspace path in {label}: {text!r}")
    return path


def _unwrap_type(tp: Any) -> Any:
    while True:
        if isinstance(tp, TypeAliasType):
            tp = tp.__value__
        elif hasattr(tp, "__supertype__"):
            tp = tp.__supertype__
        else:
            return tp


@cache
def _dc_fields(cls: type[Any]) -> tuple[tuple[str, Any], ...]:
    hints = get_type_hints(cls)
    return tuple((f.name, hints[f.name]) for f in fields(cls))


def _is_dc_type(tp: Any) -> bool:
    return isinstance(tp, type) and is_dataclass(tp)


def _is_namedtuple_type(tp: Any) -> bool:
    return (
        isinstance(tp, type)
        and issubclass(tp, tuple)
        and isinstance(getattr(cast(object, tp), "_fields", None), tuple)
    )


@cache
def _nt_fields(cls: type[Any]) -> tuple[tuple[str, Any], ...]:
    hints = get_type_hints(cls)
    return tuple((name, hints[name]) for name in cls._fields)


def _is_union(origin: Any) -> bool:
    return origin is Union or origin is types.UnionType


def _type_name(tp: Any) -> str:
    unwrapped = _unwrap_type(tp)
    if isinstance(unwrapped, type):
        return unwrapped.__name__
    raise _corrupt(f"unsupported union member: {tp!r}")


def _validate_vfs_part(raw: object) -> VfsPathPart:
    items = _expect_list(raw, "VfsPathPart")
    if len(items) != 2:
        raise _corrupt("VfsPathPart must have length 2")
    occ_raw = items[1]
    occ = None if occ_raw is None else _expect_int(occ_raw, "VfsPathPart.occurrence")
    try:
        part = VfsPathPart(_expect_str(items[0], "VfsPathPart.name"), occ)
    except InputError as exc:
        raise _corrupt(str(exc)) from exc
    if part.occurrence is not None and part.heading_key is None:
        raise _corrupt("occurrence allowed only on heading segments")
    return part


def _validate_vfs_path(raw: object) -> VfsPath:
    parts = tuple(_validate_vfs_part(item) for item in _expect_list(raw, "VfsPath"))
    for index, part in enumerate(parts):
        if index == 0 and part.occurrence is not None:
            raise _corrupt("root VfsPath segment cannot carry an occurrence")
        if part.metadata_format is not None or part.heading_key is not None:
            continue
        if (
            part.name in (".", "..")
            or "/" in part.name
            or "\\" in part.name
            or has_drive_prefix(part.name)
        ):
            raise _corrupt("unsafe physical segment in VfsPath")
    return VfsPath(parts)


class _Encoder:
    """Recursively encode dataclasses with deduplicated TextSlice sources and binary blobs."""

    def __init__(self) -> None:
        self._sources: list[str] = []
        self._source_idx: dict[str, int] = {}
        self.blobs: list[bytes] = []

    def _intern_source(self, text: str) -> int:
        idx = self._source_idx.get(text)
        if idx is None:
            idx = len(self._sources)
            self._sources.append(text)
            self._source_idx[text] = idx
        return idx

    def _add_blob(self, raw: bytes) -> int:
        idx = len(self.blobs)
        self.blobs.append(raw)
        return idx

    def encode_value(self, value: Any, tp: Any) -> object:
        tp = _unwrap_type(tp)
        origin = get_origin(tp)
        if _is_union(origin):
            return self._encode_union(value, get_args(tp))
        if value is None or (isinstance(tp, type) and tp is type(None)):
            return None
        leaf = self._encode_leaf(value, tp)
        if leaf is not _MISSING:
            return leaf
        if origin is Literal or tp in (bool, int, str):
            return value
        if isinstance(tp, type) and issubclass(tp, Enum):
            return value.value
        return self._encode_container(value, tp, origin)

    def _encode_container(self, value: Any, tp: Any, origin: Any) -> object:
        if _is_namedtuple_type(tp):
            return [
                self.encode_value(getattr(value, name), f_tp)
                for name, f_tp in _nt_fields(cast(type[Any], tp))
            ]
        if origin is tuple:
            return self._encode_tuple(value, get_args(tp))
        if origin is Mapping:
            k_tp, v_tp = get_args(tp)
            return [
                [self.encode_value(k, k_tp), self.encode_value(v, v_tp)]
                for k, v in value.items()
            ]
        if _is_dc_type(tp):
            return {
                name: self.encode_value(getattr(value, name), f_tp)
                for name, f_tp in _dc_fields(cast(type[Any], tp))
            }
        raise _corrupt(f"unsupported encode type: {tp!r}")

    def _encode_leaf(self, value: Any, tp: Any) -> object:
        if tp is Path:
            return value.as_posix()
        if tp is VfsPathPart:
            return [value.name, value.occurrence]
        if tp is VfsPath:
            return [[p.name, p.occurrence] for p in value.parts]
        if tp is TextSlice:
            return {
                "owner": self.encode_value(value.owner, VfsPath),
                "fragment": value.fragment.value,
                "source_idx": self._intern_source(value.source),
                "start": int(value.start),
                "value": value.value,
                "excluded": [[int(a), int(b)] for a, b in value.excluded],
            }
        if tp is RemovedFile:
            return {
                "path": self.encode_value(value.path, VfsPath),
                "blob_idx": self._add_blob(value.raw),
            }
        return _MISSING

    def _encode_union(self, value: Any, args: tuple[Any, ...]) -> object:
        non_none = tuple(a for a in args if a is not type(None))
        if value is None:
            return None
        if len(non_none) == 1:
            return self.encode_value(value, non_none[0])
        for branch in non_none:
            unwrapped = _unwrap_type(branch)
            if isinstance(unwrapped, type) and isinstance(value, unwrapped):
                return {"t": unwrapped.__name__, "v": self.encode_value(value, branch)}
        raise _corrupt(f"value {type(value).__name__} not in union {non_none!r}")

    def _encode_tuple(self, value: Any, args: tuple[Any, ...]) -> list[object]:
        if len(args) == 2 and args[1] is Ellipsis:
            return [self.encode_value(item, args[0]) for item in value]
        return [
            self.encode_value(item, arg) for item, arg in zip(value, args, strict=True)
        ]

    def encode(self, tx: TransactionRecord) -> str:
        kind = "pending" if isinstance(tx, PendingTransaction) else "committed"
        payload = {
            "k": kind,
            "tx": self.encode_value(tx, type(tx)),
            "sources": self._sources,
        }
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


_MISSING = object()


class _Decoder:
    """Strictly decode and validate JSONB payloads against dataclass type annotations."""

    def __init__(self, sources: list[str], blobs: Sequence[bytes]) -> None:
        self._sources = sources
        self._blobs = blobs

    def _source(self, raw: object) -> str:
        idx = _expect_int(raw, "source_idx")
        if not 0 <= idx < len(self._sources):
            raise _corrupt(f"source_idx out of range: {idx}")
        return self._sources[idx]

    def _blob(self, raw: object) -> bytes:
        idx = _expect_int(raw, "blob_idx")
        if not 0 <= idx < len(self._blobs):
            raise _corrupt(f"blob_idx out of range: {idx}")
        return self._blobs[idx]

    def decode_value(self, raw: object, tp: Any, label: str) -> Any:
        tp = _unwrap_type(tp)
        origin = get_origin(tp)
        if _is_union(origin):
            return self._decode_union(raw, get_args(tp), label)
        scalar = self._decode_scalar_or_leaf(raw, tp, origin, label)
        if scalar is not _MISSING:
            return scalar
        return self._decode_container(raw, tp, origin, label)

    def _decode_scalar_or_leaf(
        self, raw: object, tp: Any, origin: Any, label: str
    ) -> Any:
        if tp is type(None):
            if raw is not None:
                raise _corrupt(f"{label} must be null")
            return None
        leaf = self._decode_leaf(raw, tp, label)
        if leaf is not _MISSING:
            return leaf
        if origin is Literal:
            return self._decode_literal(raw, get_args(tp), label)
        if tp is bool:
            if not isinstance(raw, bool):
                raise _corrupt(f"{label} must be a bool")
            return raw
        if tp is int:
            return _expect_int(raw, label)
        if tp is str:
            return _expect_str(raw, label)
        if isinstance(tp, type) and issubclass(tp, Enum):
            return self._decode_enum(raw, tp, label)
        return _MISSING

    def _decode_container(self, raw: object, tp: Any, origin: Any, label: str) -> Any:
        if _is_namedtuple_type(tp):
            return self._decode_namedtuple(raw, cast(type[Any], tp), label)
        if origin is tuple:
            return self._decode_tuple(raw, get_args(tp), label)
        if origin is Mapping:
            return self._decode_mapping(raw, get_args(tp), label)
        if _is_dc_type(tp):
            return self._decode_dataclass(raw, cast(type[Any], tp), label)
        raise _corrupt(f"unsupported decode type in {label}: {tp!r}")

    def _decode_namedtuple(self, raw: object, cls: type[Any], label: str) -> Any:
        field_defs = _nt_fields(cls)
        items = _expect_list(raw, label)
        if len(items) != len(field_defs):
            raise _corrupt(f"{cls.__name__} must have length {len(field_defs)}")
        values = [
            self.decode_value(item, f_tp, f"{label}.{name}")
            for item, (name, f_tp) in zip(items, field_defs, strict=True)
        ]
        try:
            return cls(*values)
        except (InputError, ValueError, TypeError, ConflictError) as exc:
            raise _corrupt(f"invalid {cls.__name__}: {exc}") from exc

    def _decode_leaf(self, raw: object, tp: Any, label: str) -> Any:
        if tp is Path:
            return _expect_rel_path(raw, label)
        if tp is VfsPathPart:
            return _validate_vfs_part(raw)
        if tp is VfsPath:
            return _validate_vfs_path(raw)
        if tp is TextSlice:
            return self._decode_text_slice(raw)
        if tp is RemovedFile:
            d = _expect_dict(raw, _REMOVED_FILE_KEYS, "RemovedFile")
            return RemovedFile(
                path=_validate_vfs_path(d["path"]),
                raw=self._blob(d["blob_idx"]),
            )
        return _MISSING

    def _decode_text_slice(self, raw: object) -> TextSlice:
        d = _expect_dict(raw, _TEXT_SLICE_KEYS, "TextSlice")
        frag_tp = next(
            f_tp for name, f_tp in _dc_fields(TextSlice) if name == "fragment"
        )
        source = self._source(d["source_idx"])
        ex_items = _expect_list(d["excluded"], "TextSlice.excluded")
        excluded: list[tuple[Any, Any]] = []
        for item in ex_items:
            pair = _expect_list(item, "Span")
            if len(pair) != 2:
                raise _corrupt("Span must have length 2")
            lo = _expect_int(pair[0], "Span[0]")
            hi = _expect_int(pair[1], "Span[1]")
            if lo < 0 or hi < lo or hi > len(source):
                raise _corrupt(
                    f"Span out of bounds: ({lo}, {hi}) for len {len(source)}"
                )
            excluded.append((lo, hi))
        try:
            return TextSlice(
                owner=_validate_vfs_path(d["owner"]),
                fragment=self.decode_value(
                    d["fragment"], frag_tp, "TextSlice.fragment"
                ),
                source=source,
                start=cast(Any, _expect_int(d["start"], "TextSlice.start")),
                value=_expect_str(d["value"], "TextSlice.value"),
                excluded=cast(Any, tuple(excluded)),
            )
        except StorageError:
            raise
        except (InputError, ValueError, TypeError, ConflictError) as exc:
            raise _corrupt(f"invalid TextSlice: {exc}") from exc

    def _decode_literal(self, raw: object, choices: tuple[Any, ...], label: str) -> Any:
        for choice in choices:
            if type(raw) is type(choice) and raw == choice:
                return raw
        raise _corrupt(f"invalid literal for {label}: {raw!r}")

    def _decode_enum(self, raw: object, cls: type[Enum], label: str) -> Enum:
        text = _expect_str(raw, label)
        try:
            return cls(text)
        except ValueError as exc:
            raise _corrupt(f"invalid {label}: {text!r}") from exc

    def _decode_union(self, raw: object, args: tuple[Any, ...], label: str) -> Any:
        allows_none = any(a is type(None) for a in args)
        if raw is None:
            if allows_none:
                return None
            raise _corrupt(f"{label} must not be null")
        non_none = tuple(a for a in args if a is not type(None))
        if len(non_none) == 1:
            return self.decode_value(raw, non_none[0], label)
        obj = _expect_dict(raw, _TAG_KEYS, label)
        tag = _expect_str(obj["t"], f"{label}.t")
        by_name = {_type_name(branch): branch for branch in non_none}
        branch = by_name.get(tag)
        if branch is None:
            raise _corrupt(f"unknown {label} tag: {tag!r}")
        return self.decode_value(obj["v"], branch, f"{label}.{tag}")

    def _decode_tuple(
        self, raw: object, args: tuple[Any, ...], label: str
    ) -> tuple[Any, ...]:
        items = _expect_list(raw, label)
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(
                self.decode_value(item, args[0], f"{label}[]") for item in items
            )
        if len(items) != len(args):
            raise _corrupt(f"{label} must have length {len(args)}")
        return tuple(
            self.decode_value(item, arg, f"{label}[{idx}]")
            for idx, (item, arg) in enumerate(zip(items, args, strict=True))
        )

    def _decode_mapping(
        self, raw: object, args: tuple[Any, ...], label: str
    ) -> Mapping[Any, Any]:
        k_tp, v_tp = args
        items = _expect_list(raw, label)
        out: dict[Any, Any] = {}
        for item in items:
            pair = _expect_list(item, f"{label}[]")
            if len(pair) != 2:
                raise _corrupt(f"{label} entry must have length 2")
            key = self.decode_value(pair[0], k_tp, f"{label}.key")
            out[key] = self.decode_value(pair[1], v_tp, f"{label}.val")
        return freeze(out)

    def _decode_dataclass(self, raw: object, cls: type[Any], label: str) -> Any:
        field_defs = _dc_fields(cls)
        expected = frozenset(name for name, _ in field_defs)
        d = _expect_dict(raw, expected, cls.__name__)
        kwargs = {
            name: self.decode_value(d[name], f_tp, f"{label}.{name}")
            for name, f_tp in field_defs
        }
        try:
            instance = cls(**kwargs)
        except (InputError, ValueError, TypeError, ConflictError) as exc:
            raise _corrupt(f"invalid {cls.__name__}: {exc}") from exc
        if isinstance(instance, FileDigest) and instance.size < 0:
            raise _corrupt("FileDigest.size must be >= 0")
        return instance


def encode_record(tx: TransactionRecord) -> tuple[str, list[bytes]]:
    """Serialize a TransactionRecord into `(json_text, binary_blobs)`."""
    encoder = _Encoder()
    return encoder.encode(tx), encoder.blobs


def decode_record(json_text: str, blobs: Sequence[bytes]) -> TransactionRecord:
    """Strictly decode and validate `(json_text, binary_blobs)` into a TransactionRecord."""
    try:
        parsed: object = json.loads(json_text)
    except ValueError as exc:
        raise _corrupt(f"invalid JSON: {exc}") from exc
    root = _expect_dict(parsed, _ROOT_KEYS, "TransactionRecord")
    kind = _expect_str(root["k"], "k")
    record_cls = _RECORD_TYPES.get(kind)
    if record_cls is None:
        raise _corrupt(f"unknown record kind: {kind!r}")
    sources = [
        _expect_str(s, "source") for s in _expect_list(root["sources"], "sources")
    ]
    decoder = _Decoder(sources, blobs)
    record = cast(
        TransactionRecord,
        decoder.decode_value(root["tx"], record_cls, record_cls.__name__),
    )
    try:
        validate_glob(record.include_ignored_glob)
    except InputError as exc:
        raise _corrupt(f"invalid include_ignored_glob: {exc}") from exc
    return record
