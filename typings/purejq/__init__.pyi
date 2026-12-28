"""Subset of purejq 0.3.1 used by mdrefit and its examples."""

# Public names and keyword arguments must match purejq.
# ruff: noqa: A001, A002

from collections.abc import Iterable, Iterator, Mapping

class Program:
    def __init__(self, source: str) -> None: ...
    def run(
        self,
        value: object = None,
        inputs: Iterable[object] | None = None,
        vars: Mapping[str, object] | None = None,
    ) -> Iterator[object]: ...
    def first(
        self,
        value: object = None,
        *,
        inputs: Iterable[object] | None = None,
        vars: Mapping[str, object] | None = None,
    ) -> object: ...
    def all(
        self,
        value: object = None,
        *,
        inputs: Iterable[object] | None = None,
        vars: Mapping[str, object] | None = None,
    ) -> list[object]: ...

def parse(source: str) -> object: ...
def compile(source: str) -> Program: ...
def first(source: str, value: object = None) -> object: ...
def encode(v: object, sort_keys: bool = False, ascii: bool = False) -> str: ...
