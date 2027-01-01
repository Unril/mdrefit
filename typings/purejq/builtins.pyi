"""Registry of native filters in purejq 0.3.1."""

from collections.abc import Callable, Iterator

PY_BUILTINS: dict[tuple[str, int], Callable[..., Iterator[object]]]
