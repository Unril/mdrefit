"""CLI dependencies, per-invocation streams, diagnostics and exit codes."""

# Defer heavy optional imports with PEP 810 until first use.
__lazy_modules__ = [
    "mdrefit.backend",
    "rich.console",
    "rich.highlighter",
    "rich.text",
    "rich.theme",
]

import json
import os
import sys
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from functools import cache
from io import StringIO
from pathlib import Path
from typing import BinaryIO, Literal, TextIO, assert_never, cast, overload

from rich.console import Console, RenderableType
from rich.highlighter import Highlighter, JSONHighlighter
from rich.text import Text
from rich.theme import Theme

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

__all__ = [
    "CLI_CONTEXT",
    "CliContext",
    "CliDependencies",
    "ColorMode",
    "ErrorFormat",
    "ExitCode",
    "active_context",
    "read_file_text",
    "validate_single_stdin",
]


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


def _default_serve_mcp(root: str | None) -> None:
    """Start the FastMCP stdio server lazily to keep fastmcp unloaded in CLI runs."""
    from ..mcp import run_server

    run_server(workspace=root)


# Keep the backend lazy when dataclasses evaluate annotations for --help.
type _OpenBackend = Callable[[str | None], EditBackend]


@dataclass(frozen=True, slots=True, kw_only=True)
class CliDependencies:
    """Bind the raw --workspace option to live reads, history or MCP startup.

    Omitted streams and terminal detection use the current process at command time.
    """

    open_workspace: Callable[[str | None], VirtualWorkspace] = _default_open_workspace
    open_backend: _OpenBackend = _default_open_backend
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
    """Measure stream width in columns with a minimum fallback of 80."""
    return max(80, Console(file=stream).width)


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
            width=_stream_width(stream),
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

    def write_stdout_json(self, value: object) -> None:
        """Write a single UTF-8 JSON document terminated by LF to stdout."""
        self.write_stdout_ndjson((value,))

    def write_stdout_ndjson(self, items: Iterable[object]) -> None:
        """Stream items as UTF-8 newline-delimited JSON records to stdout."""
        stream = self.stdout_stream()
        if not self.use_color():
            for item in items:
                _write_utf8_pipe(stream, json.dumps(item, ensure_ascii=False) + "\n")
            return
        highlighter = JSONHighlighter()
        if self.stdout_is_tty():
            console = self.make_console(force_terminal=True)
            for item in items:
                console.print(
                    highlighter(json.dumps(item, ensure_ascii=False)),
                    end="\n",
                    soft_wrap=True,
                )
            return
        stream, buf, console = self._pipe_console(for_stderr=False, force_terminal=True)
        for item in items:
            console.print(
                highlighter(json.dumps(item, ensure_ascii=False)),
                end="\n",
                soft_wrap=True,
            )
            _write_utf8_pipe(stream, buf.getvalue())
            buf.seek(0)
            buf.truncate(0)

    def write_diagnostic(self, message: str, *, style: str | None = None) -> None:
        """Write a diagnostic line to stderr without interpreting Rich markup tags."""
        if style is not None and self.use_color(for_stderr=True):
            self.write_renderable(
                Text(message, style=style), for_stderr=True, end="\n", soft_wrap=True
            )
            return
        self.write_renderable(message, for_stderr=True, end="\n", soft_wrap=True)

    def report_error(self, error: MdrefitError) -> ExitCode:
        """Emit a structured JSON or human diagnostic for an MdrefitError and return ExitCode."""
        if self.error_format is ErrorFormat.JSON:
            self.write_diagnostic(error.to_json())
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
