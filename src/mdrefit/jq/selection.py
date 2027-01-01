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
def _path_parts:
    if contains("\\") then
        gsub("\\\\\\\\"; "\u0000") | gsub("\\\\\\["; "[") | gsub("\\\\\\]"; "]") |
        if contains("\\") then error("Use '/' between path segments in md_link_from: " + .) else . end |
        gsub("\u0000"; "\\")
    else . end |
    split("/") | map(select(. != "" and . != "."));
def _md_link($origin):
    def workspace_path:
        if $__mdrefit.source == null then .
        elif . != $__mdrefit.source and (startswith($__mdrefit.source + "/") | not) then .
        elif $__mdrefit.relative == null then error("Cannot link across drives")
        else $__mdrefit.relative + ltrimstr($__mdrefit.source) end;
    def relative($target; $base):
        (reduce range(0; ($base | length)) as $i
            (0; if . == $i and $target[$i] == $base[$i] then . + 1 else . end)) as $shared |
        ("../" * (($base | length) - $shared) // "") + ($target[$shared:] | map(@uri) | join("/"));
    def escape_label:
        _one_line |
        if test("[\\\\\\[\\]*_~<>&`]") then
            split("") | map(. as $char |
                if ("\\[]*_~<>&`" | contains($char)) then "\\" + . else . end
            ) | join("")
        else . end;
    def href:
        if .kind == "section" and $origin == null then ""
        else
            ((.document // .path) | workspace_path | _path_parts) as $target |
            if $origin == "/" and $target[0] == ".." then error("Site link target is outside the workspace")
            elif $origin == "/" then "/" + ($target | map(@uri) | join("/"))
            elif .kind == "section" and $origin == $target then ""
            else relative($target; ($origin // [])[:-1]) end
        end;
    select(.kind == "section" or .kind == "document" or .kind == "file") |
    ("[" + ((.title // .name) | escape_label) + "](" + href +
        (if (.slug // "") != "" then "#" + .slug else "" end) + ")") | _mdrefit_markdown;
def md_link_from($origin):
    if $origin == "/" then _md_link("/")
    else
        ($origin | if contains("\\\\") then error("Use '/' between path segments in md_link_from: " + .) else _path_parts end) as $parts |
        if ($origin | startswith("/")) or ($parts | index("..") != null) or
            ($origin | test("^[A-Za-z][A-Za-z0-9+.-]*:")) then
            error("md_link_from expects a workspace-relative path or '/'")
        # Keep the empty filename so dropping the last part gives the whole directory.
        elif ($origin | endswith("/")) then _md_link($parts + [""])
        else _md_link($parts) end
    end;
def md_link: _md_link($__mdrefit.output);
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
        source: str | None = None,
        relative: str | None = None,
    ) -> Iterator[object]:
        """Bind link paths for this invocation of the filter."""
        context = {
            "output": [part.name for part in output.parts]
            if output is not None
            else None,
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
