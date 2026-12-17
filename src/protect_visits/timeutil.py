"""Time helpers. All internal times are timezone-aware UTC.

ISO strings produced here always have the fixed form ``YYYY-MM-DDTHH:MM:SS.ffffffZ``
(microsecond precision, ``Z`` suffix). The fixed width makes the strings sort
lexicographically in time order, which the database relies on, and keeps every
round trip lossless.
"""

from __future__ import annotations

from datetime import UTC, datetime

__all__ = ["ensure_utc", "parse_iso", "to_iso_z", "utc_now"]


def utc_now() -> datetime:
    """Return the current time as an aware UTC datetime."""
    return datetime.now(UTC)


def ensure_utc(dt: datetime) -> datetime:
    """Return ``dt`` converted to UTC. Naive datetimes are rejected."""
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        raise ValueError(f"naive datetime not allowed (must be timezone-aware): {dt!r}")
    return dt.astimezone(UTC)


def to_iso_z(dt: datetime) -> str:
    """Format an aware datetime as ISO 8601 UTC with ``Z`` and microseconds."""
    return ensure_utc(dt).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_iso(value: str) -> datetime:
    """Parse an ISO 8601 string with ``Z`` or an explicit offset into aware UTC.

    Strings without an offset are rejected: every stored time is UTC and says so.
    """
    text = value.strip()
    if text.endswith(("z", "Z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"invalid ISO 8601 datetime: {value!r}") from exc
    return ensure_utc(dt)
