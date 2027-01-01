"""Presentation hints for selected source, outside the JSON data model."""

from collections.abc import Mapping
from typing import Protocol, Self, SupportsIndex, override


class _Translation(Protocol):
    def __getitem__(self, key: int, /) -> str | int | None: ...


class CodeBlock(dict[str, object]):
    """Keep the original block's code outside its compact summary."""

    def __init__(self, summary: Mapping[str, object], *, code: SourceString) -> None:
        super().__init__(summary)
        self.code = code


class SourceString(str):
    """Source language for terminal display. Equality and hashing use only text."""

    __slots__ = ("lang",)
    lang: str

    def __new__(cls, value: str, lang: str = "text") -> Self:
        result = super().__new__(cls, value)
        result.lang = lang
        return result

    @override
    def __add__(self, other: str, /) -> SourceString:
        lang = (
            "text"
            if isinstance(other, SourceString) and other.lang != self.lang
            else self.lang
        )
        return SourceString(super().__add__(other), lang)

    def __radd__(self, other: str, /) -> SourceString:
        return SourceString(other + str(self), self.lang)

    @override
    def __getitem__(self, key: SupportsIndex | slice, /) -> SourceString:
        return SourceString(super().__getitem__(key), self.lang)

    @override
    def translate(self, table: _Translation, /) -> SourceString:
        return SourceString(super().translate(table), self.lang)

    @override
    def split(self, sep: str | None = None, maxsplit: SupportsIndex = -1) -> list[str]:
        return [SourceString(part, self.lang) for part in super().split(sep, maxsplit)]
