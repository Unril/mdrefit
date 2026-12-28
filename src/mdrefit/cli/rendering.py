"""Rich themes, highlighted text, summaries, tables and outlines for CLI output."""

# Defer heavy optional imports with PEP 810 until first use.
__lazy_modules__ = [
    "mdrefit.backend",
    "rich.color",
    "rich.console",
    "rich.highlighter",
    "rich.style",
    "rich.syntax",
    "rich.table",
    "rich.text",
    "rich.theme",
    "rich.tree",
]

import json
from collections.abc import Mapping, Sequence
from functools import cache
from io import StringIO
from itertools import chain, dropwhile, islice
from typing import ClassVar, cast

from rich.color import Color, ColorType
from rich.console import Console, Group, RenderableType
from rich.highlighter import Highlighter, JSONHighlighter, RegexHighlighter
from rich.style import Style
from rich.syntax import ANSI_LIGHT, ANSISyntaxTheme, Syntax
from rich.table import Table
from rich.text import Text
from rich.theme import Theme
from rich.tree import Tree

from ..backend import ApplyResult, EditResult, PreparedEdit, TransactionSummary
from ..common import UNRESOLVED_REFERENCE_PREFIX
from ..domain.workspace import VfsEntryKind
from ..errors import InputError, InputErrorCode

PIPE_TREE_WIDTH = 10_000


def _normalize_ansi_style(style: Style) -> Style:
    """Map bright ANSI slots 9-14 to base 1-6 and drop black/white/gray tinting."""
    color = style.color
    if (
        color is not None
        and color.type is ColorType.STANDARD
        and color.number is not None
    ):
        if color.number in (0, 7, 8, 15):
            return Style.null()
        if 9 <= color.number <= 14:
            return Style(
                color=Color.from_ansi(color.number - 8),
                bold=style.bold,
                dim=style.dim,
                italic=style.italic,
                underline=style.underline,
            )
    return style


@cache
def _syntax_theme() -> ANSISyntaxTheme:
    """Build the polarity-neutral base ANSI 1-6 Syntax theme on first colored output."""
    return ANSISyntaxTheme(
        {token: _normalize_ansi_style(style) for token, style in ANSI_LIGHT.items()}
    )


@cache
def cli_theme() -> Theme:
    """Build the shared mdrefit Rich Theme on first console creation."""
    return Theme(
        {
            "tree.line": "dim",
            "json.bool_true": "italic green",
            "json.bool_false": "italic red",
            "mdrefit.dir": "bold blue",
            "mdrefit.path": "bold cyan",
            "mdrefit.file": "dim",
            "mdrefit.block": "magenta",
            "mdrefit.lineno": "dim",
            "mdrefit.heading": "bold",
            "mdrefit.meta": "dim magenta",
            "mdrefit.action": "bold cyan",
            "mdrefit.derived": "dim cyan",
            "mdrefit.edit_id": "bold green",
            "mdrefit.warning": "bold yellow",
            "mdrefit.error": "bold red",
            "mdrefit.ok": "green",
            "mdrefit.external": "blue",
        }
    )


def _make_highlighter(patterns: tuple[str, ...]) -> Highlighter:
    """Lazily define and instantiate a RegexHighlighter using the mdrefit theme prefix."""

    class _MdrefitHighlighter(RegexHighlighter):
        base_style = "mdrefit."
        highlights: ClassVar[Sequence[str]] = patterns

    return _MdrefitHighlighter()


@cache
def summary_highlighter() -> Highlighter:
    """Lazily define and instantiate the edit summary highlighter."""
    return _make_highlighter(
        (
            r"(?m)^  - (?P<derived>[a-z]+(?: [a-z]+)?:)",
            r"(?m)^(?P<action>Prepared|Applied|Undone|Verified|Noop|(?:Apply|Undo) preview · Edit ID:) (?P<edit_id>[0-9a-f]+)",
        )
    )


@cache
def link_report_highlighter() -> Highlighter:
    """Lazily define and instantiate the link audit report highlighter."""
    return _make_highlighter(
        (
            r"(?P<error>broken_(?:file|fragment)(?: in [^)]+)?)",
            r"(?m)(?P<ok>\(ok\))$",
            r"(?m)(?P<external>\(external\))$",
            r"(?m)(?P<warning>\(skipped\))$",
            r"(?m)^\s+(?P<warning>skipped:)",
            r"(?m)^(?P<path>[^:\n]+):(?P<lineno>\d+):",
        )
    )


@cache
def json_highlighter() -> Highlighter:
    """Lazily instantiate Rich's JSONHighlighter on first colored JSON output."""
    return JSONHighlighter()


def highlighted_changes(header: str, diff_block: str) -> Group:
    """Group a review summary and its optional diff for color-capable streams."""
    colored: list[RenderableType] = []
    if header:
        colored.append(summary_highlighter()(header))
    if diff_block:
        colored.append(
            Syntax(
                diff_block.removesuffix("\n"),
                "diff",
                theme=_syntax_theme(),
                word_wrap=True,
            )
        )
    return Group(*colored)


def format_stats_line(stats: Mapping[str, int]) -> str:
    """Include the total and nonempty categories for the requested stats view."""
    if "files" in stats:
        return _quantity(stats["files"], "file")
    parts = [_quantity(sum(stats.values()), "file")]
    parts.extend(f"{count} {name}" for name, count in stats.items() if count)
    return " · ".join(parts)


def _quantity(count: int, unit: str) -> str:
    return f"{count} {unit}" if count == 1 else f"{count} {unit}s"


def edit_summary(result: PreparedEdit | ApplyResult) -> str:
    """One line for the full edit, independent of review format and paging."""
    label = (
        "Prepared"
        if isinstance(result, PreparedEdit)
        else result.status.value.capitalize()
    )
    files = sum(result.stats.to_dict().values())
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
    direction = "Undo" if result.mode.value == "undo_preview" else "Apply"
    return f"{direction} preview · Edit ID: {result.edit_id}"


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
    label = {"add": "new", "delete": "deleted", "move": "moved", "noop": "noop"}.get(
        str(action)
    )
    parts = [f"+{row['added']} -{row['removed']}"]
    if label:
        parts.append(label)
    if row.get("derived"):
        parts.append("derived")
    return f"{path} ({', '.join(parts)})"


def text_warnings(page: EditResult | ApplyResult) -> list[str]:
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
        hint = (
            f"See all unresolved references with mdrefit query {page.edit_id} -F json"
            if isinstance(page, EditResult)
            else "Run mdrefit check-links to audit the current workspace."
        )
        visible.append(
            f"{_quantity(unresolved - limit, 'more unresolved reference')}. {hint}"
        )
    return visible


def format_links_text(items: Sequence[object]) -> str:
    """Include the resolved file when only the fragment is broken."""
    lines: list[str] = []
    for item in items:
        row = cast(dict[str, object], item)
        status = str(row["status"])
        resolved = row.get("resolved")
        if status == "broken_fragment" and isinstance(resolved, str):
            detail = f"broken_fragment in {resolved}"
        else:
            detail = status
        lines.append(f"{row['source']}:{row['line']}: {row['target']} ({detail})")
    return "\n".join(lines) + ("\n" if lines else "")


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


_REQUIRED_VFS_NODE_KEYS = frozenset(
    {"path", "kind", "name", "fs_depth", "heading_depth"}
)


def _node_mapping(item: object) -> Mapping[str, object]:
    """Validate that a jq-projected item carries all required VfsNode keys."""
    if isinstance(item, Mapping):
        mapping = cast(Mapping[str, object], item)
        if mapping.keys() >= _REQUIRED_VFS_NODE_KEYS:
            return mapping
    raise InputError(
        InputErrorCode.INVALID_QUERY,
        "Tree format requires outline records. Use -F json or -F ndjson for custom projections.",
    )


def _int_field(node: Mapping[str, object], key: str) -> int | None:
    """Extract an optional int field from a VfsNode mapping."""
    val = node.get(key)
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def _section_label(node: Mapping[str, object], *, context_lines: int) -> Text:
    """Format a Rich Text label for a Markdown section node and optional body excerpts."""
    line = _int_field(node, "line") or 0
    end_line = _int_field(node, "end_line") or line
    level = _int_field(node, "level") or 1
    title = str(node.get("title") or "")
    label = Text()
    label.append(f"{line}:", style="mdrefit.lineno")
    label.append(f"{'#' * level} {title}", style="mdrefit.heading")
    b_start = _int_field(node, "body_start")
    b_end = _int_field(node, "body_end")
    span = f"L{line}-{end_line}"
    if b_start is not None and b_end is not None and b_end < end_line:
        span = f"{span} (body {b_start}-{b_end})"
    label.append(f"  {span}", style="mdrefit.meta")
    body = node.get("body")
    if context_lines > 0 and isinstance(body, str):
        lines = dropwhile(lambda line: not line.strip(), body.splitlines())
        for excerpt in islice(lines, context_lines):
            label.append("\n")
            label.append("│ ", style="tree.line")
            label.append(excerpt)
    return label


def _node_label(node: Mapping[str, object], *, context_lines: int) -> Text:
    """Format a Rich Text label for any visited VfsNode kind."""
    path = str(node["path"])
    kind = str(node["kind"])
    if kind == VfsEntryKind.DIRECTORY.value:
        return Text(f"{path}/", style="mdrefit.dir")
    if kind == VfsEntryKind.FILE.value:
        size = _int_field(node, "size")
        text = f"{path} ({size} B)" if size is not None else path
        return Text(text, style="mdrefit.file")
    if kind == VfsEntryKind.DOCUMENT.value:
        label = Text(path, style="mdrefit.path")
        end_line = _int_field(node, "end_line")
        if end_line is not None:
            label.append(f" ({end_line} lines)", style="mdrefit.meta")
        return label
    if kind in (VfsEntryKind.FRONTMATTER, VfsEntryKind.REFERENCES):
        line = _int_field(node, "line") or 1
        end = _int_field(node, "end_line") or line
        label = Text()
        label.append(str(node["name"]), style="mdrefit.block")
        label.append(f" ({line}-{end})", style="mdrefit.meta")
        return label
    return _section_label(node, context_lines=context_lines)


def build_vfs_tree(nodes: Sequence[object], *, context_lines: int = 0) -> Tree | None:
    """Build a Rich Tree from outline records, including user-selected projections."""
    if not nodes:
        return None
    root = Tree("", hide_root=True, guide_style="tree.line")
    branches: dict[str, Tree] = {}
    for item in nodes:
        node = _node_mapping(item)
        path = str(node["path"])
        parent_val = node.get("parent")
        doc_val = node.get("document")
        parent_key = parent_val if isinstance(parent_val, str) else None
        doc_key = doc_val if isinstance(doc_val, str) else None
        if parent_key is not None and parent_key in branches:
            target = branches[parent_key]
        elif doc_key is not None and doc_key != path and doc_key in branches:
            target = branches[doc_key]
        else:
            target = root
        branches[path] = target.add(_node_label(node, context_lines=context_lines))
    return root


def render_vfs_tree(nodes: Sequence[object], *, context_lines: int = 0) -> str:
    """Render an outline as an uncolored Rich Tree string."""
    tree = build_vfs_tree(nodes, context_lines=context_lines)
    if tree is None:
        return ""
    buf = StringIO()
    Console(
        file=buf,
        theme=cli_theme(),
        no_color=True,
        markup=False,
        highlight=False,
        emoji=False,
        width=PIPE_TREE_WIDTH,
    ).print(tree)
    return buf.getvalue()
