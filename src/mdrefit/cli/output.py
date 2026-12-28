"""Emit CLI results with the requested serialization and separate diagnostics."""

__lazy_modules__ = [
    "mdrefit.backend",
    "mdrefit.cli.rendering",
    "mdrefit.jq.selection",
    "mdrefit.query",
]

from collections.abc import Mapping, Sequence
from typing import Literal, cast

from ..backend import (
    ApplyResult,
    EditResult,
    NoopResult,
    PreparedEdit,
    TransactionSummary,
)
from ..errors import InputError, InputErrorCode
from ..jq.selection import string_values
from ..query import QueryMeta, QueryPage
from .context import CliContext
from .rendering import (
    build_table,
    edit_summary,
    file_summary,
    format_status_table_rows,
    review_label,
    review_totals,
    summary_highlighter,
    text_warnings,
)

QueryFormat = Literal["ndjson", "json", "table", "plain", "text", "patch", "raw"]


def choose_format(
    ctx: CliContext, fmt: QueryFormat | None, select: str | None, *, edit: bool
) -> QueryFormat | None:
    """Choose selection defaults independently of the shape emitted by jq."""
    if select is not None:
        if fmt in ("text", "patch"):
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                f"{fmt} requires an unfiltered request.",
            )
        return fmt or ("json" if ctx.stdout_is_tty() else "ndjson")
    if edit:
        if fmt in ("plain", "raw"):
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                "Select strings with --result or --select.",
            )
        return fmt or "text"
    return fmt


def _emit_warnings(ctx: CliContext, warnings: Sequence[str]) -> None:
    """Emit edit or scan warnings strictly to stderr."""
    for warning in warnings:
        ctx.write_diagnostic(f"warning: {warning}", style="mdrefit.warning")


def _emit_review_diagnostics(ctx: CliContext, page: EditResult, *, text: bool) -> None:
    """Text preparations already include the edit summary on stdout."""
    _emit_warnings(ctx, text_warnings(page) if text else page.warnings)
    if not text or not isinstance(page, PreparedEdit):
        ctx.write_diagnostic(review_label(page))


def _emit_query_meta(ctx: CliContext, meta: QueryMeta) -> None:
    """Write query execution completeness metadata strictly to stderr."""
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
    ctx: CliContext, result: ApplyResult, *, output_format: str
) -> None:
    """Emit compact ApplyResult as JSON or short human summary."""
    if output_format == "json":
        ctx.write_stdout_json(result.to_dict())
        return
    ctx.write_stdout_text(
        edit_summary(result) + "\n", highlighter=summary_highlighter()
    )
    _emit_warnings(ctx, text_warnings(result))


def _emit_strings(ctx: CliContext, page: QueryPage[object], fmt: QueryFormat) -> None:
    if fmt == "raw" and (len(page.items) != 1 or page.truncated):
        raise InputError(
            InputErrorCode.INVALID_QUERY, "Raw output requires exactly one string."
        )
    strings = string_values(
        page.items, hint="Use -F ndjson or json for non-string values."
    )
    end = "" if fmt == "raw" else "\n"
    ctx.write_stdout_text("".join(item + end for item in strings), raw_uncolored=True)


def _emit_summary(ctx: CliContext, page: QueryPage[object]) -> None:
    rows = cast(Sequence[Mapping[str, object]], page.items)
    if not rows or "action" not in rows[0]:
        for row in rows:
            suffix = "/" if row["kind"] == "directory" else ""
            ctx.write_stdout_text(f"{row['path']}{suffix}\n", raw_uncolored=True)
        return
    for row in rows:
        ctx.write_stdout_text(
            file_summary(row) + "\n", highlighter=summary_highlighter()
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
            InputErrorCode.INVALID_OPERATION,
            "Patch export requires a complete edit.",
        )
    if page.patch_error:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"{page.patch_error} Review the edit and use apply or undo by ID.",
        )
    rows = cast(tuple[Mapping[str, str], ...], page.items)
    ctx.write_stdout_text("".join(item["diff"] for item in rows), raw_uncolored=True)


def emit_page(
    ctx: CliContext,
    page: QueryPage[object] | NoopResult,
    fmt: QueryFormat | None,
) -> None:
    """Serialize a query or preparation and keep diagnostics out of data streams."""
    if not isinstance(page, QueryPage):
        if fmt == "json":
            ctx.write_stdout_json(page.to_dict())
        else:
            _emit_warnings(ctx, page.warnings)
        return
    if page.meta is not None:
        _emit_query_meta(ctx, page.meta)
    if fmt == "json":
        ctx.write_stdout_json(
            page.to_dict() if isinstance(page, EditResult) else list(page.items)
        )
        return
    if isinstance(page, EditResult):
        _emit_review_diagnostics(ctx, page, text=fmt == "text")
    _emit_values(ctx, page, fmt)


def _emit_values(
    ctx: CliContext, page: QueryPage[object], fmt: QueryFormat | None
) -> None:
    if fmt in (None, "text") and page.items and isinstance(page.items[0], str):
        fmt = "raw"
    if fmt is None:
        fmt = "text" if ctx.stdout_is_tty() else "ndjson"
    if fmt == "text":
        _emit_summary(ctx, page)
    elif fmt == "patch":
        _export_patch(ctx, page)
    elif fmt == "ndjson":
        ctx.write_stdout_ndjson(page.items)
    elif fmt == "table":
        table = build_table(page.items)
        if table is not None:
            ctx.write_renderable(table)
    else:
        _emit_strings(ctx, page, fmt)


def _select_status_rows(
    summaries: Sequence[TransactionSummary], limit: int
) -> tuple[list[tuple[int, TransactionSummary]], int]:
    """Keep flagged edits visible at their original positions beyond the limit."""
    indexed = list(enumerate(summaries, start=1))
    if limit <= 0 or len(indexed) <= limit:
        return indexed, 0
    selected = indexed[:limit] + [pair for pair in indexed[limit:] if pair[1].busy]
    return selected, len(indexed) - len(selected)


def _format_status_json_rows(
    selected: Sequence[tuple[int, TransactionSummary]], *, all_workspaces: bool
) -> list[dict[str, object]]:
    """Build structured JSON rows for mdrefit status."""
    return [
        {
            "ref": None if all_workspaces else f"-{idx}",
            "edit_id": s.edit_id,
            "workspace_root": s.workspace_root,
            "status": s.status.value,
            "busy": s.busy,
            "incomplete": s.incomplete,
            "diff_stats": s.diff_stats,
            "created_at": s.created_at.isoformat(),
            "updated_at": s.updated_at.isoformat(),
            "uncertain_paths": list(s.uncertain_paths),
        }
        for idx, s in selected
    ]


def emit_status(
    ctx: CliContext,
    summaries: Sequence[TransactionSummary],
    *,
    all_workspaces: bool,
    fmt: Literal["table", "json"],
    limit: int,
) -> None:
    """Keep transaction references stable when a limited table includes busy edits."""
    selected, omitted = _select_status_rows(summaries, limit)
    if fmt == "json":
        ctx.write_stdout_json(
            _format_status_json_rows(selected, all_workspaces=all_workspaces)
        )
    else:
        table = build_table(
            format_status_table_rows(selected, all_workspaces=all_workspaces)
        )
        if table is not None:
            ctx.write_renderable(table, end="\n")
        if omitted > 0:
            ctx.write_diagnostic(
                f"Showing {len(selected)} of {len(summaries)} transaction(s). Use -n 0 to show all."
            )


def emit_gc(
    ctx: CliContext, removed: int, output_format: Literal["text", "json"]
) -> None:
    """Report the number of expired transactions removed by this invocation."""
    if output_format == "json":
        ctx.write_stdout_json({"removed": removed})
    else:
        ctx.write_stdout_text(f"Removed {removed} transaction(s).\n")
