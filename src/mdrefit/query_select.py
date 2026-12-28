"""Compile jq stages and discover the record fields visible to each stage."""

# PEP 810 lazy imports (__lazy_modules__ stays compatible with pyscn).
__lazy_modules__ = ["purejq", "purejq.errors"]

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import cast

import purejq
from purejq.errors import Halt, JqError, JqParseError

from .common import ContentView, View
from .errors import InputError, InputErrorCode

__all__ = [
    "OUTLINE_FIELDS",
    "Selection",
    "join_generated",
    "string_values",
]


def string_values(items: Sequence[object], *, hint: str) -> Iterator[str]:
    """Require string results, with guidance specific to the consuming command."""
    for item in items:
        if not isinstance(item, str):
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                f"Expected string values, got {type(item).__name__}. {hint}",
            )
        yield item


def join_generated(items: Sequence[object], *, replacing: bool) -> str:
    """Preserve each generated string and separate records with one LF."""
    if replacing and not items:
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            'Replacement query returned no results. Emit "" to clear the text.',
        )
    return "\n".join(string_values(items, hint="Select text to generate Markdown."))


# Only whole-record queries observe dictionary order.
OUTLINE_FIELDS = (
    "path",
    "kind",
    "name",
    "parent",
    "fs_depth",
    "heading_depth",
    "stem",
    "suffix",
    "size",
    "slug",
    "title",
    "document",
    "level",
    "occurrence",
    "line",
    "end_line",
    "body_start",
    "body_end",
    "frontmatter",
    "content",
    "body",
    "links",
    "resolved_links",
)
_ALL_FIELDS = frozenset(OUTLINE_FIELDS) | {
    "before",
    "after",
    "operations",
    "diff",
    "trimmed",
    "derived",
    "added",
    "removed",
}

type _Stage = Callable[[object], Iterator[object]]

# Keep these filters local to the compiled program so jq bindings and user
# definitions compose normally, without modifying purejq's process-wide builtins.
_MARKDOWN = r"""
def md_link($output):
    def relative:
        def parts: split("\\") | join("") | split("/");
        ((.document // .path) | parts) as $target |
        (($output // "") | parts | .[:-1]) as $base |
        (reduce range(0; ($base | length)) as $i
            (0; if . == $i and $target[$i] == $base[$i] then . + 1 else . end)) as $shared |
        ("../" * (($base | length) - $shared) // "") + ($target[$shared:] | map(@uri) | join("/"));
    def escape_label:
        if test("[\\\\\\[\\]*_~<>&`]") then
            split("") | map(. as $char |
                if ("\\[]*_~<>&`" | contains($char)) then "\\" + . else . end
            ) | join("")
        else . end;
    select(.kind == "section" or .kind == "document" or .kind == "file") |
    (if .kind == "section" and ($output == null or $output == .document) then ""
     else relative end) as $path |
    "[" + ((.title // .name) | escape_label) + "](" + $path +
        (if .slug != null then "#" + .slug else "" end) + ")";
def md_link: md_link(null);
def toc($level):
    select(.kind == "section" and .level <= $level) |
    ("  " * ([0, .heading_depth - 1] | max) // "") + "- " + md_link;
def toc: toc(6);
"""

_MARKDOWN_FIELDS = frozenset({"kind", "name", "path", "title", "document", "slug"})
_FUNCTION_FIELDS = {
    "md_link": _MARKDOWN_FIELDS,
    "toc": _MARKDOWN_FIELDS | {"heading_depth", "level"},
}


def _compile(expression: str, variables: Mapping[str, object]) -> _Stage:
    if any(name in expression for name in _FUNCTION_FIELDS):
        expression = _MARKDOWN + expression
    return partial(purejq.compile(expression).run, vars=variables)


@dataclass(frozen=True, slots=True, kw_only=True)
class Selection:
    """Input requirements and compiled programs for one query."""

    fields: frozenset[str] = frozenset()
    program: _Stage | None = None
    predicate: _Stage | None = None
    predicate_fields: frozenset[str] = frozenset()
    slurp: bool = False

    @classmethod
    def compile(
        cls,
        expression: str | None,
        *,
        view: View,
        variables: Mapping[str, object] | None,
        slurp: bool,
    ) -> Selection:
        """Compile the filter and discover fields only for views that use them."""
        if expression is None:
            return cls(slurp=slurp)
        bindings = variables or {}
        try:
            if view != ContentView.OUTLINE and isinstance(view, ContentView):
                return cls(program=_compile(expression, bindings), slurp=slurp)
            tree = purejq.parse(expression)
            if view == ContentView.OUTLINE and not slurp:
                split = _split_select(expression, tree, bindings)
                if split is not None:
                    return split
            project = _slurp_fields if slurp else _projection_fields
            return cls(
                program=_compile(expression, bindings),
                fields=project(tree, bindings),
                slurp=slurp,
            )
        except (JqParseError, JqError, RecursionError) as err:
            raise InputError(
                InputErrorCode.INVALID_QUERY, f"Invalid jq query {expression!r}: {err}"
            ) from err

    def run(self, records: Iterator[object]) -> Iterator[object]:
        """Evaluate a compiled jq filter over records in streaming or slurp mode."""
        program = self.program
        inputs = (list(records),) if self.slurp else records
        if program is None:
            yield from inputs
            return
        try:
            for value in inputs:
                yield from program(value)
        except Halt as err:
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                f"jq halted with code {err.code}. Use empty to skip a record.",
            ) from err
        except JqError as err:
            raise InputError(
                InputErrorCode.INVALID_QUERY, f"jq evaluation failed: {err}"
            ) from err


def _key_fields(key: object, variables: Mapping[str, object]) -> frozenset[str]:
    """Only external bindings are known here. Local jq bindings use the full record."""
    match key:
        case ("const", str(name)):
            return frozenset({name})
        case ("var", str(name)) if isinstance(value := variables.get(name), str):
            return frozenset({value})
        case _:
            return _ALL_FIELDS


# purejq exposes the parsed tree as object. Unknown expression shapes load all fields.
type _JqNode = tuple[_JqNode, ...] | list[_JqNode] | str | int | float | None


def _input_fields(
    parts: Iterable[object], variables: Mapping[str, object]
) -> frozenset[str]:
    """Arguments, interpolations and object keys and values read the same row."""
    return frozenset(
        field
        for part in parts
        if not isinstance(part, str)
        for field in _projection_fields(part, variables)
    )


def _object_fields(
    entries: list[_JqNode], variables: Mapping[str, object]
) -> frozenset[str]:
    """Inspect dynamic keys as well as values. Fall back on unknown entry shapes."""
    if not all(isinstance(entry, tuple) for entry in entries):
        return _ALL_FIELDS
    pairs = cast(list[tuple[_JqNode, ...]], entries)
    return _input_fields((part for pair in pairs for part in pair), variables)


def _projection_fields(node: object, variables: Mapping[str, object]) -> frozenset[str]:
    """Restrict loading only for expressions whose input fields are known."""
    match cast(_JqNode, node):
        case ("field", ("identity",), str(name)):
            return frozenset({name})
        case ("call", str(name), list(args)) if name in _FUNCTION_FIELDS:
            return _FUNCTION_FIELDS[name] | _input_fields(args, variables)
        case (
            ("index", ("identity",), key)
            | ("call", "has", [key])
            | ("call", "getpath", [("collect", key)])
        ):
            return _key_fields(key, variables)
        case ("const" | "var", _):
            return frozenset()
        case ("str", _, list(parts)):
            return _input_fields(parts, variables)
        case ("object", list(entries)):
            return _object_fields(entries, variables)
        case (
            ("pipe", ("call", "select", [left]), right)
            | ("binop", _, left, right)
            | ("and" | "or" | "alt" | "comma", left, right)
        ):
            # Both sides read the same input, including when select passes it through.
            return _input_fields((left, right), variables)
        case ("field" | "pipe", source, _) | ("collect" | "iterate" | "opt", source):
            # Only the value produced by source is visible downstream.
            return _projection_fields(source, variables)
        case _:
            # Identity, aliases and unknown syntax can expose any field.
            return _ALL_FIELDS


def _slurp_fields(node: object, variables: Mapping[str, object]) -> frozenset[str]:
    """Slurp supplies an array, so only element projections operate on node fields."""
    match cast(_JqNode, node):
        case ("call", "length", []):
            return frozenset()
        case ("call", "map", [projection]) | (
            "pipe",
            ("iterate", ("identity",)),
            projection,
        ):
            return _projection_fields(projection, variables)
        case ("pipe", source, _) | ("collect", source):
            return _slurp_fields(source, variables)
        case _:
            return _ALL_FIELDS


def _split_select(
    expression: str,
    tree: object,
    variables: Mapping[str, object],
) -> Selection | None:
    """Split only when both source fragments reproduce the original pipe operands."""
    match cast(_JqNode, tree):
        case ("pipe", ("call", "select", [condition]) as left, right):
            predicate_fields = _projection_fields(condition, variables)
            fields = _projection_fields(right, variables)
        case _:
            return None
    if not fields - predicate_fields:
        return None
    before, _, after = expression.partition("|")
    try:
        if purejq.parse(before) == left and purejq.parse(after) == right:
            return Selection(
                predicate=_compile(before, variables),
                predicate_fields=predicate_fields,
                program=_compile(after, variables),
                fields=fields,
            )
    except JqParseError, JqError, RecursionError:
        # A quoted or nested pipe can occur before the outer separator.
        pass
    return None
