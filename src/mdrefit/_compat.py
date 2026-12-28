"""Temporary compatibility with the project's Python type checker."""

from collections.abc import Mapping


def freeze[K, V](values: Mapping[K, V]) -> frozendict[K, V]:
    """Snapshot mutable mappings once and reuse immutable observations."""
    if isinstance(values, frozendict):
        return values
    # TODO: Replace freeze() with direct frozendict(values) calls and remove _compat.py
    # once basedpyright ships typeshed's frozendict __init__ fix (1.40.3 rejects it).
    return frozendict[K, V]() | (values if isinstance(values, dict) else dict(values))
