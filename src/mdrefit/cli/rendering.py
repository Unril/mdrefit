"""Rich themes, highlighted text, summaries, and tables for CLI output."""

# Defer heavy optional imports with PEP 810 until first use.
__lazy_modules__ = [
    "mdrefit._json",
    "mdrefit.backend",
    "rich.highlighter",
    "rich.table",
    "rich.syntax",
    "rich.text",
    "rich.box",
]

import re
from collections.abc import Mapping, Sequence
from functools import cache
from itertools import chain
from typing import ClassVar, cast

from rich import box
from rich.highlighter import Highlighter, JSONHighlighter, RegexHighlighter
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from .._json import dumps
from ..backend import (
    ApplyResult,
    EditResult,
    PreparedEdit,
    PreviewMode,
    TransactionSummary,
)
from ..errors import InputError, InputErrorCode
from ..source import SourceString

__all__ = [
    "build_table",
    "edit_summary",
    "file_summary",
    "format_json",
    "format_status_json_rows",
    "format_status_table_rows",
    "highlight_source",
    "json_highlighter",
    "review_label",
    "review_totals",
    "summary_highlighter",
]


def highlight_source(value: SourceString) -> Text:
    """Keep Markdown delimiters and tree labels literal, even at narrow widths."""
    if value.lang == "tree":
        line = Text(str(value))
        guide = re.match(r"(?:│   |    )*[├└]── ", value)
        start = guide.end() if guide else 0
        line.stylize("dim", 0, start)
        if heading := re.match(r"#{1,6} ", value[start:]):
            line.stylize("cyan", start, start + heading.end())
            line.stylize("bold", start + heading.end())
            if occurrence := re.search(r"(?<!\\)(?:\\\\)*(\[\d+\])$", value):
                line.stylize("dim yellow not bold", occurrence.start(1))
        return line
    if value.lang == "text":
        return Text(str(value))
    syntax = Syntax(
        str(value), value.lang, theme="ansi_dark", background_color="default"
    )
    if syntax.lexer is None:
        return Text(str(value))
    result = syntax.highlight(str(value))
    # Pygments adds a final LF for line-oriented lexers.
    if not value.endswith("\n") and result.plain.endswith("\n"):
        result.remove_suffix("\n")
    return result


@cache
def json_highlighter() -> JSONHighlighter:
    """Share the stateless JSON styles across selected values and table cells."""
    return JSONHighlighter()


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


_STATUS_STYLES = {
    "pending": "yellow",
    "committed": "green",
    "undone": "dim",
    "busy": "yellow",
    "incomplete": "bold red",
}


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
        row["edit_id"] = Text(s.edit_id, style="mdrefit.edit_id")
        if all_workspaces:
            row["workspace_root"] = s.workspace_root
        status = s.status.value
        if s.busy:
            status = "incomplete" if s.incomplete else "busy"
        row["status"] = Text(status, style=_STATUS_STYLES[status])
        row["updated_at"] = Text(
            s.updated_at.strftime("%Y-%m-%d %H:%M:%SZ"), style="dim"
        )
        row["changes"] = s.diff_stats
        if show_uncertain:
            row["uncertain_paths"] = list(s.uncertain_paths)
        rows.append(row)
    return rows


def format_json(value: object, *, width: int) -> str:
    """Render children once, keeping a container inline when its contents fit."""

    def render(item: object, indent: str, prefix: str, comma: str) -> str:
        if isinstance(item, dict):
            left, right = "{", "}"
            entries = [
                (dumps(key) + ": ", child)
                for key, child in cast(dict[str, object], item).items()
            ]
        elif isinstance(item, (list, tuple)):
            left, right = "[", "]"
            entries = [("", child) for child in cast(Sequence[object], item)]
        else:
            return prefix + dumps(item) + comma

        child_indent = indent + "  "
        parts = [
            render(child, child_indent, key, "," if i + 1 < len(entries) else "")
            for i, (key, child) in enumerate(entries)
        ]
        line = prefix + left + " ".join(parts) + right + comma
        if not parts or (len(indent) + len(line) <= width and "\n" not in line):
            return line
        body = "\n".join(child_indent + part for part in parts)
        return f"{prefix}{left}\n{body}\n{indent}{right}{comma}"

    return render(value, "", "", "")


def _cell_text(value: object, *, color: bool) -> Text:
    """Keep literal strings separate from styled JSON values."""
    if isinstance(value, Text):
        return value
    if color and isinstance(value, SourceString):
        return highlight_source(value)
    if isinstance(value, str):
        return Text(value)
    if value is None:
        return Text("null", style="dim")
    encoded = dumps(value)
    return json_highlighter()(encoded) if color else Text(encoded)


def _table_rows(rows: Sequence[object]) -> Sequence[Mapping[str, object]]:
    """Accept an object stream or one array of objects."""
    if len(rows) == 1 and isinstance(rows[0], list):
        rows = cast(list[object], rows[0])
    if not all(isinstance(row, Mapping) for row in rows):
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            "Table format requires a stream of objects or a single array of objects. "
            "Pipe arrays of objects through .[] or use -F json for other values.",
        )
    return cast(Sequence[Mapping[str, object]], rows)


def _numeric_column(rows: Sequence[Mapping[str, object]], key: str) -> bool:
    """Ignore missing and null cells, but keep booleans distinct from numbers."""
    found = False
    for row in rows:
        value = row.get(key)
        if value is None:
            continue
        if type(value) not in (int, float):
            return False
        found = True
    return found


def build_table(rows: Sequence[object], *, color: bool) -> Table | None:
    """Render columns in first-seen order and omit tables with no columns."""
    mappings = _table_rows(rows)
    columns = list(dict.fromkeys(chain.from_iterable(mappings)))
    if not columns:
        return None
    table = Table(box=box.MINIMAL, show_edge=False, pad_edge=False, border_style="dim")
    for col in columns:
        numeric = _numeric_column(mappings, col)
        table.add_column(
            Text(col), justify="right" if numeric else "left", overflow="fold"
        )
    for mapping in mappings:
        table.add_row(
            *(
                _cell_text(mapping[col], color=color) if col in mapping else ""
                for col in columns
            )
        )
    return table
