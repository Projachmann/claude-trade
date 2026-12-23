"""Risk rules, as plain functions. Everything here is enforced in code, never left to Claude.

- At most `max_positions` positions; at most `max_position_pct` of equity per position when buying.
- Never spend more than the available cash (costs included).
- Minimum order `min_order_usd`; at most `max_new_positions_per_day` new positions per day.
- Buy only if the probability is above `buy_threshold` AND the expected edge exceeds the round-trip cost.
- Reject prices that are missing, stale or implausible.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median

MIN_WINDOWS = 60                 # past windows needed to estimate a typical move
IMPLAUSIBLE_MOVE = 0.5           # a live price more than 50% away from the last close is not trusted


def typical_relative_move(closes: list[float], spy_closes: list[float], days: int) -> float | None:
    """Median absolute return relative to SPY over `days`-day windows (aligned, past prices only)."""
    n = min(len(closes), len(spy_closes))
    closes, spy_closes = closes[-n:], spy_closes[-n:]
    moves = [abs((closes[i] / closes[i - days] - 1) - (spy_closes[i] / spy_closes[i - days] - 1))
             for i in range(days, n)]
    return median(moves) if len(moves) >= MIN_WINDOWS else None


def expected_edge(prob: float, typical_move: float) -> float:
    """(2p - 1) x typical move: what a bet with this probability earns on average, roughly."""
    return (2 * prob - 1) * typical_move


def floor_cents(amount: float) -> float:
    """Round DOWN to whole cents, so an order never exceeds a limit by rounding."""
    return math.floor(amount * 100 + 1e-9) / 100


def round_trip_cost(cost_per_side: float) -> float:
    return 2 * cost_per_side


def qualifies(prob: float, edge: float | None, risk: dict) -> bool:
    return edge is not None and prob > risk["buy_threshold"] and edge > round_trip_cost(risk["cost_per_side"])


@dataclass
class Book:
    """The numbers sizing needs. `cash` is what is free right now (sell proceeds are not counted)."""
    equity: float
    cash: float
    positions: int
    new_today: int = 0


def size_buy(book: Book, risk: dict) -> tuple[float, str | None]:
    """Dollar amount to buy (before costs), or (0, reason) when a limit blocks it."""
    if book.positions >= risk["max_positions"]:
        return 0.0, f"already {book.positions} positions (max {risk['max_positions']})"
    if book.new_today >= risk["max_new_positions_per_day"]:
        return 0.0, f"already {book.new_today} new positions today (max {risk['max_new_positions_per_day']})"
    affordable = book.cash / (1 + risk["cost_per_side"])
    notional = floor_cents(min(risk["max_position_pct"] * book.equity, affordable))
    if notional < risk["min_order_usd"]:
        return 0.0, f"order of ${max(notional, 0):.2f} is below the ${risk['min_order_usd']:.2f} minimum"
    return notional, None


def take(book: Book, notional: float, risk: dict) -> None:
    """Book a planned buy so the next sizing sees less cash and one more position."""
    book.cash -= notional * (1 + risk["cost_per_side"])
    book.positions += 1
    book.new_today += 1


def check_price(price: float | None, at: datetime | None, now: datetime, last_close: float | None,
                max_age_minutes: int) -> str | None:
    """None if the price is usable, otherwise the reason it is not."""
    if price is None or at is None:
        return "no price"
    if not price > 0:
        return f"bad price {price!r}"
    if now - at > timedelta(minutes=max_age_minutes):
        return f"stale price from {at.isoformat()}"
    if last_close and abs(price / last_close - 1) > IMPLAUSIBLE_MOVE:
        return f"implausible price {price} vs last close {last_close}"
    return None
