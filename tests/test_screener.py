import json
import random
from datetime import date, datetime, timedelta, timezone

import pytest

from agent import db, screener
from agent.market import Session, last_complete_session
from agent.screener import Features, compute_features, is_leveraged_or_inverse, percentile_ranks, pick
from agent.timeutil import NEW_YORK, to_utc_iso


# --- helpers ----------------------------------------------------------------------------

def weekdays(end: date, n: int) -> list[date]:
    days, d = [], end
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    return days[::-1]


def make_bars(closes, end=date(2026, 12, 22), volume=1_000_000, volumes=None):
    """Daily bars stamped like Alpaca: midnight New York time, in UTC."""
    days = weekdays(end, len(closes))
    vols = volumes or [volume] * len(closes)
    return [{"t": to_utc_iso(datetime(d.year, d.month, d.day, tzinfo=NEW_YORK)), "o": c, "h": c, "l": c,
             "c": c, "v": v, "vw": c} for d, c, v in zip(days, closes, vols)]


AS_OF = date(2026, 12, 22)


# --- leveraged / inverse names (real Alpaca names) ----------------------------------------

@pytest.mark.parametrize("name", [
    "Leverage Shares 2X Long AAOI Daily ETF",
    "Tradr 2X Short AMZN Daily ETF",
    "Direxion Daily Semiconductor Bull 3X Shares",
    "GraniteShares ETF Trust GraniteShares 1.25x Long TSLA Daily ETF",
    "ProShares UltraPro QQQ",
    "ProShares UltraShort Dow 30",
    "ProShares Short S&P500",
    "ProShares Short VIX Short-Term Futures ETF",
    "AdvisorShares Trust AdvisorShares Dorsey Wright Short ETF",
    "YieldMax Short TSLA Option Income Strategy ETF",
    "YieldMax MSTR Short Option Income Strategy ETF",
    "Invesco DB US Dollar Index Bearish Fund",
    "Some Daily Inverse ETF",
])
def test_leveraged_and_inverse_funds_excluded(name):
    assert is_leveraged_or_inverse(name)


@pytest.mark.parametrize("name", [
    "10x Genomics, Inc. Class A Common Stock",
    "Build-A-Bear Workshop, Inc.",
    "RBC Bearings Incorporated",
    "Ultra Clean Holdings, Inc. Common Stock",
    "Vanguard Short-Term Bond ETF",
    "JPMorgan Ultra-Short Income ETF",
    "Dimensional Ultrashort Fixed Income ETF",
    "Convergence Long/Short Equity ETF",
    "Invesco S&P 500 Low Volatility ETF",
    "Invesco DB US Dollar Index Bullish Fund",
    "ProShares VIX Short-Term Futures ETF",
    "SPDR S&P 500 ETF Trust",
    "Apple Inc. Common Stock",
    "",
])
def test_normal_assets_kept(name):
    assert not is_leveraged_or_inverse(name)


def test_universe_filters():
    assets = [
        {"symbol": "OK", "name": "Fine Inc.", "status": "active", "tradable": True, "fractionable": True},
        {"symbol": "NOFR", "name": "x", "status": "active", "tradable": True, "fractionable": False},
        {"symbol": "NOTR", "name": "x", "status": "active", "tradable": False, "fractionable": True},
        {"symbol": "OLD", "name": "x", "status": "inactive", "tradable": True, "fractionable": True},
        {"symbol": "LEV", "name": "ProShares UltraPro QQQ", "status": "active", "tradable": True, "fractionable": True},
        {"symbol": "MAN", "name": "Manual", "status": "active", "tradable": True, "fractionable": True},
    ]
    assert [a["symbol"] for a in screener.universe(assets, exclude={"MAN"})] == ["OK"]


# --- features ------------------------------------------------------------------------------

def test_features_math():
    closes = [100.0] * 199 + [110.0]
    closes[-1 - 126] = 50.0    # 126 trading days ago
    closes[-1 - 21] = 75.0     # 21 trading days ago
    vols = [1_000_000] * 195 + [3_000_000] * 5
    f = compute_features("X", make_bars(closes, volumes=vols), AS_OF, lookback=20)
    assert f.momentum == pytest.approx(75 / 50 - 1)
    assert f.last_close == 110
    assert f.trend == pytest.approx(110 / (sum(closes[-200:]) / 200) - 1)
    assert f.volume_ratio == pytest.approx(3_000_000 / ((58 * 1_000_000 + 5 * 3_000_000) / 63))
    assert f.median_dollar_volume == pytest.approx(100 * 1_000_000)


def test_bars_after_as_of_are_ignored():
    """No lookahead: a bar dated after the screening day must not change anything."""
    bars = make_bars([100.0] * 250)
    future = make_bars([100.0] * 250 + [999.0], end=AS_OF + timedelta(days=1))
    assert compute_features("X", future, AS_OF, 20) == compute_features("X", bars, AS_OF, 20)


def test_short_history_rejected():
    assert compute_features("NEW", make_bars([10.0] * 150), AS_OF, 20) is None


def test_no_bar_on_screening_day_rejected():
    stale = make_bars([10.0] * 250, end=AS_OF - timedelta(days=7))
    assert compute_features("HALT", stale, AS_OF, 20) is None


@pytest.mark.parametrize("price,dollar_volume,ok", [(5.0, 5e6, True), (4.99, 1e9, False), (50, 4.9e6, False)])
def test_liquidity_filter(price, dollar_volume, ok):
    f = Features("X", price, dollar_volume, 0, 0, 1)
    assert screener.is_liquid(f, 5.0, 5_000_000) is ok


# --- ranking ----------------------------------------------------------------------------------

def test_percentile_ranks_with_ties():
    assert percentile_ranks({"a": 1, "b": 2, "c": 2, "d": 3}) == {"a": 0.0, "b": 0.5, "c": 0.5, "d": 1.0}
    assert percentile_ranks({"only": 7}) == {"only": 0.5}


def feats(n):
    # symbol S0 is best on every rule, S{n-1} worst
    return [Features(f"S{i}", 10, 1e7, momentum=-i, trend=-i, volume_ratio=-i) for i in range(n)]


def test_pick_top_controls_and_holdings():
    p = pick(feats(50), holdings=["S0"], n_top=17, n_control=3, seed=20261222)
    top, controls, scores = p.top, p.controls, p.scores
    assert p.ranks["S0"] == 1 and p.ranks["S1"] == 2     # ranks count holdings too
    assert top == [f"S{i}" for i in range(1, 18)]        # S0 is a holding, so it is not counted
    assert len(controls) == 3
    assert not set(controls) & set(top) and "S0" not in controls
    assert scores["S0"] == 1.0


def test_controls_are_reproducible_and_change_by_date():
    a = pick(feats(100), [], 17, 3, seed=20261222).controls
    b = pick(feats(100), [], 17, 3, seed=20261222).controls
    c = pick(feats(100), [], 17, 3, seed=20261223).controls
    assert a == b and a != c


def test_pick_with_tiny_universe():
    p = pick(feats(5), [], 17, 3, seed=1)
    assert len(p.top) == 5 and p.controls == []


# --- sessions ---------------------------------------------------------------------------------

def session(d, close_hour_ny=16):
    open_ = datetime(d.year, d.month, d.day, 9, 30, tzinfo=NEW_YORK).astimezone(timezone.utc)
    close = datetime(d.year, d.month, d.day, close_hour_ny, 0, tzinfo=NEW_YORK).astimezone(timezone.utc)
    return Session(d, open_, close)


def test_last_complete_session_waits_for_data_delay():
    sessions = [session(date(2026, 12, 22)), session(date(2026, 12, 23))]
    close = sessions[1].close
    assert last_complete_session(sessions, close + timedelta(minutes=10)).date == date(2026, 12, 22)
    assert last_complete_session(sessions, close + timedelta(minutes=16)).date == date(2026, 12, 23)


def test_early_close_counts_from_its_real_close():
    early = session(date(2026, 12, 24), close_hour_ny=13)
    two_pm = datetime(2026, 12, 24, 14, 0, tzinfo=NEW_YORK)
    assert last_complete_session([early], two_pm).date == date(2026, 12, 24)


# --- full run -----------------------------------------------------------------------------------

class FakeClient:
    def __init__(self, assets, bars):
        self.assets, self.bars = assets, bars
        self.calls = 0
        self.requested_end = None

    def list_assets(self):
        self.calls += 1
        return self.assets

    def iter_bars(self, symbols, start, end):
        self.calls += 1
        self.requested_end = end
        yield {s: self.bars[s] for s in symbols if s in self.bars}


def config():
    return {"screener": {"min_price": 5.0, "min_median_dollar_volume": 5_000_000, "volume_lookback_days": 20,
                         "candidates": 5, "control_count": 2, "history_calendar_days": 400,
                         "max_similarity": 1.0,
                         "exclude_symbols": []}}


def fake_market():
    assets, bars = [], {}
    for i in range(30):
        sym = f"T{i:02d}"
        assets.append({"symbol": sym, "name": f"{sym} Inc.", "status": "active", "tradable": True,
                       "fractionable": True, "class": "us_equity"})
        bars[sym] = make_bars([20.0 + i * 0.01 * k for k in range(250)])   # higher i = stronger trend
    assets.append({"symbol": "PENNY", "name": "Penny", "status": "active", "tradable": True, "fractionable": True})
    bars["PENNY"] = make_bars([1.0] * 250, volume=1e9)
    bars["SPY"] = make_bars([700.0] * 250)
    return assets, bars


def test_run_screen_end_to_end_and_rerun(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    client = FakeClient(*fake_market())
    sess = session(AS_OF)
    sid = screener.run_screen(client, conn, config(), sess, holdings=["HELD"])
    rows = screener.candidates(conn, sid)
    groups = [r["candidate_group"] for r in rows]
    assert groups.count("screener") == 3 and groups.count("control") == 2 and groups.count("holding") == 1
    assert [r["symbol"] for r in rows if r["candidate_group"] == "screener"] == ["T29", "T28", "T27"]
    assert "PENNY" not in {r["symbol"] for r in rows}
    assert client.requested_end == sess.close              # never asks for data after the close
    stored = conn.execute("SELECT data_as_of, seed FROM screens WHERE id = ?", (sid,)).fetchone()
    assert stored["data_as_of"] == to_utc_iso(sess.close) and stored["seed"] == 20261222
    assert conn.execute("SELECT COUNT(DISTINCT symbol) FROM daily_bars").fetchone()[0] == 6  # 5 picks + SPY

    calls = client.calls
    assert screener.run_screen(client, conn, config(), sess, holdings=["HELD"]) == sid   # rerun: same screen
    assert client.calls == calls                                                         # and no API calls


def test_top_ranked_does_not_depend_on_what_other_portfolios_hold(tmp_path):
    results = []
    for i, holdings in enumerate([[], ["T29", "T27"], ["T03", "PENNY", "HELD"]]):   # top names, or poor/ineligible ones
        conn = db.connect(tmp_path / f"{i}.db")
        sid = screener.run_screen(FakeClient(*fake_market()), conn, config(), session(AS_OF), holdings=holdings)
        results.append(screener.top_ranked(conn, sid, 3))
        conn.close()
    assert results == [["T29", "T28", "T27"]] * 3


# --- near-duplicates and takeover targets ---------------------------------------------------------------

DAYS = weekdays(AS_OF, 130)


def path(seed, start=100.0, size=0.03, n=130):
    r = random.Random(seed)
    out = [start]
    while len(out) < n:
        out.append(out[-1] * (1 + r.uniform(-size, size)))
    return out


def by_day(closes):
    return dict(zip(DAYS[-len(closes):], closes))


def test_takeover_pattern():
    before = path(1, n=120)
    offer = before[-1] * 1.32
    assert screener.looks_like_takeover(before + [offer, offer * 1.001, offer * 0.998])            # like CARS
    assert not screener.looks_like_takeover(before + [offer, offer * 1.001])                        # too soon to tell
    assert not screener.looks_like_takeover(before + [offer, offer * 1.06, offer * 0.97])           # still moving
    assert not screener.looks_like_takeover([100 + i * 0.01 for i in range(130)])                   # calm, no jump


def test_near_duplicates_and_takeovers_are_skipped_and_logged():
    a, b = path(1), path(2)
    pinned = path(3, n=120) + [200.0] * 10
    closes = {"SPY": by_day([100.0] * 130), "S0": by_day(a), "S1": by_day([x * 0.5 for x in a]),
              "S2": by_day(pinned), "S3": by_day(b), "S4": by_day(path(4)), "S5": by_day(path(5))}
    p = pick(feats(6), [], n_top=2, n_control=5, seed=1, closes=closes, max_similarity=0.7)
    assert p.top == ["S0", "S3"] and p.ranks == {"S0": 1, "S3": 2}
    assert p.duplicates == {"S1": "S0"} and p.takeovers == ["S2"]
    assert set(p.controls) == {"S4", "S5"}                            # skipped names are not controls either


def test_ranks_do_not_depend_on_holdings_even_with_duplicates():
    a = path(1)
    closes = {"SPY": by_day([100.0] * 130), "S0": by_day(a), "S1": by_day(a), **{f"S{i}": by_day(path(i)) for i in (2, 3, 4)}}
    free = pick(feats(5), [], 2, 0, 1, closes, 0.7).ranks
    held = pick(feats(5), ["S0", "S1"], 2, 0, 1, closes, 0.7).ranks
    assert free == {"S0": 1, "S2": 2} and held == {"S0": 1, "S2": 2, "S3": 3}


def test_short_common_history_is_not_called_similar():
    a = path(1)
    assert screener.similarity(by_day(a[-20:]), by_day(a[-20:])) == 0.0


def test_screen_stores_what_it_skipped(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    cfg = config()
    cfg["screener"]["max_similarity"] = 0.7
    assets, bars = fake_market()
    bars["T29"] = make_bars([20 * x for x in path(1, start=1, n=125)] + path(1, start=200, n=125))
    bars["T28"] = make_bars([10 * x for x in path(1, start=1, n=125)] + path(1, start=100, n=125))
    sid = screener.run_screen(FakeClient(assets, bars), conn, cfg, session(AS_OF), holdings=[])
    params = json.loads(conn.execute("SELECT params FROM screens").fetchone()[0])
    [(skipped, twin)] = [(s, t) for s, t in params["duplicates"].items() if {s, t} == {"T28", "T29"}]
    assert twin in screener.top_ranked(conn, sid, 10) and skipped not in screener.top_ranked(conn, sid, 10)
    assert skipped in screener.duplicates_of(conn, sid, [twin]) and screener.duplicates_of(conn, sid, ["T01"]) == []
