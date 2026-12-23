import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest

from agent import db, portfolios as pf
from agent.market import Session

UTC = timezone.utc
CFG = {
    "general": {"start_balance": 100.0},
    "predictions": {"tradable_horizons": ["1w", "1m"]},
    "risk": {"max_positions": 5, "max_position_pct": 0.20, "min_order_usd": 1.0, "max_new_positions_per_day": 3,
             "buy_threshold": 0.58, "sell_below": 0.50, "cost_per_side": 0.001, "max_price_age_minutes": 30},
}


def make_sessions(start=date(2026, 6, 1), n=400):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(Session(d, datetime(d.year, d.month, d.day, 14, 30, tzinfo=UTC),
                               datetime(d.year, d.month, d.day, 21, 0, tzinfo=UTC)))
        d += timedelta(days=1)
    return out


SESSIONS = make_sessions()
DATES = [s.date for s in SESSIONS]
AS_OF = date(2026, 12, 22)
TRADE = SESSIONS[DATES.index(AS_OF) + 1]


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    pf.start(c, TRADE.date.isoformat(), 100.0)
    yield c
    c.close()


def seed_bars(conn, symbol, closes, end=AS_OF):
    days = [d for d in DATES if d <= end][-len(closes):]
    conn.executemany("INSERT OR REPLACE INTO daily_bars (symbol, date, adjustment, close, fetched_at) "
                     "VALUES (?, ?, 'all', ?, 't')", [(symbol, d.isoformat(), c) for d, c in zip(days, closes)])
    conn.commit()


def zigzag(n=150, amp=0.02):
    return [100 * (1 + amp if i % 2 else 1 - amp) for i in range(n)]


def seed_market(conn, symbols):
    seed_bars(conn, "SPY", [100.0] * 150)
    for s in symbols:
        seed_bars(conn, s, zigzag())


def add_prediction(conn, symbol, horizon, raw, adjusted=None):
    cur = conn.execute(
        """INSERT INTO predictions (created_at, data_as_of, symbol, horizon, horizon_days, prob_raw, prob_adjusted,
               reasoning, main_risk, candidate_group, model, prompt_version, lessons_version, due_date)
           VALUES ('2026-12-22T22:00:00Z', '2026-12-22T21:30:00Z', ?, ?, 5, ?, ?, 'r', 'k', 'screener', 'm', 'p',
                   'l', 'd')""", (symbol, horizon, raw, raw if adjusted is None else adjusted))
    conn.commit()
    return conn.execute("SELECT * FROM predictions WHERE id = ?", (cur.lastrowid,)).fetchone()


def inputs(preds=(), ranking=(), also_hold=()):
    return pf.DayInputs(as_of=AS_OF.isoformat(), trade_session=TRADE, sessions=SESSIONS, ranking=list(ranking), also_hold=list(also_hold),
                        predictions={(p["symbol"], p["horizon"]): p for p in preds})


def buy(conn, portfolio, symbol, price=100.0, notional=19.99, horizon="1w", trade_date=None):
    """Plan and fill a buy directly, to set up a holding."""
    trade_date = trade_date or TRADE.date.isoformat()
    pf.save_plans(conn, [pf.Plan(portfolio, symbol, "buy", "setup", notional=notional, horizon=horizon)], trade_date)
    t = conn.execute("SELECT * FROM planned_trades WHERE portfolio = ? AND symbol = ? AND side = 'buy' "
                     "AND trade_date = ?", (portfolio, symbol, trade_date)).fetchone()
    assert pf.fill(conn, t, price, CFG, SESSIONS) is None
    conn.commit()


# --- ledger -----------------------------------------------------------------------------------------

def test_start_is_once(conn):
    assert pf.start(conn, "2026-12-30", 100.0) == []
    assert [pf.cash(conn, p) for p in pf.PORTFOLIOS] == [100.0] * 5


def test_ledger_is_append_only(conn):
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE ledger SET cash = 1000")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM ledger")


def test_buy_and_sell_cash_math_with_costs(conn):
    buy(conn, "C", "AAA", price=50.0, notional=20.0)
    assert pf.positions(conn, "C") == {"AAA": pytest.approx(0.4)}
    assert pf.cash(conn, "C") == pytest.approx(100 - 20 - 0.02)
    pf.save_plans(conn, [pf.Plan("C", "AAA", "sell", "test")], TRADE.date.isoformat())
    t = pf.planned(conn, TRADE.date.isoformat(), "C")[0]
    pf.fill(conn, t, 60.0, CFG, SESSIONS)
    assert pf.positions(conn, "C") == {}
    assert pf.cash(conn, "C") == pytest.approx(100 - 20.02 + 24 * 0.999)


def test_fill_rechecks_cash_and_positions(conn):
    for i in range(5):
        buy(conn, "C", f"S{i}", notional=19.0)
    pf.save_plans(conn, [pf.Plan("C", "S9", "buy", "x", notional=1.0, horizon="1w")], TRADE.date.isoformat())
    t = pf.planned(conn, TRADE.date.isoformat(), "C")[0]
    assert "positions" in pf.fill(conn, t, 10.0, CFG, SESSIONS)


def test_fill_refuses_more_than_cash(conn):
    pf.save_plans(conn, [pf.Plan("B", "AAA", "buy", "x", notional=100.0, horizon="1m")], TRADE.date.isoformat())
    t = pf.planned(conn, TRADE.date.isoformat(), "B")[0]
    assert "cash" in pf.fill(conn, t, 10.0, CFG, SESSIONS)       # $100 + costs > $100


def test_save_plans_is_idempotent(conn):
    plans = [pf.Plan("B", "AAA", "buy", "x", notional=10.0, horizon="1m")]
    assert pf.save_plans(conn, plans, "2026-12-23") == 1
    assert pf.save_plans(conn, plans, "2026-12-23") == 0


def test_exit_due_counts_sessions(conn):
    buy(conn, "C", "AAA", horizon="1w")
    m = pf.meta(conn, "C")["AAA"]
    assert m["exit_due"] == DATES[DATES.index(TRADE.date) + 5].isoformat()


def test_drawdown(conn):
    for d, eq in [("2026-12-01", 100), ("2026-12-02", 110), ("2026-12-03", 88), ("2026-12-04", 99)]:
        conn.execute("INSERT INTO portfolio_values VALUES ('C', ?, 0, 0, ?)", (d, eq))
    current, worst = pf.drawdown(conn, "C")
    assert current == pytest.approx(99 / 110 - 1) and worst == pytest.approx(88 / 110 - 1)


# --- A: index ----------------------------------------------------------------------------------------

def test_index_buys_spy_once(conn):
    [plan] = pf.plan_index(conn, inputs(), CFG)
    assert (plan.symbol, plan.notional) == ("SPY", 99.9)
    assert plan.notional * 1.001 <= 100
    buy(conn, "A", "SPY", notional=plan.notional, horizon="10y")
    assert pf.plan_index(conn, inputs(), CFG) == []


# --- B: rules only ------------------------------------------------------------------------------------

def test_rules_buy_top5_with_daily_limit(conn):
    plans = pf.plan_rules(conn, inputs(ranking=["T1", "T2", "T3", "T4", "T5"]), CFG)
    assert [p.symbol for p in plans] == ["T1", "T2", "T3"]           # at most 3 new per day
    assert all(p.notional == 20.0 for p in plans)


def test_rules_sell_when_leaving_top5_or_at_horizon_end(conn):
    buy(conn, "B", "OUT", horizon="1m")
    buy(conn, "B", "OLD", horizon="1w", trade_date=DATES[DATES.index(TRADE.date) - 5].isoformat())
    buy(conn, "B", "STAY", horizon="1m")
    sells = {p.symbol: p.reason for p in pf.plan_rules(conn, inputs(ranking=["OLD", "STAY"]), CFG) if p.side == "sell"}
    assert "top 10" in sells["OUT"] and "horizon" in sells["OLD"] and "STAY" not in sells


# --- E: Claude's ranking ---------------------------------------------------------------------------------

def month(conn, probs):
    return [add_prediction(conn, s, "1m", p) for s, p in probs.items()]


def test_ranking_buys_highest_rated_even_below_threshold(conn):
    probs = {"P1": 0.41, "P2": 0.49, "P3": 0.45, "P4": 0.47, "P5": 0.43, "P6": 0.30}
    plans = pf.plan_ranking(conn, inputs(month(conn, probs)), CFG)
    assert [(p.portfolio, p.symbol, p.side) for p in plans] == [("E", s, "buy") for s in ("P2", "P4", "P3")]
    assert all(p.notional == 20.0 and p.horizon == "1m" and p.prediction_id for p in plans)
    assert plans[0].prob == 0.49


def test_ranking_uses_raw_1m_probabilities_only(conn):
    preds = [add_prediction(conn, "AAA", "1m", raw=0.40, adjusted=0.90), add_prediction(conn, "AAA", "1w", 0.95),
             add_prediction(conn, "BBB", "1m", raw=0.45, adjusted=0.10), add_prediction(conn, "WEEK", "1w", 0.99)]
    assert pf.claude_ranking(inputs(preds), {}) == ["BBB", "AAA"]


def test_ranking_ties_prefer_held_then_1w(conn):
    preds = month(conn, {s: 0.47 for s in ("T1", "T2", "T3", "T4", "T5", "T6", "T7")})
    preds += [add_prediction(conn, "T6", "1w", 0.48)]
    assert pf.claude_ranking(inputs(preds), {"T7": 1.0}) == ["T7", "T6", "T1", "T2", "T3", "T4", "T5"]


def test_ranking_sells_what_left_the_top5_or_expired(conn):
    buy(conn, "E", "OUT", horizon="1m")
    buy(conn, "E", "UNRATED", horizon="1m")                           # no new opinion: stays
    buy(conn, "E", "OLD", horizon="1w", trade_date=DATES[DATES.index(TRADE.date) - 5].isoformat())
    buy(conn, "E", "STAY", horizon="1m")
    preds = month(conn, {"OUT": 0.30, "OLD": 0.50, "N1": 0.49, "N2": 0.48, "N3": 0.47, "N4": 0.46, "N5": 0.45, "N6": 0.44,
                         "N7": 0.43, "N8": 0.42, "STAY": 0.41})
    sells = {p.symbol: p.reason for p in pf.plan_ranking(conn, inputs(preds), CFG) if p.side == "sell"}
    assert set(sells) == {"OUT", "OLD"}
    assert "Claude's top 10" in sells["OUT"] and "horizon" in sells["OLD"]


def test_ranking_without_predictions_keeps_unexpired_positions(conn):
    buy(conn, "E", "OLD", horizon="1w", trade_date=DATES[DATES.index(TRADE.date) - 5].isoformat())
    buy(conn, "E", "NEW", horizon="1m")
    assert [(p.symbol, p.side) for p in pf.plan_ranking(conn, inputs(), CFG)] == [("OLD", "sell")]


def test_same_list_gives_b_and_e_the_same_trades(conn):
    seed_market(conn, ["X1", "X2", "X3", "X4"])
    for p in ("B", "E"):
        buy(conn, p, "X4", horizon="1m")
        buy(conn, p, "ZZZ", horizon="1w", trade_date=DATES[DATES.index(TRADE.date) - 5].isoformat())   # expired
    day = inputs(month(conn, {"X1": 0.49, "X2": 0.48, "X3": 0.47, "X4": 0.46}), ranking=["X1", "X2", "X3", "X4"])
    trades = [[(p.symbol, p.side, p.notional, p.horizon) for p in plan(conn, day, CFG)]
              for plan in (pf.plan_rules, pf.plan_ranking)]
    assert trades[0] == trades[1] and len(trades[0]) == 4             # 1 sell, 3 buys


def test_e_does_not_change_the_other_plans_or_claudes_tickers(conn):
    buy(conn, "E", "EEE", horizon="1m")
    assert pf.all_holdings(conn) == set()                             # E's holdings are not added to the prompt
    assert {p.portfolio for p in pf.plan_day(conn, inputs(month(conn, {"AAA": 0.45})), CFG)} == {"A", "E"}


def test_b_and_e_keep_ranks_6_to_10_but_do_not_buy_them(conn):
    ten = [f"R{i}" for i in range(1, 11)]
    for p in ("B", "E"):
        buy(conn, p, "R9", horizon="1m")
    day = inputs(month(conn, {s: 0.5 - i / 100 for i, s in enumerate(ten)} | {"R11": 0.1}), ranking=ten)
    for plan in (pf.plan_rules, pf.plan_ranking):
        assert [(p.symbol, p.side) for p in plan(conn, day, CFG)] == [("R1", "buy"), ("R2", "buy"), ("R3", "buy")]


def test_b_keeps_a_near_duplicate_but_never_buys_it(conn):
    day = inputs(ranking=["ONE"], also_hold=["TWIN"])
    assert [p.symbol for p in pf.plan_rules(conn, day, CFG)] == ["ONE"]
    buy(conn, "B", "TWIN", horizon="1m")
    assert [(p.symbol, p.side) for p in pf.plan_rules(conn, day, CFG)] == [("ONE", "buy")]


# --- C and D: Claude -------------------------------------------------------------------------------------

def test_claude_buys_only_qualifying_ideas(conn):
    seed_market(conn, ["GOOD", "WEAK", "FLAT"])
    seed_bars(conn, "FLAT", [100.0] * 150)                            # no typical move -> no edge
    preds = [add_prediction(conn, "GOOD", "1w", 0.65), add_prediction(conn, "WEAK", "1w", 0.55),
             add_prediction(conn, "FLAT", "1w", 0.90)]
    plans = pf.plan_claude(conn, "C", inputs(preds), CFG)
    assert [(p.symbol, p.side, p.horizon) for p in plans] == [("GOOD", "buy", "1w")]
    assert plans[0].edge == pytest.approx(0.30 * 0.04 / 0.98, rel=0.05)


def test_c_uses_raw_and_d_uses_adjusted(conn):
    seed_market(conn, ["AAA"])
    preds = [add_prediction(conn, "AAA", "1w", raw=0.65, adjusted=0.52)]
    assert [p.symbol for p in pf.plan_claude(conn, "C", inputs(preds), CFG)] == ["AAA"]
    assert pf.plan_claude(conn, "D", inputs(preds), CFG) == []


def test_claude_picks_the_best_horizon_and_biggest_edges_first(conn):
    seed_market(conn, ["A1", "A2", "A3", "A4"])
    preds = [add_prediction(conn, "A1", "1w", 0.60), add_prediction(conn, "A1", "1m", 0.70),
             add_prediction(conn, "A2", "1w", 0.80), add_prediction(conn, "A3", "1w", 0.62),
             add_prediction(conn, "A4", "1w", 0.61)]
    plans = pf.plan_claude(conn, "C", inputs(preds), CFG)
    assert [(p.symbol, p.horizon) for p in plans] == [("A2", "1w"), ("A1", "1m"), ("A3", "1w")]   # 3 per day


def test_claude_sells_when_probability_drops(conn):
    seed_market(conn, ["AAA"])
    buy(conn, "C", "AAA", horizon="1w")
    preds = [add_prediction(conn, "AAA", "1w", 0.45)]
    [plan] = pf.plan_claude(conn, "C", inputs(preds), CFG)
    assert plan.side == "sell" and "0.45" in plan.reason


def test_claude_holds_between_050_and_threshold(conn):
    seed_market(conn, ["AAA"])
    buy(conn, "C", "AAA", horizon="1w")
    assert pf.plan_claude(conn, "C", inputs([add_prediction(conn, "AAA", "1w", 0.53)]), CFG) == []


def test_claude_renews_or_sells_at_horizon_end(conn):
    seed_market(conn, ["KEEP", "DROP"])
    week_ago = DATES[DATES.index(TRADE.date) - 5].isoformat()
    buy(conn, "C", "KEEP", horizon="1w", trade_date=week_ago)
    buy(conn, "C", "DROP", horizon="1w", trade_date=week_ago)
    preds = [add_prediction(conn, "KEEP", "1w", 0.70), add_prediction(conn, "DROP", "1w", 0.55)]
    plans = pf.plan_claude(conn, "C", inputs(preds), CFG)
    assert [(p.symbol, p.side) for p in plans] == [("DROP", "sell")]
    assert pf.meta(conn, "C")["KEEP"]["exit_due"] > TRADE.date.isoformat()


def test_without_predictions_only_expired_positions_are_sold(conn):
    seed_market(conn, ["OLD", "NEW"])
    buy(conn, "C", "OLD", horizon="1w", trade_date=DATES[DATES.index(TRADE.date) - 5].isoformat())
    buy(conn, "C", "NEW", horizon="1w")
    assert [(p.symbol, p.side) for p in pf.plan_claude(conn, "C", inputs(), CFG)] == [("OLD", "sell")]


def test_claude_respects_max_positions(conn):
    seed_market(conn, ["H1", "H2", "H3", "H4", "H5", "NEW"])
    for s in ["H1", "H2", "H3", "H4", "H5"]:
        buy(conn, "C", s, notional=10.0)
    day = inputs([add_prediction(conn, "NEW", "1w", 0.70)] + [add_prediction(conn, s, "1w", 0.55)
                                                              for s in ["H1", "H2", "H3", "H4", "H5"]])
    assert pf.plan_claude(conn, "C", day, CFG) == []
    assert day.skipped == [("C", "NEW", "already 5 positions (max 5)")]


# --- corporate actions ------------------------------------------------------------------------------------

def test_split_dividend_and_cash_merger(conn):
    seed_market(conn, ["SPL", "DIV", "MRG"])
    for s in ["SPL", "DIV", "MRG"]:
        buy(conn, "C", s, price=10.0, notional=10.0, trade_date="2026-12-01")
    actions = {
        "forward_splits": [{"id": "s1", "symbol": "SPL", "new_rate": 2, "old_rate": 1, "ex_date": "2026-12-10"}],
        "cash_dividends": [{"id": "d1", "symbol": "DIV", "rate": 0.5, "ex_date": "2026-12-10"},
                           {"id": "d0", "symbol": "DIV", "rate": 9.9, "ex_date": "2026-11-01"}],   # before entry
        "cash_mergers": [{"id": "m1", "acquiree_symbol": "MRG", "rate": 12.0, "effective_date": "2026-12-15"}],
    }
    cash_before = pf.cash(conn, "C")
    notes = pf.apply_corporate_actions(conn, actions, "2026-12-22")
    assert len(notes) == 3
    held = pf.positions(conn, "C")
    assert held["SPL"] == pytest.approx(2.0) and "MRG" not in held
    assert pf.cash(conn, "C") == pytest.approx(cash_before + 0.5 + 12.0)
    assert pf.apply_corporate_actions(conn, actions, "2026-12-22") == []     # applied once only
