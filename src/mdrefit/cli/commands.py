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

from ..backend import (
    dispatch_query,
)
from ..common import ChangeView, ContentView, EditRef, View
from ..domain.intents import UpdateScope
from ..domain.paths import VfsPath
from ..errors import (
    InputError,
    InputErrorCode,
    MdrefitError,
)
from ..operations import (
    ContentQuery,
    expand_steps,
)
from ..query import (
    QueryRoot,
    VfsQuery,
    query_vfs,
)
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
    emit_apply_result,
    emit_gc,
    emit_link_audit,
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

_CheckFormat = Literal["text", "json"]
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

    view: Annotated[
        View | None,
        Parameter(
            metavar="VIEW", help="Review template (default files; patch implies diff)."
        ),
    ] = None
    max_lines: Annotated[
        int | None,
        Parameter(
            validator=validators.Number(gte=1, lte=500),
            help="Limit trimmed diffs to 1-500 lines (default 40).",
        ),
    ] = None
    output_format: Annotated[
        QueryFormat | None,
        Parameter(name=["--format", "-F"], help="Export the whole edit with patch."),
    ] = None

    def merge(self, other: PreviewFlagOptions) -> PreviewFlagOptions:
        """Review options belong to the entire request, wherever they appear."""
        if (
            (self.view and other.view)
            or (self.max_lines and other.max_lines)
            or (self.output_format and other.output_format)
        ):
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "Provide each review option only once per request.",
            )
        return PreviewFlagOptions(
            view=self.view or other.view,
            max_lines=self.max_lines or other.max_lines,
            output_format=self.output_format or other.output_format,
        )


# Dataclasses evaluate field annotations at import. Keep operation models lazy.
type _Operations = list[CliEditOperation]


@dataclass(frozen=True)
class _Plan:
    operations: _Operations
    options: PreviewFlagOptions | None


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
    parent = active_context()
    ctx = CliContext(
        workspace=workspace,
        error_format=error_format,
        color=color,
        deps=parent.deps,
    )
    CLI_CONTEXT.set(ctx)
    if not tokens:
        return ctx.report_message_error(
            "missing command. Use mdrefit --help.",
            code="INVALID_OPERATION",
            error_name="InputError",
            exit_code=ExitCode.INVALID_INPUT,
        )
    out = ctx.make_console(markup=True)
    err = ctx.make_console(for_stderr=True, markup=True)
    if tokens[0] == "prepare":
        return _prepare_chain(ctx, tokens[1:])
    return app(tokens, console=out, error_console=err)


def _resolve_view(view: View | None, fmt: str | None, default: View) -> View:
    if fmt == "patch":
        if view not in (None, ChangeView.DIFF):
            raise InputError(
                InputErrorCode.INVALID_OPERATION, "Patch export requires --view diff."
            )
        return ChangeView.DIFF
    return view or default


def _validate_format(
    view: View, opts: QueryFlagOptions, fmt: QueryFormat | None
) -> None:
    if fmt == "patch" and opts.filters_patch:
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            "Patch export requires a full unfiltered diff.",
        )
    if fmt == "plain" and opts.select is None and view != ContentView.RAW:
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            "Use --select for plain strings or --view raw for literal text.",
        )
    if fmt == "text" and opts.projected:
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            "Text output requires a view without --select or --slurp.",
        )


def _choose_format(ctx: CliContext, view: View, opts: QueryFlagOptions) -> QueryFormat:
    """Resolve presentation before any backend writes or workspace scans."""
    fmt = opts.output_format
    if opts.context:
        if view != ContentView.OUTLINE or opts.projected or fmt not in (None, "text"):
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                "-C/--context requires outline text without --select or --slurp.",
            )
        fmt = "text"
    _validate_format(view, opts, fmt)
    if fmt is not None:
        return fmt
    if opts.slurp:
        return "json"
    records: QueryFormat = "json" if ctx.stdout_is_tty() else "ndjson"
    if opts.select is not None:
        return records
    if isinstance(view, ChangeView):
        return "text"
    if view == ContentView.RAW:
        return "plain"
    if view == ContentView.OUTLINE and records == "json":
        return "text"
    return records


@Parameter(name="*")
@dataclass(frozen=True)
class QueryFlagOptions:
    """Shared filtering, projection, formatting, and exit-status flags for query."""

    max_depth: Annotated[
        int | None,
        Parameter(
            name=["--max-depth", "-d"],
            validator=validators.Number(gte=0),
            help="Limit filesystem traversal (0 stays at the root). Heading depth is separate.",
        ),
    ] = None
    heading_depth: Annotated[
        int | None,
        Parameter(
            validator=validators.Number(gte=0),
            help="Limit heading traversal (0 omits child headings). Selected fields can still require parsing.",
        ),
    ] = None
    no_ignore: _NoIgnoreOpt = False
    exclude: _ExcludeOpt = ()
    view: Annotated[
        View | None,
        Parameter(
            metavar="VIEW",
            help="Bare edit IDs default to files. Live and projected paths default to outline.",
        ),
    ] = None
    max_lines: Annotated[
        int | None,
        Parameter(
            validator=validators.Number(gte=1, lte=500),
            help="Excerpt size for trimmed only (default 40).",
        ),
    ] = None
    select: Annotated[
        str | None,
        Parameter(
            name=["--select", "-s"],
            allow_leading_hyphen=True,
            help="jq filter. Use `md_link` for Markdown links or toc for a contents list.",
        ),
    ] = None
    slurp: Annotated[
        bool, Parameter(negative="", help="Collect flat records into one JSON array.")
    ] = False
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
            help="Use text for outlines, plain for strings and patch for a complete edit.",
        ),
    ] = None
    context: Annotated[
        Literal[0, 1, 2, 3],
        Parameter(
            name=["--context", "-C"],
            help="Show 0-3 lines per heading in tree output. Requires outline without --select or --slurp.",
        ),
    ] = 0
    limit: Annotated[
        int | None,
        Parameter(
            validator=validators.Number(gte=1),
            help="Max records returned.",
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

    @property
    def projected(self) -> bool:
        """Selection and aggregation replace the default view records."""
        return self.select is not None or self.slurp

    def tree_fields(self, fmt: QueryFormat, view: View) -> frozenset[str] | None:
        """Only section excerpts require text beyond the structural tree."""
        if fmt != "text" or view != ContentView.OUTLINE:
            return None
        return frozenset({"body"}) if self.context else frozenset()

    @property
    def filters_patch(self) -> bool:
        """A patch must describe the full, unprojected edit."""
        return (
            self.projected
            or self.max_lines is not None
            or self.limit is not None
            or bool(self.exclude)
            or self.no_ignore
            or self.max_depth is not None
        )


@app.command(name="query", group=_INSPECT_GROUP)
def cmd_query(
    root: _RootArg = "",
    *,
    options: QueryFlagOptions | None = None,
) -> ExitCode:
    """Inspect a live path, saved edit or path within it (e.g. -1/docs).

    Examples:
      mdrefit query docs -C 2
      mdrefit query docs --view frontmatter
      mdrefit query -1 --view broken-links
      mdrefit query docs -s 'select(.kind == "document") | .path' -F plain
    """
    ctx = active_context()
    opts = options or QueryFlagOptions()
    address = QueryRoot.parse(root)
    if root.startswith("-") and address.ref is None:
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            f"Unknown option {root!r}. Prefix a live path with ./ or use query --help.",
        )
    view = _resolve_view(opts.view, opts.output_format, address.default_view)
    fmt = _choose_format(ctx, view, opts)
    query = VfsQuery(
        view=view,
        max_depth=opts.max_depth,
        heading_depth=opts.heading_depth,
        select=opts.select,
        vars=parse_jq_vars(opts.arg, opts.argjson),
        no_ignore=opts.no_ignore,
        exclude=opts.exclude,
        slurp=opts.slurp,
        limit=opts.limit,
        max_lines=opts.max_lines,
        outline_fields=opts.tree_fields(fmt, view),
    )
    if fmt == "patch" and (address.ref is None or address.path is not None):
        raise InputError(
            InputErrorCode.INVALID_QUERY, "Patch export requires a complete edit."
        )
    res = dispatch_query(
        address,
        query,
        workspace=ctx.workspace,
        open_workspace=ctx.deps.open_workspace,
        open_backend=ctx.deps.open_backend,
    )
    emit_page(
        ctx,
        res,
        view,
        fmt,
        context=opts.context,
        selected=opts.projected,
        explicit=opts.output_format is not None,
    )
    return ExitCode.CONFLICT if opts.exit_status and not res.items else ExitCode.SUCCESS


@app.command(name="check-links", group=_INSPECT_GROUP)
def cmd_check_links(
    root: Annotated[str, Parameter(help="Live path to audit.")] = "",
    *,
    no_ignore: _NoIgnoreOpt = False,
    exclude: _ExcludeOpt = (),
    output_format: Annotated[
        _CheckFormat | None,
        Parameter(
            name=["--format", "-F"],
            help="Format: text or json.",
        ),
    ] = None,
) -> ExitCode:
    """Audit Markdown files for broken local links and heading fragments."""
    ctx = active_context()
    fmt = output_format or ("text" if ctx.stdout_is_tty() else "json")
    ws = ctx.deps.open_workspace(ctx.workspace)
    res = query_vfs(
        ws,
        VfsQuery(
            view=ContentView.BROKEN_LINKS,
            no_ignore=no_ignore,
            exclude=exclude,
        ),
        roots=(VfsPath() if root == "." else VfsPath.parse_read(root),),
    )
    emit_link_audit(ctx, res, fmt)
    if res.items:
        return ExitCode.BROKEN_LINKS
    if res.meta is not None and res.meta.skipped:
        return ExitCode.INCOMPLETE_SCAN
    return ExitCode.SUCCESS


@prepare_app.default
def cmd_prepare_default(
    *,
    from_json: Annotated[
        str | None,
        Parameter(help="Read a nonempty JSON array of operations from file or '-'."),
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
    for part in parts:
        request = prepare_app(
            part,
            console=ctx.make_console(markup=True),
            error_console=ctx.make_console(for_stderr=True, markup=True),
        )
        if not isinstance(request, _Plan):
            return _coerce_exit_code(request)
        plans.extend(request.operations)
        if request.options is not None:
            options = options.merge(request.options)
    view = _resolve_view(options.view, options.output_format, ChangeView.FILES)
    fmt = _choose_format(
        ctx, view, QueryFlagOptions(output_format=options.output_format)
    )
    if options.max_lines is not None and view != ChangeView.TRIMMED:
        raise InputError(
            InputErrorCode.INVALID_OPERATION, "--max-lines requires --view trimmed."
        )
    steps = expand_steps(plans)
    result = ctx.deps.open_backend(ctx.workspace).prepare(
        steps, view=view, max_lines=options.max_lines
    )
    emit_page(ctx, result, view, fmt, explicit=options.output_format is not None)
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
    text = active_context().resolve_text_arg(
        value, file, allow_stdin=allow_stdin, required=True, label=label
    )
    assert text is not None
    return text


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
) -> list[str]:
    """Resolve positional, --from-json, or --from-lines targets into a list of strings."""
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
        Parameter(name_transform=str.lower, help="Replacement content scope."),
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
    no_repair_links: _NoRepairLinksOpt = False,
    include_ignored: _IgnoreGlobOpt = None,
    from_json: _FromJsonOpt = None,
    from_lines: _FromLinesOpt = None,
    preview_opts: PreviewFlagOptions | None = None,
) -> _Plan:
    """Prepare scoped, contextual, or whole-fragment text replacements."""
    ctx = active_context()
    stdin_claimed = validate_single_stdin(
        ("--from-json -", from_json),
        ("--from-lines -", from_lines),
        ("--old-file -", old_file),
        ("--new-file -", new_file),
    )
    new_text = _edit_text(
        new, new_file, from_root, select, allow_stdin=not stdin_claimed, label="--new"
    )
    target_list = _resolve_simple_targets(ctx, targets, from_json, from_lines)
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
    emit_apply_result(ctx, result, output_format=output_format)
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
            help="Time since last state change (default 1d). Use 0s to clear all eligible history, including incomplete diagnostics.",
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
        return initial_ctx.report_message_error(
            "missing command. Use mdrefit --help.",
            code="INVALID_OPERATION",
            error_name="InputError",
            exit_code=ExitCode.INVALID_INPUT,
        )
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
        return active_context().report_message_error(
            str(error),
            code="IO_ERROR",
            error_name="OSError",
            exit_code=ExitCode.FAILURE,
        )
    except KeyboardInterrupt:
        active_context().write_diagnostic(
            "mdrefit: interrupted", style="mdrefit.warning"
        )
        return ExitCode.INTERRUPTED
    finally:
        with suppress(ValueError):
            CLI_CONTEXT.reset(ctx_token)
