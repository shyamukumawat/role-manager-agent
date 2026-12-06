from datetime import UTC, datetime


def utcnow() -> datetime:
    """Timezone-aware current UTC time. Always use this, never datetime.now()/utcnow()."""
    return datetime.now(UTC)


def as_utc(value: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes; treat them as UTC so comparisons work on both databases."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)
