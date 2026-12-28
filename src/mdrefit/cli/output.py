"""Emit CLI results with the requested serialization and separate diagnostics."""

__lazy_modules__ = [
    "mdrefit.backend",
    "mdrefit.cli.rendering",
    "mdrefit.query",
    "mdrefit.query_select",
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
from ..common import ChangeView, ContentView, View
from ..errors import InputError, InputErrorCode
from ..query import QueryMeta, QueryPage
from ..query_select import string_values
from .context import CliContext
from .rendering import (
    build_table,
    build_vfs_tree,
    edit_summary,
    file_summary,
    format_links_text,
    format_stats_line,
    format_status_table_rows,
    highlighted_changes,
    link_report_highlighter,
    review_label,
    summary_highlighter,
    text_warnings,
)

QueryFormat = Literal["ndjson", "json", "table", "plain", "text", "patch"]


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


def _render_change_text(ctx: CliContext, header: str, diff_block: str = "") -> None:
    """Render a review while keeping individual diff lines intact on pipes."""
    if not ctx.use_color():
        parts = (header, diff_block.removesuffix("\n"))
        ctx.write_stdout_text("\n".join(filter(None, parts)) + "\n", raw_uncolored=True)
        return
    ctx.write_renderable(
        highlighted_changes(header, diff_block), end="\n", soft_wrap=True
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


def _emit_query_items(
    ctx: CliContext,
    items: Sequence[object],
    *,
    fmt: str,
    context: int,
) -> None:
    """Render the selected records without review metadata."""
    if fmt == "ndjson":
        ctx.write_stdout_ndjson(items)
    elif fmt == "json":
        ctx.write_stdout_json(list(items))
    elif fmt in ("table", "text"):
        rendered = (
            build_table(items)
            if fmt == "table"
            else build_vfs_tree(items, context_lines=context)
        )
        if rendered is not None:
            ctx.write_renderable(rendered, end="\n")
    elif fmt == "plain":
        strings = string_values(
            items, hint="Use -F ndjson or json for non-string values."
        )
        ctx.write_stdout_text(
            "".join(item + "\n" for item in strings), raw_uncolored=True
        )


def _render_changes(
    ctx: CliContext, result: QueryPage[object], view: ChangeView
) -> None:
    rows = cast(tuple[Mapping[str, object], ...], result.items)
    if view == ChangeView.STATS and rows:
        _render_change_text(ctx, format_stats_line(cast(Mapping[str, int], rows[0])))
        return
    for row in rows:
        header = file_summary(row)
        ops = cast(Sequence[str], row.get("operations", ()))
        header += "".join(f"\n  - {op}" for op in ops)
        block = (
            str(row.get(view.value, ""))
            if view in (ChangeView.DIFF, ChangeView.TRIMMED)
            else ""
        )
        _render_change_text(ctx, header, block)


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
    ctx.write_stdout_text(
        "".join(item.get("diff", "") for item in rows), raw_uncolored=True
    )


def _emit_raw(ctx: CliContext, page: QueryPage[object], *, explicit: bool) -> None:
    if len(page.items) > 1:
        if explicit:
            raise InputError(
                InputErrorCode.INVALID_QUERY, "Use JSON for multiple raw records."
            )
        ctx.write_stdout_json(list(page.items))
    elif page.items:
        ctx.write_stdout_text(
            cast(dict[str, str], page.items[0])["content"], raw_uncolored=True
        )


def emit_page(
    ctx: CliContext,
    page: QueryPage[object] | NoopResult,
    view: View,
    fmt: QueryFormat,
    *,
    context: int = 0,
    selected: bool = False,
    explicit: bool = False,
) -> None:
    """Serialize a query or preparation and route review identity and warnings to stderr."""
    if not isinstance(page, QueryPage):
        if fmt == "json":
            ctx.write_stdout_json(page.to_dict())
        else:
            _emit_warnings(ctx, page.warnings)
        return
    if page.meta is not None:
        _emit_query_meta(ctx, page.meta)
    if isinstance(page, EditResult):
        if fmt == "json":
            ctx.write_stdout_json(page.to_dict())
            return
        _emit_review_diagnostics(ctx, page, text=fmt == "text")
    if fmt == "text":
        _render_view(ctx, page, view, context)
    elif fmt == "patch":
        _export_patch(ctx, page)
    elif fmt == "plain" and view == ContentView.RAW and not selected:
        _emit_raw(ctx, page, explicit=explicit)
    else:
        _emit_query_items(ctx, page.items, fmt=fmt, context=context)


def _render_view(
    ctx: CliContext, page: QueryPage[object], view: View, context: int
) -> None:
    if isinstance(view, ChangeView):
        _render_changes(ctx, page, view)
    elif view in (ContentView.LINKS, ContentView.BACKLINKS, ContentView.BROKEN_LINKS):
        body = format_links_text(page.items)
        if body:
            ctx.write_stdout_text(body, highlighter=link_report_highlighter())
    else:
        _emit_query_items(
            ctx,
            page.items,
            fmt="text" if view == ContentView.OUTLINE else "table",
            context=context,
        )
    if isinstance(page, PreparedEdit):
        _render_change_text(ctx, edit_summary(page))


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


def emit_link_audit(
    ctx: CliContext, page: QueryPage[object], fmt: Literal["text", "json"]
) -> None:
    """Write all findings before reporting skipped or excluded paths."""
    if fmt == "json":
        ctx.write_stdout_json(list(page.items))
    else:
        _render_view(ctx, page, ContentView.BROKEN_LINKS, 0)
    if page.meta is not None:
        _emit_query_meta(ctx, page.meta)


def emit_gc(
    ctx: CliContext, removed: int, output_format: Literal["text", "json"]
) -> None:
    """Report the number of expired transactions removed by this invocation."""
    if output_format == "json":
        ctx.write_stdout_json({"removed": removed})
    else:
        ctx.write_stdout_text(f"Removed {removed} transaction(s).\n")
