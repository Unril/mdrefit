"""Command-line adapter built with Cyclopts v5 and Rich over the shared Backend."""

# Defer heavy optional imports with PEP 810 until first use.
__lazy_modules__ = [
    "mdrefit.backend",
    "mdrefit.cli.operations",
    "mdrefit.cli.output",
    "mdrefit.operations",
    "mdrefit.query",
    "more_itertools",
    "pydantic",
]

import difflib
import sys
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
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
from more_itertools import split_at
from pydantic import ValidationError

from ..backend import dispatch_query
from ..common import MAX_TRIMMED_LINES, EditRef
from ..domain.intents import UpdateScope
from ..errors import (
    InputError,
    InputErrorCode,
    MdrefitError,
    StorageError,
    StorageErrorCode,
)
from ..operations import (
    ContentQuery,
    expand_steps,
)
from ..query import QueryRoot, VfsQuery
from .context import (
    CLI_CONTEXT,
    CliContext,
    CliDependencies,
    ColorMode,
    ErrorFormat,
    ExitCode,
    active_context,
    validate_single_stdin,
)
from .inputs import (
    parse_duration,
    parse_from_lines,
    parse_jq_vars,
    parse_operations,
    parse_paths_json,
)
from .operations import (
    CliCopyOp,
    CliEditOperation,
    CliInsertOp,
    CliMoveOp,
    CliRemoveOp,
    CliUpdateOp,
)
from .output import (
    QueryFormat,
    choose_format,
    emit_apply_result,
    emit_gc,
    emit_page,
    emit_status,
)

__all__ = ["ExitCode", "app", "main"]

_INSPECT_GROUP = Group("Inspect", sort_key=1)
_EDIT_GROUP = Group("Edit", sort_key=2)
_TX_GROUP = Group("Transactions", sort_key=3)
_SERVER_GROUP = Group("Server", sort_key=4)

_PREPARE_SUGGESTIONS = {
    "rename": "move",
    "mv": "move",
    "cp": "copy",
    "rm": "remove",
    "del": "remove",
    "delete": "remove",
    "add": "insert",
    "edit": "update",
    "replace": "update",
}
_PREPARE_SUBCOMMAND_NAMES = ("move", "copy", "insert", "remove", "update")
_PREPARE_SUBCOMMANDS = ", ".join(_PREPARE_SUBCOMMAND_NAMES)

_ApplyFormat = Literal["text", "json"]
_StatusFormat = Literal["table", "json"]

# Plain Annotated aliases (not PEP 695 `type`) so Cyclopts v5 reads Parameter metadata directly.
_IgnoreGlobOpt = Annotated[
    str | None,
    Parameter(
        name="--include-ignored",
        help="Glob bypassing .gitignore for discovery and backlink scans.",
    ),
]
_UpdateTargetsArg = Annotated[
    str,
    Parameter(help="Target Markdown documents, sections, frontmatter or @references."),
]
_NoIgnoreOpt = Annotated[
    bool,
    Parameter(
        name=["--no-ignore", "-I"],
        negative="",
        help="Disable .gitignore rules (.git/ is still excluded).",
    ),
]
_ExcludeOpt = Annotated[
    tuple[str, ...],
    Parameter(
        name=["--exclude", "-E"],
        negative_iterable="",
        help="Workspace-relative exclusion glob (repeatable).",
    ),
]
_NoRepairLinksOpt = Annotated[
    bool,
    Parameter(
        name="--no-repair-links",
        negative="",
        help="Opt out of automatic inbound and rebased link repair.",
    ),
]
_BeforeOpt = Annotated[
    str | None,
    Parameter(
        allow_leading_hyphen=True,
        help="Sibling heading segment to insert before (e.g. '## Setup').",
    ),
]
_FromJsonOpt = Annotated[
    str | None,
    Parameter(
        help="Read a JSON array or NDJSON stream of path strings from file or '-'."
    ),
]
_FromLinesOpt = Annotated[
    str | None,
    Parameter(
        help="Read one virtual path per line from a file or '-'. Preserve spaces and skip empty lines."
    ),
]
_RootArg = Annotated[
    str,
    Parameter(
        allow_leading_hyphen=True,
        help="Live path, ID[/path] or -1[/path]. Prefix ./ to force a live path.",
    ),
]
_EDIT_REF_HELP = "Full ID (8 lowercase hex digits), unique 3-7 hex prefix or position (-1 is newest by creation time)."
_EditIdArg = Annotated[str, Parameter(allow_leading_hyphen=True, help=_EDIT_REF_HELP)]
_TransferSourcesArg = Annotated[
    str,
    Parameter(
        help="Pass SOURCE DESTINATION for one pair or use --to for multiple sources."
    ),
]
_InsertDestArg = Annotated[
    str,
    Parameter(help="Target section, new file, frontmatter or @references path."),
]
_TargetsArg = Annotated[
    str,
    Parameter(help="Target directories, files, sections, frontmatter or @references."),
]
app = App(
    name="mdrefit",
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

prepare_app = App(
    name="prepare",
    help="Plan ordered steps with + or pass a JSON array with --from-json.",
    group=_EDIT_GROUP,
    result_action="return_value",
    exit_on_error=False,
    print_error=False,
    suppress_keyboard_interrupt=False,
)
app.command(prepare_app)


@Parameter(name="*")
@dataclass(frozen=True)
class PreviewFlagOptions:
    """Review options for the complete edit."""

    result: Annotated[
        str | None,
        Parameter(
            allow_leading_hyphen=True,
            help="jq expression over the prepared edit. Use -s within a step to generate content.",
        ),
    ] = None
    max_lines: Annotated[
        int | None,
        Parameter(
            validator=validators.Number(gte=1, lte=MAX_TRIMMED_LINES),
            help=f"Limit trimmed diffs to 1-{MAX_TRIMMED_LINES} lines (default 40).",
        ),
    ] = None
    output_format: Annotated[
        QueryFormat | None,
        Parameter(
            name=["--format", "-F"],
            help="Choose the review format. Use patch without --result to export the complete edit.",
        ),
    ] = None

    def merge(self, other: PreviewFlagOptions) -> PreviewFlagOptions:
        """Review options belong to the entire request, wherever they appear."""
        if (
            (self.result is not None and other.result is not None)
            or (self.max_lines and other.max_lines)
            or (self.output_format and other.output_format)
        ):
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "Provide each review option only once per request.",
            )
        return PreviewFlagOptions(
            result=self.result if self.result is not None else other.result,
            max_lines=self.max_lines or other.max_lines,
            output_format=self.output_format or other.output_format,
        )


# Dataclasses evaluate field annotations at import. Keep operation models lazy.
type _Operations = list[CliEditOperation]


@dataclass(frozen=True)
class _Plan:
    operations: _Operations
    options: PreviewFlagOptions | None


def _report_missing_command(ctx: CliContext) -> ExitCode:
    return ctx.report_message_error(
        "missing command. Use mdrefit --help.",
        code="INVALID_OPERATION",
        error_name="InputError",
        exit_code=ExitCode.INVALID_INPUT,
    )


@app.meta.default
def _meta(
    *tokens: Annotated[str, Parameter(show=False, allow_leading_hyphen=True)],
    workspace: Annotated[
        str | None,
        Parameter(
            name=["--workspace", "-W"],
            help="Workspace root directory (overrides `MCP_WORKSPACE_ROOT` and cwd).",
        ),
    ] = None,
    error_format: Annotated[
        ErrorFormat,
        Parameter(help="Stderr diagnostic format (human or json)."),
    ] = ErrorFormat.HUMAN,
    color: Annotated[
        ColorMode,
        Parameter(help="ANSI color policy (auto, always, or never)."),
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
    failed = False
    token = CLI_CONTEXT.set(ctx)
    try:
        if not tokens:
            return _report_missing_command(ctx)
        if tokens[0] == "prepare":
            return _prepare_chain(ctx, tokens[1:])
        out = ctx.make_console(markup=True)
        err = ctx.make_console(for_stderr=True, markup=True)
        return app(tokens, console=out, error_console=err)
    except BaseException:
        failed = True
        raise
    finally:
        # Under main(), keep the parsed CliContext active across exception unwind so
        # main()'s error handler sees --error-format and --color before resetting it.
        if not failed or parent_raw is None:
            CLI_CONTEXT.reset(token)


@Parameter(name="*")
@dataclass(frozen=True)
class QueryFlagOptions:
    """Shared filtering, projection, formatting, and exit-status flags for query."""

    no_ignore: _NoIgnoreOpt = False
    exclude: _ExcludeOpt = ()
    max_lines: Annotated[
        int | None,
        Parameter(
            validator=validators.Number(gte=1, lte=MAX_TRIMMED_LINES),
            help=f"Excerpt size for .trimmed on edits, 1-{MAX_TRIMMED_LINES} lines (default 40).",
        ),
    ] = None
    select: Annotated[
        str | None,
        Parameter(
            name=["--select", "-s"],
            allow_leading_hyphen=True,
            help="jq expression over the addressed object. Use walk_fs for the file tree or walk to include headings.",
        ),
    ] = None
    arg: Annotated[
        tuple[tuple[str, str], ...],
        Parameter(
            name="--arg",
            negative_iterable="",
            allow_leading_hyphen=True,
            help="String jq var (NAME VALUE).",
        ),
    ] = ()
    argjson: Annotated[
        tuple[tuple[str, str], ...],
        Parameter(
            name="--argjson",
            negative_iterable="",
            allow_leading_hyphen=True,
            help="JSON jq var (NAME JSON).",
        ),
    ] = ()
    output_format: Annotated[
        QueryFormat | None,
        Parameter(
            name=["--format", "-F"],
            help="Use raw for one exact string, plain for lines or patch for a complete edit.",
        ),
    ] = None
    limit: Annotated[
        int | None,
        Parameter(
            validator=validators.Number(gte=1),
            help="Return at most N results. Omit to see them all. Only MCP supports paging.",
        ),
    ] = None
    exit_status: Annotated[
        bool,
        Parameter(
            name=["--exit-status", "-e"],
            negative="",
            help="Exit 3 when zero records match.",
        ),
    ] = False

    fail_if_any: Annotated[
        bool,
        Parameter(
            negative="",
            help="Exit 4 on any result (incomplete audits still exit 5 without results).",
        ),
    ] = False

    def request(self, fmt: QueryFormat | None, *, edit: bool) -> VfsQuery:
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
        if fmt == "patch" and not edit:
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                "Patch export requires a complete unfiltered edit.",
            )
        return VfsQuery(
            patch=fmt == "patch",
            select=self.select,
            vars=parse_jq_vars(self.arg, self.argjson),
            no_ignore=self.no_ignore,
            exclude=self.exclude,
            limit=self.limit,
            max_lines=self.max_lines,
        )


@app.command(name="query", group=_INSPECT_GROUP)
def cmd_query(
    root: _RootArg = "",
    *,
    options: QueryFlagOptions | None = None,
) -> ExitCode:
    """Inspect a live path, saved edit or path within it (e.g. -1/docs).

    Examples:
      mdrefit query docs/guide.md
      mdrefit query docs -s '.audit.broken[]' --fail-if-any
      mdrefit query -1 -s '.changes[].path' -F plain
      mdrefit query docs -s 'walk_fs | documents | .path' -F plain
    """
    ctx = active_context()
    opts = options or QueryFlagOptions()
    address = QueryRoot.parse(root)
    if root.startswith("-") and address.ref is None:
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            f"Unknown option {root!r}. Prefix a live path with ./ or use query --help.",
        )
    edit = address.ref is not None and address.path is None
    fmt = choose_format(ctx, opts.output_format, opts.select, edit=edit)
    query = opts.request(fmt, edit=edit)
    res = dispatch_query(
        address,
        query,
        workspace=ctx.workspace,
        open_workspace=ctx.deps.open_workspace,
        open_backend=ctx.deps.open_backend,
    )
    emit_page(ctx, res, fmt, edit=edit)
    if opts.fail_if_any and res.items:
        return ExitCode.MATCH_FOUND
    if res.meta is not None and res.meta.skipped:
        return ExitCode.INCOMPLETE_SCAN
    return ExitCode.CONFLICT if opts.exit_status and not res.items else ExitCode.SUCCESS


@prepare_app.default
def cmd_prepare_default(
    *,
    from_json: Annotated[
        str | None,
        Parameter(
            help="Read a nonempty JSON array of move/copy/insert/remove/update operation objects from file or '-'."
        ),
    ] = None,
    preview_opts: PreviewFlagOptions | None = None,
) -> _Plan:
    """Prepare a JSON array or combine subcommands with a standalone +."""
    if from_json is None:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"Pass a subcommand ({_PREPARE_SUBCOMMANDS}) or --from-json FILE.",
        )
    raw = active_context().read_source_text(from_json, label="--from-json")
    return _Plan(parse_operations(raw), preview_opts)


def _split_steps(tokens: Sequence[str]) -> list[list[str]]:
    """Only standalone plus signs separate command steps."""
    parts = list(split_at(tokens, lambda arg: arg == "+"))
    for part in parts:
        if not part or part[0].startswith("-"):
            if len(parts) == 1:
                break
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "Every step around '+' must start with an operation.",
            )
        if part[0] not in _PREPARE_SUBCOMMAND_NAMES:
            raise InputError(
                InputErrorCode.INVALID_OPERATION, _prepare_typo_message(part[0])
            )
    return parts


def _prepare_chain(ctx: CliContext, tokens: Sequence[str]) -> ExitCode:
    """Parse each step through Cyclopts before registering one backend review."""
    parts = _split_steps(tokens)
    plans: _Operations = []
    options = PreviewFlagOptions()
    out = ctx.make_console(markup=True)
    err = ctx.make_console(for_stderr=True, markup=True)
    for part in parts:
        request = prepare_app(part, console=out, error_console=err)
        if not isinstance(request, _Plan):
            return _coerce_exit_code(request)
        plans.extend(request.operations)
        if request.options is not None:
            options = options.merge(request.options)
    fmt = choose_format(ctx, options.output_format, options.result, edit=True)
    if fmt == "patch" and options.max_lines is not None:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            "Patch export requires a complete untrimmed edit.",
        )
    steps = expand_steps(plans)
    result = ctx.deps.open_backend(ctx.workspace).prepare(
        steps, select=options.result, patch=fmt == "patch", max_lines=options.max_lines
    )
    emit_page(ctx, result, fmt, edit=True)
    return ExitCode.SUCCESS


@Parameter(name="*")
@dataclass(frozen=True)
class TransferFlagOptions:
    """Input and destination flags shared by move and copy."""

    to: Annotated[
        str | None,
        Parameter(allow_leading_hyphen=True, help="Destination virtual path."),
    ] = None
    before: _BeforeOpt = None
    no_repair_links: _NoRepairLinksOpt = False
    include_ignored: _IgnoreGlobOpt = None
    from_json: _FromJsonOpt = None
    from_lines: _FromLinesOpt = None


_SelectText = Annotated[
    str | None,
    Parameter(
        name=["--select", "-s"],
        help="Generate text from jq string results in the current draft.",
    ),
]
_FromRoot = Annotated[
    str | None, Parameter(name="--from", help="Draft path to query with --select.")
]


def _edit_text(
    value: str | None,
    file: str | None,
    root: str | None,
    select: str | None,
    *,
    label: str,
    allow_stdin: bool = True,
) -> str | ContentQuery:
    if root is not None or select is not None:
        if root is None or not select or value is not None or file is not None:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                f"Use --from and --select together instead of {label} or {label}-file.",
            )
        return ContentQuery(root=root, select=select)
    return active_context().resolve_text_arg(
        value, file, allow_stdin=allow_stdin, required=True, label=label
    )


def _transfer(
    kind: Literal["move", "copy"],
    sources: Sequence[str],
    options: TransferFlagOptions | None,
    preview_opts: PreviewFlagOptions | None,
    select: str | None = None,
) -> _Plan:
    """One destination applies to the whole ordered path list."""
    opts = options or TransferFlagOptions()
    if opts.to is None:
        if opts.from_json is not None or opts.from_lines is not None:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "--to is required with --from-json or --from-lines.",
            )
        if len(sources) != 2:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "Pass SOURCE DESTINATION or specify --to DESTINATION.",
            )
        paths, dest = [sources[0]], sources[1]
    else:
        paths = _resolve_simple_targets(
            active_context(), sources, opts.from_json, opts.from_lines
        )
        dest = opts.to
    transfer = (
        partial(CliMoveOp, op="move")
        if kind == "move"
        else partial(CliCopyOp, op="copy", select=select)
    )
    op = transfer(
        paths=paths,
        destination=dest,
        before=opts.before,
        repair_links=not opts.no_repair_links,
        include_ignored_glob=opts.include_ignored,
    )
    return _Plan([op], preview_opts)


@prepare_app.command(name="move")
def cmd_prepare_move(
    *sources: _TransferSourcesArg,
    options: TransferFlagOptions | None = None,
    preview_opts: PreviewFlagOptions | None = None,
) -> _Plan:
    """Move or rename entries. Merging into an existing page removes the source on apply."""
    return _transfer("move", sources, options, preview_opts)


@prepare_app.command(name="copy")
def cmd_prepare_copy(
    *sources: _TransferSourcesArg,
    select: _SelectText = None,
    options: TransferFlagOptions | None = None,
    preview_opts: PreviewFlagOptions | None = None,
) -> _Plan:
    """Copy entries. Merging into an existing page keeps the source."""
    return _transfer("copy", sources, options, preview_opts, select)


@prepare_app.command(name="insert")
def cmd_prepare_insert(
    destination: _InsertDestArg,
    *,
    from_root: _FromRoot = None,
    select: _SelectText = None,
    before: _BeforeOpt = None,
    content: Annotated[
        str | None,
        Parameter(allow_leading_hyphen=True, help="Markdown or frontmatter text."),
    ] = None,
    content_file: Annotated[
        str | None, Parameter(help="Read content from file or '-'.")
    ] = None,
    no_repair_links: _NoRepairLinksOpt = False,
    include_ignored: _IgnoreGlobOpt = None,
    preview_opts: PreviewFlagOptions | None = None,
) -> _Plan:
    """Insert a section, new file, frontmatter or reference definitions."""
    body = _edit_text(content, content_file, from_root, select, label="--content")
    op = CliInsertOp(
        op="insert",
        destination=destination,
        before=before,
        content=body,
        repair_links=not no_repair_links,
        include_ignored_glob=include_ignored,
    )
    return _Plan([op], preview_opts)


def _resolve_simple_targets(
    ctx: CliContext,
    targets: Sequence[str],
    from_json: str | None,
    from_lines: str | None,
    *,
    check_stdin: bool = True,
) -> list[str]:
    """Resolve positional, --from-json, or --from-lines targets into a list of strings."""
    if check_stdin:
        validate_single_stdin(
            ("--from-json", from_json),
            ("--from-lines", from_lines),
        )
    if sum((bool(targets), from_json is not None, from_lines is not None)) != 1:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            "Provide exactly one of: positional targets, --from-json, or --from-lines.",
        )
    if from_json is not None:
        return parse_paths_json(ctx.read_source_text(from_json, label="--from-json"))
    if from_lines is not None:
        return parse_from_lines(ctx.read_source_text(from_lines, label="--from-lines"))
    return list(targets)


@prepare_app.command(name="remove")
def cmd_prepare_remove(
    *targets: _TargetsArg,
    include_ignored: _IgnoreGlobOpt = None,
    from_json: _FromJsonOpt = None,
    from_lines: _FromLinesOpt = None,
    preview_opts: PreviewFlagOptions | None = None,
) -> _Plan:
    """Remove directories, files, sections, frontmatter or reference definitions."""
    ctx = active_context()
    target_list = _resolve_simple_targets(ctx, targets, from_json, from_lines)
    op = CliRemoveOp(
        op="remove",
        paths=target_list,
        include_ignored_glob=include_ignored,
    )
    return _Plan([op], preview_opts)


@prepare_app.command(name="update")
def cmd_prepare_update(
    *targets: _UpdateTargetsArg,
    from_root: _FromRoot = None,
    select: _SelectText = None,
    scope: Annotated[
        UpdateScope,
        Parameter(
            name_transform=str.lower,
            help=(
                "Choose what to replace. For sections, all includes descendants and "
                "body stops at the first child heading. Use prose for visible text, "
                "heading for titles or levels and file_link for destination paths."
            ),
        ),
    ],
    old: Annotated[
        str | None,
        Parameter(allow_leading_hyphen=True, help="Text to replace."),
    ] = None,
    old_file: Annotated[
        str | None, Parameter(help="Read search text from file or '-'.")
    ] = None,
    new: Annotated[
        str | None,
        Parameter(allow_leading_hyphen=True, help="Replacement text."),
    ] = None,
    new_file: Annotated[
        str | None, Parameter(help="Read replacement text from file or '-'.")
    ] = None,
    before_context: Annotated[
        str | None,
        Parameter(allow_leading_hyphen=True, help="Required preceding context."),
    ] = None,
    after_context: Annotated[
        str | None,
        Parameter(allow_leading_hyphen=True, help="Required following context."),
    ] = None,
    unique: Annotated[
        bool,
        Parameter(negative="", help="Require exactly one match."),
    ] = False,
    no_repair_links: Annotated[
        bool,
        Parameter(
            name="--no-repair-links",
            negative="",
            help="Opt out of automatic link repair (valid only with --scope heading).",
        ),
    ] = False,
    include_ignored: _IgnoreGlobOpt = None,
    from_json: _FromJsonOpt = None,
    from_lines: _FromLinesOpt = None,
    preview_opts: PreviewFlagOptions | None = None,
) -> _Plan:
    """Prepare scoped, contextual, or whole-fragment text replacements."""
    ctx = active_context()
    stdin_claimed = validate_single_stdin(
        ("--from-json", from_json),
        ("--from-lines", from_lines),
        ("--old-file", old_file),
        ("--new-file", new_file),
    )
    new_text = _edit_text(
        new, new_file, from_root, select, allow_stdin=not stdin_claimed, label="--new"
    )
    target_list = _resolve_simple_targets(
        ctx, targets, from_json, from_lines, check_stdin=False
    )
    old_text = ctx.resolve_text_arg(
        old, old_file, allow_stdin=False, required=False, label="--old"
    )
    op = CliUpdateOp(
        op="update",
        paths=target_list,
        scope=scope,
        old=old_text,
        new=new_text,
        repair_links=False if no_repair_links else None,
        before_context=before_context,
        after_context=after_context,
        unique=unique,
        include_ignored_glob=include_ignored,
    )
    return _Plan([op], preview_opts)


_ApplyFormatOpt = Annotated[
    _ApplyFormat,
    Parameter(name=["--format", "-F"], help="Output format (text or json)."),
]


def _run_tx_command(
    edit_id: str, action: Literal["apply", "undo"], output_format: _ApplyFormat
) -> ExitCode:
    """Execute backend apply or undo and emit its compact result."""
    ctx = active_context()
    ref = EditRef.parse(edit_id)
    backend = ctx.deps.open_backend(ctx.workspace)
    result = backend.apply(ref) if action == "apply" else backend.undo(ref)
    emit_apply_result(ctx, result, fmt=output_format)
    return ExitCode.SUCCESS


@app.command(name="apply", group=_TX_GROUP)
def cmd_apply(
    edit_id: _EditIdArg, *, output_format: _ApplyFormatOpt = "text"
) -> ExitCode:
    """Apply a pending or undone edit, or verify a committed one. Retry by full ID."""
    return _run_tx_command(edit_id, "apply", output_format)


@app.command(name="undo", group=_TX_GROUP)
def cmd_undo(
    edit_id: _EditIdArg, *, output_format: _ApplyFormatOpt = "text"
) -> ExitCode:
    """Reverse a committed edit or mark a pending edit undone. Keep the ID for retries and reapplication."""
    return _run_tx_command(edit_id, "undo", output_format)


@app.command(name="status", group=_TX_GROUP)
def cmd_status(
    *,
    limit: Annotated[
        int | None,
        Parameter(
            name=["-n", "--limit"],
            validator=validators.Number(gte=0),
            help="Show the newest N edits plus all busy and incomplete edits. Use 0 for all. Defaults: 5 for tables, 0 for JSON.",
        ),
    ] = None,
    all_workspaces: Annotated[
        bool,
        Parameter(
            name="--all", negative="", help="List records across all workspaces."
        ),
    ] = False,
    output_format: Annotated[
        _StatusFormat | None,
        Parameter(
            name=["--format", "-F"],
            help="Output format (table or json).",
        ),
    ] = None,
) -> ExitCode:
    """List retained edits by creation time, newest first. Busy means a held lock, incomplete means an interrupted write."""
    ctx = active_context()
    fmt = output_format or ("table" if ctx.stdout_is_tty() else "json")
    effective_limit = (5 if fmt == "table" else 0) if limit is None else limit
    summaries = ctx.deps.open_backend(ctx.workspace).list_records(
        all_workspaces=all_workspaces
    )
    emit_status(
        ctx, summaries, all_workspaces=all_workspaces, fmt=fmt, limit=effective_limit
    )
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
            help="Time since last state change as Ns, Nm, Nh, or Nd (default 1d). Use 0s to clear all eligible history, including incomplete diagnostics.",
        ),
    ] = None,
    output_format: Annotated[
        _ApplyFormat,
        Parameter(name=["--format", "-F"], help="Output format (text or json)."),
    ] = "text",
) -> ExitCode:
    """Remove old history and compact the database. Skip busy edits and leave workspace files intact."""
    ctx = active_context()
    threshold = parse_duration(older_than) if older_than is not None else None
    removed = ctx.deps.open_backend(ctx.workspace).sweep_expired(
        older_than=threshold,
        all_workspaces=all_workspaces,
        compact=True,
    )
    emit_gc(ctx, removed, output_format)
    return ExitCode.SUCCESS


@app.command(name="mcp", group=_SERVER_GROUP)
def cmd_mcp() -> ExitCode:
    """Start the FastMCP stdio server."""
    ctx = active_context()
    ctx.deps.serve_mcp(ctx.workspace)
    return ExitCode.SUCCESS


def _coerce_exit_code(result: object) -> ExitCode:
    """Validate that a Cyclopts command returned ExitCode or None."""
    if result is None:
        return ExitCode.SUCCESS
    if isinstance(result, ExitCode):
        return result
    raise TypeError(f"Unexpected command result: {type(result).__name__}")


def _prepare_typo_message(token: str) -> str:
    """Prefer known synonyms over spelling guesses such as rename → remove."""
    lower = token.lower()
    suggestion = _PREPARE_SUGGESTIONS.get(lower)
    if suggestion is None:
        matches = difflib.get_close_matches(lower, _PREPARE_SUBCOMMAND_NAMES, n=1)
        suggestion = matches[0] if matches else None
    hint = f" (did you mean {suggestion!r}?)" if suggestion else ""
    return (
        f"Invalid prepare subcommand {token!r}{hint}. "
        f"Pass a subcommand ({_PREPARE_SUBCOMMANDS}) or --from-json. "
        "Use query to review a saved edit."
    )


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
        return _coerce_exit_code(app.meta(tokens, console=out, error_console=err))
    except (CycloptsError, ValidationError) as error:
        message = str(error)
        if (
            isinstance(error, MissingArgumentError)
            and error.argument is not None
            and error.argument.name == "--scope"
        ):
            message += f" Choose one of {', '.join(UpdateScope)}."
        return active_context().report_message_error(
            message,
            code="INVALID_OPERATION",
            error_name="InputError",
            exit_code=ExitCode.INVALID_INPUT,
        )
    except MdrefitError as error:
        return active_context().report_error(error)
    except OSError as error:
        return active_context().report_error(
            StorageError(StorageErrorCode.IO_ERROR, str(error))
        )
    except KeyboardInterrupt:
        active_context().write_diagnostic(
            "mdrefit: interrupted", style="mdrefit.warning"
        )
        return ExitCode.INTERRUPTED
    finally:
        with suppress(ValueError):
            CLI_CONTEXT.reset(ctx_token)
