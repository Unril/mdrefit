"""Command-line adapter built with Cyclopts v5 and Rich over the shared Backend."""

# Defer heavy optional imports with PEP 810 until first use.
__lazy_modules__ = [
    "mdrefit.operations",
    "mdrefit.query",
    "pydantic",
]

import difflib
import re
import sys
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from importlib.metadata import version
from typing import Annotated, Literal, cast

from cyclopts import App, CycloptsError, Group, Parameter, validators
from pydantic import ValidationError

from ..backend import DiffMode, EditBackend, TransactionSummary
from ..domain.intents import UpdateScope
from ..domain.paths import VfsEntryKind, VfsPath, VirtualWorkspace
from ..errors import (
    ConflictError,
    EditId,
    InputError,
    InputErrorCode,
    MdrefitError,
    Reason,
    TransactionCode,
    TransactionError,
    is_valid_edit_id,
)
from ..operations import (
    CliCopyOp,
    CliEditOperation,
    CliInsertOp,
    CliMoveOp,
    CliRemoveOp,
    CliUpdateOp,
    PatchOp,
    TransferItem,
    prepare_operation,
)
from ..query import (
    QueryTemplate,
    VfsNode,
    VfsQuery,
    query_nodes,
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
    build_table,
    build_vfs_tree,
    link_report_highlighter,
    parse_duration,
    parse_jq_vars,
    render_raw,
    resolve_preview_options,
    validate_single_stdin,
)

__all__ = ["ExitCode", "app", "main"]

_INSPECT_GROUP = Group("Inspect", sort_key=1)
_EDIT_GROUP = Group("Edit", sort_key=2)
_TX_GROUP = Group("Transactions", sort_key=3)
_SERVER_GROUP = Group("Server", sort_key=4)

_STACK_REF_RE = re.compile(r"^-([1-9][0-9]*)$")
_EDIT_ID_PREFIX_RE = re.compile(r"^[0-9a-f]{3,7}$")
_GLOBAL_VALUE_OPTIONS = frozenset({"-W", "--workspace", "--error-format", "--color"})
_PREPARE_SYNONYMS_BY_CMD: dict[str, tuple[str, ...]] = {
    "move": ("mv", "rename"),
    "copy": ("cp", "clone"),
    "insert": ("add", "create"),
    "remove": ("rm", "delete", "del"),
    "update": ("edit", "replace"),
    "patch": (),
}
_PREPARE_SUBCOMMAND_NAMES = tuple(_PREPARE_SYNONYMS_BY_CMD)
_PREPARE_SUBCOMMANDS = ", ".join(_PREPARE_SUBCOMMAND_NAMES)
_PREPARE_SYNONYMS: dict[str, str] = {
    synonym: cmd
    for cmd, synonyms in _PREPARE_SYNONYMS_BY_CMD.items()
    for synonym in synonyms
}

_QueryFormat = Literal["tree", "ndjson", "json", "table", "raw"]
_CheckFormat = Literal["text", "json"]
_PrepareFormat = Literal["text", "json", "patch"]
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
_NoRepairLinksOpt = Annotated[
    bool,
    Parameter(
        name="--no-repair-links",
        negative="",
        help="Opt out of automatic inbound and rebased link repair.",
    ),
]
_ToOpt = Annotated[
    str | None,
    Parameter(allow_leading_hyphen=True, help="Destination virtual path."),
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
    Parameter(help="Read JSON array or NDJSON records from file or '-'."),
]
_FromLinesOpt = Annotated[
    str | None,
    Parameter(help="Read one virtual path per non-empty line from file or '-'."),
]
_RootArg = Annotated[
    str,
    Parameter(help="Workspace-relative path to inspect (default: whole workspace)."),
]
_OptionalEditIdArg = Annotated[
    str | None,
    Parameter(
        help="Existing 8-hex edit ID (or 3+ hex prefix) or recent stack index (e.g. -1) to re-preview."
    ),
]
_EditIdArg = Annotated[
    str,
    Parameter(
        help="8-hex edit ID (or 3+ hex prefix) returned by prepare, or recent stack index (e.g. -1)."
    ),
]
_MoveSourcesArg = Annotated[
    str,
    Parameter(
        help="Source virtual path(s); omit --to to pass a single source and destination pair."
    ),
]
_CopySourcesArg = Annotated[
    str,
    Parameter(
        help="Source virtual path(s); omit --to to pass a single source and destination pair."
    ),
]
_InsertDestArg = Annotated[
    str,
    Parameter(help="Target section path, new file path, or frontmatter node."),
]
_TargetsArg = Annotated[
    str,
    Parameter(
        help="Directory, file, frontmatter, or section virtual path(s) to target."
    ),
]
_PatchTargetArg = Annotated[
    str,
    Parameter(help="Document or section body virtual path to patch."),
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
    help="Prepare an edit preview or re-preview an existing edit ID or stack index (e.g. -1).",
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
    """Shared preview detail, file-filter, line-cap, and output format flags."""

    diff: Annotated[
        DiffMode | None,
        Parameter(help="Preview detail level (default: files; full for -F patch)."),
    ] = None
    file: Annotated[
        tuple[str, ...],
        Parameter(
            name="--file",
            negative_iterable="",
            help="Filter preview entries/hunks to path or dir prefix (repeatable).",
        ),
    ] = ()
    max_lines: Annotated[
        int | None,
        Parameter(
            validator=validators.Number(gte=1, lte=500),
            help="Override default 40-line cap in trimmed/full diff modes.",
        ),
    ] = None
    output_format: Annotated[
        _PrepareFormat,
        Parameter(
            name=["--output-format", "-F"],
            help="Output format (text, json, or patch).",
        ),
    ] = "text"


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
    return app(tokens, console=out, error_console=err)


def _emit_query_items(
    ctx: CliContext,
    items: Sequence[object],
    *,
    fmt: str,
    exit_status: bool = False,
    raw_syntax_lexer: str | None = None,
) -> ExitCode:
    """Write query records in ndjson, json, table, or raw format and compute exit code."""
    if fmt == "ndjson":
        ctx.write_stdout_ndjson(items)
    elif fmt == "json":
        ctx.write_stdout_json(list(items))
    elif fmt == "table":
        table = build_table(items)
        if table is not None:
            ctx.write_renderable(table, end="\n")
    elif fmt == "raw":
        ctx.write_stdout_text(render_raw(items), syntax_lexer=raw_syntax_lexer)
    return ExitCode.CONFLICT if exit_status and not items else ExitCode.SUCCESS


def _extract_raw_node_content(nodes: Sequence[VfsNode]) -> list[str]:
    """Extract raw Markdown `.content` strings deduplicating descendants under emitted ancestors."""
    texts: list[str] = []
    emitted: list[VfsPath] = []
    for node in nodes:
        if node.kind in {VfsEntryKind.DIRECTORY, VfsEntryKind.FILE}:
            continue
        if any(node.path != anc and node.path.has_prefix(anc) for anc in emitted):
            continue
        emitted.append(node.path)
        if node.content is not None:
            texts.append(node.content)
    return texts


def _emit_tree_result(
    ctx: CliContext,
    items: Sequence[object],
    *,
    context: int,
    exit_status: bool,
) -> ExitCode:
    """Render query items as a Rich tree and apply --exit-status."""
    tree = build_vfs_tree(items, context_lines=context)
    if tree is not None:
        ctx.write_renderable(tree, end="\n")
    return ExitCode.CONFLICT if exit_status and not items else ExitCode.SUCCESS


def _run_node_query(
    ctx: CliContext,
    ws: object,
    query: VfsQuery,
    *,
    fmt: _QueryFormat,
    context: int,
    implicit_raw: bool,
    exit_status: bool,
) -> ExitCode:
    """Execute typed query_nodes directly for tree or implicit raw Markdown output."""
    node_res = query_nodes(
        cast(VirtualWorkspace, ws), query, content=implicit_raw or context > 0
    )
    if node_res.meta is not None:
        ctx.emit_query_meta(node_res.meta)
    if fmt == "tree":
        return _emit_tree_result(
            ctx, node_res.items, context=context, exit_status=exit_status
        )
    slices = _extract_raw_node_content(node_res.items)
    return _emit_query_items(
        ctx,
        slices,
        fmt="raw",
        exit_status=exit_status,
        raw_syntax_lexer="markdown",
    )


def _validate_query_format(
    fmt: _QueryFormat,
    *,
    template: QueryTemplate | None,
    slurp: bool,
    context: int,
) -> None:
    """Reject incompatible -F tree and -C/--context combinations."""
    if fmt == "tree" and (template is not None or slurp):
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            "-F tree cannot be combined with --template or --slurp.",
        )
    if context > 0 and fmt != "tree":
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            "-C/--context is only valid with -F tree output.",
        )


def _choose_query_format(
    ctx: CliContext,
    requested: _QueryFormat | None,
    *,
    template: QueryTemplate | None,
    select: str | None,
    slurp: bool,
) -> _QueryFormat:
    """Select the default output format matching TTY vs pipe and active query options."""
    if requested is not None:
        return requested
    if slurp:
        return "json"
    if ctx.stdout_is_tty():
        return "tree" if template is None and select is None else "json"
    return "ndjson"


@Parameter(name="*")
@dataclass(frozen=True)
class QueryFlagOptions:
    """Shared filtering, projection, formatting, and exit-status flags for query."""

    max_depth: Annotated[
        int | None,
        Parameter(
            name=["--max-depth", "-d"],
            validator=validators.Number(gte=0),
            help="Max filesystem recursion depth (0 for root only).",
        ),
    ] = None
    heading_depth: Annotated[
        int | None,
        Parameter(
            validator=validators.Number(gte=0),
            help="Max heading depth (0 skips heading parsing).",
        ),
    ] = None
    no_ignore: Annotated[
        bool,
        Parameter(
            name=["--no-ignore", "-I"],
            negative="",
            help="Disable .gitignore rules (.git/ is still excluded).",
        ),
    ] = False
    exclude: Annotated[
        tuple[str, ...],
        Parameter(
            name=["--exclude", "-E"],
            negative_iterable="",
            help="Workspace-relative exclusion glob (repeatable).",
        ),
    ] = ()
    template: Annotated[
        QueryTemplate | None,
        Parameter(help="Built-in query preset (accepts broken-links or broken_links)."),
    ] = None
    meta: Annotated[
        bool,
        Parameter(
            negative="",
            help="Scan fully and write execution metadata to stderr.",
        ),
    ] = False
    select: Annotated[
        str | None,
        Parameter(
            name=["--select", "-s"],
            allow_leading_hyphen=True,
            help="jq filter expression.",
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
        _QueryFormat | None,
        Parameter(
            name=["--output-format", "-F"],
            help="Format: tree, ndjson, json, table, or raw (default: tree/json on TTY, ndjson when piped).",
        ),
    ] = None
    context: Annotated[
        Literal[0, 1, 2, 3],
        Parameter(
            name=["--context", "-C"],
            help="Excerpt lines per heading in tree mode (0 to 3).",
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


@app.command(name="query", group=_INSPECT_GROUP, synonym=["search", "find", "ls"])
def cmd_query(
    root: _RootArg = "",
    *,
    options: QueryFlagOptions | None = None,
) -> ExitCode:
    """Query VFS entries, frontmatter, links, backlinks, and headings.

    Fields depend on entry `kind` (for example, `level`/`slug`/`title` on sections, `frontmatter` on documents, `size` on files): `path`, `kind`, `name`, `parent`, `fs_depth`, `heading_depth`, `stem`, `suffix`, `size`, `document`, `title`, `slug`, `level`, `occurrence`, `line`, `end_line`, `body_start`, `body_end`, `frontmatter`, `content`, `body`, `links`.

    Examples:
      mdrefit query docs -F tree -C 2
      mdrefit query docs --template frontmatter
      mdrefit query docs --template broken-links --meta
      mdrefit query docs -s 'select(.kind == "document") | .path' -F raw
    """
    opts = options or QueryFlagOptions()
    ctx = active_context()
    fmt = _choose_query_format(
        ctx,
        opts.output_format,
        template=opts.template,
        select=opts.select,
        slurp=opts.slurp,
    )
    _validate_query_format(
        fmt, template=opts.template, slurp=opts.slurp, context=opts.context
    )
    query = VfsQuery(
        root=VfsPath.parse(root),
        max_depth=opts.max_depth,
        heading_depth=opts.heading_depth,
        select=opts.select,
        vars=parse_jq_vars(opts.arg, opts.argjson),
        no_ignore=opts.no_ignore,
        exclude=opts.exclude,
        slurp=opts.slurp,
        template=opts.template,
        include_meta=opts.meta,
        limit=opts.limit,
    )
    ws = ctx.deps.open_workspace(ctx.workspace)
    implicit_raw = fmt == "raw" and opts.select is None and opts.template is None
    if (fmt == "tree" and opts.select is None) or implicit_raw:
        return _run_node_query(
            ctx,
            ws,
            query,
            fmt=fmt,
            context=opts.context,
            implicit_raw=implicit_raw,
            exit_status=opts.exit_status,
        )
    res = query_vfs(ws, query, force_content=fmt == "tree" and opts.context > 0)
    if res.meta is not None:
        ctx.emit_query_meta(res.meta)
    if fmt == "tree":
        return _emit_tree_result(
            ctx, res.items, context=opts.context, exit_status=opts.exit_status
        )
    return _emit_query_items(ctx, res.items, fmt=fmt, exit_status=opts.exit_status)


def _format_broken_links_text(items: Sequence[object]) -> str:
    """Format broken ResolvedLink rows per architecture.md check-links text format."""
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


@app.command(
    name="check-links", group=_INSPECT_GROUP, synonym=["lint", "audit", "verify"]
)
def cmd_check_links(
    root: _RootArg = "",
    *,
    no_ignore: Annotated[
        bool,
        Parameter(
            name=["--no-ignore", "-I"],
            negative="",
            help="Disable .gitignore rules (.git/ is still excluded).",
        ),
    ] = False,
    exclude: Annotated[
        tuple[str, ...],
        Parameter(
            name=["--exclude", "-E"],
            negative_iterable="",
            help="Workspace-relative exclusion glob (repeatable).",
        ),
    ] = (),
    output_format: Annotated[
        _CheckFormat | None,
        Parameter(
            name=["--output-format", "-F"],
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
            root=VfsPath.parse(root),
            template=QueryTemplate.BROKEN_LINKS,
            no_ignore=no_ignore,
            exclude=exclude,
        ),
    )
    if fmt == "json":
        ctx.write_stdout_json(list(res.items))
    else:
        body = _format_broken_links_text(res.items)
        if body:
            ctx.write_stdout_text(body, highlighter=link_report_highlighter())
    if res.meta is not None:
        ctx.emit_query_meta(res.meta)
    if res.items:
        return ExitCode.BROKEN_LINKS
    if res.meta is not None and res.meta.skipped:
        return ExitCode.INCOMPLETE_SCAN
    return ExitCode.SUCCESS


def _run_prepare_op(
    ctx: CliContext, op: CliEditOperation, opts: PreviewFlagOptions
) -> ExitCode:
    """Prepare one CLI edit operation and emit its formatted preview result."""
    preview = resolve_preview_options(
        diff=opts.diff,
        files=opts.file,
        max_lines=opts.max_lines,
        output_format=opts.output_format,
    )
    result = prepare_operation(
        ctx.deps.open_backend(ctx.workspace), op, preview=preview
    )
    ctx.emit_edit_result(result, output_format=opts.output_format)
    return ExitCode.SUCCESS


def _parse_edit_ref(ref: str, *, include_prepare_hint: bool = False) -> str | int:
    """Validate an 8-hex edit ID, 3--7 hex prefix, or stack index (-1, -2, ...) without opening storage."""
    if is_valid_edit_id(ref) or _EDIT_ID_PREFIX_RE.fullmatch(ref):
        return ref
    if match := _STACK_REF_RE.fullmatch(ref):
        return int(match.group(1))
    if include_prepare_hint:
        did_you_mean = _suggest_prepare_subcommand(ref)
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"Invalid edit ID {ref!r}{did_you_mean}. Pass an 8-hex EDIT_ID (or 3+ hex prefix), a recent index (e.g. -1), or a subcommand ({_PREPARE_SUBCOMMANDS}).",
        )
    raise InputError(
        InputErrorCode.INVALID_OPERATION,
        f"Invalid edit ID {ref!r}. Expected an 8-hex EDIT_ID (or 3+ hex prefix) or recent index (e.g. -1).",
    )


def _resolve_edit_ref(backend: EditBackend, parsed: str | int) -> EditId:
    """Resolve a pre-validated EditId, hex prefix, or positive stack index against workspace transactions."""
    if isinstance(parsed, str) and is_valid_edit_id(parsed):
        return EditId(parsed)
    summaries = backend.list_records(all_workspaces=False)
    if isinstance(parsed, int):
        if parsed > len(summaries):
            raise TransactionError(
                TransactionCode.EDIT_EXPIRED,
                f"No transaction at index -{parsed} (workspace has {len(summaries)} transaction(s)).",
            )
        return summaries[parsed - 1].edit_id
    matches = [row.edit_id for row in summaries if row.edit_id.startswith(parsed)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise TransactionError(
            TransactionCode.EDIT_EXPIRED,
            f"No active transaction matching prefix '{parsed}'.",
        )
    preview = ", ".join(matches[:5])
    suffix = f" (+{len(matches) - 5} more)" if len(matches) > 5 else ""
    raise ConflictError(
        Reason.AMBIGUOUS,
        f"Ambiguous edit ID prefix '{parsed}'; matches: {preview}{suffix}. Pass more characters.",
    )


@prepare_app.default
def cmd_prepare_default(
    edit_id: _OptionalEditIdArg = None,
    *,
    from_json: Annotated[
        str | None,
        Parameter(help="Read one edit operation JSON object from file or '-'."),
    ] = None,
    preview_opts: PreviewFlagOptions | None = None,
) -> ExitCode:
    """Re-preview an edit ID / stack index (-1) or prepare a JSON edit operation (mutually exclusive with subcommands)."""
    ctx = active_context()
    opts = preview_opts or PreviewFlagOptions()
    if (edit_id is None) == (from_json is None):
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"Pass either an 8-hex EDIT_ID, a recent index (e.g. -1), --from-json, or a subcommand ({_PREPARE_SUBCOMMANDS}).",
        )
    preview = resolve_preview_options(
        diff=opts.diff,
        files=opts.file,
        max_lines=opts.max_lines,
        output_format=opts.output_format,
    )
    if from_json is not None:
        return _run_prepare_op(ctx, ctx.parse_single_operation_json(from_json), opts)
    assert edit_id is not None
    parsed = _parse_edit_ref(edit_id, include_prepare_hint=True)
    backend = ctx.deps.open_backend(ctx.workspace)
    resolved = _resolve_edit_ref(backend, parsed)
    result = backend.preview_transaction(resolved, preview=preview)
    ctx.emit_edit_result(result, output_format=opts.output_format)
    return ExitCode.SUCCESS


def _paths_from_records(records: Sequence[object]) -> list[str]:
    """Extract VfsPath strings from string or `{path: ...}` JSON records."""
    paths: list[str] = []
    for record in records:
        if isinstance(record, str):
            paths.append(record)
        elif isinstance(record, dict) and isinstance(
            raw := cast(dict[str, object], record).get("path"), str
        ):
            paths.append(raw)
        else:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "Expected path strings or objects with a 'path' field in --from-json stream.",
            )
    if not paths:
        raise InputError(
            InputErrorCode.INVALID_OPERATION, "Empty --from-json record list."
        )
    return paths


def _items_from_records(records: Sequence[object]) -> list[TransferItem]:
    """Validate `{source, destination, before?}` records from --from-json."""
    items: list[TransferItem] = []
    for record in records:
        try:
            items.append(TransferItem.model_validate(record))
        except ValidationError as err:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                f"Expected {{source, destination, before?}} items in --from-json stream: {err}",
            ) from err
    if not items:
        raise InputError(
            InputErrorCode.INVALID_OPERATION, "Empty --from-json item list."
        )
    return items


def _resolve_transfer_args(
    ctx: CliContext,
    *,
    sources: Sequence[str],
    to: str | None,
    before: str | None,
    from_json: str | None,
    from_lines: str | None,
) -> tuple[str | list[str] | None, list[TransferItem] | None, str | None, str | None]:
    """Resolve positional, --from-json, or --from-lines transfer inputs."""
    chosen = sum((bool(sources), from_json is not None, from_lines is not None))
    if chosen != 1:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            "Provide exactly one of: positional sources, --from-json, or --from-lines.",
        )
    if from_json is not None:
        records = ctx.parse_records_json(from_json)
        if to is not None:
            return _paths_from_records(records), None, to, before
        if before is not None:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "--before requires --to when --from-json supplies items.",
            )
        return None, _items_from_records(records), None, None
    if from_lines is not None:
        if to is None:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "--to is required with --from-lines.",
            )
        return ctx.parse_from_lines(from_lines), None, to, before
    if to is not None:
        return list(sources), None, to, before
    if len(sources) == 2:
        return sources[0], None, sources[1], before
    raise InputError(
        InputErrorCode.INVALID_OPERATION,
        "Pass SOURCE DESTINATION or specify --to DESTINATION.",
    )


def _check_stream_stdin(from_json: str | None, from_lines: str | None) -> None:
    """Reject commands requesting stdin for both --from-json and --from-lines."""
    stdin_uses = [
        name
        for name, flag in (
            ("--from-json -", from_json == "-"),
            ("--from-lines -", from_lines == "-"),
        )
        if flag
    ]
    validate_single_stdin(*stdin_uses)


def _run_transfer_prepare(
    op_kind: Literal["move", "copy"],
    sources: Sequence[str],
    *,
    to: str | None,
    before: str | None,
    drop_donor_frontmatter: bool,
    no_repair_links: bool,
    include_ignored: str | None,
    from_json: str | None,
    from_lines: str | None,
    preview_opts: PreviewFlagOptions | None,
) -> ExitCode:
    """Resolve transfer CLI arguments and prepare a move or copy operation."""
    ctx = active_context()
    _check_stream_stdin(from_json, from_lines)
    src, items, dest, anchor = _resolve_transfer_args(
        ctx,
        sources=sources,
        to=to,
        before=before,
        from_json=from_json,
        from_lines=from_lines,
    )
    op: CliMoveOp | CliCopyOp
    if op_kind == "move":
        op = CliMoveOp(
            op="move",
            source=src,
            items=items,
            destination=dest,
            before=anchor,
            repair_links=not no_repair_links,
            drop_donor_frontmatter=drop_donor_frontmatter,
            include_ignored_glob=include_ignored,
        )
    else:
        op = CliCopyOp(
            op="copy",
            source=src,
            items=items,
            destination=dest,
            before=anchor,
            repair_links=not no_repair_links,
            drop_donor_frontmatter=drop_donor_frontmatter,
            include_ignored_glob=include_ignored,
        )
    return _run_prepare_op(ctx, op, preview_opts or PreviewFlagOptions())


@prepare_app.command(name="move", synonym=list(_PREPARE_SYNONYMS_BY_CMD["move"]))
def cmd_prepare_move(
    *sources: _MoveSourcesArg,
    to: _ToOpt = None,
    before: _BeforeOpt = None,
    drop_donor_frontmatter: Annotated[
        bool,
        Parameter(negative="", help="Allow dropping donor frontmatter on merge."),
    ] = False,
    no_repair_links: _NoRepairLinksOpt = False,
    include_ignored: _IgnoreGlobOpt = None,
    from_json: _FromJsonOpt = None,
    from_lines: _FromLinesOpt = None,
    preview_opts: PreviewFlagOptions | None = None,
) -> ExitCode:
    """Prepare a move for files, directories, sections, frontmatter, or paired items."""
    return _run_transfer_prepare(
        "move",
        sources,
        to=to,
        before=before,
        drop_donor_frontmatter=drop_donor_frontmatter,
        no_repair_links=no_repair_links,
        include_ignored=include_ignored,
        from_json=from_json,
        from_lines=from_lines,
        preview_opts=preview_opts,
    )


@prepare_app.command(name="copy", synonym=list(_PREPARE_SYNONYMS_BY_CMD["copy"]))
def cmd_prepare_copy(
    *sources: _CopySourcesArg,
    to: _ToOpt = None,
    before: _BeforeOpt = None,
    drop_donor_frontmatter: Annotated[
        bool,
        Parameter(negative="", help="Allow dropping donor frontmatter on merge."),
    ] = False,
    no_repair_links: _NoRepairLinksOpt = False,
    include_ignored: _IgnoreGlobOpt = None,
    from_json: _FromJsonOpt = None,
    from_lines: _FromLinesOpt = None,
    preview_opts: PreviewFlagOptions | None = None,
) -> ExitCode:
    """Prepare a copy for files, directories, sections, frontmatter, or paired items."""
    return _run_transfer_prepare(
        "copy",
        sources,
        to=to,
        before=before,
        drop_donor_frontmatter=drop_donor_frontmatter,
        no_repair_links=no_repair_links,
        include_ignored=include_ignored,
        from_json=from_json,
        from_lines=from_lines,
        preview_opts=preview_opts,
    )


@prepare_app.command(name="insert", synonym=list(_PREPARE_SYNONYMS_BY_CMD["insert"]))
def cmd_prepare_insert(
    destination: _InsertDestArg,
    *,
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
) -> ExitCode:
    """Prepare inserting a section, new file, or frontmatter interior."""
    ctx = active_context()
    body = ctx.resolve_text_arg(
        content,
        content_file,
        allow_stdin=True,
        required=True,
        label="--content",
    )
    assert body is not None
    op = CliInsertOp(
        op="insert",
        destination=destination,
        before=before,
        content=body,
        repair_links=not no_repair_links,
        include_ignored_glob=include_ignored,
    )
    return _run_prepare_op(ctx, op, preview_opts or PreviewFlagOptions())


def _resolve_simple_targets(
    ctx: CliContext,
    targets: Sequence[str],
    from_json: str | None,
    from_lines: str | None,
) -> list[str]:
    """Resolve positional, --from-json, or --from-lines targets into a list of strings."""
    if sum((bool(targets), from_json is not None, from_lines is not None)) != 1:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            "Provide exactly one of: positional targets, --from-json, or --from-lines.",
        )
    if from_json is not None:
        return _paths_from_records(ctx.parse_records_json(from_json))
    if from_lines is not None:
        return ctx.parse_from_lines(from_lines)
    return list(targets)


@prepare_app.command(name="remove", synonym=list(_PREPARE_SYNONYMS_BY_CMD["remove"]))
def cmd_prepare_remove(
    *targets: _TargetsArg,
    include_ignored: _IgnoreGlobOpt = None,
    from_json: _FromJsonOpt = None,
    from_lines: _FromLinesOpt = None,
    preview_opts: PreviewFlagOptions | None = None,
) -> ExitCode:
    """Prepare removing directories, files, frontmatter, or sections."""
    ctx = active_context()
    _check_stream_stdin(from_json, from_lines)
    target_list = _resolve_simple_targets(ctx, targets, from_json, from_lines)
    op = CliRemoveOp(
        op="remove",
        target=target_list,
        include_ignored_glob=include_ignored,
    )
    return _run_prepare_op(ctx, op, preview_opts or PreviewFlagOptions())


@prepare_app.command(name="update", synonym=list(_PREPARE_SYNONYMS_BY_CMD["update"]))
def cmd_prepare_update(
    *targets: _TargetsArg,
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
) -> ExitCode:
    """Prepare scoped, contextual, or whole-fragment text replacements."""
    ctx = active_context()
    stdin_uses = [
        name
        for name, flag in (
            ("--from-json -", from_json == "-"),
            ("--from-lines -", from_lines == "-"),
            ("--old-file -", old_file == "-"),
            ("--new-file -", new_file == "-"),
        )
        if flag
    ]
    validate_single_stdin(*stdin_uses)
    new_text = ctx.resolve_text_arg(
        new,
        new_file,
        allow_stdin=not bool(stdin_uses),
        required=True,
        label="--new",
    )
    assert new_text is not None
    target_list = _resolve_simple_targets(ctx, targets, from_json, from_lines)
    old_text = ctx.resolve_text_arg(
        old, old_file, allow_stdin=False, required=False, label="--old"
    )
    op = CliUpdateOp(
        op="update",
        target=target_list,
        scope=scope,
        old=old_text,
        new=new_text,
        repair_links=False if no_repair_links else None,
        before_context=before_context,
        after_context=after_context,
        unique=unique,
        include_ignored_glob=include_ignored,
    )
    return _run_prepare_op(ctx, op, preview_opts or PreviewFlagOptions())


@prepare_app.command(name="patch")
def cmd_prepare_patch(
    target: _PatchTargetArg,
    *,
    patch: Annotated[
        str | None,
        Parameter(allow_leading_hyphen=True, help="V4A patch text."),
    ] = None,
    patch_file: Annotated[
        str | None, Parameter(help="Read V4A patch from file or '-'.")
    ] = None,
    preview_opts: PreviewFlagOptions | None = None,
) -> ExitCode:
    """Prepare an atomic V4A patch on a document or section body."""
    ctx = active_context()
    patch_text = ctx.resolve_text_arg(
        patch, patch_file, allow_stdin=True, required=True, label="--patch"
    )
    assert patch_text is not None
    op = PatchOp(op="patch", target=target, patch=patch_text)
    return _run_prepare_op(ctx, op, preview_opts or PreviewFlagOptions())


_ApplyFormatOpt = Annotated[
    _ApplyFormat,
    Parameter(name=["--output-format", "-F"], help="Output format (text or json)."),
]


def _run_tx_command(
    edit_id: str, action: Literal["apply", "undo"], output_format: _ApplyFormat
) -> ExitCode:
    """Execute backend apply or undo and emit its compact result."""
    ctx = active_context()
    parsed = _parse_edit_ref(edit_id)
    backend = ctx.deps.open_backend(ctx.workspace)
    resolved = _resolve_edit_ref(backend, parsed)
    result = backend.apply(resolved) if action == "apply" else backend.undo(resolved)
    ctx.emit_apply_result(result, output_format=output_format)
    return ExitCode.SUCCESS


@app.command(name="apply", group=_TX_GROUP, synonym=["commit", "run"])
def cmd_apply(
    edit_id: _EditIdArg, *, output_format: _ApplyFormatOpt = "text"
) -> ExitCode:
    """Apply a pending edit ID or stack index (e.g. -1), or verify if already committed."""
    return _run_tx_command(edit_id, "apply", output_format)


@app.command(name="undo", group=_TX_GROUP, synonym=["revert", "rollback"])
def cmd_undo(
    edit_id: _EditIdArg, *, output_format: _ApplyFormatOpt = "text"
) -> ExitCode:
    """Undo a committed edit ID or stack index (e.g. -1), discard pending, or no-op if absent ID."""
    return _run_tx_command(edit_id, "undo", output_format)


def _select_status_rows(
    summaries: Sequence[TransactionSummary], limit: int
) -> tuple[list[tuple[int, TransactionSummary]], int]:
    """Slice recent summaries while keeping any busy MANUAL_RECOVERY rows visible."""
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
            "diff_stats": s.diff_stats,
            "created_at": s.created_at.isoformat(),
            "updated_at": s.updated_at.isoformat(),
            "uncertain_paths": list(s.uncertain_paths),
        }
        for idx, s in selected
    ]


def _format_status_table_rows(
    selected: Sequence[tuple[int, TransactionSummary]], *, all_workspaces: bool
) -> list[dict[str, object]]:
    """Build compact terminal table rows for mdrefit status."""
    show_uncertain = any(s.uncertain_paths for _, s in selected)
    rows: list[dict[str, object]] = []
    for idx, s in selected:
        status_label = f"busy ({s.status.value})" if s.busy else s.status.value
        row: dict[str, object] = {}
        if not all_workspaces:
            row["ref"] = f"-{idx}"
        row["edit_id"] = s.edit_id
        if all_workspaces:
            row["workspace_root"] = s.workspace_root
        row["status"] = status_label
        row["updated_at"] = s.updated_at.strftime("%Y-%m-%d %H:%M:%SZ")
        row["changes"] = s.diff_stats
        if show_uncertain:
            row["uncertain_paths"] = list(s.uncertain_paths)
        rows.append(row)
    return rows


@app.command(name="status", group=_TX_GROUP, synonym=["show", "list", "log"])
def cmd_status(
    *,
    limit: Annotated[
        int | None,
        Parameter(
            name=["-n", "--limit"],
            validator=validators.Number(gte=0),
            help="Maximum entries to show (default: 5 in table, all in JSON; 0 for all).",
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
            name=["--output-format", "-F"],
            help="Output format (table or json).",
        ),
    ] = None,
) -> ExitCode:
    """List recent live and `MANUAL_RECOVERY` transactions in ~/.mdrefit/state.db (or $MDREFIT_STATE_DIR/state.db)."""
    ctx = active_context()
    fmt = output_format or ("table" if ctx.stdout_is_tty() else "json")
    effective_limit = (5 if fmt == "table" else 0) if limit is None else limit
    summaries = ctx.deps.open_backend(ctx.workspace).list_records(
        all_workspaces=all_workspaces
    )
    selected, omitted = _select_status_rows(summaries, effective_limit)
    if fmt == "json":
        ctx.write_stdout_json(
            _format_status_json_rows(selected, all_workspaces=all_workspaces)
        )
    else:
        table = build_table(
            _format_status_table_rows(selected, all_workspaces=all_workspaces)
        )
        if table is not None:
            ctx.write_renderable(table, end="\n")
        if omitted > 0:
            ctx.write_diagnostic(
                f"Showing {len(selected)} of {len(summaries)} transaction(s). Use -n 0 to show all."
            )
    return ExitCode.SUCCESS


@app.command(name="gc", group=_TX_GROUP, synonym=["clean", "prune", "vacuum"])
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
            help="Expiration threshold (e.g. 1d, 12h, 30m, 0s).",
        ),
    ] = None,
    include_busy: Annotated[
        bool,
        Parameter(
            negative="",
            help="Also clear busy `MANUAL_RECOVERY` records (single workspace only).",
        ),
    ] = False,
    output_format: Annotated[
        _ApplyFormat,
        Parameter(name=["--output-format", "-F"], help="Output format (text or json)."),
    ] = "text",
) -> ExitCode:
    """Sweep expired transaction records from ~/.mdrefit/state.db (or $MDREFIT_STATE_DIR/state.db) and compact with VACUUM."""
    ctx = active_context()
    threshold = parse_duration(older_than) if older_than is not None else None
    removed = ctx.deps.open_backend(ctx.workspace).sweep_expired(
        older_than=threshold,
        include_busy=include_busy,
        all_workspaces=all_workspaces,
        compact=True,
    )
    if output_format == "json":
        ctx.write_stdout_json({"removed": removed})
    else:
        ctx.write_stdout_text(f"Removed {removed} expired transaction(s).\n")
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


def _first_command_index(tokens: Sequence[str]) -> int | None:
    """Return the index of the top-level command token, skipping global options and values."""
    idx = 0
    while idx < len(tokens):
        arg = tokens[idx]
        if arg == "--":
            return None
        if arg in _GLOBAL_VALUE_OPTIONS:
            idx += 2
            continue
        if arg.startswith("-"):
            idx += 1
            continue
        return idx
    return None


def _suggest_prepare_subcommand(token: str) -> str:
    """Return a `(did you mean '...'?)` suffix for a mistyped or synonym prepare subcommand."""
    lower = token.lower()
    if lower in _PREPARE_SYNONYMS:
        return f" (did you mean {_PREPARE_SYNONYMS[lower]!r}?)"
    matches = difflib.get_close_matches(lower, _PREPARE_SUBCOMMAND_NAMES, n=1)
    return f" (did you mean {matches[0]!r}?)" if matches else ""


def _prepare_typo_message(tokens: Sequence[str]) -> str | None:
    """Return a clearer error when Cyclopts fails on a mistyped `prepare` subcommand."""
    cmd_idx = _first_command_index(tokens)
    if cmd_idx is None or tokens[cmd_idx] != "prepare" or cmd_idx + 1 >= len(tokens):
        return None
    first = tokens[cmd_idx + 1]
    if first.startswith("-") or first in _PREPARE_SUBCOMMAND_NAMES:
        return None
    lower = first.lower()
    if lower not in _PREPARE_SYNONYMS and (
        is_valid_edit_id(first) or _EDIT_ID_PREFIX_RE.fullmatch(first)
    ):
        return None
    did_you_mean = _suggest_prepare_subcommand(first)
    return (
        f"Invalid prepare subcommand or edit ID {first!r}{did_you_mean}. "
        f"Pass a subcommand ({_PREPARE_SUBCOMMANDS}), an 8-hex EDIT_ID (or 3+ hex prefix), "
        "or a recent index (e.g. -1)."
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
        message = (
            _prepare_typo_message(tokens) if isinstance(error, CycloptsError) else None
        ) or str(error)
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
