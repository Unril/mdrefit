"""Parse ordered prepare steps and submit a single edit for review."""

__lazy_modules__ = [
    "mdrefit.cli.operations",
    "mdrefit.operations",
    "more_itertools",
]

import difflib
from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial
from typing import Annotated, Literal

from cyclopts import App, Group, Parameter, validators
from more_itertools import split_at

from ..common import MAX_TRIMMED_LINES
from ..domain.intents import UpdateScope
from ..errors import InputError, InputErrorCode
from ..operations import ContentQuery, expand_steps
from .context import CliContext, ExitCode, active_context, validate_single_stdin
from .inputs import (
    normalize_cli_path,
    parse_from_lines,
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
from .output import FORMAT_DEFAULTS, QueryFormat, choose_view, default_format, emit_page

__all__ = ["prepare_app", "prepare_chain"]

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

prepare_app = App(
    name="prepare",
    help="Plan ordered steps with + or pass a JSON array with --from-json.",
    group=Group("Edit", sort_key=2),
    result_action="return_value",
    exit_on_error=False,
    print_error=False,
    suppress_keyboard_interrupt=False,
)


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
            help=f"{FORMAT_DEFAULTS} Use patch without --result to export the complete edit.",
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


def prepare_chain(ctx: CliContext, tokens: Sequence[str]) -> ExitCode:
    """Parse each step through Cyclopts before registering one backend review."""
    parts = _split_steps(tokens)
    plans: _Operations = []
    options = PreviewFlagOptions()
    out = ctx.make_console(markup=True)
    err = ctx.make_console(for_stderr=True, markup=True)
    for part in parts:
        request = prepare_app(part, console=out, error_console=err)
        if not isinstance(request, _Plan):
            return ExitCode.from_result(request)
        plans.extend(request.operations)
        if request.options is not None:
            options = options.merge(request.options)
    fmt = options.output_format or default_format(ctx)
    view = choose_view(fmt, options.result, edit=True)
    patch = fmt == "patch"
    if patch and options.max_lines is not None:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            "Patch export requires a complete untrimmed edit.",
        )
    steps = expand_steps(plans)
    result = ctx.deps.open_backend(ctx.workspace).prepare(
        steps, select=options.result, patch=patch, max_lines=options.max_lines
    )
    emit_page(ctx, result, fmt, view=view)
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
        return ContentQuery(root=normalize_cli_path(root), select=select)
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
        paths, dest = (normalize_cli_path(sources[0]),), sources[1]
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
        destination=normalize_cli_path(dest),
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
        destination=normalize_cli_path(destination),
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
) -> tuple[str, ...]:
    """Resolve positional, --from-json, or --from-lines targets in order."""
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
        return tuple(
            parse_paths_json(ctx.read_source_text(from_json, label="--from-json"))
        )
    if from_lines is not None:
        targets = parse_from_lines(
            ctx.read_source_text(from_lines, label="--from-lines")
        )
    return tuple(normalize_cli_path(path) for path in targets)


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
    if scope is UpdateScope.FILE_LINK:
        if old is not None:
            old = normalize_cli_path(old).removeprefix("./")
        if new is not None:
            new = normalize_cli_path(new).removeprefix("./")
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
