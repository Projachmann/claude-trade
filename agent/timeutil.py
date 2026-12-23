"""Time helpers. Store UTC; compute market times in America/New_York."""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_utc_iso(dt: datetime) -> str:
    """ISO 8601 in UTC, e.g. 2026-12-23T14:30:00Z. Naive datetimes are rejected."""
    if dt.tzinfo is None:
        raise ValueError("naive datetime: attach a time zone first")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_now_iso() -> str:
    return to_utc_iso(utc_now())


def parse_utc_iso(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


def to_new_york(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("naive datetime: attach a time zone first")
    return dt.astimezone(NEW_YORK)
