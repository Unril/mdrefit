"""Compatibility for purejq's exact-type comparison table."""

from typing import cast

from purejq import ops


def register_record(record_type: type[dict[str, object]]) -> None:
    """Give our concrete dictionary the object rank used by purejq 0.3.1."""
    # Remove when the minimum purejq version ranks dict subclasses as objects.
    ranks = cast(dict[type[object], int], ops._RANKS)  # pyright: ignore[reportPrivateUsage]
    ranks[record_type] = ranks[dict]
