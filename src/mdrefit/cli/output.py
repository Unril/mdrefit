"""Emit CLI results with the requested serialization and separate diagnostics."""

__lazy_modules__ = [
    "mdrefit._json",
    "mdrefit.backend",
    "mdrefit.cli.rendering",
    "mdrefit.domain.changes",
    "mdrefit.query",
]

from collections.abc import Mapping, Sequence
from typing import Literal, cast

from .._json import dumps
from ..backend import (
    ApplyResult,
    EditResult,
    NoopResult,
    PreparedEdit,
    TransactionSummary,
)
from ..domain.changes import UNRESOLVED_REFERENCE_PREFIX
from ..errors import InputError, InputErrorCode
from ..query import QueryMeta, QueryPage
from ..source import SourceString
from .context import CliContext, ValueFormat
from .rendering import (
    build_table,
    edit_summary,
    file_summary,
    format_status_json_rows,
    format_status_table_rows,
    review_label,
    review_totals,
    summary_highlighter,
)

__all__ = [
    "FORMAT_DEFAULTS",
    "QueryFormat",
    "StatusFormat",
    "choose_view",
    "default_format",
    "emit_apply_result",
    "emit_gc",
    "emit_page",
    "emit_status",
]

FORMAT_DEFAULTS = "Defaults to `text` on a terminal and `ndjson` when redirected."
StatusFormat = Literal[ValueFormat, "table"]
QueryFormat = Literal[StatusFormat, "patch", "raw"]
type _View = Literal["path", "selection", "review"]


def default_format(ctx: CliContext) -> Literal["text", "ndjson"]:
    """Choose a data format based on stdout alone."""
    return "text" if ctx.stdout_is_tty() else "ndjson"


def choose_view(fmt: QueryFormat, select: str | None, *, edit: bool) -> _View:
    """Distinguish a bare review from projected paths and explicit jq results."""
    if select is not None:
        return "selection"
    if not edit:
        return "path"
    if fmt == "raw":
        raise InputError(
            InputErrorCode.INVALID_QUERY, "Select a scalar with --result or --select."
        )
    return "review"


def _text_warnings(page: EditResult | ApplyResult) -> list[str]:
    """Keep distinct review warnings visible even in a workspace with many broken links."""
    limit = 5
    visible: list[str] = []
    unresolved = 0
    for warning in page.warnings:
        if warning.startswith(UNRESOLVED_REFERENCE_PREFIX):
            unresolved += 1
            if unresolved > limit:
                continue
        visible.append(warning)
    if unresolved > limit:
        extra = unresolved - limit
        label = (
            "1 more unresolved reference"
            if extra == 1
            else f"{extra} more unresolved references"
        )
        hint = (
            f"See all unresolved references with mdrefit query {page.edit_id} -F json"
            if isinstance(page, EditResult)
            else "Run mdrefit query -s '.audit.broken[]' --fail-if-any to audit the current workspace."
        )
        visible.append(f"{label}. {hint}")
    return visible


def _emit_warnings(ctx: CliContext, warnings: Sequence[str]) -> None:
    """Emit edit or scan warnings strictly to stderr."""
    for warning in warnings:
        ctx.write_diagnostic(f"warning: {warning}", style="mdrefit.warning")


def _emit_review_diagnostics(ctx: CliContext, page: EditResult, *, text: bool) -> None:
    """Text preparations already include the edit summary on stdout."""
    _emit_warnings(ctx, _text_warnings(page) if text else page.warnings)
    if not text or not isinstance(page, PreparedEdit):
        ctx.write_diagnostic(review_label(page))


def _emit_query_meta(ctx: CliContext, meta: QueryMeta | None) -> None:
    """Write query execution completeness metadata strictly to stderr."""
    if meta is None:
        return
    ctx.write_diagnostic(
        f"meta: scanned={meta.scanned} excluded={len(meta.excluded)} "
        f"skipped={len(meta.skipped)} total={meta.total}"
    )
    for excluded in meta.excluded:
        ctx.write_diagnostic(f"  excluded: {excluded}")
    for skipped in meta.skipped:
        ctx.write_diagnostic(f"  skipped: {skipped}", style="mdrefit.warning")
    if not meta.scanned and meta.excluded:
        ctx.write_diagnostic(
            "warning: No Markdown files scanned. Check --exclude patterns "
            "and .gitignore rules, or retry with --no-ignore.",
            style="mdrefit.warning",
        )


def emit_apply_result(
    ctx: CliContext, result: ApplyResult, *, fmt: ValueFormat
) -> None:
    """Emit ApplyResult as JSON or a short human summary."""
    if fmt != "text":
        ctx.write_values((result.to_dict(),), fmt=fmt)
        return
    ctx.write_stdout_text(
        edit_summary(result) + "\n", highlighter=summary_highlighter()
    )
    _emit_warnings(ctx, _text_warnings(result))


def _emit_raw(ctx: CliContext, page: QueryPage[object]) -> None:
    if (
        len(page.items) != 1
        or page.truncated
        or not isinstance(page.items[0], str | bool | int | float | None)
    ):
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            "Raw output requires exactly one scalar from a complete result.",
        )
    value = page.items[0]
    if value is not None:
        ctx.write_stdout_text(
            value if isinstance(value, str) else dumps(value), raw_uncolored=True
        )


def _emit_text(ctx: CliContext, page: QueryPage[object], *, view: _View) -> None:
    if view == "selection":
        ctx.write_values(page.items, fmt="text")
        return
    if page.items and isinstance(page.items[0], SourceString) and ctx.stdout_is_tty():
        ctx.write_source(page.items[0])
        return
    if page.items and isinstance(page.items[0], str):
        _emit_raw(ctx, page)
        return
    rows = cast(Sequence[Mapping[str, object]], page.items)
    if view == "path":
        ctx.write_stdout_text(
            "".join(
                f"{row['path']}{'/' if row['kind'] == 'directory' else ''}\n"
                for row in rows
            ),
            raw_uncolored=True,
        )
        return
    assert isinstance(page, EditResult)
    ctx.write_stdout_text(
        "".join(file_summary(row) + "\n" for row in rows), raw_uncolored=True
    )
    footer = (
        edit_summary(page)
        if isinstance(page, PreparedEdit)
        else review_totals(rows, truncated=page.truncated)
    )
    ctx.write_stdout_text(footer + "\n", highlighter=summary_highlighter())


def _export_patch(ctx: CliContext, page: QueryPage[object]) -> None:
    if not isinstance(page, EditResult) or page.truncated:
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            "Patch export requires a complete edit.",
        )
    if page.patch_error:
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            f"{page.patch_error} Review the edit and use apply or undo by ID.",
        )
    rows = cast(tuple[Mapping[str, str], ...], page.items)
    ctx.write_stdout_text("".join(item["diff"] for item in rows), raw_uncolored=True)


def _review_output_error(page: EditResult, error: InputError) -> InputError:
    """Keep the saved ID available when the requested export cannot be rendered."""
    label = "Prepared edit" if isinstance(page, PreparedEdit) else "Edit"
    return InputError(
        error.code,
        f"{label} {page.edit_id}. Inspect it with query {page.edit_id}. {error.detail}",
    )


def emit_page(
    ctx: CliContext,
    page: QueryPage[object] | NoopResult,
    fmt: QueryFormat,
    *,
    view: _View,
) -> None:
    """Serialize a query or preparation and keep diagnostics out of data streams."""
    if (fmt == "json" or (fmt == "ndjson" and view == "review")) and (
        isinstance(page, EditResult) or not isinstance(page, QueryPage)
    ):
        ctx.write_values((page.to_dict(),), fmt=fmt)
        if isinstance(page, EditResult):
            _emit_query_meta(ctx, page.meta)
        return
    if not isinstance(page, QueryPage):
        _emit_warnings(ctx, page.warnings)
        return
    try:
        _emit_values(ctx, page, fmt, view=view)
    except InputError as error:
        if isinstance(page, EditResult):
            raise _review_output_error(page, error) from error
        raise
    _emit_query_meta(ctx, page.meta)
    if isinstance(page, EditResult):
        _emit_review_diagnostics(ctx, page, text=fmt == "text" and view == "review")


def _emit_values(
    ctx: CliContext, page: QueryPage[object], fmt: QueryFormat, *, view: _View
) -> None:
    if fmt in ("json", "ndjson"):
        ctx.write_values(page.items if fmt == "ndjson" else (page.items,), fmt=fmt)
    elif fmt == "text":
        _emit_text(ctx, page, view=view)
    elif fmt == "patch":
        _export_patch(ctx, page)
    elif fmt == "table":
        _emit_table(ctx, page.items)
    else:
        _emit_raw(ctx, page)


def _emit_table(ctx: CliContext, rows: Sequence[object]) -> None:
    """Validate all rows before rendering, suppressing the header for empty results."""
    table = build_table(rows, color=ctx.use_color())
    if table is not None:
        ctx.write_renderable(table)


def _select_status_rows(
    summaries: Sequence[TransactionSummary], limit: int
) -> tuple[list[tuple[int, TransactionSummary]], int]:
    """Keep flagged edits visible at their original positions beyond the limit."""
    indexed = list(enumerate(summaries, start=1))
    if limit <= 0 or len(indexed) <= limit:
        return indexed, 0
    selected = indexed[:limit] + [pair for pair in indexed[limit:] if pair[1].busy]
    return selected, len(indexed) - len(selected)


def emit_status(
    ctx: CliContext,
    summaries: Sequence[TransactionSummary],
    *,
    all_workspaces: bool,
    fmt: StatusFormat,
    limit: int | None,
) -> None:
    """Keep transaction references stable when a limited table includes busy edits."""
    if limit is None:
        limit = 5 if fmt in ("text", "table") else 0
    selected, omitted = _select_status_rows(summaries, limit)
    if fmt in ("json", "ndjson"):
        rows = format_status_json_rows(selected, all_workspaces=all_workspaces)
        ctx.write_values(rows if fmt == "ndjson" else (rows,), fmt=fmt)
        return
    _emit_table(ctx, format_status_table_rows(selected, all_workspaces=all_workspaces))
    if omitted > 0:
        ctx.write_diagnostic(
            f"Showing {len(selected)} of {len(summaries)} transaction(s). Use -n 0 to show all."
        )


def emit_gc(ctx: CliContext, removed: int, fmt: ValueFormat) -> None:
    """Report the number of expired transactions removed by this invocation."""
    if fmt != "text":
        ctx.write_values(({"removed": removed},), fmt=fmt)
    else:
        ctx.write_stdout_text(f"Removed {removed} transaction(s).\n")
