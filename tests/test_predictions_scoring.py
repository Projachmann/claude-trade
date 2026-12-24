import math
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest

from agent import db, predictions as preds, scoring
from agent.market import Session
from agent.predictions import PredictionIn, ValidationError

UTC = timezone.utc


# --- a synthetic calendar: weekdays only, open 14:30Z, close 21:00Z ------------------------

def make_sessions(start=date(2026, 11, 2), n=300):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(Session(d, datetime(d.year, d.month, d.day, 14, 30, tzinfo=UTC),
                               datetime(d.year, d.month, d.day, 21, 0, tzinfo=UTC)))
        d += timedelta(days=1)
    return out


SESSIONS = make_sessions()
S = {s.date: s for s in SESSIONS}
D0 = date(2026, 12, 1)                                        # a Tuesday
AFTER_CLOSE_D0 = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)      # predictions are made after the close


def nth_session_after(day, n):
    i = [s.date for s in SESSIONS].index(day)
    return SESSIONS[i + n].date


def after_complete(day):
    """A moment when `day`'s session is complete and its data old enough."""
    return S[day].close + timedelta(minutes=20)


def p(symbol="AAA", horizon="1d", prob=0.6, group="screener", **kw):
    args = dict(symbol=symbol, horizon=horizon, prob_raw=prob, prob_adjusted=prob, reasoning="because",
                main_risk="it might not", candidate_group=group, sources=["https://example.com"])
    args.update(kw)
    return PredictionIn(**args)


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


def save(conn, items, created=AFTER_CLOSE_D0):
    return preds.save(conn, claude_run_id=None, created_at=created, data_as_of=created - timedelta(minutes=30),
                      model="m", prompt_version="p1", lessons_version="l0", items=items, sessions=SESSIONS)


class FakePrices:
    """Prices keyed by (symbol, date). `adjusted` defaults to `raw` when not given."""

    def __init__(self, raw=None, adjusted=None, actions=None, inactive=(), last_close=None):
        self.raw, self.adjusted = raw or {}, adjusted
        self.actions, self.inactive, self.last = actions or {}, set(inactive), last_close or {}

    def opens(self, symbols, day, adjustment):
        table = self.raw if adjustment == "raw" or self.adjusted is None else self.adjusted
        return {s: table[(s, day)] for s in symbols if (s, day) in table}

    def corporate_actions(self, symbol, start, end):
        return self.actions.get(symbol, {})

    def is_active(self, symbol):
        return symbol not in self.inactive

    def last_close_before(self, symbol, day):
        return self.last.get(symbol)


# --- validation ------------------------------------------------------------------------------

KNOWN = {"AAA", "BBB", "SPY"}
HORIZONS = ["1d", "1w", "1m", "1y", "5y", "10y"]


def test_valid_predictions_pass():
    items = [p(), p(horizon="1w"), p(symbol="BBB")]
    assert preds.validate(items, KNOWN, HORIZONS) == items


@pytest.mark.parametrize("bad, message", [
    (dict(symbol="ZZZ"), "unknown ticker"),
    (dict(symbol="SPY"), "benchmark"),
    (dict(horizon="1h"), "horizon"),
    (dict(prob_raw=1.2), "probability"),
    (dict(prob_raw=-0.1), "probability"),
    (dict(prob_adjusted=math.nan), "probability"),
    (dict(prob_raw=True), "probability"),
    (dict(prob_raw="0.6"), "probability"),
    (dict(reasoning="  "), "reasoning"),
    (dict(main_risk=""), "main risk"),
    (dict(group="other"), "group"),
    (dict(sources="https://x"), "sources"),
])
def test_invalid_predictions_rejected(bad, message):
    with pytest.raises(ValidationError, match=message):
        preds.validate([p(**bad)], KNOWN, HORIZONS)


def test_duplicates_rejected_and_all_problems_listed():
    with pytest.raises(ValidationError) as e:
        preds.validate([p(), p(), p(symbol="ZZZ")], KNOWN, HORIZONS)
    assert "duplicate" in str(e.value) and "unknown ticker" in str(e.value)


def test_horizon_not_in_config_rejected():
    with pytest.raises(ValidationError):
        preds.validate([p(horizon="10y")], KNOWN, ["1d", "1w"])


# --- dates -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("created, expected_ref", [
    (datetime(2026, 12, 1, 22, 0, tzinfo=UTC), date(2026, 12, 2)),    # after the close -> next day
    (datetime(2026, 12, 1, 15, 0, tzinfo=UTC), date(2026, 12, 2)),    # during the session -> next open
    (datetime(2026, 12, 1, 13, 0, tzinfo=UTC), date(2026, 12, 1)),    # before the open -> that day's open
    (datetime(2026, 12, 4, 22, 0, tzinfo=UTC), date(2026, 12, 7)),    # Friday evening -> Monday
])
def test_reference_session_is_first_open_after_creation(created, expected_ref):
    assert preds.reference_session(SESSIONS, created)[1].date == expected_ref


@pytest.mark.parametrize("horizon_days, expected", [(1, date(2026, 12, 3)), (5, date(2026, 12, 9)),
                                                    (21, date(2026, 12, 31))])
def test_end_session_counts_trading_days_from_reference(horizon_days, expected):
    assert preds.end_session(SESSIONS, AFTER_CLOSE_D0, horizon_days).date == expected


def test_due_date_beyond_calendar_is_estimated():
    due = date.fromisoformat(preds.due_date(SESSIONS, AFTER_CLOSE_D0, 2520))
    assert date(2036, 11, 1) < due < date(2037, 1, 31)


# --- saving ---------------------------------------------------------------------------------------

def test_save_stores_everything(conn):
    [pid] = save(conn, [p(horizon="1w", prob=0.7)])
    row = conn.execute("SELECT * FROM predictions WHERE id = ?", (pid,)).fetchone()
    assert (row["symbol"], row["horizon"], row["horizon_days"], row["prob_raw"]) == ("AAA", "1w", 5, 0.7)
    assert row["due_date"] == "2026-12-09"
    assert row["created_at"] == "2026-12-01T22:00:00Z" and row["data_as_of"] == "2026-12-01T21:30:00Z"
    assert row["sources"] == '["https://example.com"]'


def test_save_refuses_lookahead(conn):
    with pytest.raises(ValidationError, match="lookahead"):
        preds.save(conn, claude_run_id=None, created_at=AFTER_CLOSE_D0,
                   data_as_of=AFTER_CLOSE_D0 + timedelta(minutes=1), model="m", prompt_version="p",
                   lessons_version="l", items=[p()], sessions=SESSIONS)


def test_saved_predictions_cannot_be_changed(conn):
    [pid] = save(conn, [p()])
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE predictions SET prob_raw = 0.9 WHERE id = ?", (pid,))


# --- reference prices -------------------------------------------------------------------------------

REF = date(2026, 12, 2)


def test_reference_waits_for_the_reference_session(conn):
    save(conn, [p()])
    prices = FakePrices(raw={("AAA", REF): 10.0, ("SPY", REF): 700.0})
    assert scoring.record_references(conn, prices, SESSIONS, S[REF].close) == 0   # data not old enough
    assert scoring.record_references(conn, prices, SESSIONS, after_complete(REF)) == 1
    ref = preds.latest_ref(conn, 1)
    assert (ref["symbol_price"], ref["spy_price"], ref["ref_time"]) == (10.0, 700.0, "2026-12-02T14:30:00Z")
    assert scoring.record_references(conn, prices, SESSIONS, after_complete(REF)) == 0   # rerun: nothing new


def test_missing_reference_price_waits_then_voids(conn):
    save(conn, [p()])
    prices = FakePrices(raw={("SPY", REF): 700.0})
    assert scoring.record_references(conn, prices, SESSIONS, after_complete(REF)) == 0
    assert preds.latest_outcome(conn, 1) is None
    later = after_complete(nth_session_after(REF, 10))
    scoring.record_references(conn, prices, SESSIONS, later)
    assert preds.latest_outcome(conn, 1)["status"] == "void"


def test_missing_benchmark_price_stops(conn):
    save(conn, [p()])
    with pytest.raises(RuntimeError, match="SPY"):
        scoring.record_references(conn, FakePrices(raw={("AAA", REF): 10.0}), SESSIONS, after_complete(REF))


# --- outcomes -------------------------------------------------------------------------------------

END_1D = date(2026, 12, 3)


def with_ref(conn, items, raw):
    save(conn, items)
    scoring.record_references(conn, FakePrices(raw=raw), SESSIONS, after_complete(REF))


def test_normal_resolution_uses_adjusted_opens(conn):
    with_ref(conn, [p("AAA"), p("BBB")], {("AAA", REF): 10.0, ("BBB", REF): 20.0, ("SPY", REF): 700.0})
    adjusted = {("AAA", REF): 5.0, ("AAA", END_1D): 5.5,      # a 2:1 split: raw 10 -> adjusted 5
                ("BBB", REF): 20.0, ("BBB", END_1D): 20.1,
                ("SPY", REF): 700.0, ("SPY", END_1D): 707.0}
    prices = FakePrices(adjusted=adjusted)
    assert scoring.resolve_due(conn, prices, SESSIONS, S[END_1D].close) == 0     # not complete yet
    assert scoring.resolve_due(conn, prices, SESSIONS, after_complete(END_1D)) == 2
    a, b = preds.latest_outcome(conn, 1), preds.latest_outcome(conn, 2)
    assert a["symbol_return"] == pytest.approx(0.10) and a["spy_return"] == pytest.approx(0.01) and a["beat"] == 1
    assert b["symbol_return"] == pytest.approx(0.005) and b["beat"] == 0
    assert scoring.resolve_due(conn, prices, SESSIONS, after_complete(END_1D)) == 0   # rerun: no duplicates


def test_tie_does_not_beat(conn):
    with_ref(conn, [p("AAA")], {("AAA", REF): 10.0, ("SPY", REF): 700.0})
    prices = FakePrices(adjusted={("AAA", REF): 10.0, ("AAA", END_1D): 10.1,
                                  ("SPY", REF): 700.0, ("SPY", END_1D): 707.0})
    scoring.resolve_due(conn, prices, SESSIONS, after_complete(END_1D))
    assert preds.latest_outcome(conn, 1)["beat"] == 0


def special(conn, **prices_kw):
    with_ref(conn, [p("OLD")], {("OLD", REF): 10.0, ("SPY", REF): 700.0})
    adjusted = {("OLD", REF): 10.0, ("SPY", REF): 700.0, ("SPY", END_1D): 700.0}
    prices = FakePrices(adjusted=adjusted, **prices_kw)
    prices.raw = {**adjusted, **prices_kw.get("raw", {})}
    return prices


def test_ticker_change_follows_new_symbol(conn):
    prices = special(conn, raw={("NEW", END_1D): 12.0},
                     actions={"OLD": {"name_changes": [{"old_symbol": "OLD", "new_symbol": "NEW"}]}})
    scoring.resolve_due(conn, prices, SESSIONS, after_complete(END_1D))
    o = preds.latest_outcome(conn, 1)
    assert (o["status"], o["beat"]) == ("ticker_changed", 1) and o["symbol_return"] == pytest.approx(0.2)


def test_cash_merger_uses_deal_price(conn):
    prices = special(conn, actions={"OLD": {"cash_mergers": [{"acquiree_symbol": "OLD", "rate": 9.0}]}})
    scoring.resolve_due(conn, prices, SESSIONS, after_complete(END_1D))
    o = preds.latest_outcome(conn, 1)
    assert o["status"] == "merged" and o["symbol_return"] == pytest.approx(-0.1) and o["beat"] == 0


def test_stock_and_cash_merger_values_acquirer_shares(conn):
    deal = {"acquiree_symbol": "OLD", "acquiree_rate": 1, "acquirer_symbol": "BIG", "acquirer_rate": 0.5,
            "cash_rate": 2.0}
    prices = special(conn, raw={("BIG", END_1D): 20.0}, actions={"OLD": {"stock_and_cash_mergers": [deal]}})
    scoring.resolve_due(conn, prices, SESSIONS, after_complete(END_1D))
    o = preds.latest_outcome(conn, 1)
    assert o["status"] == "merged" and o["symbol_return"] == pytest.approx((0.5 * 20 + 2) / 10 - 1)


def test_worthless_removal_is_total_loss(conn):
    prices = special(conn, actions={"OLD": {"worthless_removals": [{"symbol": "OLD"}]}})
    scoring.resolve_due(conn, prices, SESSIONS, after_complete(END_1D))
    o = preds.latest_outcome(conn, 1)
    assert (o["status"], o["symbol_return"], o["beat"]) == ("delisted", -1.0, 0)


def test_delisted_uses_last_close(conn):
    prices = special(conn, inactive={"OLD"}, last_close={"OLD": (REF, 8.0)})
    scoring.resolve_due(conn, prices, SESSIONS, after_complete(END_1D))
    o = preds.latest_outcome(conn, 1)
    assert o["status"] == "delisted" and o["symbol_return"] == pytest.approx(-0.2)


def test_halted_waits_then_voids(conn):
    prices = special(conn)
    scoring.resolve_due(conn, prices, SESSIONS, after_complete(END_1D))
    assert preds.latest_outcome(conn, 1) is None                      # still active: wait
    scoring.resolve_due(conn, prices, SESSIONS, after_complete(nth_session_after(END_1D, 10)))
    assert preds.latest_outcome(conn, 1)["status"] == "void"


# --- scores ------------------------------------------------------------------------------------------

def add_scored(conn, symbol, prob, beat, created, resolved, horizon="1d", prob_adjusted=None):
    cur = conn.execute(
        """INSERT INTO predictions (created_at, data_as_of, symbol, horizon, horizon_days, prob_raw, prob_adjusted,
               reasoning, main_risk, candidate_group, model, prompt_version, lessons_version, due_date)
           VALUES (?, ?, ?, ?, 1, ?, ?, 'r', 'k', 'screener', 'm', 'p', 'l', 'd')""",
        (created, created, symbol, horizon, prob, prob if prob_adjusted is None else prob_adjusted))
    status = "resolved" if beat is not None else "void"
    conn.execute("INSERT INTO prediction_outcomes (prediction_id, resolved_at, status, beat) VALUES (?, ?, ?, ?)",
                 (cur.lastrowid, resolved, status, beat))


def test_brier_against_base_rate_known_at_the_time(conn):
    add_scored(conn, "A", 0.8, 1, "2026-12-01T22:00:00Z", "2026-12-03T22:00:00Z")
    add_scored(conn, "B", 0.3, 0, "2026-12-01T22:00:00Z", "2026-12-03T22:00:00Z", prob_adjusted=0.1)
    add_scored(conn, "C", 0.6, 1, "2026-12-05T22:00:00Z", "2026-12-08T22:00:00Z")
    add_scored(conn, "D", 0.5, None, "2026-12-05T22:00:00Z", "2026-12-08T22:00:00Z")   # void: excluded
    [row] = scoring.brier_table(conn, ["1d"])
    assert (row["n"], row["dates"]) == (3, 2)
    assert row["brier_raw"] == pytest.approx((0.04 + 0.09 + 0.16) / 3)
    assert row["brier_adjusted"] == pytest.approx((0.04 + 0.01 + 0.16) / 3)
    # A and B were made before anything resolved -> base 0.5; C sees A and B (1 of 2 beat) -> 0.5
    assert row["brier_base"] == pytest.approx(0.25)
    assert row["skill_raw"] == pytest.approx(1 - row["brier_raw"] / 0.25)


def test_base_rate_ignores_outcomes_not_yet_known():
    rows = [{"created_at": "2026-12-01T22:00:00Z", "resolved_at": "2026-12-10T22:00:00Z", "beat": 1},
            {"created_at": "2026-12-05T22:00:00Z", "resolved_at": "2026-12-06T22:00:00Z", "beat": 0},
            {"created_at": "2026-12-11T22:00:00Z", "resolved_at": "2026-12-12T22:00:00Z", "beat": 1}]
    assert scoring.base_rates(rows) == [0.5, 0.5, 0.5]   # 3rd sees both earlier outcomes: 1 of 2


def test_empty_horizon_reports_zero():
    c = db.connect(":memory:")
    assert scoring.brier_table(c, ["1y"]) == [{"horizon": "1y", "n": 0, "dates": 0}]


def test_calibration_buckets(conn):
    for i, beat in enumerate([1, 1, 0, 1]):
        add_scored(conn, f"S{i}", 0.75, beat, "2026-12-01T22:00:00Z", "2026-12-03T22:00:00Z")
    add_scored(conn, "L", 0.15, 0, "2026-12-01T22:00:00Z", "2026-12-03T22:00:00Z")
    add_scored(conn, "ONE", 1.0, 1, "2026-12-01T22:00:00Z", "2026-12-03T22:00:00Z")   # 1.0 goes in the top bucket
    table = scoring.calibration(conn)
    assert [(b["low"], b["n"]) for b in table] == [(0.1, 1), (0.7, 4), (0.9, 1)]
    assert table[1]["observed"] == 0.75 and table[1]["mean_prob"] == pytest.approx(0.75)


# --- ranking ------------------------------------------------------------------------------------------

def add_run(conn, day, probs, returns, spy=0.01, horizon="1d", horizon_days=1):
    for i, (p, r) in enumerate(zip(probs, returns)):
        cur = conn.execute(
            """INSERT INTO predictions (created_at, data_as_of, symbol, horizon, horizon_days, prob_raw, prob_adjusted,
                   reasoning, main_risk, candidate_group, model, prompt_version, lessons_version, due_date)
               VALUES (?, 't', ?, ?, ?, ?, 0.5, 'r', 'k', 'screener', 'm', 'p', 'l', 'd')""",
            (f"{day}T22:00:00Z", f"S{i:02}", horizon, horizon_days, p))
        conn.execute("INSERT INTO prediction_outcomes (prediction_id, resolved_at, status, symbol_return, spy_return, "
                     "beat) VALUES (?, 't', 'resolved', ?, ?, ?)", (cur.lastrowid, r, spy, int(r > spy)))


def test_rank_correlation():
    assert scoring.rank_correlation([1, 2, 3], [10, 20, 900]) == pytest.approx(1)
    assert scoring.rank_correlation([3, 1, 2], [-5, 9, 0]) == pytest.approx(-1)
    assert scoring.rank_correlation([1, 1, 2, 2], [1, 2, 3, 4]) == pytest.approx(4 / 20 ** 0.5)   # ties
    assert scoring.rank_correlation([0.5, 0.5, 0.5], [1, 2, 3]) == 0.0


def test_ranking_table_averages_runs(conn):
    probs = [0.40 + i / 100 for i in range(10)]
    up = [i / 100 for i in range(10)]
    add_run(conn, "2026-12-01", probs, up)                            # perfect order
    add_run(conn, "2026-12-02", probs, up[::-1])                      # reversed
    add_run(conn, "2026-12-03", probs, up)
    add_run(conn, "2026-12-04", probs[:9], up[:9])                    # too few tickers: ignored
    [row] = scoring.ranking_table(conn, ["1d"])
    assert (row["runs"], row["independent"]) == (3, 3)
    assert row["correlation"] == pytest.approx(1 / 3) and row["positive"] == pytest.approx(2 / 3)
    assert row["spread"] == pytest.approx(0.05 / 3)


def test_ranking_counts_overlapping_runs_once(conn):
    for d in range(1, 13):
        add_run(conn, f"2026-12-{d:02}", [0.4 + i / 100 for i in range(10)], [i / 100 for i in range(10)],
                horizon="1w", horizon_days=5)
    [row] = scoring.ranking_table(conn, ["1w"])
    assert (row["runs"], row["independent"]) == (12, 2)


def test_ranking_is_empty_without_results(conn):
    assert scoring.ranking_table(conn, ["1m"]) == [{"horizon": "1m", "runs": 0, "independent": 0}]


def test_samples_are_stored_and_append_only(conn):
    for i in (1, 2):
        conn.execute("INSERT INTO claude_runs (id, created_at, trading_date, purpose, model, prompt_version, "
                     "lessons_version, data_as_of, status) VALUES (?, 't', 'd', 'daily', 'm', 'p', 'l', 't', 'ok')", (i,))
    add_run(conn, "2026-12-01", [0.45], [0.02])
    pid = conn.execute("SELECT MAX(id) FROM predictions").fetchone()[0]
    preds.save_samples(conn, [pid], [{1: 0.4, 2: 0.5}])
    assert [r[0] for r in conn.execute("SELECT prob FROM prediction_samples ORDER BY claude_run_id")] == [0.4, 0.5]
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM prediction_samples")


# --- the real price wrapper: the free plan refuses requests that end less than 15 minutes ago ---------

class RecordingClient:
    def __init__(self):
        self.ends = []

    def get_bars(self, symbols, start, end, *, adjustment):
        self.ends.append(end)
        return {}


def test_price_requests_never_end_in_the_last_15_minutes():
    """2026-12-24: the evening job asked for prices up to the next day and Alpaca answered 403."""
    now = datetime(2026, 12, 24, 21, 20, tzinfo=timezone.utc)
    client = RecordingClient()
    prices = scoring.Prices(client, now)
    prices.opens({"SPY"}, date(2026, 12, 24), adjustment="raw")
    prices.last_close_before("SPY", date(2026, 12, 24))
    assert client.ends == [now - timedelta(minutes=16)] * 2


def test_price_requests_for_older_days_keep_their_end_date():
    client = RecordingClient()
    prices = scoring.Prices(client, datetime(2026, 12, 28, 21, 20, tzinfo=timezone.utc))
    prices.opens({"SPY"}, date(2026, 12, 24), adjustment="raw")
    prices.last_close_before("SPY", date(2026, 12, 24))
    assert client.ends == [date(2026, 12, 25), date(2026, 12, 24)]
