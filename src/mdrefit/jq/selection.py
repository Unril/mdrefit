"""Compile jq with Markdown helpers and evaluate it against a single object."""

# PEP 810 lazy imports (__lazy_modules__ stays compatible with pyscn).
__lazy_modules__ = ["purejq", "purejq.errors"]

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from functools import partial

import purejq
from purejq.errors import Halt, JqError, JqParseError

from ..errors import InputError, InputErrorCode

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


type _Stage = Callable[[object], Iterator[object]]

# Keep these filters local to the compiled program so jq bindings and user
# definitions compose normally, without modifying purejq's process-wide builtins.
_MARKDOWN = r"""
def walk_nodes: recurse(.children[]);
def files: select(.kind == "file" or .kind == "document");
def documents: select(.kind == "document");
def sections: select(.kind == "section");
def frontmatter: documents | .frontmatter // empty;
def broken: select(.status == "broken_file" or .status == "broken_fragment");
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


@dataclass(frozen=True, slots=True, kw_only=True)
class Selection:
    """A compiled jq filter with query-local bindings."""

    program: _Stage

    @classmethod
    def compile(
        cls,
        expression: str,
        *,
        variables: Mapping[str, object] | None = None,
    ) -> Selection:
        """Compile once, without inspecting the interpreter's syntax tree."""
        try:
            program = purejq.compile(_MARKDOWN + expression)
            return cls(program=partial(program.run, vars=variables or {}))
        except (JqParseError, JqError, RecursionError) as err:
            raise InputError(
                InputErrorCode.INVALID_QUERY, f"Invalid jq query {expression!r}: {err}"
            ) from err

    def run(self, record: object) -> Iterator[object]:
        """Run one filter and translate explicit jq termination and evaluation errors."""
        try:
            yield from self.program(record)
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
