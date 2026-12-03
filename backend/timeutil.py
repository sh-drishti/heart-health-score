"""
Timestamp handling shared by the Mongo-backed modules.

Kept in one place because the reasons are subtle:

  - pymongo returns naive datetimes, and `str()` on one yields a
    space-separated string that JavaScript parses as *local* time. Every
    endpoint that returns a stored timestamp has to format it the same way, or
    a displayed time shifts between saving and reloading.
  - The patient-logged data (wearable readings, water) is filed under the
    user's *local* day. That day comes from the offset the phone sent with each
    time, never from the server's clock: 00:10 in India is still the previous
    day in UTC.
"""

from datetime import datetime, timedelta, timezone
from typing import Any

# Phones' clocks drift. A time a few minutes "in the future" is a clock
# difference, not bad data.
CLOCK_SKEW = timedelta(minutes=5)


def iso_utc(value: Any) -> str:
    """Format a stored timestamp as ISO-8601 UTC. Non-datetimes pass through."""

    if isinstance(value, datetime):
        aware = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return aware.isoformat()
    return str(value or "")


def offset_minutes(value: datetime) -> int:
    """The UTC offset an aware datetime was sent with, in minutes (330 for India)."""

    return int(value.utcoffset().total_seconds() // 60)


def local_day(value: datetime) -> str:
    """The calendar date in the datetime's own offset, as YYYY-MM-DD."""

    return value.date().isoformat()


def iso_local(stored: Any, minutes: Any) -> Any:
    """
    A stored (UTC) timestamp shown in the offset it was originally sent with,
    so the app gets back the same local time it sent. Non-datetimes pass through.
    """

    if not isinstance(stored, datetime):
        return stored
    aware = stored if stored.tzinfo else stored.replace(tzinfo=timezone.utc)
    return aware.astimezone(timezone(timedelta(minutes=int(minutes or 0)))).isoformat()


def not_in_future(value: datetime, field: str) -> datetime:
    """Validator helper: refuse a time later than now, allowing for clock drift."""

    if value > datetime.now(timezone.utc) + CLOCK_SKEW:
        raise ValueError(f"{field} cannot be in the future")
    return value
