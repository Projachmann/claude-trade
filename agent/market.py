"""Trading sessions from Alpaca's calendar (never from fixed offsets)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .timeutil import parse_utc_iso, to_new_york

# Free plan: full-market (sip) data must be at least 15 minutes old. One minute of margin.
SIP_DELAY = timedelta(minutes=16)


@dataclass(frozen=True)
class Session:
    date: date
    open: datetime    # UTC
    close: datetime   # UTC; early closes are already reflected by Alpaca


def bar_date(bar: dict) -> date:
    """Alpaca daily bars are stamped at midnight New York time of the session date."""
    return to_new_york(parse_utc_iso(bar["t"])).date()


def parse_sessions(calendar: list[dict]) -> list[Session]:
    return [Session(date.fromisoformat(d["date"]), parse_utc_iso(d["core_start"]), parse_utc_iso(d["core_end"]))
            for d in calendar]


def sessions_between(client, start: date, end: date) -> list[Session]:
    return parse_sessions(client.get_calendar(start, end))


def last_complete_session(sessions: list[Session], now: datetime, delay: timedelta = SIP_DELAY) -> Session:
    """The newest session whose close is at least `delay` in the past at `now`."""
    done = [s for s in sessions if s.close + delay <= now]
    if not done:
        raise ValueError("no completed session in the given calendar range")
    return max(done, key=lambda s: s.date)


def recent_complete_session(client, now: datetime) -> Session:
    today = to_new_york(now).date()
    return last_complete_session(sessions_between(client, today - timedelta(days=14), today), now)
