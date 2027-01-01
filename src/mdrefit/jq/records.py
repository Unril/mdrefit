"""Read-only input records for purejq. Only ordinary JSON values leave the adapter."""

from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, final

if TYPE_CHECKING:
    from _collections_abc import dict_items, dict_values

__all__ = ["LazyRecord"]


@final
class LazyRecord(dict[str, object]):
    """Advertise all keys immediately and load each deferred field once."""

    __slots__ = ("_field_types", "_summary")

    def __init__(
        self,
        field_types: Mapping[str, str],
        fields: Mapping[str, object] | None = None,
        /,
        *,
        summary: tuple[str, ...] = (),
        **values: object,
    ) -> None:
        super().__init__(fields or {}, **values)
        self._field_types = field_types
        self._summary = summary

    def summary_items(self) -> Iterator[tuple[str, object]]:
        """Return the record's public summary regardless of prior lookups."""
        for key in self._summary or self:
            if key in self:
                yield key, self[key]

    @property
    def field_types(self) -> Mapping[str, str]:
        """Identify the original record schema before export discards loaders."""
        return self._field_types

    def describe(self) -> Mapping[str, object]:
        """Report declared types for available fields without invoking loaders."""
        fields = {key: self._field_types[key] for key in sorted(self)}
        if self._summary:
            return {**dict(self.summary_items()), "fields": fields}
        return fields

    def _materialize(self) -> None:
        for key in self:
            self[key]

    def __getitem__(self, key: str) -> object:
        value = super().__getitem__(key)
        # Only loaders are callable. JSON values include cached nulls.
        if callable(value):
            value = value()
            self[key] = value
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
