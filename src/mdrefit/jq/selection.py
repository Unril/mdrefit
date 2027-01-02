"""Compile jq with Markdown helpers and evaluate it against a single object."""

# PEP 810 lazy imports (__lazy_modules__ stays compatible with pyscn).
__lazy_modules__ = ["mdrefit.jq._compat", "purejq.errors"]

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from purejq.errors import Halt, JqError, JqParseError

from ..errors import InputError, InputErrorCode
from ._compat import purejq

if TYPE_CHECKING:
    # Dataclass creation inspects annotations before a query needs the interpreter.
    from purejq import Program

    from ..domain.paths import VfsPath

__all__ = [
    "Selection",
    "string_values",
]


def string_values(items: Iterable[object], *, hint: str) -> Iterator[str]:
    """Require string results, with guidance specific to the consuming command."""
    for item in items:
        if not isinstance(item, str):
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                f"Expected string values, got {type(item).__name__}. {hint}",
            )
        yield item


# Public helpers are local to the compiled program so user definitions compose normally.
_MARKDOWN = r"""
def describe:
    def value_type:
        if type == "number" and ((isnan or isinfinite) | not) and . == floor
        then "integer" else type end;
    if type == "object" then _mdrefit_record_description // map_values(value_type)
    elif type == "array" then {type: type, length: length}
    else value_type end;
def _children($limit): select(.depth + 1 <= $limit) | .children[];
def traverse($depth):
    (.depth + $depth) as $limit | recurse(_children($limit));
def traverse: traverse(infinite);
def traverse_fs($depth):
    (.depth + $depth) as $limit | recurse(select(.kind == "directory") | _children($limit));
def traverse_fs: traverse_fs(infinite);
def files: select(.kind == "file" or .kind == "document");
def documents: select(.kind == "document");
def sections: select(.kind == "section");
def _one_line: gsub("[ \t]*\r?\n+[ \t]*"; " ");
def tree($depth):
    def caption:
        if .kind == "section" then _mdrefit_section_caption
        elif .name == "" then "." else .name | _one_line end;
    (.depth + $depth) as $limit |
    def branches($pad):
        (.kind == "directory") as $directory |
        [_children($limit) | select($directory or .kind == "section")] |
        .[-1].path as $last | .[] |
        if .path == $last then ($pad + "└── " + caption), branches($pad + "    ")
        else ($pad + "├── " + caption), branches($pad + "│   ") end;
    (caption, branches("")) | _mdrefit_tree_line;
def tree: tree(infinite);
def frontmatter: documents | .frontmatter // empty;
def broken: select(.status == "broken_file" or .status == "broken_fragment");
def md_link_from($origin):
    if ($origin | type) != "string" then error("md_link_from expects a workspace-relative path or '/'")
    else _mdrefit_md_link($origin) | _mdrefit_markdown end;
def md_link: _mdrefit_md_link($__mdrefit.output) | _mdrefit_markdown;
def toc($from_depth; $to_depth):
    (.depth + $from_depth) as $first |
    (.depth + $to_depth) as $limit |
    def bullets($indent):
        _children($limit) |
        if .kind == "section" and .depth >= $first
        then ($indent + "- " + md_link), bullets($indent + "  ")
        else bullets($indent) end;
    bullets("");
def toc($depth): toc(1; $depth);
def toc: toc(infinite);
"""


@dataclass(frozen=True, slots=True, kw_only=True)
class Selection:
    """A compiled jq filter with query-local bindings."""

    program: Program
    variables: Mapping[str, object]

    @classmethod
    def compile(
        cls,
        expression: str,
        *,
        variables: Mapping[str, object] | None = None,
    ) -> Selection:
        """Compile with Markdown helpers and report syntax errors in the user's source."""
        if variables and "__mdrefit" in variables:
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                "Variable __mdrefit is reserved for Markdown helpers.",
            )
        try:
            try:
                program = purejq.compile(_MARKDOWN + expression)
            except JqParseError:
                # Only reparse failures. PureJQ embeds offsets in free-form messages.
                purejq.compile(expression)
                raise
            return cls(program=program, variables=variables or {})
        except (JqParseError, JqError, RecursionError) as err:
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                f"Invalid jq query {expression!r}: {err}",
            ) from err

    def run(
        self,
        record: Mapping[str, object],
        *,
        output: VfsPath | None = None,
        output_origin: tuple[str, ...] | None = None,
        source: str | None = None,
        relative: str | None = None,
    ) -> Iterator[object]:
        """Bind link paths for this invocation of the filter."""
        origin = (
            list(output_origin)
            if output_origin is not None
            else [part.name for part in output.parts]
            if output is not None
            else None
        )
        context = {
            "output": origin,
            "source": source.rstrip("/") if source is not None else None,
            "relative": relative,
        }
        try:
            yield from self.program.run(
                record, vars={**self.variables, "__mdrefit": context}
            )
        except Halt as err:
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                f"jq halted with code {err.code}. Use empty to skip a record.",
            ) from err
        except RecursionError as err:
            raise InputError(
                InputErrorCode.INVALID_QUERY, "jq exceeded the recursion limit."
            ) from err
        except JqError as err:
            raise InputError(
                InputErrorCode.INVALID_QUERY, f"jq evaluation failed: {err}"
            ) from err
