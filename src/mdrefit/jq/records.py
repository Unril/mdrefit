"""Read-only input records for purejq. Only ordinary JSON values leave the adapter."""

from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, final

from ._compat import register_record

if TYPE_CHECKING:
    from _collections_abc import dict_items, dict_values

__all__ = ["LazyRecord"]

_PENDING = sentinel("_PENDING")


@final
class LazyRecord(dict[str, object]):
    """Advertise all keys immediately and load each deferred field once."""

    __slots__ = ("_load",)

    def __init__(
        self,
        fields: dict[str, object],
        deferred: dict[str, Callable[[], object]],
    ) -> None:
        super().__init__(fields)
        self.update(dict.fromkeys(deferred, _PENDING))
        self._load = deferred

    def _materialize(self) -> None:
        for key in tuple(self._load):
            self[key]

    def __getitem__(self, key: str) -> object:
        value = super().__getitem__(key)
        if value is _PENDING:
            value = self._load[key]()
            self[key] = value
            del self._load[key]
        return value

    def get(self, key: object, default: object = None, /) -> object:
        if isinstance(key, str) and key in self:
            return self[key]
        return default

    def items(self) -> dict_items[str, object]:
        self._materialize()
        return super().items()

    def values(self) -> dict_values[str, object]:
        self._materialize()
        return super().values()

    # Force dict(record) in jq updates to use key lookup instead of copying slots.
    def __iter__(self) -> Iterator[str]:
        return super().__iter__()


register_record(LazyRecord)
