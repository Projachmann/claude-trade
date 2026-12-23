from datetime import datetime, timedelta, timezone

import pytest

from agent import risk

RISK = {"max_positions": 5, "max_position_pct": 0.20, "min_order_usd": 1.0, "max_new_positions_per_day": 3,
        "buy_threshold": 0.58, "sell_below": 0.50, "cost_per_side": 0.001}


def zigzag(n, amplitude=0.02):
    return [100 * (1 + amplitude if i % 2 else 1 - amplitude) for i in range(n)]


def test_typical_relative_move():
    move = risk.typical_relative_move(zigzag(200), [100.0] * 200, 5)
    assert move == pytest.approx(0.04 / 0.98, rel=0.05)
    assert risk.typical_relative_move([100.0] * 200, [100.0] * 200, 5) == 0


def test_typical_move_needs_enough_history():
    assert risk.typical_relative_move(zigzag(40), [100.0] * 40, 5) is None


def test_typical_move_aligns_the_most_recent_prices():
    spy_longer = [50.0] * 100 + [100.0] * 200     # extra old SPY history must be ignored
    assert risk.typical_relative_move(zigzag(200), spy_longer, 5) == risk.typical_relative_move(zigzag(200), [100.0] * 200, 5)


@pytest.mark.parametrize("prob, move, ok", [
    (0.60, 0.04, True),       # edge 0.8% > 0.2% cost
    (0.58, 0.04, False),      # must be ABOVE the threshold
    (0.581, 0.04, True),
    (0.70, 0.004, False),     # edge 0.16% < 0.2% cost
    (0.90, None, False),      # no estimate, no trade
    (0.40, 0.10, False),
])
def test_qualifies(prob, move, ok):
    edge = risk.expected_edge(prob, move) if move is not None else None
    assert risk.qualifies(prob, edge, RISK) is ok


def test_size_is_capped_at_20_percent_of_equity():
    assert risk.size_buy(risk.Book(equity=100, cash=100, positions=0), RISK) == (20.0, None)


def test_size_never_exceeds_cash_including_costs():
    notional, _ = risk.size_buy(risk.Book(equity=100, cash=10, positions=4), RISK)
    assert notional * (1 + RISK["cost_per_side"]) <= 10
    assert notional == pytest.approx(9.98, abs=0.01)


@pytest.mark.parametrize("book, reason", [
    (risk.Book(equity=100, cash=100, positions=5), "positions"),
    (risk.Book(equity=100, cash=100, positions=1, new_today=3), "new positions today"),
    (risk.Book(equity=100, cash=0.99, positions=0), "minimum"),
    (risk.Book(equity=4, cash=4, positions=0), "minimum"),          # 20% of $4 = $0.80
])
def test_limits_block_buys(book, reason):
    notional, why = risk.size_buy(book, RISK)
    assert notional == 0 and reason in why


def test_take_books_cash_and_counts():
    book = risk.Book(equity=100, cash=100, positions=0)
    for _ in range(3):
        notional, _ = risk.size_buy(book, RISK)
        risk.take(book, notional, RISK)
    assert (book.positions, book.new_today) == (3, 3)
    assert book.cash == pytest.approx(100 - 3 * 20.0 * 1.001)
    assert risk.size_buy(book, RISK)[0] == 0                         # 4th new position today is refused


NOW = datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("price, age_min, last, problem", [
    (50.0, 1, 49.0, None),
    (None, 1, 49.0, "no price"),
    (0.0, 1, 49.0, "bad price"),
    (-3.0, 1, 49.0, "bad price"),
    (50.0, 45, 49.0, "stale"),
    (80.0, 1, 49.0, "implausible"),
    (20.0, 1, 49.0, "implausible"),
    (50.0, 1, None, None),
])
def test_price_checks(price, age_min, last, problem):
    got = risk.check_price(price, NOW - timedelta(minutes=age_min), NOW, last, 30)
    assert (got is None) if problem is None else (problem in got)
