"""Screener: all tickers -> about 20 candidates. Plain code, no Claude.

Steps:
1. Universe: active, tradable, fractionable US assets from Alpaca, minus leveraged and
   inverse funds (name rules below) and the manual exclusion list in config.toml.
2. Daily bars (split- and dividend-adjusted) up to the last completed session only.
3. Liquidity filter: last close >= min_price, median daily dollar volume over the last
   volume_lookback_days >= min_median_dollar_volume, a bar on the screening day itself,
   and at least 200 days of history.
4. Score = average of three percentile ranks (0 = worst, 1 = best) among eligible tickers:
   - momentum:     return from 126 to 21 trading days ago ("6-month momentum, skip last month")
   - trend:        last close relative to its 200-day average
   - volume_ratio: average volume of the last 5 days / last 63 days (unusual volume)
5. Going down that ranking, skip (and log):
   - near-duplicates: daily returns relative to SPY (last 63 days) correlate more than
     max_similarity with a better-ranked pick, so both would be the same bet twice
   - takeover targets: a jump of 10% or more in the last 126 days, after which the price has hardly
     moved. The price is pinned to the offer, so there is little left to win.
6. Picks: the top (candidates - control_count) that remain, plus control_count random eligible
   tickers (the control group, seed = the date), plus every current holding.
"""
from __future__ import annotations

import json
import logging
import random
import re
import sqlite3
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from statistics import StatisticsError, correlation, mean, median

from .market import Session, bar_date
from .timeutil import to_utc_iso, utc_now_iso

log = logging.getLogger(__name__)

MIN_HISTORY = 200          # trading days of bars needed for the 200-day average
MOMENTUM_FROM, MOMENTUM_TO = 126, 21
SIMILARITY_DAYS = 63
TAKEOVER_LOOKBACK, TAKEOVER_JUMP = 126, 0.10
TAKEOVER_MAX_RANGE = 0.02  # high-low spread of the closes since the jump (at most the last 10)

# --- leveraged / inverse funds -------------------------------------------------------

_FUND_WORDS = re.compile(r"etf|etn|fund|trust|proshares|direxion|tradr|leverage shares|graniteshares|t-rex|defiance",
                         re.I)
_MULTIPLIER = re.compile(r"(?<![\d.])(-?1x|1\.\d+x|[2-5](\.\d+)?x)\b", re.I)    # 2X, 3x, 1.25x, -1x; not 10x
_INVERSE_WORDS = re.compile(r"\b(inverse|bear|bearish)\b", re.I)
_PROSHARES_GEARED = re.compile(r"proshares.*\b(ultra\w*|short)\b(?!-term)", re.I)          # Ultra, UltraPro, UltraShort, Short
_SHORT = re.compile(r"\bshort\b", re.I)
# "Short" in these names means short-duration bonds or long/short equity, not an inverse fund.
_SHORT_IS_BONDS = re.compile(r"term|duration|maturity|income|bond|treasury|muni|fixed|credit|loan|"
                             r"government|cash|long[/-]short|long-short", re.I)
_YIELDMAX_SHORT = re.compile(r"yieldmax\b.*\bshort\b", re.I)    # YieldMax short-exposure funds


def is_leveraged_or_inverse(name: str) -> bool:
    if not name or not _FUND_WORDS.search(name):
        return False            # operating companies (10x Genomics, Build-A-Bear) never match
    if _MULTIPLIER.search(name) or _INVERSE_WORDS.search(name) or _PROSHARES_GEARED.search(name):
        return True
    if _YIELDMAX_SHORT.search(name):
        return True
    return bool(_SHORT.search(name) and not _SHORT_IS_BONDS.search(name))


def universe(assets: list[dict], exclude: set[str]) -> list[dict]:
    """Assets the screener may consider at all (before price and liquidity checks)."""
    return [a for a in assets
            if a.get("status") == "active" and a.get("tradable") and a.get("fractionable")
            and a.get("class", "us_equity") == "us_equity"
            and a["symbol"] not in exclude
            and not is_leveraged_or_inverse(a.get("name") or "")]


# --- features --------------------------------------------------------------------------

@dataclass
class Features:
    symbol: str
    last_close: float
    median_dollar_volume: float
    momentum: float
    trend: float
    volume_ratio: float


def compute_features(symbol: str, bars: list[dict], as_of: date, lookback: int) -> Features | None:
    """Features from bars up to and including `as_of`. None if history is too short or stale."""
    bars = [b for b in bars if bar_date(b) <= as_of]          # no lookahead, even if Alpaca sent more
    if len(bars) < MIN_HISTORY or bar_date(bars[-1]) != as_of:
        return None
    closes = [float(b["c"]) for b in bars]
    volumes = [float(b["v"]) for b in bars]
    if min(closes[-MIN_HISTORY:]) <= 0:
        return None
    avg_volume_63 = mean(volumes[-63:])
    return Features(
        symbol=symbol,
        last_close=closes[-1],
        median_dollar_volume=median(c * v for c, v in zip(closes[-lookback:], volumes[-lookback:])),
        momentum=closes[-1 - MOMENTUM_TO] / closes[-1 - MOMENTUM_FROM] - 1,
        trend=closes[-1] / mean(closes[-MIN_HISTORY:]) - 1,
        volume_ratio=mean(volumes[-5:]) / avg_volume_63 if avg_volume_63 > 0 else 0.0,
    )


def is_liquid(f: Features, min_price: float, min_dollar_volume: float) -> bool:
    return f.last_close >= min_price and f.median_dollar_volume >= min_dollar_volume


# --- ranking ----------------------------------------------------------------------------

def percentile_ranks(values: dict[str, float]) -> dict[str, float]:
    """0 for the smallest, 1 for the largest; ties share their average rank."""
    if len(values) == 1:
        return {k: 0.5 for k in values}
    ordered = sorted(values.items(), key=lambda kv: kv[1])
    ranks: dict[str, float] = {}
    i = 0
    while i < len(ordered):
        j = i
        while j + 1 < len(ordered) and ordered[j + 1][1] == ordered[i][1]:
            j += 1
        for k in range(i, j + 1):
            ranks[ordered[k][0]] = ((i + j) / 2) / (len(ordered) - 1)
        i = j + 1
    return ranks


def score(features: list[Features]) -> dict[str, float]:
    if not features:
        return {}
    parts = [percentile_ranks({f.symbol: getattr(f, name) for f in features})
             for name in ("momentum", "trend", "volume_ratio")]
    return {f.symbol: sum(p[f.symbol] for p in parts) / len(parts) for f in features}


def control_seed(as_of: date) -> int:
    return int(as_of.strftime("%Y%m%d"))


def looks_like_takeover(closes: list[float]) -> bool:
    """A big one-day jump, then a price that hardly moves: the usual trace of an agreed buyout."""
    closes = closes[-TAKEOVER_LOOKBACK - 1:]
    if len(closes) < 4:
        return False
    gains = [b / a - 1 for a, b in zip(closes, closes[1:])]
    jump = max(range(len(gains)), key=gains.__getitem__)
    since = closes[jump + 1:][-10:]                    # the jump day's close and what followed
    return (gains[jump] >= TAKEOVER_JUMP and len(since) >= 3
            and (max(since) - min(since)) / mean(since) <= TAKEOVER_MAX_RANGE)


def relative_returns(closes: dict[date, float], spy: dict[date, float]) -> dict[date, float]:
    days = sorted(spy)[-SIMILARITY_DAYS - 1:]
    return {b: closes[b] / closes[a] - spy[b] / spy[a] for a, b in zip(days, days[1:]) if a in closes and b in closes}


def similarity(a: dict[date, float], b: dict[date, float]) -> float:
    """Correlation of two return series over their common days; 0 if there is too little to compare."""
    days = sorted(a.keys() & b.keys())
    if len(days) < SIMILARITY_DAYS // 2:
        return 0.0
    try:
        return correlation([a[d] for d in days], [b[d] for d in days])
    except StatisticsError:      # one of them never moved
        return 0.0


@dataclass
class Picks:
    top: list[str]               # for Claude: the best names that are not held already
    controls: list[str]
    scores: dict[str, float]
    ranks: dict[str, int]        # 1 = best, holdings included, so it does not depend on what is held
    duplicates: dict[str, str]   # skipped name -> the better-ranked name it moves with
    takeovers: list[str]


def pick(eligible: list[Features], holdings: list[str], n_top: int, n_control: int, seed: int,
         closes: dict[str, dict[date, float]] | None = None, max_similarity: float = 1.0) -> Picks:
    """`closes` (symbol -> date -> close, SPY included) switches the duplicate and takeover checks on."""
    scores = score(eligible)
    held, closes = set(holdings), closes or {}
    ordered = sorted(scores, key=lambda s: (-scores[s], s))
    returns: dict[str, dict[date, float]] = {}
    top, ranks, duplicates, takeovers = [], {}, {}, []
    for sym in ordered:
        if len(top) == n_top:
            break
        if sym in closes and "SPY" in closes:
            if looks_like_takeover([c for _, c in sorted(closes[sym].items())]):
                takeovers.append(sym)
                continue
            mine = relative_returns(closes[sym], closes["SPY"])
            twin = next((s for s in ranks if s in returns and similarity(mine, returns[s]) > max_similarity), None)
            if twin:
                duplicates[sym] = twin
                continue
            returns[sym] = mine
        ranks[sym] = len(ranks) + 1
        if sym not in held:
            top.append(sym)
    rest = sorted(set(scores) - held - set(top) - set(duplicates) - set(takeovers))
    controls = random.Random(seed).sample(rest, min(n_control, len(rest)))
    return Picks(top, controls, scores, ranks, duplicates, takeovers)


# --- storage and the full run -------------------------------------------------------------

def existing_screen(conn: sqlite3.Connection, trade_date: date) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM screens WHERE trade_date = ?", (trade_date.isoformat(),)).fetchone()


def candidates(conn: sqlite3.Connection, screen_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM screen_candidates WHERE screen_id = ? "
        "ORDER BY CASE candidate_group WHEN 'screener' THEN 0 WHEN 'control' THEN 1 ELSE 2 END, rank, symbol",
        (screen_id,)).fetchall()


def top_ranked(conn: sqlite3.Connection, screen_id: int, n: int) -> list[str]:
    """The n best names of the whole screen (portfolio B's list), whoever holds them."""
    return [r[0] for r in conn.execute("SELECT symbol FROM screen_candidates WHERE screen_id = ? AND rank <= ? "
                                       "ORDER BY rank", (screen_id, n))]


def duplicates_of(conn: sqlite3.Connection, screen_id: int, symbols: list[str]) -> list[str]:
    """Names skipped only because they move with one of `symbols`. If B already holds such a name, it
    keeps it: swapping two near-identical tickers would only cost money."""
    params = json.loads(conn.execute("SELECT params FROM screens WHERE id = ?", (screen_id,)).fetchone()[0])
    return [s for s, twin in params.get("duplicates", {}).items() if twin in symbols]


def save_assets(conn: sqlite3.Connection, assets: list[dict]) -> None:
    now = utc_now_iso()
    conn.executemany(
        """INSERT INTO assets (symbol, name, exchange, asset_class, status, tradable, fractionable, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (symbol) DO UPDATE SET name = excluded.name, exchange = excluded.exchange,
               asset_class = excluded.asset_class, status = excluded.status, tradable = excluded.tradable,
               fractionable = excluded.fractionable, updated_at = excluded.updated_at""",
        [(a["symbol"], a.get("name"), a.get("exchange"), a.get("class"), a.get("status"),
          int(bool(a.get("tradable"))), int(bool(a.get("fractionable"))), now) for a in assets])


def save_bars(conn: sqlite3.Connection, symbol: str, bars: list[dict], as_of: date) -> None:
    """Cache adjusted bars (later fetches replace earlier ones: adjustments change over time)."""
    now = utc_now_iso()
    conn.executemany(
        """INSERT OR REPLACE INTO daily_bars (symbol, date, adjustment, open, high, low, close, volume, vwap,
               fetched_at) VALUES (?, ?, 'all', ?, ?, ?, ?, ?, ?, ?)""",
        [(symbol, bar_date(b).isoformat(), b.get("o"), b.get("h"), b.get("l"), b["c"], b.get("v"), b.get("vw"), now)
         for b in bars if bar_date(b) <= as_of])


def run_screen(client, conn: sqlite3.Connection, config: dict, session: Session,
               holdings: list[str]) -> int:
    """Screen as of `session` (a completed session). Safe to rerun: returns the existing screen id."""
    as_of = session.date
    found = existing_screen(conn, as_of)
    if found:
        log.info("screen for %s already exists (id %d); not redoing it", as_of, found["id"])
        return found["id"]

    cfg = config["screener"]
    assets = client.list_assets()
    save_assets(conn, assets)
    allowed = universe(assets, set(cfg.get("exclude_symbols", [])))
    log.info("universe: %d active assets, %d after tradable/fractionable/leveraged filters", len(assets), len(allowed))

    start = as_of - timedelta(days=cfg["history_calendar_days"])
    end = session.close  # nothing after the screened session's close
    features: dict[str, Features] = {}
    kept_bars: dict[str, list[dict]] = {}
    wanted_bars = set(holdings) | {"SPY"}
    for i, batch in enumerate(client.iter_bars([a["symbol"] for a in allowed] + list(wanted_bars), start, end)):
        for symbol, bars in batch.items():
            f = compute_features(symbol, bars, as_of, cfg["volume_lookback_days"])
            if f:
                features[symbol] = f
            # Keep bars only for symbols that could end up as candidates, to bound memory.
            if symbol in wanted_bars or (f and is_liquid(f, cfg["min_price"], cfg["min_median_dollar_volume"])):
                kept_bars[symbol] = bars
        if i % 10 == 9:
            log.info("bars: %d batches done, %d symbols with features", i + 1, len(features))

    allowed_symbols = {a["symbol"] for a in allowed}
    eligible = [f for s, f in features.items() if s in allowed_symbols
                and is_liquid(f, cfg["min_price"], cfg["min_median_dollar_volume"])]
    n_control = cfg["control_count"]
    seed = control_seed(as_of)
    closes = {s: {bar_date(b): float(b["c"]) for b in bars if bar_date(b) <= as_of} for s, bars in kept_bars.items()}
    picks = pick(eligible, holdings, cfg["candidates"] - n_control, n_control, seed, closes, cfg["max_similarity"])
    log.info("eligible after price/liquidity filters: %d", len(eligible))
    log.info("skipped as near-duplicates: %s",
             ", ".join(f"{s} (moves with {t})" for s, t in picks.duplicates.items()) or "none")
    log.info("skipped as takeover targets: %s", ", ".join(picks.takeovers) or "none")

    params = {k: cfg[k] for k in ("min_price", "min_median_dollar_volume", "volume_lookback_days",
                                  "candidates", "control_count", "history_calendar_days", "max_similarity")}
    params["duplicates"], params["takeovers"] = picks.duplicates, picks.takeovers
    params["rules"] = "score = mean percentile rank of momentum(126->21d), trend(close/sma200), volume(5d/63d)"
    with conn:
        cur = conn.execute(
            """INSERT INTO screens (trade_date, created_at, data_as_of, seed, universe_count, eligible_count, params)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (as_of.isoformat(), utc_now_iso(), to_utc_iso(session.close), seed, len(allowed), len(eligible),
             json.dumps(params)))
        screen_id = cur.lastrowid
        rows = [(s, "screener", picks.ranks[s]) for s in picks.top]
        rows += [(s, "control", None) for s in picks.controls]
        rows += [(s, "holding", picks.ranks.get(s)) for s in sorted(set(holdings))]
        for symbol, group, rank in rows:
            f = features.get(symbol)
            values = asdict(f) if f else {}
            conn.execute(
                """INSERT INTO screen_candidates (screen_id, symbol, candidate_group, rank, score, last_close,
                       median_dollar_volume, momentum, trend, volume_ratio) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (screen_id, symbol, group, rank, picks.scores.get(symbol), values.get("last_close"),
                 values.get("median_dollar_volume"), values.get("momentum"), values.get("trend"),
                 values.get("volume_ratio")))
            if symbol in kept_bars:
                save_bars(conn, symbol, kept_bars[symbol], as_of)
        if "SPY" in kept_bars:
            save_bars(conn, "SPY", kept_bars["SPY"], as_of)
    missing = [s for s in holdings if s not in features]
    if missing:
        log.warning("holdings without usable bars (still included): %s", ", ".join(missing))
    return screen_id
