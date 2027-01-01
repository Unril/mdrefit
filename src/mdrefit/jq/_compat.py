"""Install mdrefit's record support before purejq binds functions at compile time."""

from collections.abc import Iterator
from typing import cast

import purejq
from purejq import builtins, ops

from ..domain.paths import VfsPathPart
from ..source import SourceString
from .records import LazyRecord

__all__ = ["purejq"]


def _record_description(value: object, _env: object) -> Iterator[object]:
    """Only original mdrefit records have declared types. Projections are plain jq objects."""
    if isinstance(value, LazyRecord):
        yield value.describe()


def _section_caption(value: object, _env: object) -> Iterator[object]:
    """Section names already contain the normalized title and actual heading markers."""
    if isinstance(value, dict):
        row = cast(dict[str, object], value)
        name, occurrence = row.get("name"), row.get("occurrence")
        if isinstance(name, str) and (
            occurrence is None or isinstance(occurrence, int)
        ):
            yield str(VfsPathPart(name, occurrence))


def _tree_line(value: object, _env: object) -> Iterator[object]:
    if isinstance(value, str):
        yield SourceString(value, "tree")


def _markdown(value: object, _env: object) -> Iterator[object]:
    if isinstance(value, str):
        yield SourceString(value, "md")


# Remove when the minimum purejq version ranks subclasses like their base types.
_ranks = cast(dict[type[object], int], ops._RANKS)  # pyright: ignore[reportPrivateUsage]
_ranks[LazyRecord] = _ranks[dict]
_ranks[SourceString] = _ranks[str]
builtins.PY_BUILTINS["_mdrefit_record_description", 0] = _record_description
builtins.PY_BUILTINS["_mdrefit_tree_line", 0] = _tree_line
builtins.PY_BUILTINS["_mdrefit_section_caption", 0] = _section_caption
builtins.PY_BUILTINS["_mdrefit_markdown", 0] = _markdown
