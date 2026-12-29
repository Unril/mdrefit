"""Rich themes, highlighted text, summaries, and tables for CLI output."""

# Defer heavy optional imports with PEP 810 until first use.
__lazy_modules__ = [
    "mdrefit.backend",
    "rich.highlighter",
    "rich.table",
]

import json
from collections.abc import Mapping, Sequence
from functools import cache
from itertools import chain
from typing import ClassVar, cast

from rich.highlighter import Highlighter, RegexHighlighter
from rich.table import Table

from ..backend import (
    ApplyResult,
    EditResult,
    PreparedEdit,
    PreviewMode,
    TransactionSummary,
)
from ..errors import InputError, InputErrorCode

__all__ = [
    "build_table",
    "edit_summary",
    "file_summary",
    "format_status_json_rows",
    "format_status_table_rows",
    "review_label",
    "review_totals",
    "summary_highlighter",
]


@cache
def summary_highlighter() -> Highlighter:
    """Lazily define and instantiate the edit summary highlighter."""

    class _MdrefitHighlighter(RegexHighlighter):
        base_style = "mdrefit."
        highlights: ClassVar[Sequence[str]] = (
            r"(?m)^(?P<action>Prepared|Applied|Undone|Verified|Noop|(?:Apply|Undo) preview · Edit ID:) (?P<edit_id>[0-9a-f]+)",
        )

    return _MdrefitHighlighter()


def _quantity(count: int, unit: str) -> str:
    return f"{count} {unit}" if count == 1 else f"{count} {unit}s"


def edit_summary(result: PreparedEdit | ApplyResult) -> str:
    """One line for the full edit, independent of review format and paging."""
    label = (
        "Prepared"
        if isinstance(result, PreparedEdit)
        else result.status.value.capitalize()
    )
    files = result.stats.total
    parts = [f"{label} {result.edit_id}", _quantity(files, "file")]
    if isinstance(result, PreparedEdit):
        parts.append(result.diff_stats)
    if result.replacements is not None:
        parts.append(_quantity(result.replacements, "replacement"))
    return " · ".join(parts)


def review_label(result: EditResult) -> str:
    """Identify a newly prepared edit or the direction of a saved review."""
    if isinstance(result, PreparedEdit):
        return edit_summary(result)
    direction = "Undo" if result.mode is PreviewMode.UNDO_PREVIEW else "Apply"
    return f"{direction} preview · Edit ID: {result.edit_id}"


def review_totals(rows: Sequence[Mapping[str, object]], *, truncated: bool) -> str:
    """Total only the file rows already rendered, excluding directory entries."""
    files = added = removed = 0
    for row in rows:
        if not str(row["path"]).endswith("/"):
            files += 1
            added += cast(int, row["added"])
            removed += cast(int, row["removed"])
    label = "Shown" if truncated else "Total"
    return f"{label} · {_quantity(files, 'file')} · +{added} -{removed}"


def file_summary(row: Mapping[str, object]) -> str:
    """Describe one changed path, including the original path for a move."""
    path = str(row["path"])
    action = row["action"]
    if action == "move":
        path = f"{row['old_path']} -> {path}"
    if path.endswith("/"):
        label = {"add": "new dir", "move": "moved", "delete": "deleted"}.get(
            str(action), action
        )
        return f"{path} ({label})"
    label = {"add": "new", "delete": "deleted", "move": "moved"}.get(str(action))
    parts = [f"+{row['added']} -{row['removed']}"]
    if label:
        parts.append(label)
    if row.get("derived"):
        parts.append("derived")
    return f"{path} ({', '.join(parts)})"


def format_status_json_rows(
    selected: Sequence[tuple[int, TransactionSummary]], *, all_workspaces: bool
) -> list[dict[str, object]]:
    """Build structured JSON rows for mdrefit status."""
    return [s.to_dict(ref=None if all_workspaces else f"-{idx}") for idx, s in selected]


def format_status_table_rows(
    selected: Sequence[tuple[int, TransactionSummary]], *, all_workspaces: bool
) -> list[dict[str, object]]:
    """Build compact terminal table rows for mdrefit status."""
    show_uncertain = any(s.uncertain_paths for _, s in selected)
    rows: list[dict[str, object]] = []
    for idx, s in selected:
        row: dict[str, object] = {}
        if not all_workspaces:
            row["ref"] = f"-{idx}"
        row["edit_id"] = s.edit_id
        if all_workspaces:
            row["workspace_root"] = s.workspace_root
        row["status"] = s.status.value
        if s.busy:
            row["status"] = "incomplete" if s.incomplete else "busy"
        row["updated_at"] = s.updated_at.strftime("%Y-%m-%d %H:%M:%SZ")
        row["changes"] = s.diff_stats
        if show_uncertain:
            row["uncertain_paths"] = list(s.uncertain_paths)
        rows.append(row)
    return rows


def _cell_text(value: object) -> str:
    """Format one table cell value, encoding nested containers as compact JSON."""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def build_table(rows: Sequence[object]) -> Table | None:
    """Build a Rich Table from flat mapping records, returning None when empty."""
    if not rows:
        return None
    if not all(isinstance(row, Mapping) for row in rows):
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            "Table format requires object records. Use -F json or -F ndjson for scalars.",
        )
    mappings = cast(Sequence[Mapping[str, object]], rows)
    columns = list(dict.fromkeys(chain.from_iterable(mappings)))
    table = Table(show_header=True, box=None, pad_edge=False)
    for col in columns:
        table.add_column(col, no_wrap=False, overflow="fold")
    for mapping in mappings:
        table.add_row(*(_cell_text(mapping.get(col)) for col in columns))
    return table
