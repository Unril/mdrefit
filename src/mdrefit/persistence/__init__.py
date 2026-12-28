"""SQLite transaction store and compact validated JSONB codec."""

from datetime import UTC, datetime, timedelta

__all__ = ["DEFAULT_TRANSACTION_TTL", "normalize_utc"]

DEFAULT_TRANSACTION_TTL = timedelta(days=1)


def normalize_utc(value: datetime) -> datetime:
    """Convert naive or offset-aware timestamps to UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
