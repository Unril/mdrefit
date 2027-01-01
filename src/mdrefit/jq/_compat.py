"""Install mdrefit's record support before purejq binds functions at compile time."""

from collections.abc import Iterator
from typing import cast

import purejq
from purejq import builtins, ops

from .records import LazyRecord

__all__ = ["purejq"]


def _record_description(value: object, _env: object) -> Iterator[object]:
    """Only original mdrefit records have declared types. Projections are plain jq objects."""
    if isinstance(value, LazyRecord):
        yield value.describe()


# Remove when the minimum purejq version ranks dict subclasses as objects.
_ranks = cast(dict[type[object], int], ops._RANKS)  # pyright: ignore[reportPrivateUsage]
_ranks[LazyRecord] = _ranks[dict]
builtins.PY_BUILTINS["_mdrefit_record_description", 0] = _record_description
