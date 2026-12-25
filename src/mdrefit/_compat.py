"""Temporary compatibility with the project's Python type checker."""


def freeze[K, V](values: dict[K, V]) -> frozendict[K, V]:
    """Snapshot a working dictionary so later changes cannot alter a saved plan."""
    # TODO: Replace freeze() with direct frozendict(values) calls and remove _compat.py
    # once basedpyright ships typeshed's frozendict __init__ fix (1.40.3 rejects it).
    return frozendict[K, V]() | values
