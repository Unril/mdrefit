"""Evaluate a single address against a workspace or supplied edit object."""

import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from math import isfinite
from typing import cast

from .common import EditRef
from .domain.intents import QuerySource, Step, Update
from .domain.paths import VfsPath, validate_glob
from .domain.workspace import VfsEntryKind, VirtualWorkspace
from .errors import InputError, InputErrorCode
from .jq.links import LinkStatus, QueryMeta
from .jq.nodes import NodeTree, VfsNode
from .jq.selection import Selection, string_values

__all__ = [
    "GeneratedContent",
    "LinkStatus",
    "QueryMeta",
    "QueryPage",
    "QueryRoot",
    "VfsNode",
    "VfsQuery",
    "query_vfs",
    "walk_vfs",
]

_ROOT_PATH = VfsPath()


@dataclass(frozen=True, slots=True, kw_only=True)
class QueryRoot:
    """Resolve the syntax once, before choosing whether to open history."""

    ref: EditRef | None = None
    path: VfsPath | None = None

    @classmethod
    def parse(cls, text: str) -> QueryRoot:
        """A leading ./ forces a live path even when the first segment looks like an ID."""
        head, _, tail = text.partition("/")
        if EditRef.is_valid(head):
            return cls(
                ref=EditRef.parse(head),
                path=VfsPath()
                if tail == "."
                else VfsPath.parse_read(tail)
                if tail
                else None,
            )
        path = text.removeprefix("./")
        return cls(path=VfsPath() if path == "." else VfsPath.parse_read(path))


@dataclass(frozen=True, slots=True, kw_only=True)
class VfsQuery:
    """Bound traversal, bind jq variables and page the resulting values."""

    max_depth: int | None = None
    heading_depth: int | None = None
    select: str | None = None
    vars: Mapping[str, object] | None = None
    no_ignore: bool = False
    exclude: tuple[str, ...] = ()
    max_lines: int | None = None
    patch: bool = False
    skip: int = 0
    limit: int | None = None
    max_page_bytes: int | None = None
    _selection: Selection | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        """Validate options and compile any selection before the first workspace read."""
        _validate_non_negative("max_depth", self.max_depth)
        _validate_non_negative("heading_depth", self.heading_depth)
        _validate_non_negative("skip", self.skip)
        if self.patch and (
            self.select is not None
            or self.max_depth is not None
            or self.heading_depth is not None
            or self.exclude
            or self.no_ignore
            or self.limit is not None
            or self.skip
            or self.max_lines is not None
        ):
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                "Patch requires an unfiltered, unpaged edit without clipping",
            )
        if self.max_lines is not None and not 1 <= self.max_lines <= 500:
            raise InputError(
                InputErrorCode.INVALID_QUERY, "max_lines must be between 1 and 500"
            )
        if self.limit is not None and self.limit < 1:
            raise InputError(
                InputErrorCode.INVALID_QUERY, f"limit must be >= 1, got {self.limit}"
            )
        for pattern in self.exclude:
            validate_glob(pattern)
        if self.select is not None:
            object.__setattr__(
                self, "_selection", Selection.compile(self.select, variables=self.vars)
            )

    def paginate(self, items: Iterator[object]) -> QueryPage[object]:
        """Read one extra result for pagination. Audits finish when the field is read."""
        page: list[object] = []
        total = 0
        used = 0
        for total, value in enumerate(items, start=1):
            if total <= self.skip:
                continue
            if len(page) == self.limit:
                break
            item = _export_value(value) if self.select is not None else value
            if self.max_page_bytes is not None:
                used = _page_bytes_with(item, used=used, limit=self.max_page_bytes)
                if used > self.max_page_bytes:
                    break
            page.append(item)
        offset = self.skip + len(page)
        truncated = offset < total
        return QueryPage(
            items=tuple(page),
            truncated=truncated,
            next_skip=offset if truncated else None,
        )

    def project(self, record: dict[str, object]) -> QueryPage[object]:
        """Evaluate one jq input and detach only the results retained on this page."""
        if self._selection is None:
            raise InputError(
                InputErrorCode.INVALID_QUERY, "An object projection requires select"
            )
        return self.paginate(self._selection.run(record))


def _validate_non_negative(name: str, value: int | None) -> None:
    """Reject negative depth or skip arguments with InputError."""
    if value is not None and value < 0:
        raise InputError(
            InputErrorCode.INVALID_QUERY, f"{name} must be non-negative, got {value}"
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class QueryPage[T]:
    """Paginated read-only query result carrying optional execution metadata."""

    items: tuple[T, ...]
    truncated: bool
    next_skip: int | None
    meta: QueryMeta | None = None

    def to_dict(self) -> dict[str, object]:
        """Return the shared wire page, retaining null cursors and audit metadata."""
        return {
            "items": list(self.items),
            "truncated": self.truncated,
            "next_skip": self.next_skip,
            "meta": self.meta.to_dict() if self.meta is not None else None,
        }


def _json_text(text: str) -> str:
    if not text.isascii() and re.search(r"[\ud800-\udfff]", text):
        raise InputError(
            InputErrorCode.INVALID_QUERY, "jq emitted invalid Unicode text."
        )
    return text


def _export_value(value: object) -> object:
    """Detach selected objects and check JSON scalars only after jq has run."""
    if isinstance(value, float) and not isfinite(value):
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            "JSON cannot represent NaN or infinity. Select a finite number or null.",
        )
    if isinstance(value, str):
        return _json_text(value)
    if isinstance(value, dict):
        return {
            _json_text(key): _export_value(child)
            for key, child in cast(dict[str, object], value).items()
        }
    if isinstance(value, list):
        return [_export_value(child) for child in cast(list[object], value)]
    return value


def _page_bytes_with(item: object, *, used: int, limit: int) -> int:
    """Measure the next record once. An oversized first record cannot be paged."""
    size = len(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode())
    if used:
        return used + 1 + size  # Comma before subsequent records.
    size += 2  # Array brackets.
    if size > limit:
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            f"One record exceeds the page budget ({limit / 1024:g} KiB). "
            "Read a section, select fewer fields, use .trimmed or export with the CLI.",
        )
    return size


def query_vfs(
    workspace: VirtualWorkspace,
    query: VfsQuery = VfsQuery(),
    *,
    root: VfsPath = _ROOT_PATH,
) -> QueryPage[object]:
    """Read one literal, list one directory or evaluate one selected object."""
    if query.patch or query.max_lines is not None:
        raise InputError(
            InputErrorCode.INVALID_QUERY, "Patch and max_lines require a bare edit"
        )
    tree = NodeTree(workspace, query, root)
    row = tree.address()
    if query.select is not None:
        page = query.project(tree.record(row))
        return replace(page, meta=tree.meta)
    if row.node.kind is VfsEntryKind.DIRECTORY:
        return query.paginate(child.node.to_summary() for child in tree.children(row))
    return query.paginate(iter((tree.literal(row),)))


class GeneratedContent:
    """Reuse compiled filters within one pass, never the results of a draft read."""

    def __init__(self) -> None:
        self._filters: dict[str, Selection] = {}

    def resolve(
        self, workspace: VirtualWorkspace, step: Step, source: QuerySource
    ) -> Step:
        """Generate the complete insertion or replacement against this step's input."""
        if source.select not in self._filters:
            self._filters[source.select] = Selection.compile(source.select)
        tree = NodeTree(workspace, VfsQuery(), source.root)
        items = self._filters[source.select].run(tree.record(tree.address()))
        values = [
            _json_text(value)
            for value in string_values(items, hint="Select text to generate Markdown.")
        ]
        meta = tree.meta
        if meta is not None and meta.skipped:
            raise InputError(
                InputErrorCode.INVALID_QUERY, f"Incomplete scan: {meta.skipped[0]}"
            )
        if isinstance(step.operation, Update) and not values:
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                'Replacement query returned no results. Emit "" to clear the text.',
            )
        return step.with_generated_text("\n".join(values))


def walk_vfs(
    workspace: VirtualWorkspace,
    query: VfsQuery = VfsQuery(),
    *,
    roots: tuple[VfsPath, ...] = (_ROOT_PATH,),
    kinds: frozenset[VfsEntryKind] | None = None,
) -> Iterator[VfsNode]:
    """Yield immutable structure without retaining document sources or query fields."""
    for root in roots:
        tree = NodeTree(workspace, query, root)
        for row in tree.walk(tree.address()):
            if (root.parts or row.node.path.parts) and (
                kinds is None or row.node.kind in kinds
            ):
                yield row.node
