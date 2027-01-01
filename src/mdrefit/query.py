"""Evaluate a single address against a workspace or supplied edit object."""

__lazy_modules__ = [
    "mdrefit._json",
    "mdrefit.domain.preview",
    "mdrefit.jq.edits",
    "mdrefit.jq.records",
    "mdrefit.jq._field_types",
    "mdrefit.source",
]

import re
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from math import isfinite
from typing import cast

from ._json import dumps
from .common import MAX_TRIMMED_LINES, EditRef
from .domain.intents import QuerySource, Step, Update, operation_targets
from .domain.paths import VfsPath, validate_glob
from .domain.preview import PreviewMode
from .domain.workspace import VfsEntryKind, VirtualWorkspace
from .errors import InputError, InputErrorCode
from .jq._field_types import CODE_BLOCK
from .jq.edits import EditView, summaries
from .jq.links import LinkStatus, QueryMeta, ScanTracker
from .jq.nodes import NodeTree
from .jq.records import LazyRecord
from .jq.selection import Selection, string_values
from .source import CodeBlock, SourceString

__all__ = [
    "GeneratedContent",
    "LinkStatus",
    "QueryMeta",
    "QueryPage",
    "QueryRoot",
    "ScanTracker",
    "VfsQuery",
    "query_review",
    "query_vfs",
    "string_values",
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
        head, separator, tail = text.partition("/")
        if EditRef.is_valid(head):
            return cls(
                ref=EditRef.parse(head),
                path=VfsPath.parse_operation(tail, read_only=True)
                if separator
                else None,
            )
        return cls(path=VfsPath.parse_operation(text, read_only=True))


@dataclass(frozen=True, slots=True, kw_only=True)
class VfsQuery:
    """Select values from one root and page the results."""

    select: str | None = None
    vars: Mapping[str, object] | None = None
    no_ignore: bool = False
    exclude: tuple[str, ...] = ()
    max_lines: int | None = None
    patch: bool = False
    skip: int = 0
    limit: int | None = None
    max_page_bytes: int | None = None
    selection: Selection | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        """Validate options and compile any selection before the first workspace read."""
        if self.skip < 0:
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                f"skip must be non-negative, got {self.skip}",
            )
        if self.patch and (
            self.select is not None
            or self.exclude
            or self.no_ignore
            or self.limit is not None
            or self.max_page_bytes is not None
            or self.skip
            or self.max_lines is not None
        ):
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                "Patch requires an unfiltered, unpaged edit without clipping",
            )
        if self.max_lines is not None and not 1 <= self.max_lines <= MAX_TRIMMED_LINES:
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                f"max_lines must be between 1 and {MAX_TRIMMED_LINES}",
            )
        if self.limit is not None and self.limit < 1:
            raise InputError(
                InputErrorCode.INVALID_QUERY, f"limit must be >= 1, got {self.limit}"
            )
        for pattern in self.exclude:
            validate_glob(pattern)
        if self.select is not None:
            object.__setattr__(
                self, "selection", Selection.compile(self.select, variables=self.vars)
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
            item = _export_value(value, top_level=True)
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
            InputErrorCode.INVALID_QUERY, "Query result contains invalid Unicode text."
        )
    return text


def _export_object(record: dict[str, object], *, top_level: bool) -> dict[str, object]:
    """Keep preview source only for a complete block at the top of the stream."""
    # Directory summaries are plain dicts and need no jq interpreter.
    if type(record) is dict or not isinstance(record, LazyRecord):
        return {_json_text(key): _export_value(child) for key, child in record.items()}
    summary = {
        _json_text(key): _export_value(child) for key, child in record.summary_items()
    }
    if top_level and record.field_types is CODE_BLOCK:
        return CodeBlock(summary, code=cast(SourceString, record["code"]))
    return summary


def _export_value(value: object, *, top_level: bool = False) -> object:
    """Detach selected objects and check JSON scalars only after jq has run."""
    if (
        isinstance(value, int)
        and value.bit_length() > sys.int_info.str_digits_check_threshold
    ):
        # jq arithmetic can exceed the decimal conversion limit even with small inputs.
        try:
            str(value)
        except ValueError as err:
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                "Query result exceeds the integer digit limit. Select a smaller number.",
            ) from err
    if isinstance(value, float) and not isfinite(value):
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            "JSON cannot represent NaN or infinity. Select a finite number or null.",
        )
    if isinstance(value, str):
        return _json_text(value)
    if isinstance(value, dict):
        return _export_object(cast(dict[str, object], value), top_level=top_level)
    if isinstance(value, list):
        return [_export_value(child) for child in cast(list[object], value)]
    return value


def _page_bytes_with(item: object, *, used: int, limit: int) -> int:
    """Measure the next record once. An oversized first record cannot be paged."""
    size = len(dumps(item).encode())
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


def query_review(
    edit: EditView,
    query: VfsQuery,
) -> tuple[QueryPage[object], tuple[str, ...]]:
    """Project or paginate one review and append any truncation or filter warning."""
    if query.selection is None:
        page = query.paginate(summaries(edit.review, patch=query.patch))
        shown = len(page.items)
    else:
        record = edit.record(max_lines=query.max_lines)
        page = query.paginate(query.selection.run(record))
        shown = None
    total = edit.review.total
    if shown == total:
        return page, edit.warnings
    action = "Applying" if edit.mode is PreviewMode.PREVIEW else "Undoing"
    if shown is None:
        warning = f"{action} this edit changes {total} {edit.review.unit}."
    else:
        warning = f"Showing {shown} of {total} {edit.review.unit}. {action} this edit changes all {total}."
    return page, (*edit.warnings, warning)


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
    tree = NodeTree(workspace, root, no_ignore=query.no_ignore, exclude=query.exclude)
    row = tree.address()
    if query.selection is not None:
        page = query.paginate(tree.select(row, query.selection))
        return replace(page, meta=tree.meta)
    if row.node.kind is VfsEntryKind.DIRECTORY:
        return query.paginate(tree.summaries())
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
        tree = NodeTree(
            workspace, source.root, include_ignored_glob=step.include_ignored_glob
        )
        (target,) = operation_targets(step.operation, writes_only=True)
        items = tree.select(tree.address(), self._filters[source.select], output=target)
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
