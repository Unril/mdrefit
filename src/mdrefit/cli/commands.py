"""Command-line adapter built with Cyclopts v5 and Rich over the shared Backend."""

# Defer heavy optional imports with PEP 810 until first use.
__lazy_modules__ = [
    "mdrefit.backend",
    "mdrefit.cli._jq_help",
    "mdrefit.cli.output",
    "mdrefit.query",
    "pydantic",
]

import sys
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from importlib.metadata import version
from typing import Annotated, Literal

from cyclopts import (
    App,
    CycloptsError,
    Group,
    MissingArgumentError,
    Parameter,
    validators,
)
from pydantic import ValidationError

from ..backend import dispatch_query
from ..common import MAX_TRIMMED_LINES, EditRef
from ..domain.intents import UpdateScope
from ..errors import (
    STORAGE_WARNINGS,
    InputError,
    InputErrorCode,
    MdrefitError,
    StorageError,
    StorageErrorCode,
)
from ..query import QueryRoot, VfsQuery
from ._jq_help import TOPICS
from .context import (
    CLI_CONTEXT,
    CliContext,
    CliDependencies,
    ColorMode,
    ErrorFormat,
    ExitCode,
    ValueFormat,
    active_context,
)
from .inputs import normalize_cli_path, parse_duration, parse_jq_vars
from .output import (
    FORMAT_DEFAULTS,
    QueryFormat,
    StatusFormat,
    choose_view,
    default_format,
    emit_apply_result,
    emit_gc,
    emit_page,
    emit_status,
)
from .prepare import prepare_app, prepare_chain

__all__ = ["ExitCode", "app", "main"]

_INSPECT_GROUP = Group("Inspect", sort_key=1)
_TX_GROUP = Group("Transactions", sort_key=3)
_SERVER_GROUP = Group("Server", sort_key=4)
_GLOBAL = Group("Global options", sort_key=0)
_INPUT = Group("Query input", sort_key=1)
_SELECTION = Group("Selection", sort_key=2)
_OUTPUT = Group("Output", sort_key=3)
_EXIT = Group("Exit status", sort_key=4)

# Plain Annotated aliases (not PEP 695 `type`) so Cyclopts v5 reads Parameter metadata directly.
_NoIgnoreOpt = Annotated[
    bool,
    Parameter(
        name=["--no-ignore", "-I"],
        group=_INPUT,
        negative="",
        help="Disable `.gitignore` rules. Keep excluding `.git/`.",
    ),
]
_ExcludeOpt = Annotated[
    tuple[str, ...],
    Parameter(
        name=["--exclude", "-E"],
        group=_INPUT,
        metavar="GLOB...",
        negative_iterable="",
        help="Workspace-relative exclusion glob (repeatable).",
    ),
]
_RootArg = Annotated[
    str,
    Parameter(
        group=_INPUT,
        allow_leading_hyphen=True,
        help=r"Live path, `ID[/path]` or `-1[/path]`. Omit for the workspace root. Use `/` or `\` between segments. Prefix with `./` to force a live path. Use `guide.md#setup` for a heading unless that filename exists.",
    ),
]
_EDIT_REF_HELP = "Full ID (8 lowercase hex digits), unique 3-7 hex prefix or position (-1 is newest by creation time)."
_EditIdArg = Annotated[str, Parameter(allow_leading_hyphen=True, help=_EDIT_REF_HELP)]
app = App(
    name="mdrefit",
    usage="mdrefit [GLOBAL OPTIONS] COMMAND [OPTIONS]",
    default_parameter=Parameter(show_default=False),
    help="Inspect and refactor Markdown documents.",
    version=version("mdrefit"),
    result_action="return_value",
    exit_on_error=False,
    print_error=False,
    suppress_keyboard_interrupt=False,
)
app.meta.exit_on_error = False
app.meta.print_error = False
app.meta.suppress_keyboard_interrupt = False

app.command(prepare_app)


def _report_missing_command(ctx: CliContext) -> ExitCode:
    return ctx.report_error("missing command. Use mdrefit --help.")


@app.meta.default
def _meta(
    *tokens: Annotated[str, Parameter(show=False, allow_leading_hyphen=True)],
    workspace: Annotated[
        str | None,
        Parameter(
            name=["--workspace", "-W"],
            metavar="DIR",
            group=_GLOBAL,
            help="Workspace root directory (overrides `MCP_WORKSPACE_ROOT` and cwd).",
        ),
    ] = None,
    error_format: Annotated[
        ErrorFormat,
        Parameter(
            group=_GLOBAL, help="Format diagnostics on stderr.", show_default=True
        ),
    ] = ErrorFormat.HUMAN,
    color: Annotated[
        ColorMode,
        Parameter(group=_GLOBAL, help="Control ANSI colors.", show_default=True),
    ] = ColorMode.AUTO,
) -> object:
    """Global options shared by all mdrefit commands."""
    parent_raw = CLI_CONTEXT.get()
    parent = parent_raw or CliContext()
    ctx = CliContext(
        workspace=workspace,
        error_format=error_format,
        color=color,
        deps=parent.deps,
    )
    reporting_error = False
    token = CLI_CONTEXT.set(ctx)
    capture = error_format is ErrorFormat.JSON and tokens[:1] != ("mcp",)
    warning_token = STORAGE_WARNINGS.set(ctx.storage_warnings if capture else None)
    try:
        if not tokens:
            return _report_missing_command(ctx)
        if tokens[0] == "prepare":
            return prepare_chain(ctx, tokens[1:])
        out = ctx.make_console(markup=True)
        err = ctx.make_console(for_stderr=True, markup=True)
        return app(tokens, console=out, error_console=err)
    except CycloptsError, ValidationError, MdrefitError, OSError, KeyboardInterrupt:
        reporting_error = parent_raw is not None
        raise
    finally:
        STORAGE_WARNINGS.reset(warning_token)
        # Under main(), keep the parsed CliContext active across exception unwind so
        # main()'s error handler sees --error-format and --color before resetting it.
        if not reporting_error:
            CLI_CONTEXT.reset(token)
            for warning in ctx.storage_warnings:
                ctx.write_diagnostic(warning)


@Parameter(name="*")
@dataclass(frozen=True)
class QueryFlagOptions:
    """Shared filtering, projection, formatting, and exit-status flags for query."""

    no_ignore: _NoIgnoreOpt = False
    exclude: _ExcludeOpt = ()
    max_lines: Annotated[
        int | None,
        Parameter(
            group=_OUTPUT,
            metavar="LINES",
            validator=validators.Number(gte=1, lte=MAX_TRIMMED_LINES),
            help=f"Excerpt size for `.trimmed` on edits, 1-{MAX_TRIMMED_LINES} lines (default 40).",
        ),
    ] = None
    select: Annotated[
        str | None,
        Parameter(
            name=["--select", "-s"],
            group=_SELECTION,
            metavar="EXPR",
            allow_leading_hyphen=True,
            help="jq expression over the addressed object. Use `keys` for field names or `describe` for a summary and field types. Use `traverse_fs` for the file tree or `traverse | sections` for headings.",
        ),
    ] = None
    arg: Annotated[
        tuple[tuple[str, str], ...],
        Parameter(
            name="--arg",
            group=_SELECTION,
            metavar="NAME VALUE",
            negative_iterable="",
            allow_leading_hyphen=True,
            help="Bind a jq variable to a string (repeatable).",
        ),
    ] = ()
    argjson: Annotated[
        tuple[tuple[str, str], ...],
        Parameter(
            name="--argjson",
            group=_SELECTION,
            metavar="NAME JSON",
            negative_iterable="",
            allow_leading_hyphen=True,
            help="Bind a jq variable to a parsed JSON value (repeatable).",
        ),
    ] = ()
    output_format: Annotated[
        QueryFormat | None,
        Parameter(
            name=["--format", "-F"],
            group=_OUTPUT,
            metavar="FORMAT",
            help=f"{FORMAT_DEFAULTS} Use `raw` for one complete scalar or `patch` for a complete edit.",
        ),
    ] = None
    limit: Annotated[
        int | None,
        Parameter(
            validator=validators.Number(gte=1),
            group=_OUTPUT,
            metavar="N",
            help="Return at most N results. Omit to see them all. Only MCP supports paging.",
        ),
    ] = None
    exit_status: Annotated[
        bool,
        Parameter(
            name=["--exit-status", "-e"],
            group=_EXIT,
            negative="",
            help="Exit 3 when zero records match.",
        ),
    ] = False

    fail_if_any: Annotated[
        bool,
        Parameter(
            negative="",
            group=_EXIT,
            help="Exit 4 on any result (incomplete audits still exit 5 without results).",
        ),
    ] = False

    def request(self, *, edit: bool) -> VfsQuery:
        """Validate CLI combinations before opening a workspace."""
        if self.fail_if_any and self.exit_status:
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                "Choose either --fail-if-any or --exit-status.",
            )
        if self.max_lines is not None and not edit:
            raise InputError(
                InputErrorCode.INVALID_QUERY, "--max-lines requires a bare edit."
            )
        patch = self.output_format == "patch"
        if patch and not edit:
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                "Patch export requires a complete unfiltered edit.",
            )
        return VfsQuery(
            patch=patch,
            select=self.select,
            vars=parse_jq_vars(self.arg, self.argjson),
            no_ignore=self.no_ignore,
            exclude=self.exclude,
            limit=self.limit,
            max_lines=self.max_lines,
        )


def _parse_query_root(raw_root: str) -> QueryRoot:
    """Normalize a CLI query root and distinguish malformed relative refs from unknown flags."""
    root = normalize_cli_path(raw_root)
    if root.startswith("-"):
        head = root.partition("/")[0]
        if not EditRef.is_valid(head):
            if EditRef.is_relative_spelling(head):
                EditRef.parse(head)
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                f"Unknown option {root!r}. Prefix a live path with ./ or use query --help.",
            )
    return QueryRoot.parse(root)


@app.command(name="query", group=_INSPECT_GROUP, usage="mdrefit query [ROOT] [OPTIONS]")
def cmd_query(
    root: _RootArg = "",
    *,
    options: QueryFlagOptions | None = None,
) -> ExitCode:
    """Inspect a path or review a saved edit.

    Use a live path, a saved edit or a path within an edit such as `-1/docs`.

    Run `mdrefit help jq` for fields, functions and examples.

    Examples:
      mdrefit query docs/guide.md
      mdrefit query docs -s '.audit.broken[]' --fail-if-any
      mdrefit query -1 -s '.changes[].path'
      mdrefit query docs -s 'traverse_fs | documents | .path'
    """
    ctx = active_context()
    opts = options or QueryFlagOptions()
    address = _parse_query_root(root)
    edit = address.ref is not None and address.path is None
    fmt = opts.output_format or default_format(ctx)
    view = choose_view(fmt, opts.select, edit=edit)
    query = opts.request(edit=edit)
    res = dispatch_query(
        address,
        query,
        workspace=ctx.workspace,
        open_workspace=ctx.deps.open_workspace,
        open_backend=ctx.deps.open_backend,
    )
    emit_page(ctx, res, fmt, view=view)
    if opts.fail_if_any and res.items:
        return ExitCode.MATCH_FOUND
    if res.meta is not None and res.meta.skipped:
        return ExitCode.INCOMPLETE_SCAN
    return ExitCode.CONFLICT if opts.exit_status and not res.items else ExitCode.SUCCESS


@app.command(name="help", group=_INSPECT_GROUP, usage="mdrefit help jq [TOPIC]")
def cmd_help(
    reference: Annotated[Literal["jq"], Parameter(help="Show the jq overview.")],
    topic: Annotated[
        str,
        Parameter(
            help="Use fields, functions, examples, a field such as .path or a function such as traverse."
        ),
    ] = "",
    /,
) -> ExitCode:
    """Run `mdrefit help jq` to browse the offline jq reference."""
    ctx = active_context()
    page = TOPICS.get(topic)
    if page is None:
        return ctx.report_error(
            f"Unknown {reference} topic {topic!r}. Run mdrefit help jq for available topics."
        )
    ctx.write_stdout_text(page)
    return ExitCode.SUCCESS


_FormatOpt = Annotated[
    ValueFormat | None,
    Parameter(name=["--format", "-F"], metavar="FORMAT", help=FORMAT_DEFAULTS),
]


def _run_tx_command(
    edit_id: str, action: Literal["apply", "undo"], output_format: ValueFormat | None
) -> ExitCode:
    """Execute backend apply or undo and emit its compact result."""
    ctx = active_context()
    ref = EditRef.parse(edit_id)
    backend = ctx.deps.open_backend(ctx.workspace)
    result = backend.apply(ref) if action == "apply" else backend.undo(ref)
    emit_apply_result(ctx, result, fmt=output_format or default_format(ctx))
    return ExitCode.SUCCESS


@app.command(name="apply", group=_TX_GROUP)
def cmd_apply(edit_id: _EditIdArg, *, output_format: _FormatOpt = None) -> ExitCode:
    """Write a prepared edit or verify a previous apply.

    Prefer the full ID for retries so a newer edit cannot change the target.
    """
    return _run_tx_command(edit_id, "apply", output_format)


@app.command(name="undo", group=_TX_GROUP)
def cmd_undo(edit_id: _EditIdArg, *, output_format: _FormatOpt = None) -> ExitCode:
    """Reverse a committed edit or mark a pending edit undone.

    Keep the ID for retries and reapplication.
    """
    return _run_tx_command(edit_id, "undo", output_format)


@app.command(name="status", group=_TX_GROUP)
def cmd_status(
    *,
    limit: Annotated[
        int | None,
        Parameter(
            name=["-n", "--limit"],
            metavar="N",
            validator=validators.Number(gte=0),
            help="Show the newest N edits plus all busy and incomplete edits. Use 0 for all. Defaults: 5 for text and table, 0 for JSON and NDJSON.",
        ),
    ] = None,
    all_workspaces: Annotated[
        bool,
        Parameter(
            name="--all", negative="", help="List records across all workspaces."
        ),
    ] = False,
    output_format: Annotated[
        StatusFormat | None,
        Parameter(
            name=["--format", "-F"],
            metavar="FORMAT",
            help=FORMAT_DEFAULTS,
        ),
    ] = None,
) -> ExitCode:
    """List retained edits by creation time, newest first.

    Busy means a held lock, incomplete means an interrupted write.
    """
    ctx = active_context()
    fmt = output_format or default_format(ctx)
    summaries = ctx.deps.open_backend(ctx.workspace).list_records(
        all_workspaces=all_workspaces
    )
    emit_status(ctx, summaries, all_workspaces=all_workspaces, fmt=fmt, limit=limit)
    return ExitCode.SUCCESS


@app.command(name="gc", group=_TX_GROUP)
def cmd_gc(
    *,
    all_workspaces: Annotated[
        bool,
        Parameter(
            name="--all", negative="", help="Sweep records across all workspaces."
        ),
    ] = False,
    older_than: Annotated[
        str | None,
        Parameter(
            allow_leading_hyphen=True,
            metavar="DURATION",
            help="Time since last state change as Ns, Nm, Nh, or Nd (default 1d). Use 0s to clear all eligible history, including incomplete diagnostics.",
        ),
    ] = None,
    output_format: _FormatOpt = None,
) -> ExitCode:
    """Remove old history and compact the database.

    Skip busy edits and leave workspace files intact.
    """
    ctx = active_context()
    threshold = parse_duration(older_than) if older_than is not None else None
    removed = ctx.deps.open_backend(ctx.workspace).sweep_expired(
        older_than=threshold,
        all_workspaces=all_workspaces,
        compact=True,
    )
    emit_gc(ctx, removed, output_format or default_format(ctx))
    return ExitCode.SUCCESS


@app.command(name="mcp", group=_SERVER_GROUP)
def cmd_mcp(
    *,
    workspace_tool: Annotated[
        bool,
        Parameter(
            negative="",
            help="Enable the workspace tool for sessions without an associated workspace.",
        ),
    ] = False,
    skill: Annotated[
        bool,
        Parameter(
            negative="",
            help="Expose the bundled mdrefit skill and its references over MCP.",
        ),
    ] = False,
) -> ExitCode:
    """Start the FastMCP stdio server."""
    ctx = active_context()
    ctx.deps.serve_mcp(ctx.workspace, workspace_tool, skill)
    return ExitCode.SUCCESS


def _requested_json(tokens: Sequence[str]) -> bool:
    """Recover the diagnostic format when global option parsing fails before _meta."""
    args = iter(tokens)
    for arg in args:
        if arg == "--":
            break
        name, equals, value = arg.partition("=")
        if name == "--error-format":
            return (value if equals else next(args, "")).lower() == ErrorFormat.JSON
    return False


def _report_interrupt() -> ExitCode:
    """Flush buffered storage warnings and report KeyboardInterrupt with active styling."""
    ctx = active_context()
    for warning in ctx.storage_warnings:
        ctx.write_diagnostic(warning)
    ctx.write_diagnostic("mdrefit: interrupted", style="mdrefit.warning")
    return ExitCode.INTERRUPTED


def main(
    argv: Sequence[str] | None = None,
    *,
    deps: CliDependencies | None = None,
) -> ExitCode:
    """Execute CLI arguments (excluding executable name) and return ExitCode."""
    tokens = sys.argv[1:] if argv is None else list(argv)
    initial_ctx = CliContext(deps=CliDependencies() if deps is None else deps)
    if not tokens:
        return _report_missing_command(initial_ctx)
    ctx_token = CLI_CONTEXT.set(initial_ctx)
    try:
        out = initial_ctx.make_console(markup=True)
        err = initial_ctx.make_console(for_stderr=True, markup=True)
        return ExitCode.from_result(app.meta(tokens, console=out, error_console=err))
    except (CycloptsError, ValidationError) as error:
        if active_context() is initial_ctx and _requested_json(tokens):
            initial_ctx.error_format = ErrorFormat.JSON
        message = str(error)
        if (
            isinstance(error, MissingArgumentError)
            and error.argument is not None
            and error.argument.name == "--scope"
        ):
            message += f" Choose one of {', '.join(UpdateScope)}."
        return active_context().report_error(message)
    except MdrefitError as error:
        return active_context().report_error(error)
    except OSError as error:
        return active_context().report_error(
            StorageError(StorageErrorCode.IO_ERROR, str(error))
        )
    except KeyboardInterrupt:
        return _report_interrupt()
    finally:
        with suppress(ValueError):
            CLI_CONTEXT.reset(ctx_token)
