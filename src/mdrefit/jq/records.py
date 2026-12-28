"""Read-only input records for purejq. Only ordinary JSON values leave the adapter."""

from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, final

from ._compat import register_record

if TYPE_CHECKING:
    from _collections_abc import dict_items, dict_values

_PENDING = object()


@final
class LazyRecord(dict[str, object]):
    """Advertise all keys immediately and load a group of related values once."""

    __slots__ = ("_load",)

    def __init__(
        self,
        fields: dict[str, object],
        deferred: tuple[str, ...],
        load: Callable[[], Mapping[str, object]],
    ) -> None:
        super().__init__(fields)
        self.update(dict.fromkeys(deferred, _PENDING))
        self._load: Callable[[], Mapping[str, object]] | None = load

    def _materialize(self) -> None:
        if self._load is not None:
            self.update(self._load())
            self._load = None

    def __getitem__(self, key: str) -> object:
        value = super().__getitem__(key)
        if value is _PENDING:
            self._materialize()
            return super().__getitem__(key)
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
