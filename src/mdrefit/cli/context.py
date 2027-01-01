"""CLI dependencies, per-invocation streams, diagnostics and exit codes."""

# Defer heavy optional imports with PEP 810 until first use.
__lazy_modules__ = [
    "mdrefit._json",
    "mdrefit.backend",
    "mdrefit.cli.rendering",
    "rich.console",
    "rich.highlighter",
    "rich.text",
    "rich.theme",
]

import os
import sys
from collections.abc import Callable, Iterable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from functools import cache
from io import StringIO
from pathlib import Path
from typing import BinaryIO, Literal, TextIO, assert_never, cast, overload

from rich.console import Console, RenderableType
from rich.highlighter import Highlighter
from rich.text import Text
from rich.theme import Theme

from .._json import dumps
from ..backend import (
    Backend,
    EditBackend,
    open_live_workspace,
    resolve_cli_workspace,
)
from ..domain.workspace import VirtualWorkspace
from ..errors import (
    ConflictError,
    InputError,
    InputErrorCode,
    MdrefitError,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from ..source import CodeBlock, SourceString
from .rendering import format_json, highlight_source, json_highlighter

__all__ = [
    "CLI_CONTEXT",
    "CliContext",
    "CliDependencies",
    "ColorMode",
    "ErrorFormat",
    "ExitCode",
    "ValueFormat",
    "active_context",
    "read_file_text",
    "validate_single_stdin",
]


ValueFormat = Literal["text", "ndjson", "json"]


class ExitCode(IntEnum):
    """Stable CLI exit codes distinguishing input, conflict, and query outcomes."""

    SUCCESS = 0
    FAILURE = 1
    INVALID_INPUT = 2
    CONFLICT = 3
    MATCH_FOUND = 4
    INCOMPLETE_SCAN = 5
    INTERRUPTED = 130

    @classmethod
    def from_result(cls, result: object) -> ExitCode:
        """Validate that a Cyclopts command returned ExitCode or None."""
        if result is None:
            return cls.SUCCESS
        if isinstance(result, cls):
            return result
        raise TypeError(f"Unexpected command result: {type(result).__name__}")

    @classmethod
    def _from_storage_code(cls, code: StorageErrorCode) -> ExitCode:
        match code:
            case (
                StorageErrorCode.PATH_RESERVED
                | StorageErrorCode.PATH_OUTSIDE_WORKSPACE
                | StorageErrorCode.INVALID_WORKSPACE
            ):
                return cls.INVALID_INPUT
            case (
                StorageErrorCode.STORE_ERROR
                | StorageErrorCode.SYMLINK_UNSUPPORTED
                | StorageErrorCode.DECODE_ERROR
                | StorageErrorCode.IO_ERROR
                | StorageErrorCode.FILE_TOO_LARGE
                | StorageErrorCode.UNSUPPORTED_LINE_ENDINGS
            ):
                return cls.FAILURE
            case _:
                assert_never(code)

    @classmethod
    def _from_transaction_code(cls, code: TransactionCode) -> ExitCode:
        match code:
            case (
                TransactionCode.FILE_CHANGED
                | TransactionCode.UNDO_FILE_CHANGED
                | TransactionCode.EDIT_EXPIRED
                | TransactionCode.WORKSPACE_BUSY
            ):
                return cls.CONFLICT
            case TransactionCode.WRITE_FAILED | TransactionCode.EDIT_INCOMPLETE:
                return cls.FAILURE
            case _:
                assert_never(code)

    @classmethod
    def from_error(cls, error: MdrefitError) -> ExitCode:
        """Map any MdrefitError subclass and code to its documented ExitCode."""
        if isinstance(error, InputError):
            return cls.INVALID_INPUT
        if isinstance(error, ConflictError):
            return cls.CONFLICT
        if isinstance(error, StorageError):
            return cls._from_storage_code(error.code)
        if isinstance(error, TransactionError):
            return cls._from_transaction_code(error.code)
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
    return open_live_workspace(resolve_cli_workspace(root))


def _default_open_backend(root: str | None) -> EditBackend:
    return Backend.for_workspace(resolve_cli_workspace(root).root)


def _default_serve_mcp(root: str | None, workspace_tool: bool, skill: bool) -> None:
    """Start the FastMCP stdio server lazily to keep fastmcp unloaded in CLI runs."""
    from ..mcp import run_server

    run_server(workspace=root, workspace_tool=workspace_tool, skill=skill)


# Keep the backend lazy when dataclasses evaluate annotations for --help.
type _OpenBackend = Callable[[str | None], EditBackend]


@dataclass(frozen=True, slots=True, kw_only=True)
class CliDependencies:
    """Bind the raw --workspace option to live reads, history or MCP startup.

    Omitted streams and terminal detection use the current process at command time.
    """

    open_workspace: Callable[[str | None], VirtualWorkspace] = _default_open_workspace
    open_backend: _OpenBackend = _default_open_backend
    serve_mcp: Callable[[str | None, bool, bool], None] = _default_serve_mcp
    stdin: TextIO | None = None
    stdout: TextIO | None = None
    stderr: TextIO | None = None
    is_tty: bool | None = None
    width: int | None = None


def _terminal_values(items: Iterable[object]) -> Iterator[object]:
    """Preview original blocks and separate adjacent previews with a blank line."""
    previous_block = False
    for item in items:
        block = isinstance(item, CodeBlock)
        if block:
            if previous_block:
                yield ""
            yield item.code
        else:
            yield item
        previous_block = block


def _format_value(
    value: object, fmt: ValueFormat, width: int | None
) -> tuple[str, bool]:
    """Return display text and whether to apply JSON highlighting."""
    if fmt == "text":
        if isinstance(value, str):
            return value, False
        if width is not None and isinstance(value, (dict, list, tuple)):
            return format_json(cast(object, value), width=width), True
        return dumps(value), False
    if fmt == "json" and width is not None:
        return format_json(value, width=width), True
    return dumps(value), True


def _write_utf8_pipe(stream: TextIO, text: str) -> None:
    """Write UTF-8 bytes directly on buffered pipes to avoid Windows ANSI code pages."""
    buf = getattr(stream, "buffer", None)
    if buf is not None:
        binary = cast(BinaryIO, buf)
        binary.write(text.encode("utf-8"))
        binary.flush()
    else:
        stream.write(text)


@cache
def _cli_theme() -> Theme:
    """Build the shared mdrefit Rich Theme on first console creation."""
    return Theme(
        {
            "json.bool_true": "italic green",
            "json.bool_false": "italic red",
            "mdrefit.action": "bold cyan",
            "mdrefit.edit_id": "bold green",
            "mdrefit.warning": "bold yellow",
            "mdrefit.error": "bold red",
        }
    )


def _stream_width(stream: TextIO) -> int:
    """Use the destination terminal's width when available."""
    try:
        return os.get_terminal_size(stream.fileno()).columns or 100
    except AttributeError, OSError, ValueError:
        return 100


def _validate_stdin_consumers(consumers: list[str]) -> None:
    if len(consumers) > 1:
        names = ", ".join(consumers)
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"Only one input may read from stdin ('-'); got: {names}.",
        )


def validate_single_stdin(*sources: tuple[str, str | None]) -> bool:
    """Reject competing sources and report whether an explicit input claims stdin."""
    consumers = [label for label, source in sources if source == "-"]
    _validate_stdin_consumers(consumers)
    return bool(consumers)


@dataclass(slots=True, kw_only=True)
class CliContext:
    """Per-invocation CLI state and stream/rendering I/O stored in a ContextVar."""

    workspace: str | None = None
    error_format: ErrorFormat = ErrorFormat.HUMAN
    color: ColorMode = ColorMode.AUTO
    deps: CliDependencies = CliDependencies()
    _stdin_consumers: list[str] = field(default_factory=list)
    storage_warnings: list[str] = field(default_factory=list)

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
            width=width or self.deps.width or _stream_width(stream),
        )

    def _pipe_console(
        self, *, for_stderr: bool, force_terminal: bool
    ) -> tuple[TextIO, StringIO, Console]:
        """Build a non-TTY Console writing into a fresh StringIO sized to stream."""
        stream = self.stderr_stream() if for_stderr else self.stdout_stream()
        buf = StringIO()
        console = self.make_console(
            for_stderr=for_stderr,
            file=buf,
            force_terminal=force_terminal,
            width=self.deps.width or _stream_width(stream),
        )
        return stream, buf, console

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
            stream, buf, console = self._pipe_console(
                for_stderr=for_stderr, force_terminal=color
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
        highlighter: Highlighter | None = None,
        raw_uncolored: bool = False,
    ) -> None:
        """Emit text to stdout with optional highlighting or forced uncolored UTF-8."""
        if raw_uncolored:
            _write_utf8_pipe(self.stdout_stream(), text)
            return
        if text and highlighter is not None and self.use_color():
            self.write_renderable(highlighter(text), end="", soft_wrap=True)
            return
        self.write_renderable(text, end="", soft_wrap=True)

    def _layout_width(self, fmt: ValueFormat, *, tty: bool) -> int | None:
        """Only text and terminal JSON use adaptive spacing."""
        if fmt == "text" or (fmt == "json" and tty):
            return self.deps.width or _stream_width(self.stdout_stream())
        return None

    def _value_console(self, *, tty: bool) -> tuple[StringIO | None, Console | None]:
        """Buffer ANSI on pipes so the stream still receives UTF-8 bytes."""
        if not self.use_color():
            return None, None
        if tty:
            return None, self.make_console(force_terminal=True)
        _, buf, console = self._pipe_console(for_stderr=False, force_terminal=True)
        return buf, console

    def write_values(self, items: Iterable[object], *, fmt: ValueFormat) -> None:
        """Terminate each selection with LF when it lacks one."""
        stream = self.stdout_stream()
        tty = self.stdout_is_tty()
        buf, console = self._value_console(tty=tty)
        width = self._layout_width(fmt, tty=tty)
        if fmt == "text" and tty:
            items = _terminal_values(items)
        for item in items:
            line, highlight = _format_value(item, fmt, width)
            end = "" if line.endswith("\n") else "\n"
            if console is not None and tty and isinstance(line, SourceString):
                console.print(highlight_source(line), soft_wrap=True, end=end)
            elif console is None or not highlight:
                _write_utf8_pipe(stream, line + end)
                continue
            else:
                console.print(json_highlighter()(line), soft_wrap=True)
            if buf is not None:
                _write_utf8_pipe(stream, buf.getvalue())
                buf.seek(0)
                buf.truncate(0)

    def write_source(self, value: SourceString) -> None:
        """Style a bare terminal read without adding a line ending."""
        if self.use_color():
            self.write_renderable(highlight_source(value), end="", soft_wrap=True)
        else:
            _write_utf8_pipe(self.stdout_stream(), value)

    def write_diagnostic(self, message: str, *, style: str | None = None) -> None:
        """Write a diagnostic line to stderr without interpreting Rich markup tags."""
        if style is not None and self.use_color(for_stderr=True):
            self.write_renderable(
                Text(message, style=style), for_stderr=True, end="\n", soft_wrap=True
            )
            return
        self.write_renderable(message, for_stderr=True, end="\n", soft_wrap=True)

    def report_error(self, error: MdrefitError | str) -> ExitCode:
        """Report a domain error or a CLI parser message without adding a code prefix."""
        if self.error_format is ErrorFormat.JSON:
            payload: dict[str, object] = (
                error.to_dict()
                if isinstance(error, MdrefitError)
                else {
                    "error": "InputError",
                    "code": InputErrorCode.INVALID_OPERATION,
                    "message": error,
                }
            )
            if self.storage_warnings:
                payload["warnings"] = self.storage_warnings
            self.write_diagnostic(dumps(payload))
        else:
            self.write_diagnostic(f"mdrefit: {error}", style="mdrefit.error")
        return (
            ExitCode.from_error(error)
            if isinstance(error, MdrefitError)
            else ExitCode.INVALID_INPUT
        )

    @overload
    def resolve_text_arg(
        self,
        text: str | None,
        file_path: str | None,
        *,
        allow_stdin: bool,
        required: Literal[True],
        label: str,
    ) -> str: ...

    @overload
    def resolve_text_arg(
        self,
        text: str | None,
        file_path: str | None,
        *,
        allow_stdin: bool,
        required: Literal[False],
        label: str,
    ) -> str | None: ...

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
            return self.read_source_text(file_path, label=label)
        if text is not None:
            return text
        if allow_stdin and self.stdin_is_piped():
            return self.read_source_text("-", label=label)
        if required:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                f"Provide {label} via option, file, or piped stdin.",
            )
        return None

    def read_source_text(self, source: str, *, label: str) -> str:
        """Read UTF-8 text from stdin (`-`) or a local file path."""
        if source == "-":
            self._stdin_consumers.append(label)
            _validate_stdin_consumers(self._stdin_consumers)
            return self.stdin_stream().read()
        return read_file_text(source, label=label)


CLI_CONTEXT: ContextVar[CliContext | None] = ContextVar(
    "mdrefit_cli_context", default=None
)


def active_context() -> CliContext:
    """Return the active per-invocation CliContext."""
    return CLI_CONTEXT.get() or CliContext()


def read_file_text(path: str, *, label: str) -> str:
    """Read UTF-8 text from a local file path, translating OS/decode errors to InputError."""
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise InputError(
            InputErrorCode.INVALID_PATH,
            f"Cannot read {label} file {path!r}: {err}",
        ) from err
