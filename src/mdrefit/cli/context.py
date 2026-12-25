"""Stream I/O, formatting, DI context, parsing, and exit codes for the CLI adapter."""

# Defer heavy optional imports with PEP 810 until first use.
__lazy_modules__ = [
    "mdrefit.operations",
    "pydantic",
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
import os
import re
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from enum import IntEnum, StrEnum
from functools import cache
from io import StringIO
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, ClassVar, Literal, TextIO, cast

from pydantic import ConfigDict, TypeAdapter, ValidationError
from rich.color import Color, ColorType
from rich.console import Console, Group, RenderableType
from rich.highlighter import Highlighter, JSONHighlighter, RegexHighlighter
from rich.style import Style
from rich.syntax import ANSI_LIGHT, ANSISyntaxTheme, Syntax
from rich.table import Table
from rich.text import Text
from rich.theme import Theme
from rich.tree import Tree

from ..backend import (
    ApplyResult,
    Backend,
    EditBackend,
    EditResult,
    WorkspaceRoots,
)
from ..domain.paths import VfsEntryKind, VfsPath, VirtualWorkspace
from ..domain.preview import DiffMode, PreviewOptions
from ..errors import (
    CommitError,
    ConflictError,
    InputError,
    InputErrorCode,
    MdrefitError,
    Reason,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from ..operations import CliEditOperation, format_error_json
from ..query import QueryMeta, VfsNode

if TYPE_CHECKING:
    from rich.highlighter import Highlighter as _Highlighter
    from rich.syntax import ANSISyntaxTheme as _ANSISyntaxTheme
    from rich.theme import Theme as _Theme

__all__ = [
    "CLI_CONTEXT",
    "CliContext",
    "CliDependencies",
    "ColorMode",
    "ErrorFormat",
    "ExitCode",
    "active_context",
    "build_table",
    "build_vfs_tree",
    "link_report_highlighter",
    "parse_duration",
    "parse_jq_vars",
    "read_file_text",
    "render_raw",
    "render_vfs_tree",
    "validate_single_stdin",
]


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
def _syntax_theme() -> _ANSISyntaxTheme:
    """Build the polarity-neutral base ANSI 1-6 Syntax theme on first colored output."""
    return ANSISyntaxTheme(
        {token: _normalize_ansi_style(style) for token, style in ANSI_LIGHT.items()}
    )


@cache
def _cli_theme() -> _Theme:
    """Build the shared mdrefit Rich Theme on first console creation."""
    return Theme(
        {
            "tree.line": "dim",
            "json.bool_true": "italic green",
            "json.bool_false": "italic red",
            "mdrefit.dir": "bold blue",
            "mdrefit.path": "bold cyan",
            "mdrefit.file": "dim",
            "mdrefit.frontmatter": "magenta",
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


def _make_highlighter(patterns: tuple[str, ...]) -> _Highlighter:
    """Lazily define and instantiate a RegexHighlighter using the mdrefit theme prefix."""

    class _MdrefitHighlighter(RegexHighlighter):
        base_style = "mdrefit."
        highlights: ClassVar[Sequence[str]] = patterns

    return _MdrefitHighlighter()


@cache
def _summary_highlighter() -> _Highlighter:
    """Lazily define and instantiate the edit summary highlighter."""
    return _make_highlighter(
        (
            r"(?m)^(?P<action>(?!derived:)(?:[a-z]+(?: [a-z]+)?|Stats|Preview|Applied|Undone|Discarded|Verified|Noop):)",
            r"(?m)^(?P<derived>derived:)$",
            r"(?m)^  - (?P<derived>[a-z]+(?: [a-z]+)?:)",
            r"(?m)^Edit ID: (?P<edit_id>[0-9a-f]+)$",
        )
    )


@cache
def link_report_highlighter() -> _Highlighter:
    """Lazily define and instantiate the link audit report highlighter."""
    return _make_highlighter(
        (
            r"(?P<error>broken_(?:file|fragment)(?: in [^)]+)?)",
            r"(?P<ok>\[ok\])",
            r"(?P<external>\[external\])",
            r"(?P<warning>\[skipped\])",
            r"(?m)^\s+(?P<warning>skipped:)",
            r"(?m)^(?P<path>[^:\n]+):(?P<lineno>\d+):",
        )
    )


@cache
def _json_highlighter() -> _Highlighter:
    """Lazily instantiate Rich's JSONHighlighter on first colored JSON output."""
    return JSONHighlighter()


_DURATION_RE = re.compile(r"^(-?\d+)([smhd])$")
_DURATION_SECONDS: dict[str, int] = {"s": 1, "m": 60, "h": 3600, "d": 86400}


@cache
def _cli_edit_op_adapter() -> TypeAdapter[CliEditOperation]:
    """Lazily build the discriminated CliEditOperation adapter on first JSON payload."""
    return TypeAdapter(CliEditOperation, config=ConfigDict(defer_build=True))


_INPUT_STORAGE_CODES = frozenset(
    {
        StorageErrorCode.PATH_OUTSIDE_WORKSPACE,
        StorageErrorCode.PATH_RESERVED,
        StorageErrorCode.INVALID_WORKSPACE,
    }
)
_CONFLICT_TX_CODES = frozenset(
    {
        TransactionCode.FILE_CHANGED,
        TransactionCode.UNDO_FILE_CHANGED,
        TransactionCode.EDIT_EXPIRED,
        TransactionCode.WORKSPACE_BUSY,
    }
)
_PIPE_TREE_WIDTH = 10_000


class ExitCode(IntEnum):
    """Stable CLI exit codes distinguishing input, conflict, and link-audit outcomes."""

    SUCCESS = 0
    FAILURE = 1
    INVALID_INPUT = 2
    CONFLICT = 3
    BROKEN_LINKS = 4
    INCOMPLETE_SCAN = 5
    INTERRUPTED = 130

    @classmethod
    def from_error(cls, error: MdrefitError) -> ExitCode:
        """Map any MdrefitError subclass and code to its documented ExitCode."""
        if isinstance(error, InputError):
            return cls.INVALID_INPUT
        if isinstance(error, ConflictError):
            return cls.CONFLICT
        if isinstance(error, StorageError):
            return (
                cls.INVALID_INPUT if error.code in _INPUT_STORAGE_CODES else cls.FAILURE
            )
        if isinstance(error, CommitError):
            return cls.FAILURE
        if isinstance(error, TransactionError):
            return cls.CONFLICT if error.code in _CONFLICT_TX_CODES else cls.FAILURE
        return cls.FAILURE


class ColorMode(StrEnum):
    """Terminal color policy honoring NO_COLOR in auto mode."""

    AUTO = "auto"
    ALWAYS = "always"
    NEVER = "never"


class ErrorFormat(StrEnum):
    """Stderr diagnostic encoding."""

    HUMAN = "human"
    JSON = "json"


def _default_open_workspace(root: str | None) -> VirtualWorkspace:
    """Open a read-only VirtualWorkspace via Backend.open_workspace_for_roots."""
    return Backend.open_workspace_for_roots(WorkspaceRoots(explicit=root))


def _default_open_backend(root: str | None) -> EditBackend:
    """Open a locked EditBackend via Backend.for_roots."""
    return Backend.for_roots(WorkspaceRoots(explicit=root))


def _default_serve_mcp(root: str | None) -> None:
    """Start the FastMCP stdio server lazily to keep fastmcp unloaded in CLI runs."""
    from ..mcp import run_server

    run_server(workspace=root)


@dataclass(frozen=True, slots=True, kw_only=True)
class CliDependencies:
    """Injectable workspace, backend, server, and stream seams for CLI unit tests."""

    open_workspace: Callable[[str | None], VirtualWorkspace] = _default_open_workspace
    open_backend: Callable[[str | None], EditBackend] = _default_open_backend
    serve_mcp: Callable[[str | None], None] = _default_serve_mcp
    stdin: TextIO | None = None
    stdout: TextIO | None = None
    stderr: TextIO | None = None
    is_tty: bool | None = None


def _write_utf8_pipe(stream: TextIO, text: str) -> None:
    """Write UTF-8 bytes directly on buffered pipes to avoid Windows ANSI code pages."""
    buf = getattr(stream, "buffer", None)
    if buf is not None:
        binary = cast(BinaryIO, buf)
        binary.write(text.encode("utf-8"))
        binary.flush()
    else:
        stream.write(text)


def _stream_width(stream: TextIO) -> int:
    """Measure stream width in columns with a minimum fallback of 80."""
    return max(80, Console(file=stream).width)


def _pipe_width(renderable: RenderableType, stream: TextIO) -> int:
    """Keep piped Tree outlines unwrapped while honoring stream width for other renderables."""
    return _PIPE_TREE_WIDTH if isinstance(renderable, Tree) else _stream_width(stream)


def validate_single_stdin(*consumers: str) -> None:
    """Reject commands that attempt to read from stdin more than once."""
    if len(consumers) > 1:
        names = ", ".join(consumers)
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"Only one input may read from stdin ('-'); got: {names}.",
        )


def _format_stats_line(stats: Mapping[str, int]) -> str:
    """Format non-zero file change counts into a compact summary."""
    parts = [f"{count} {name}" for name, count in stats.items() if count]
    return ", ".join(parts) if parts else "no files changed"


@dataclass(frozen=True, slots=True, kw_only=True)
class CliContext:
    """Per-invocation CLI state and stream/rendering I/O stored in a ContextVar."""

    workspace: str | None = None
    error_format: ErrorFormat = ErrorFormat.HUMAN
    color: ColorMode = ColorMode.AUTO
    deps: CliDependencies = CliDependencies()

    def stdout_stream(self) -> TextIO:
        """Return the configured stdout stream."""
        return sys.stdout if self.deps.stdout is None else self.deps.stdout

    def stderr_stream(self) -> TextIO:
        """Return the configured stderr stream."""
        return sys.stderr if self.deps.stderr is None else self.deps.stderr

    def stdin_stream(self) -> TextIO:
        """Return the configured stdin stream."""
        return sys.stdin if self.deps.stdin is None else self.deps.stdin

    def stdout_is_tty(self) -> bool:
        """Determine whether stdout is interactive, honoring DI overrides."""
        if self.deps.is_tty is not None:
            return self.deps.is_tty
        return self.stdout_stream().isatty()

    def stderr_is_tty(self) -> bool:
        """Determine whether stderr is interactive, honoring DI overrides."""
        if self.deps.is_tty is not None:
            return self.deps.is_tty
        return self.stderr_stream().isatty()

    def stdin_is_piped(self) -> bool:
        """Return True when stdin is non-interactive (piped or redirected)."""
        return not self.stdin_stream().isatty()

    def use_color(self, *, for_stderr: bool = False) -> bool:
        """Resolve ANSI color policy (`always` overrides `NO_COLOR`)."""
        if self.color is ColorMode.ALWAYS:
            return True
        if self.color is ColorMode.NEVER:
            return False
        tty = self.stderr_is_tty() if for_stderr else self.stdout_is_tty()
        return tty and not os.environ.get("NO_COLOR")

    def make_console(
        self,
        *,
        for_stderr: bool = False,
        file: TextIO | None = None,
        markup: bool = False,
        force_terminal: bool | None = None,
        width: int | None = None,
    ) -> Console:
        """Construct a themed Rich Console honoring resolved color policy."""
        stream = (
            file
            if file is not None
            else (self.stderr_stream() if for_stderr else self.stdout_stream())
        )
        color = self.use_color(for_stderr=for_stderr)
        color_system: Literal["auto", "standard"] = (
            "standard" if color and os.environ.get("TERM") == "dumb" else "auto"
        )
        return Console(
            file=stream,
            stderr=for_stderr if file is None else False,
            theme=_cli_theme(),
            color_system=color_system,
            no_color=not color,
            force_terminal=force_terminal,
            markup=markup,
            highlight=False,
            emoji=False,
            width=width
            if width is not None
            else (_stream_width(stream) if file is not None else None),
        )

    def write_renderable(
        self,
        renderable: RenderableType,
        *,
        for_stderr: bool = False,
        end: str = "\n",
        soft_wrap: bool = False,
    ) -> None:
        """Emit any Rich renderable or plain text honoring TTY, UTF-8 pipes, and color mode."""
        stream = self.stderr_stream() if for_stderr else self.stdout_stream()
        color = self.use_color(for_stderr=for_stderr)
        tty = self.stderr_is_tty() if for_stderr else self.stdout_is_tty()
        if not tty:
            if not color and isinstance(renderable, str):
                _write_utf8_pipe(stream, renderable + end)
                return
            buf = StringIO()
            console = self.make_console(
                for_stderr=for_stderr,
                file=buf,
                force_terminal=color,
                width=_pipe_width(renderable, stream),
            )
            console.print(renderable, end=end, soft_wrap=soft_wrap)
            _write_utf8_pipe(stream, buf.getvalue())
            return
        self.make_console(for_stderr=for_stderr, force_terminal=color).print(
            renderable, end=end, soft_wrap=soft_wrap
        )

    def write_stdout_text(
        self,
        text: str,
        *,
        syntax_lexer: str | None = None,
        highlighter: Highlighter | None = None,
        raw_uncolored: bool = False,
    ) -> None:
        """Emit text to stdout with optional highlighting or forced uncolored UTF-8."""
        if raw_uncolored:
            _write_utf8_pipe(self.stdout_stream(), text)
            return
        if text and self.use_color():
            if syntax_lexer is not None:
                syntax = Syntax(
                    text.removesuffix("\n"),
                    syntax_lexer,
                    theme=_syntax_theme(),
                    word_wrap=True,
                )
                self.write_renderable(syntax, end="")
                return
            if highlighter is not None:
                self.write_renderable(highlighter(text), end="", soft_wrap=True)
                return
        self.write_renderable(text, end="", soft_wrap=True)

    def write_stdout_json(self, value: object) -> None:
        """Write a single UTF-8 JSON document terminated by LF to stdout."""
        encoded = json.dumps(value, ensure_ascii=False)
        if self.use_color():
            self.write_renderable(
                _json_highlighter()(encoded), end="\n", soft_wrap=True
            )
            return
        _write_utf8_pipe(self.stdout_stream(), encoded + "\n")

    def write_stdout_ndjson(self, items: Iterable[object]) -> None:
        """Stream items as UTF-8 newline-delimited JSON records to stdout."""
        stream = self.stdout_stream()
        color = self.use_color()
        highlighter = _json_highlighter() if color else None
        for item in items:
            encoded = json.dumps(item, ensure_ascii=False)
            if highlighter is not None:
                self.write_renderable(highlighter(encoded), end="\n", soft_wrap=True)
            else:
                _write_utf8_pipe(stream, encoded + "\n")

    def write_diagnostic(self, message: str, *, style: str | None = None) -> None:
        """Write a diagnostic line to stderr without interpreting Rich markup tags."""
        if style is not None and self.use_color(for_stderr=True):
            self.write_renderable(
                Text(message, style=style), for_stderr=True, end="\n", soft_wrap=True
            )
            return
        self.write_renderable(message, for_stderr=True, end="\n", soft_wrap=True)

    def emit_warnings(self, warnings: Sequence[str]) -> None:
        """Emit edit or scan warnings strictly to stderr."""
        for warning in warnings:
            self.write_diagnostic(f"warning: {warning}", style="mdrefit.warning")

    def emit_query_meta(self, meta: QueryMeta) -> None:
        """Write query execution completeness metadata strictly to stderr."""
        self.write_diagnostic(
            f"meta: scanned={meta.scanned} excluded={len(meta.excluded)} "
            f"skipped={len(meta.skipped)} total={meta.total}"
        )
        for excluded in meta.excluded:
            self.write_diagnostic(f"  excluded: {excluded}")
        for skipped in meta.skipped:
            self.write_diagnostic(f"  skipped: {skipped}", style="mdrefit.warning")

    def report_error(self, error: MdrefitError) -> ExitCode:
        """Emit a structured JSON or human diagnostic for an MdrefitError and return ExitCode."""
        if self.error_format is ErrorFormat.JSON:
            self.write_diagnostic(format_error_json(error))
        else:
            self.write_diagnostic(f"mdrefit: {error}", style="mdrefit.error")
        return ExitCode.from_error(error)

    def report_message_error(
        self,
        message: str,
        *,
        code: str,
        error_name: str,
        exit_code: ExitCode,
    ) -> ExitCode:
        """Emit a structured JSON or human diagnostic for a CLI-level error."""
        if self.error_format is ErrorFormat.JSON:
            payload = {"error": error_name, "code": code, "message": message}
            self.write_diagnostic(json.dumps(payload, ensure_ascii=False))
        else:
            self.write_diagnostic(f"mdrefit: {message}", style="mdrefit.error")
        return exit_code

    def resolve_text_arg(
        self,
        text: str | None,
        file_path: str | None,
        *,
        allow_stdin: bool,
        required: bool,
        label: str,
    ) -> str | None:
        """Resolve text input from inline option, file path (`-` for stdin), or piped stdin."""
        if text is not None and file_path is not None:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                f"Cannot combine inline {label} and {label} file.",
            )
        if file_path is not None:
            if file_path == "-":
                return self.stdin_stream().read()
            return read_file_text(file_path, label=label)
        if text is not None:
            return text
        if allow_stdin and self.stdin_is_piped():
            return self.stdin_stream().read()
        if required:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                f"Provide {label} via option, file, or piped stdin.",
            )
        return None

    def _read_source_text(self, source: str, *, label: str) -> str:
        """Read UTF-8 text from stdin (`-`) or a local file path."""
        if source == "-":
            return self.stdin_stream().read()
        return read_file_text(source, label=label)

    def parse_single_operation_json(self, source: str) -> CliEditOperation:
        """Parse a single CliEditOperation JSON object for `prepare --from-json`."""
        raw = self._read_source_text(source, label="--from-json")
        if not raw.strip():
            raise InputError(
                InputErrorCode.INVALID_OPERATION, "Empty --from-json input."
            )
        try:
            parsed: object = json.loads(raw)
        except json.JSONDecodeError as err:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                f"Invalid JSON in --from-json: {err}",
            ) from err
        if not isinstance(parsed, dict):
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "prepare --from-json expects a single JSON object.",
            )
        try:
            return _cli_edit_op_adapter().validate_python(parsed)
        except ValidationError as err:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                f"Invalid edit operation JSON: {err}",
            ) from err

    def parse_records_json(self, source: str) -> list[object]:
        """Parse a JSON array or NDJSON stream for subcommand `--from-json`."""
        raw = self._read_source_text(source, label="--from-json")
        if not raw.strip():
            raise ConflictError(Reason.MISSING, "Empty --from-json input.")
        try:
            parsed: object = json.loads(raw)
        except json.JSONDecodeError as whole_err:
            return _parse_ndjson_lines(raw, fallback_error=whole_err)
        if isinstance(parsed, list):
            return list(cast(list[object], parsed))
        return [parsed]

    def parse_from_lines(self, source: str) -> list[str]:
        """Read non-empty stripped VfsPath lines from file or stdin."""
        raw = self._read_source_text(source, label="--from-lines")
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        if not lines:
            raise ConflictError(Reason.MISSING, "Empty --from-lines input.")
        return lines

    def _render_edit_colored(self, header: str, diff_block: str, footer: str) -> None:
        """Emit styled edit summary, optional Syntax diff block, and footer."""
        parts: list[RenderableType] = []
        summary_hl = _summary_highlighter()
        if header:
            parts.append(summary_hl(header))
        if diff_block:
            if header:
                parts.append(Text(""))
            parts.append(
                Syntax(
                    diff_block.removesuffix("\n"),
                    "diff",
                    theme=_syntax_theme(),
                    word_wrap=True,
                )
            )
        parts.append(summary_hl(footer))
        self.write_renderable(Group(*parts), end="\n", soft_wrap=True)

    def _render_edit_plain(self, header: str, diff_block: str, footer: str) -> None:
        """Emit unstyled edit summary, optional diff block, and footer."""
        sections = [part for part in (header, diff_block.removesuffix("\n")) if part]
        plain = "\n\n".join(sections)
        output = f"{plain}\n{footer}\n" if plain else f"{footer}\n"
        self.write_renderable(output, end="", soft_wrap=True)

    def emit_edit_result(self, result: EditResult, *, output_format: str) -> None:
        """Emit EditResult as text, JSON, or pure uncolored patch with warnings on stderr."""
        if output_format == "json":
            self.write_stdout_json(result.to_dict())
            return
        if output_format == "patch":
            self.write_stdout_text(result.diff, raw_uncolored=True)
            self.emit_warnings(result.warnings)
            return
        footer_lines = [f"Stats: {result.diff_stats}"] if result.diff_stats else []
        footer_lines.append(f"Edit ID: {result.edit_id}")
        footer = "\n".join(footer_lines)
        if self.use_color():
            self._render_edit_colored(result.summary, result.diff, footer)
        else:
            self._render_edit_plain(result.summary, result.diff, footer)
        self.emit_warnings(result.warnings)

    def emit_apply_result(self, result: ApplyResult, *, output_format: str) -> None:
        """Emit compact ApplyResult as JSON or short human summary."""
        if output_format == "json":
            self.write_stdout_json(result.to_dict())
            return
        stats_line = _format_stats_line(result.stats.to_dict())
        label = result.status.value.capitalize()
        lines = [f"{label}: {stats_line}"]
        if result.replacements is not None:
            lines.append(f"Replacements: {result.replacements}")
        lines.append(f"Edit ID: {result.edit_id}")
        text = "\n".join(lines) + "\n"
        self.write_stdout_text(text, highlighter=_summary_highlighter())
        self.emit_warnings(result.warnings)


CLI_CONTEXT: ContextVar[CliContext | None] = ContextVar(
    "mdrefit_cli_context", default=None
)


def active_context() -> CliContext:
    """Return the active per-invocation CliContext."""
    return CLI_CONTEXT.get() or CliContext()


def render_raw(items: Sequence[object]) -> str:
    """Render raw unquoted string values, rejecting non-string JSON items."""
    parts: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                f"Raw format requires string values, got {type(item).__name__}. "
                "Use -F ndjson or json for non-string values.",
            )
        parts.append(item)
    if not parts:
        return ""
    return "\n".join(parts) + ("\n" if not parts[-1].endswith("\n") else "")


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
    mappings: list[Mapping[str, object]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                "Table format requires object records; use -F ndjson, json, or raw for scalars.",
            )
        mappings.append(cast(Mapping[str, object], row))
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
    if isinstance(item, VfsNode):
        return item.to_record()
    if not isinstance(item, Mapping):
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            "Tree format requires VfsNode records; use -F ndjson, json, or raw for custom projections.",
        )
    mapping = cast(Mapping[str, object], item)
    if not mapping.keys() >= _REQUIRED_VFS_NODE_KEYS:
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            "Tree format requires VfsNode records; use -F ndjson, json, or raw for custom projections.",
        )
    return mapping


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
        for excerpt in body.splitlines()[:context_lines]:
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
    if kind == VfsEntryKind.FRONTMATTER.value:
        line = _int_field(node, "line") or 1
        end = _int_field(node, "end_line") or line
        label = Text()
        label.append(str(node["name"]), style="mdrefit.frontmatter")
        label.append(f" ({line}-{end})", style="mdrefit.meta")
        return label
    return _section_label(node, context_lines=context_lines)


def build_vfs_tree(
    nodes: Sequence[VfsNode | object], *, context_lines: int = 0
) -> Tree | None:
    """Build a Rich Tree uniformly representing typed VfsNode or projected VfsNode results."""
    if not nodes:
        return None
    mappings = [_node_mapping(item) for item in nodes]
    root = Tree("", hide_root=True, guide_style="tree.line")
    branches: dict[str, Tree] = {}
    for node in mappings:
        path = str(node["path"])
        kind = str(node["kind"])
        parent_val = node.get("parent")
        doc_val = node.get("document")
        parent_key = parent_val if isinstance(parent_val, str) else None
        doc_key = doc_val if isinstance(doc_val, str) else None
        if parent_key is not None and parent_key in branches:
            target = branches[parent_key]
        elif (
            kind in {VfsEntryKind.SECTION.value, VfsEntryKind.FRONTMATTER.value}
            and doc_key is not None
            and doc_key in branches
        ):
            target = branches[doc_key]
        else:
            target = root
        branches[path] = target.add(_node_label(node, context_lines=context_lines))
    return root


def render_vfs_tree(
    nodes: Sequence[VfsNode | object], *, context_lines: int = 0
) -> str:
    """Render VfsNode sequences as an uncolored Rich Tree string."""
    tree = build_vfs_tree(nodes, context_lines=context_lines)
    if tree is None:
        return ""
    buf = StringIO()
    Console(
        file=buf,
        theme=_cli_theme(),
        no_color=True,
        markup=False,
        highlight=False,
        emoji=False,
        width=_PIPE_TREE_WIDTH,
    ).print(tree)
    return buf.getvalue()


def resolve_preview_options(
    *,
    diff: DiffMode | None,
    files: Sequence[str],
    max_lines: int | None,
    output_format: str,
) -> PreviewOptions:
    """Build validated PreviewOptions honoring `-F patch` defaults and conflict rules."""
    if output_format == "patch":
        if diff is not None and diff is not DiffMode.FULL:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                f"-F patch requires --diff full, got {diff.value!r}.",
            )
        if max_lines is not None:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "-F patch cannot be combined with --max-lines.",
            )
        return PreviewOptions(
            diff=DiffMode.FULL,
            files=tuple(VfsPath.parse(item) for item in files),
            untruncated=True,
        )
    return PreviewOptions(
        diff=DiffMode.FILES if diff is None else diff,
        files=tuple(VfsPath.parse(item) for item in files),
        max_lines=max_lines,
    )


def parse_duration(raw: str) -> timedelta:
    """Parse `<N>s`, `<N>m`, `<N>h`, or `<N>d` into a non-negative timedelta."""
    match = _DURATION_RE.match(raw.strip())
    if match is None:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"Invalid duration {raw!r}. Use <N>s, <N>m, <N>h, or <N>d (e.g. 1d, 12h, 30m, 0s).",
        )
    amount = int(match.group(1))
    if amount < 0:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"Duration must be non-negative, got {raw!r}.",
        )
    unit = match.group(2)
    try:
        return timedelta(seconds=amount * _DURATION_SECONDS[unit])
    except OverflowError as exc:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"Duration out of range: {raw!r}.",
        ) from exc


def parse_jq_vars(
    args: Sequence[tuple[str, str]],
    argjsons: Sequence[tuple[str, str]],
) -> dict[str, object] | None:
    """Combine repeatable `--arg` and `--argjson` pairs into a jq variable map."""
    if not args and not argjsons:
        return None
    result: dict[str, object] = dict(args)
    for key, raw_json in argjsons:
        try:
            result[key] = json.loads(raw_json)
        except json.JSONDecodeError as err:
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                f"Invalid JSON for --argjson {key!r}: {err}",
            ) from err
    return result


def read_file_text(path: str, *, label: str) -> str:
    """Read UTF-8 text from a local file path, translating OS/decode errors to InputError."""
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise InputError(
            InputErrorCode.INVALID_PATH,
            f"Cannot read {label} file {path!r}: {err}",
        ) from err


def _parse_ndjson_lines(
    raw: str, *, fallback_error: json.JSONDecodeError | None = None
) -> list[object]:
    """Decode non-blank NDJSON lines into a list of JSON values."""
    records: list[object] = []
    multiline = "\n" in raw.strip()
    for line_no, line in enumerate(raw.splitlines(), 1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            records.append(cast(object, json.loads(stripped)))
        except json.JSONDecodeError as err:
            if (
                fallback_error is not None
                and not records
                and multiline
                and stripped[:1] in ("[", "{")
            ):
                raise InputError(
                    InputErrorCode.INVALID_OPERATION,
                    f"Invalid JSON in --from-json input: {fallback_error}",
                ) from fallback_error
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                f"Invalid JSON on line {line_no} of --from-json input: {err}",
            ) from err
    return records
