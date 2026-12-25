"""Compact validated JSONB serializer/deserializer for TransactionRecord payloads."""

import json
from collections.abc import Mapping, Sequence
from enum import Enum
from ntpath import isreserved
from pathlib import Path
from typing import cast

from .._compat import freeze
from ..domain.changes import (
    AnchorChange,
    AnchorTarget,
    Change,
    ChangeOrigin,
    ChangeSet,
    ConsumedDocument,
    DerivedKind,
    FileDigest,
    GapEvidence,
    PhysicalAction,
    PhysicalChange,
    PlacedSection,
    Relocation,
    RemovedFile,
    ReplayMode,
    SubtreeChange,
    TextChange,
    TextSlice,
    WrapperAction,
    WrapperChange,
)
from ..domain.documents import Fragment
from ..domain.edits import CharOffset
from ..domain.intents import (
    HunkConstraints,
    Insert,
    Move,
    MoveKind,
    Operation,
    Remove,
    ResolvedMove,
    Update,
    UpdateContext,
    UpdateScope,
)
from ..domain.paths import (
    VfsDestination,
    VfsPath,
    VfsPathPart,
    has_drive_prefix,
    validate_glob,
)
from ..domain.text import Span
from ..engine import (
    CommittedTransaction,
    PendingTransaction,
    ReviewFingerprint,
    TransactionRecord,
)
from ..errors import (
    InputError,
    StorageError,
    StorageErrorCode,
)
from ..storage.batch import (
    CommittedFile,
    CommittedFileAction,
    FileGuard,
    FileTextFormat,
    FsEntry,
    FsMove,
    PhysicalEvidence,
)
from ..storage.workspace import FileIdentity, FilePermissions

__all__ = [
    "decode_record",
    "encode_record",
]


def _corrupt(message: str) -> StorageError:
    """Construct a STORE_ERROR StorageError for invalid persisted records."""
    return StorageError(
        StorageErrorCode.STORE_ERROR, f"Corrupt transaction record: {message}"
    )


def _expect_dict(value: object, keys: frozenset[str], label: str) -> dict[str, object]:
    """Validate value is a dict with the exact expected key set."""
    if not isinstance(value, dict):
        raise _corrupt(f"{label} must be an object")
    raw = cast(dict[object, object], value)
    if not all(isinstance(k, str) for k in raw):
        raise _corrupt(f"{label} keys must be strings")
    typed = cast(dict[str, object], raw)
    actual = frozenset(typed)
    if actual != keys:
        raise _corrupt(f"{label} keys mismatch: {sorted(actual)}")
    return typed


def _expect_tag(raw: object, label: str) -> tuple[dict[object, object], str]:
    """Extract the string discriminator `t` from a raw JSON object."""
    if not isinstance(raw, dict):
        raise _corrupt(f"{label} must be an object")
    obj = cast(dict[object, object], raw)
    tag = _expect_str(obj.get("t"), f"{label}.t")
    return obj, tag


def _expect_str(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise _corrupt(f"{label} must be a string")
    return value


def _expect_opt_str(value: object, label: str) -> str | None:
    return None if value is None else _expect_str(value, label)


def _expect_int(value: object, label: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise _corrupt(f"{label} must be an integer")
    return value


def _expect_pair(value: object, label: str) -> list[object]:
    """Validate value is a JSON array of exactly two elements."""
    pair = _expect_list(value, label)
    if len(pair) != 2:
        raise _corrupt(f"{label} must have length 2")
    return pair


def _expect_opt_int(value: object, label: str) -> int | None:
    return None if value is None else _expect_int(value, label)


def _expect_bool(value: object, label: str) -> bool:
    if not isinstance(value, bool):
        raise _corrupt(f"{label} must be a bool")
    return value


def _expect_list(value: object, label: str) -> list[object]:
    if not isinstance(value, list):
        raise _corrupt(f"{label} must be a list")
    return cast(list[object], value)


def _expect_enum[E: Enum](cls: type[E], value: object, label: str) -> E:
    text = _expect_str(value, label)
    try:
        return cls(text)
    except ValueError as exc:
        raise _corrupt(f"invalid {label}: {text!r}") from exc


def _expect_rel_path(value: object, label: str) -> Path:
    text = _expect_str(value, label)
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


class _Encoder:
    """Serialize a TransactionRecord with deduplicated TextSlice sources and binary blobs."""

    def __init__(self) -> None:
        self._sources: list[str] = []
        self._source_idx: dict[str, int] = {}
        self.blobs: list[bytes] = []

    def source(self, text: str) -> int:
        idx = self._source_idx.get(text)
        if idx is None:
            idx = len(self._sources)
            self._sources.append(text)
            self._source_idx[text] = idx
        return idx

    def blob(self, raw: bytes) -> int:
        idx = len(self.blobs)
        self.blobs.append(raw)
        return idx

    def vfs(self, path: VfsPath) -> list[list[str | int | None]]:
        return [[part.name, part.occurrence] for part in path.parts]

    def part(self, part: VfsPathPart | None) -> list[str | int | None] | None:
        return None if part is None else [part.name, part.occurrence]

    def dest(self, dest: VfsDestination) -> dict[str, object]:
        return {"p": self.vfs(dest.path), "b": self.part(dest.before)}

    def context(self, ctx: UpdateContext | None) -> dict[str, object] | None:
        if ctx is None:
            return None
        hunk = (
            None
            if ctx.hunk is None
            else {"a": list(ctx.hunk.anchors), "e": ctx.hunk.eof}
        )
        return {"b": ctx.before, "a": ctx.after, "h": hunk}

    def op(self, op: Operation) -> dict[str, object]:
        if isinstance(op, Move):
            return {
                "t": "move",
                "s": self.vfs(op.source),
                "d": self.dest(op.destination),
                "drop": op.drop_donor_frontmatter,
            }
        if isinstance(op, Insert):
            content: object = (
                {"p": self.vfs(op.content)}
                if isinstance(op.content, VfsPath)
                else {"s": op.content}
            )
            return {"t": "insert", "c": content, "d": self.dest(op.destination)}
        if isinstance(op, Remove):
            return {"t": "remove", "p": self.vfs(op.target)}
        return {
            "t": "update",
            "p": self.vfs(op.target),
            "sc": op.scope.value,
            "o": op.old,
            "n": op.new,
            "cx": self.context(op.context),
        }

    def text_slice(self, sl: TextSlice) -> dict[str, object]:
        return {
            "o": self.vfs(sl.owner),
            "f": sl.fragment.value,
            "si": self.source(sl.source),
            "st": int(sl.start),
            "v": sl.value,
            "ex": [[int(a), int(b)] for a, b in sl.excluded],
        }

    def gap(self, gap: GapEvidence) -> dict[str, object]:
        return {
            "p": self.vfs(gap.parent),
            "l": self.part(gap.left),
            "r": self.part(gap.right),
        }

    def endpoint(
        self, ep: PlacedSection | GapEvidence | ConsumedDocument
    ) -> dict[str, object]:
        if isinstance(ep, PlacedSection):
            return {
                "t": "placed",
                "pt": [ep.part.name, ep.part.occurrence],
                "s": ep.source,
                "g": self.gap(ep.gap),
            }
        if isinstance(ep, ConsumedDocument):
            return {"t": "doc", "p": self.vfs(ep.path), "s": ep.text}
        return {"t": "gap", "g": self.gap(ep)}

    def _encode_text_change(self, change: TextChange) -> dict[str, object]:
        return {
            "t": "text",
            "b": self.text_slice(change.before),
            "a": self.text_slice(change.after),
            "dk": None if change.derived_kind is None else change.derived_kind.value,
            "rm": change.replay_mode.value,
            "sc": None if change.scope is None else change.scope.value,
            "cx": self.context(change.context),
            "ro": None if change.retry_owner is None else self.vfs(change.retry_owner),
        }

    def _encode_physical_change(self, change: PhysicalChange) -> dict[str, object]:
        return {
            "t": "phys",
            "a": change.action.value,
            "p": self.vfs(change.path),
            "dir": change.is_directory,
            "f": [
                {"p": self.vfs(item.path), "bi": self.blob(item.raw)}
                for item in change.files
            ],
            "ds": [self.vfs(p) for p in change.directories],
            "or": change.origin.value,
        }

    def _encode_subtree_change(self, change: SubtreeChange) -> dict[str, object]:
        return {
            "t": "sub",
            "b": self.endpoint(change.before),
            "a": self.endpoint(change.after),
            "or": change.origin.value,
            "rg": None if change.restore_gap is None else self.gap(change.restore_gap),
            "fd": None if change.final_donor is None else self.vfs(change.final_donor),
            "ma": [{"p": self.vfs(m.path), "s": m.slug} for m in change.merged_anchors],
        }

    def change(self, change: Change) -> dict[str, object]:
        if isinstance(change, TextChange):
            return self._encode_text_change(change)
        if isinstance(change, WrapperChange):
            return {
                "t": "wrapper",
                "p": self.vfs(change.document),
                "h": change.heading_text,
                "a": change.action.value,
            }
        if isinstance(change, Relocation):
            return {
                "t": "reloc",
                "s": self.vfs(change.source),
                "d": self.vfs(change.destination),
            }
        if isinstance(change, PhysicalChange):
            return self._encode_physical_change(change)
        return self._encode_subtree_change(change)

    def effects(self, eff: ChangeSet) -> dict[str, object]:
        return {
            "w": [self.change(c) for c in eff.write_set],
            "warn": list(eff.warnings),
            "rm": [
                {
                    "k": m.kind.value,
                    "s": self.vfs(m.source),
                    "d": self.dest(m.destination),
                    "dn": [self.vfs(d) for d in m.donors],
                    "oa": None
                    if m.original_anchor is None
                    else self.vfs(m.original_anchor),
                }
                for m in eff.resolved_moves
            ],
            "tc": [[self.vfs(p), count] for p, count in eff.target_counts.items()],
            "rep": eff.replacements,
            "ac": [
                {
                    "b": [self.vfs(a.before.path), a.before.slug],
                    "a": [self.vfs(a.after.path), a.after.slug],
                }
                for a in eff.anchor_changes
            ],
        }

    def digest(self, d: FileDigest) -> dict[str, object]:
        return {"s": d.size, "h": d.sha256}

    def fingerprint(self, fp: ReviewFingerprint) -> dict[str, object]:
        return {
            "ri": [
                [self.vfs(k), [self.vfs(m) for m in v]]
                for k, v in fp.relocation_inventories.items()
            ],
            "md": [
                [self.vfs(k), self.digest(v)] for k, v in fp.merge_donor_digests.items()
            ],
            "ab": [[self.vfs(k), self.digest(v)] for k, v in fp.ambiguous_base.items()],
        }

    def fs_entry(self, e: FsEntry) -> dict[str, object]:
        return {
            "t": "entry",
            "p": e.path.as_posix() if e.path.parts else "",
            "id": list(e.identity),
            "dir": e.is_directory,
        }

    def _encode_revision(self, item: FsEntry | FileGuard | None) -> object:
        if item is None:
            return None
        if isinstance(item, FsEntry):
            return self.fs_entry(item)
        return {
            "t": "guard",
            "id": list(item.identity),
            "dg": self.digest(item.digest),
            "m": int(item.mode),
        }

    def _encode_revisions(
        self, revisions: Mapping[Path, FsEntry | FileGuard | None]
    ) -> list[list[object]]:
        return [
            [path.as_posix() if path.parts else "", self._encode_revision(item)]
            for path, item in revisions.items()
        ]

    def evidence(self, ev: PhysicalEvidence) -> dict[str, object]:
        return {
            "rev": self._encode_revisions(ev.revisions),
            "cr": [[p.as_posix(), list(i)] for p, i in ev.created.items()],
            "rf": [
                [p.as_posix(), [f.bom, f.newline]]
                for p, f in ev.restore_formats.items()
            ],
            "rel": [
                {
                    "s": m.source.as_posix(),
                    "d": m.destination.as_posix(),
                    "m": [self.fs_entry(e) for e in m.members],
                }
                for m in ev.relocations
            ],
            "cw": list(ev.cleanup_warnings),
            "f": [
                {
                    "p": f.path.as_posix(),
                    "a": f.action.value,
                    "fmt": [f.format.bom, f.format.newline],
                }
                for f in ev.files
            ],
            "ag": [p.as_posix() for p in ev.absent_guards],
        }

    def encode(self, tx: TransactionRecord) -> str:
        base: dict[str, object] = {
            "ops": [self.op(o) for o in tx.operations],
            "eff": self.effects(tx.effects),
            "ig": tx.include_ignored_glob,
            "rl": tx.repair_links,
        }
        if isinstance(tx, PendingTransaction):
            base["k"] = "pending"
            base["fp"] = self.fingerprint(tx.fingerprint)
        else:
            base["k"] = "committed"
            base["ev"] = self.evidence(tx.evidence)
        base["src"] = self._sources
        return json.dumps(base, ensure_ascii=False, separators=(",", ":"))


class _Decoder:
    """Strictly validate and reconstruct a TransactionRecord from JSONB text and binary blobs."""

    def __init__(self, sources: list[str], blobs: Sequence[bytes]) -> None:
        self._sources = sources
        self._blobs = blobs

    def source(self, idx: object) -> str:
        i = _expect_int(idx, "source_idx")
        if not 0 <= i < len(self._sources):
            raise _corrupt(f"source_idx out of range: {i}")
        return self._sources[i]

    def blob(self, idx: object) -> bytes:
        i = _expect_int(idx, "blob_idx")
        if not 0 <= i < len(self._blobs):
            raise _corrupt(f"blob_idx out of range: {i}")
        return self._blobs[i]

    def part(self, raw: object) -> VfsPathPart:
        items = _expect_list(raw, "VfsPathPart")
        if len(items) != 2:
            raise _corrupt("VfsPathPart must have length 2")
        try:
            return VfsPathPart(
                _expect_str(items[0], "part.name"),
                _expect_opt_int(items[1], "part.occ"),
            )
        except InputError as exc:
            raise _corrupt(str(exc)) from exc

    def vfs(self, raw: object) -> VfsPath:
        parts = tuple(self.part(item) for item in _expect_list(raw, "VfsPath"))
        for part in parts:
            if part.occurrence is not None:
                if part.heading_key is None:
                    raise _corrupt("occurrence allowed only on heading segments")
                continue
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

    def opt_vfs(self, raw: object) -> VfsPath | None:
        return None if raw is None else self.vfs(raw)

    def dest(self, raw: object) -> VfsDestination:
        d = _expect_dict(raw, frozenset({"p", "b"}), "VfsDestination")
        return VfsDestination(
            path=self.vfs(d["p"]),
            before=None if d["b"] is None else self.part(d["b"]),
        )

    def context(self, raw: object) -> UpdateContext | None:
        if raw is None:
            return None
        d = _expect_dict(raw, frozenset({"b", "a", "h"}), "UpdateContext")
        hunk_raw = d["h"]
        hunk: HunkConstraints | None = None
        if hunk_raw is not None:
            hd = _expect_dict(hunk_raw, frozenset({"a", "e"}), "HunkConstraints")
            hunk = HunkConstraints(
                anchors=tuple(
                    _expect_str(x, "anchor") for x in _expect_list(hd["a"], "anchors")
                ),
                eof=_expect_bool(hd["e"], "eof"),
            )
        return UpdateContext(
            before=_expect_str(d["b"], "before"),
            after=_expect_str(d["a"], "after"),
            hunk=hunk,
        )

    def op(self, raw: object) -> Operation:
        obj, kind = _expect_tag(raw, "Operation")
        if kind == "move":
            d = _expect_dict(obj, frozenset({"t", "s", "d", "drop"}), "Move")
            return Move(
                source=self.vfs(d["s"]),
                destination=self.dest(d["d"]),
                drop_donor_frontmatter=_expect_bool(d["drop"], "drop"),
            )
        if kind == "insert":
            d = _expect_dict(obj, frozenset({"t", "c", "d"}), "Insert")
            c_raw = d["c"]
            if not isinstance(c_raw, dict):
                raise _corrupt("Insert content must be an object")
            c = cast(dict[object, object], c_raw)
            if len(c) != 1:
                raise _corrupt("Insert content must have one key")
            content: str | VfsPath = (
                self.vfs(c["p"])
                if "p" in c
                else _expect_str(c.get("s"), "Insert.content")
            )
            return Insert(content=content, destination=self.dest(d["d"]))
        if kind == "remove":
            d = _expect_dict(obj, frozenset({"t", "p"}), "Remove")
            return Remove(target=self.vfs(d["p"]))
        if kind == "update":
            d = _expect_dict(obj, frozenset({"t", "p", "sc", "o", "n", "cx"}), "Update")
            return Update(
                target=self.vfs(d["p"]),
                scope=_expect_enum(UpdateScope, d["sc"], "Update.scope"),
                old=_expect_opt_str(d["o"], "Update.old"),
                new=_expect_str(d["n"], "Update.new"),
                context=self.context(d["cx"]),
            )
        raise _corrupt(f"unknown Operation kind: {kind!r}")

    def text_slice(self, raw: object) -> TextSlice:
        d = _expect_dict(raw, frozenset({"o", "f", "si", "st", "v", "ex"}), "TextSlice")
        excluded: list[Span] = []
        for item in _expect_list(d["ex"], "excluded"):
            pair = _expect_list(item, "Span")
            if len(pair) != 2:
                raise _corrupt("Span must have length 2")
            excluded.append(
                (
                    CharOffset(_expect_int(pair[0], "Span[0]")),
                    CharOffset(_expect_int(pair[1], "Span[1]")),
                )
            )
        try:
            return TextSlice(
                owner=self.vfs(d["o"]),
                fragment=_expect_enum(Fragment, d["f"], "fragment"),
                source=self.source(d["si"]),
                start=CharOffset(_expect_int(d["st"], "start")),
                value=_expect_str(d["v"], "value"),
                excluded=tuple(excluded),
            )
        except StorageError:
            raise
        except (InputError, ValueError, TypeError) as exc:
            raise _corrupt(f"invalid TextSlice: {exc}") from exc

    def gap(self, raw: object) -> GapEvidence:
        d = _expect_dict(raw, frozenset({"p", "l", "r"}), "GapEvidence")
        return GapEvidence(
            parent=self.vfs(d["p"]),
            left=None if d["l"] is None else self.part(d["l"]),
            right=None if d["r"] is None else self.part(d["r"]),
        )

    def endpoint(self, raw: object) -> PlacedSection | GapEvidence | ConsumedDocument:
        obj, kind = _expect_tag(raw, "endpoint")
        if kind == "placed":
            d = _expect_dict(obj, frozenset({"t", "pt", "s", "g"}), "PlacedSection")
            return PlacedSection(
                part=self.part(d["pt"]),
                source=_expect_str(d["s"], "source"),
                gap=self.gap(d["g"]),
            )
        if kind == "doc":
            d = _expect_dict(obj, frozenset({"t", "p", "s"}), "ConsumedDocument")
            return ConsumedDocument(
                path=self.vfs(d["p"]), text=_expect_str(d["s"], "text")
            )
        if kind == "gap":
            d = _expect_dict(obj, frozenset({"t", "g"}), "GapEndpoint")
            return self.gap(d["g"])
        raise _corrupt(f"unknown endpoint kind: {kind!r}")

    def _decode_text_change(self, obj: dict[object, object]) -> TextChange:
        d = _expect_dict(
            obj,
            frozenset({"t", "b", "a", "dk", "rm", "sc", "cx", "ro"}),
            "TextChange",
        )
        return TextChange(
            before=self.text_slice(d["b"]),
            after=self.text_slice(d["a"]),
            derived_kind=None
            if d["dk"] is None
            else _expect_enum(DerivedKind, d["dk"], "derived_kind"),
            replay_mode=_expect_enum(ReplayMode, d["rm"], "replay_mode"),
            scope=None
            if d["sc"] is None
            else _expect_enum(UpdateScope, d["sc"], "scope"),
            context=self.context(d["cx"]),
            retry_owner=self.opt_vfs(d["ro"]),
        )

    def _decode_physical_change(self, obj: dict[object, object]) -> PhysicalChange:
        d = _expect_dict(
            obj,
            frozenset({"t", "a", "p", "dir", "f", "ds", "or"}),
            "PhysicalChange",
        )
        files = tuple(
            RemovedFile(path=self.vfs(fd["p"]), raw=self.blob(fd["bi"]))
            for item in _expect_list(d["f"], "files")
            for fd in (_expect_dict(item, frozenset({"p", "bi"}), "RemovedFile"),)
        )
        return PhysicalChange(
            action=_expect_enum(PhysicalAction, d["a"], "action"),
            path=self.vfs(d["p"]),
            is_directory=_expect_bool(d["dir"], "is_directory"),
            files=files,
            directories=tuple(
                self.vfs(p) for p in _expect_list(d["ds"], "directories")
            ),
            origin=_expect_enum(ChangeOrigin, d["or"], "origin"),
        )

    def _decode_subtree_change(self, obj: dict[object, object]) -> SubtreeChange:
        d = _expect_dict(
            obj, frozenset({"t", "b", "a", "or", "rg", "fd", "ma"}), "SubtreeChange"
        )
        anchors = tuple(
            AnchorTarget(path=self.vfs(ad["p"]), slug=_expect_str(ad["s"], "slug"))
            for item in _expect_list(d["ma"], "merged_anchors")
            for ad in (_expect_dict(item, frozenset({"p", "s"}), "AnchorTarget"),)
        )
        return SubtreeChange(
            before=self.endpoint(d["b"]),
            after=self.endpoint(d["a"]),
            origin=_expect_enum(ChangeOrigin, d["or"], "origin"),
            restore_gap=None if d["rg"] is None else self.gap(d["rg"]),
            final_donor=self.opt_vfs(d["fd"]),
            merged_anchors=anchors,
        )

    def change(self, raw: object) -> Change:
        obj, kind = _expect_tag(raw, "Change")
        if kind == "text":
            return self._decode_text_change(obj)
        if kind == "wrapper":
            d = _expect_dict(obj, frozenset({"t", "p", "h", "a"}), "WrapperChange")
            return WrapperChange(
                document=self.vfs(d["p"]),
                heading_text=_expect_str(d["h"], "heading_text"),
                action=_expect_enum(WrapperAction, d["a"], "action"),
            )
        if kind == "reloc":
            d = _expect_dict(obj, frozenset({"t", "s", "d"}), "Relocation")
            return Relocation(source=self.vfs(d["s"]), destination=self.vfs(d["d"]))
        if kind == "phys":
            return self._decode_physical_change(obj)
        if kind == "sub":
            return self._decode_subtree_change(obj)
        raise _corrupt(f"unknown Change kind: {kind!r}")

    def _decode_resolved_moves(self, raw: object) -> tuple[ResolvedMove, ...]:
        moves: list[ResolvedMove] = []
        for item in _expect_list(raw, "resolved_moves"):
            md = _expect_dict(
                item, frozenset({"k", "s", "d", "dn", "oa"}), "ResolvedMove"
            )
            moves.append(
                ResolvedMove(
                    kind=_expect_enum(MoveKind, md["k"], "MoveKind"),
                    source=self.vfs(md["s"]),
                    destination=self.dest(md["d"]),
                    donors=tuple(self.vfs(p) for p in _expect_list(md["dn"], "donors")),
                    original_anchor=self.opt_vfs(md["oa"]),
                )
            )
        return tuple(moves)

    def _decode_anchor_changes(self, raw: object) -> tuple[AnchorChange, ...]:
        changes: list[AnchorChange] = []
        for item in _expect_list(raw, "anchor_changes"):
            ad = _expect_dict(item, frozenset({"b", "a"}), "AnchorChange")
            before = _expect_pair(ad["b"], "before")
            after = _expect_pair(ad["a"], "after")
            changes.append(
                AnchorChange(
                    before=AnchorTarget(
                        path=self.vfs(before[0]), slug=_expect_str(before[1], "slug")
                    ),
                    after=AnchorTarget(
                        path=self.vfs(after[0]), slug=_expect_str(after[1], "slug")
                    ),
                )
            )
        return tuple(changes)

    def effects(self, raw: object) -> ChangeSet:
        d = _expect_dict(
            raw, frozenset({"w", "warn", "rm", "tc", "rep", "ac"}), "ChangeSet"
        )
        tc: dict[VfsPath, int] = {}
        for item in _expect_list(d["tc"], "target_counts"):
            pair = _expect_pair(item, "target_count")
            tc[self.vfs(pair[0])] = _expect_int(pair[1], "count")
        return ChangeSet(
            write_set=tuple(self.change(c) for c in _expect_list(d["w"], "write_set")),
            warnings=tuple(
                _expect_str(w, "warning") for w in _expect_list(d["warn"], "warnings")
            ),
            resolved_moves=self._decode_resolved_moves(d["rm"]),
            target_counts=freeze(tc),
            replacements=_expect_opt_int(d["rep"], "replacements"),
            anchor_changes=self._decode_anchor_changes(d["ac"]),
        )

    def digest(self, raw: object) -> FileDigest:
        d = _expect_dict(raw, frozenset({"s", "h"}), "FileDigest")
        size = _expect_int(d["s"], "size")
        if size < 0:
            raise _corrupt("negative digest size")
        return FileDigest(size=size, sha256=_expect_str(d["h"], "sha256"))

    def identity(self, raw: object) -> FileIdentity:
        pair = _expect_pair(raw, "FileIdentity")
        return FileIdentity(
            _expect_int(pair[0], "device"), _expect_int(pair[1], "inode")
        )

    def fmt(self, raw: object) -> FileTextFormat:
        pair = _expect_pair(raw, "FileTextFormat")
        nl = _expect_str(pair[1], "newline")
        if nl not in ("\n", "\r\n"):
            raise _corrupt(f"invalid newline: {nl!r}")
        return FileTextFormat(bom=_expect_bool(pair[0], "bom"), newline=nl)

    def fs_entry(self, raw: object) -> FsEntry:
        d = _expect_dict(raw, frozenset({"t", "p", "id", "dir"}), "FsEntry")
        if d["t"] != "entry":
            raise _corrupt("expected FsEntry tag")
        return FsEntry(
            path=_expect_rel_path(d["p"], "FsEntry.path"),
            identity=self.identity(d["id"]),
            is_directory=_expect_bool(d["dir"], "FsEntry.dir"),
        )

    def fingerprint(self, raw: object) -> ReviewFingerprint:
        d = _expect_dict(raw, frozenset({"ri", "md", "ab"}), "ReviewFingerprint")
        ri = {
            self.vfs(pair[0]): tuple(
                self.vfs(m) for m in _expect_list(pair[1], "members")
            )
            for item in _expect_list(d["ri"], "relocation_inventories")
            for pair in (_expect_pair(item, "ri_pair"),)
        }
        md = {
            self.vfs(pair[0]): self.digest(pair[1])
            for item in _expect_list(d["md"], "merge_donor_digests")
            for pair in (_expect_pair(item, "md_pair"),)
        }
        ab = {
            self.vfs(pair[0]): self.digest(pair[1])
            for item in _expect_list(d["ab"], "ambiguous_base")
            for pair in (_expect_pair(item, "ab_pair"),)
        }
        return ReviewFingerprint(
            relocation_inventories=ri, merge_donor_digests=md, ambiguous_base=ab
        )

    def _decode_revision_value(self, raw: object) -> FsEntry | FileGuard | None:
        if raw is None:
            return None
        val_obj, val_tag = _expect_tag(raw, "revision")
        if val_tag == "entry":
            return self.fs_entry(val_obj)
        if val_tag != "guard":
            raise _corrupt(f"unknown revision tag: {val_tag!r}")
        gd = _expect_dict(val_obj, frozenset({"t", "id", "dg", "m"}), "FileGuard")
        return FileGuard(
            identity=self.identity(gd["id"]),
            digest=self.digest(gd["dg"]),
            mode=FilePermissions(_expect_int(gd["m"], "mode")),
        )

    def _decode_revisions(self, raw: object) -> dict[Path, FsEntry | FileGuard | None]:
        revs: dict[Path, FsEntry | FileGuard | None] = {}
        for item in _expect_list(raw, "revisions"):
            pair = _expect_pair(item, "rev_pair")
            revs[_expect_rel_path(pair[0], "rev.path")] = self._decode_revision_value(
                pair[1]
            )
        return revs

    def _decode_relocations(self, raw: object) -> tuple[FsMove, ...]:
        return tuple(
            FsMove(
                source=_expect_rel_path(md["s"], "move.source"),
                destination=_expect_rel_path(md["d"], "move.destination"),
                members=tuple(
                    self.fs_entry(e) for e in _expect_list(md["m"], "move.members")
                ),
            )
            for item in _expect_list(raw, "relocations")
            for md in (_expect_dict(item, frozenset({"s", "d", "m"}), "FsMove"),)
        )

    def _decode_committed_files(self, raw: object) -> tuple[CommittedFile, ...]:
        return tuple(
            CommittedFile(
                path=_expect_rel_path(fd["p"], "file.path"),
                action=_expect_enum(CommittedFileAction, fd["a"], "file.action"),
                format=self.fmt(fd["fmt"]),
            )
            for item in _expect_list(raw, "files")
            for fd in (
                _expect_dict(item, frozenset({"p", "a", "fmt"}), "CommittedFile"),
            )
        )

    def evidence(self, raw: object) -> PhysicalEvidence:
        d = _expect_dict(
            raw,
            frozenset({"rev", "cr", "rf", "rel", "cw", "f", "ag"}),
            "PhysicalEvidence",
        )
        created = {
            _expect_rel_path(pair[0], "created.path"): self.identity(pair[1])
            for item in _expect_list(d["cr"], "created")
            for pair in (_expect_pair(item, "created_pair"),)
        }
        restore_formats = {
            _expect_rel_path(pair[0], "rf.path"): self.fmt(pair[1])
            for item in _expect_list(d["rf"], "restore_formats")
            for pair in (_expect_pair(item, "rf_pair"),)
        }
        absent = tuple(
            _expect_rel_path(p, "absent_guard")
            for p in _expect_list(d["ag"], "absent_guards")
        )
        return PhysicalEvidence(
            revisions=self._decode_revisions(d["rev"]),
            created=created,
            restore_formats=restore_formats,
            relocations=self._decode_relocations(d["rel"]),
            cleanup_warnings=tuple(
                _expect_str(w, "cleanup_warning")
                for w in _expect_list(d["cw"], "cleanup_warnings")
            ),
            files=self._decode_committed_files(d["f"]),
            absent_guards=absent,
        )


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
    if not isinstance(parsed, dict):
        raise _corrupt("root payload must be an object")
    parsed_obj = cast(dict[object, object], parsed)
    kind = _expect_str(parsed_obj.get("k"), "k")
    if kind == "pending":
        d = _expect_dict(
            parsed_obj,
            frozenset({"k", "ops", "eff", "ig", "rl", "fp", "src"}),
            "PendingTransaction",
        )
    elif kind == "committed":
        d = _expect_dict(
            parsed_obj,
            frozenset({"k", "ops", "eff", "ig", "rl", "ev", "src"}),
            "CommittedTransaction",
        )
    else:
        raise _corrupt(f"unknown record kind: {kind!r}")
    sources = [_expect_str(s, "source") for s in _expect_list(d["src"], "src")]
    decoder = _Decoder(sources, blobs)
    try:
        ig = validate_glob(_expect_opt_str(d["ig"], "include_ignored_glob"))
    except InputError as exc:
        raise _corrupt(f"invalid include_ignored_glob: {exc}") from exc
    ops = tuple(decoder.op(o) for o in _expect_list(d["ops"], "ops"))
    eff = decoder.effects(d["eff"])
    rl = _expect_bool(d["rl"], "repair_links")
    if kind == "pending":
        return PendingTransaction(
            operations=ops,
            effects=eff,
            fingerprint=decoder.fingerprint(d["fp"]),
            include_ignored_glob=ig,
            repair_links=rl,
        )
    return CommittedTransaction(
        operations=ops,
        effects=eff,
        evidence=decoder.evidence(d["ev"]),
        include_ignored_glob=ig,
        repair_links=rl,
    )
