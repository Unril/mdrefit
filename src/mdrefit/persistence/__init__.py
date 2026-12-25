"""SQLite transaction store and compact validated JSONB codec."""

from datetime import UTC, datetime

__all__ = ["normalize_utc"]


def normalize_utc(value: datetime) -> datetime:
    """Convert naive or offset-aware timestamps to UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
