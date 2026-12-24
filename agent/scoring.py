"""Resolving and scoring predictions.

Normal case: both opens (reference session and end session) come from the same fresh fetch of
split- and dividend-adjusted bars, so splits and dividends between them are handled and the
return is a total return. SPY is treated the same way.

Special cases (ticker has no price at the end): never dropped silently.
- ticker_changed: follow the new symbol (raw prices, dividends ignored: approximate)
- merged:         cash takeover -> cash per share; stock takeover -> value of the acquirer shares (+ cash)
- delisted:       worthless removal -> -100%; otherwise the last available close
- void:           no usable price after waiting VOID_AFTER_SESSIONS; the reason is stored

Scores: Brier score (mean of (probability - outcome)^2, lower is better) per horizon, against
always predicting the base rate known at the time of each prediction.

Ranking score: did the tickers Claude rated higher also return more? Unlike Brier it uses the size of
the returns, not only beat / did not beat. Computed within each run, then averaged over runs.
"""
from __future__ import annotations

import logging
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta
from statistics import mean

from . import predictions as preds
from .alpaca import AlpacaError
from .market import SIP_DELAY, Session, bar_date
from .screener import percentile_ranks
from .timeutil import to_new_york

log = logging.getLogger(__name__)

VOID_AFTER_SESSIONS = 10
RANKING_TOP = 5
RANKING_MIN_TICKERS = 10     # fewer resolved tickers in a run say nothing about a ranking
APPROX = "approximate: raw prices, dividends ignored"


class Prices:
    """Thin wrapper over the Alpaca client for the few price questions scoring asks."""

    def __init__(self, client, now: datetime):
        self.client = client
        self.latest = now - SIP_DELAY     # the free plan refuses any request that ends later than this

    def _end(self, day: date) -> date | datetime:
        """The end of a price request: `day`, or the newest moment the free plan allows if that is earlier."""
        return day if day < to_new_york(self.latest).date() else self.latest

    def opens(self, symbols: set[str], day: date, adjustment: str) -> dict[str, float]:
        bars = self.client.get_bars(sorted(symbols), day, self._end(day + timedelta(days=1)), adjustment=adjustment)
        out = {}
        for sym, rows in bars.items():
            for b in rows:
                if bar_date(b) == day:
                    out[sym] = float(b["o"])
        return out

    def last_close_before(self, symbol: str, day: date) -> tuple[date, float] | None:
        rows = self.client.get_bars([symbol], day - timedelta(days=60), self._end(day), adjustment="raw").get(symbol, [])
        return (bar_date(rows[-1]), float(rows[-1]["c"])) if rows else None

    def corporate_actions(self, symbol: str, start: date, end: date) -> dict[str, list]:
        return self.client.get_corporate_actions([symbol], start, end)

    def is_active(self, symbol: str) -> bool:
        try:
            return self.client.get_asset(symbol).get("status") == "active"
        except AlpacaError as e:
            if e.status == 404:
                return False
            raise


def _complete(session: Session, now: datetime) -> bool:
    return session.close + SIP_DELAY <= now


def _sessions_since(sessions: list[Session], day: date, now: datetime) -> int:
    return sum(1 for s in sessions if s.date > day and _complete(s, now))


# --- step A: reference prices --------------------------------------------------------------

def record_references(conn: sqlite3.Connection, prices: Prices, sessions: list[Session], now: datetime) -> int:
    """Store the reference (next-open) price for predictions whose reference session is complete."""
    groups: dict[Session, list[sqlite3.Row]] = defaultdict(list)
    for p in preds.needing_reference(conn):
        _, ref = preds.reference_session(sessions, preds.created(p))
        if _complete(ref, now):
            groups[ref].append(p)
    count = 0
    for ref, rows in groups.items():
        opens = prices.opens({r["symbol"] for r in rows} | {preds.BENCHMARK}, ref.date, adjustment="raw")
        if preds.BENCHMARK not in opens:
            raise RuntimeError(f"no {preds.BENCHMARK} open for {ref.date}: price data problem, stopping")
        with conn:
            for r in rows:
                if r["symbol"] in opens:
                    preds.add_ref(conn, r["id"], ref.open, opens[r["symbol"]], opens[preds.BENCHMARK])
                    count += 1
                elif _sessions_since(sessions, ref.date, now) >= VOID_AFTER_SESSIONS:
                    preds.add_outcome(conn, r["id"], "void", note=f"no reference price on {ref.date}")
                    log.warning("prediction %d void: no reference price for %s", r["id"], r["symbol"])
    return count


# --- step B: outcomes ----------------------------------------------------------------------------

def unresolved_with_ref(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT p.* FROM predictions p
           WHERE EXISTS (SELECT 1 FROM prediction_refs r WHERE r.prediction_id = p.id)
             AND NOT EXISTS (SELECT 1 FROM prediction_outcomes o WHERE o.prediction_id = p.id)
           ORDER BY p.id""").fetchall()


def resolve_due(conn: sqlite3.Connection, prices: Prices, sessions: list[Session], now: datetime) -> int:
    """Write an outcome for every prediction whose end session is complete."""
    groups: dict[tuple[Session, Session], list[sqlite3.Row]] = defaultdict(list)
    for p in unresolved_with_ref(conn):
        created = preds.created(p)
        _, ref = preds.reference_session(sessions, created)
        end = preds.end_session(sessions, created, p["horizon_days"])
        if end is not None and _complete(end, now):
            groups[(ref, end)].append(p)

    count = 0
    for (ref, end), rows in groups.items():
        symbols = {r["symbol"] for r in rows} | {preds.BENCHMARK}
        start_open = prices.opens(symbols, ref.date, adjustment="all")
        end_open = prices.opens(symbols, end.date, adjustment="all")
        if preds.BENCHMARK not in start_open or preds.BENCHMARK not in end_open:
            raise RuntimeError(f"no {preds.BENCHMARK} prices for {ref.date}/{end.date}: stopping")
        spy_ret = end_open[preds.BENCHMARK] / start_open[preds.BENCHMARK] - 1
        for r in rows:
            sym = r["symbol"]
            with conn:
                if sym in start_open and sym in end_open:
                    preds.add_outcome(conn, r["id"], "resolved",
                                      symbol_return=end_open[sym] / start_open[sym] - 1, spy_return=spy_ret)
                    count += 1
                elif _resolve_special(conn, prices, sessions, r, ref, end, spy_ret, now):
                    count += 1
    return count


def _resolve_special(conn, prices: Prices, sessions, row, ref: Session, end: Session, spy_ret: float,
                     now: datetime) -> bool:
    sym, pid = row["symbol"], row["id"]
    ref_row = preds.latest_ref(conn, pid)
    ref_price = ref_row["symbol_price"]
    actions = prices.corporate_actions(sym, ref.date, end.date)

    for a in actions.get("name_changes", []):
        if a.get("old_symbol") == sym and a.get("new_symbol"):
            new = a["new_symbol"]
            price = prices.opens({new}, end.date, adjustment="raw").get(new)
            if price:
                preds.add_outcome(conn, pid, "ticker_changed", symbol_return=price / ref_price - 1,
                                  spy_return=spy_ret, note=f"{sym} -> {new} on {a.get('process_date')}; {APPROX}")
                return True
    for a in actions.get("cash_mergers", []):
        if a.get("acquiree_symbol") == sym and a.get("rate"):
            preds.add_outcome(conn, pid, "merged", symbol_return=float(a["rate"]) / ref_price - 1,
                              spy_return=spy_ret, note=f"cash merger at {a['rate']} per share; {APPROX}")
            return True
    for kind in ("stock_mergers", "stock_and_cash_mergers"):
        for a in actions.get(kind, []):
            if a.get("acquiree_symbol") == sym and a.get("acquirer_symbol"):
                acq = a["acquirer_symbol"]
                acq_price = prices.opens({acq}, end.date, adjustment="raw").get(acq)
                if acq_price:
                    ratio = float(a.get("acquirer_rate") or 0) / float(a.get("acquiree_rate") or 1)
                    value = ratio * acq_price + float(a.get("cash_rate") or 0)
                    preds.add_outcome(conn, pid, "merged", symbol_return=value / ref_price - 1, spy_return=spy_ret,
                                      note=f"{kind[:-1]} into {acq}: {ratio:g} shares + {a.get('cash_rate') or 0} cash; "
                                           f"{APPROX}")
                    return True
    for a in actions.get("worthless_removals", []):
        if a.get("symbol") == sym:
            preds.add_outcome(conn, pid, "delisted", symbol_return=-1.0, spy_return=spy_ret,
                              note=f"removed as worthless on {a.get('process_date')}")
            return True
    if not prices.is_active(sym):
        last = prices.last_close_before(sym, end.date)
        if last:
            preds.add_outcome(conn, pid, "delisted", symbol_return=last[1] / ref_price - 1, spy_return=spy_ret,
                              note=f"no longer active; last close {last[1]} on {last[0]}; {APPROX}")
            return True
    if _sessions_since(sessions, end.date, now) >= VOID_AFTER_SESSIONS:
        preds.add_outcome(conn, pid, "void", note=f"no price for {sym} on {end.date} and no corporate action found")
        log.warning("prediction %d void: no price for %s", pid, sym)
        return True
    log.info("prediction %d (%s): no end price yet, waiting", pid, sym)
    return False


# --- scores ------------------------------------------------------------------------------------

def scored_rows(conn: sqlite3.Connection, horizon: str | None = None) -> list[sqlite3.Row]:
    """Predictions with their latest non-void outcome, oldest first."""
    sql = """SELECT p.id, p.created_at, p.horizon, p.symbol, p.candidate_group, p.prob_raw, p.prob_adjusted,
                    p.horizon_days, o.beat, o.resolved_at, o.symbol_return, o.spy_return
             FROM predictions p
             JOIN prediction_outcomes o ON o.id = (SELECT MAX(id) FROM prediction_outcomes WHERE prediction_id = p.id)
             WHERE o.status != 'void'"""
    args: tuple = ()
    if horizon:
        sql += " AND p.horizon = ?"
        args = (horizon,)
    return conn.execute(sql + " ORDER BY p.created_at, p.id", args).fetchall()


def base_rates(rows: list[sqlite3.Row]) -> list[float]:
    """For each row: the share of earlier-RESOLVED outcomes that beat SPY (0.5 if none yet)."""
    out = []
    for r in rows:
        past = [x["beat"] for x in rows if x["resolved_at"] < r["created_at"]]
        out.append(sum(past) / len(past) if past else 0.5)
    return out


def brier_table(conn: sqlite3.Connection, horizons: list[str], groups: tuple[str, ...] = preds.GROUPS) -> list[dict]:
    table = []
    for h in horizons:
        rows = [r for r in scored_rows(conn, h) if r["candidate_group"] in groups]
        if not rows:
            table.append({"horizon": h, "n": 0, "dates": 0})
            continue
        base = base_rates(rows)
        y = [r["beat"] for r in rows]

        def brier(ps):
            return sum((p - o) ** 2 for p, o in zip(ps, y)) / len(y)

        b_raw, b_adj, b_base = brier([r["prob_raw"] for r in rows]), brier([r["prob_adjusted"] for r in rows]), brier(base)
        table.append({
            "horizon": h, "n": len(rows), "dates": len({r["created_at"][:10] for r in rows}),
            "beat_rate": sum(y) / len(y),
            "brier_raw": b_raw, "brier_adjusted": b_adj, "brier_base": b_base,
            "skill_raw": 1 - b_raw / b_base if b_base else None,
            "skill_adjusted": 1 - b_adj / b_base if b_base else None,
        })
    return table


def rank_correlation(xs: list[float], ys: list[float]) -> float:
    """Spearman: +1 = same order, 0 = unrelated, -1 = reversed. 0 if either side is all ties."""
    def ranks(values):
        by_index = percentile_ranks(dict(enumerate(values)))
        return [by_index[i] for i in range(len(values))]

    rx, ry = ranks(xs), ranks(ys)
    mx, my = mean(rx), mean(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    var = sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry)
    return cov / var ** 0.5 if var else 0.0


def ranking_table(conn: sqlite3.Connection, horizons: list[str]) -> list[dict]:
    """Per horizon, averaged over runs: the rank correlation between Claude's raw probability and the
    return relative to SPY, and how much more the 5 highest-rated tickers returned than the rest.
    `independent` is roughly how many non-overlapping periods the runs cover."""
    table = []
    for h in horizons:
        runs: dict[str, list[sqlite3.Row]] = defaultdict(list)
        for r in scored_rows(conn, h):
            if r["symbol_return"] is not None and r["spy_return"] is not None:
                runs[r["created_at"]].append(r)      # one run saves all its predictions with one timestamp
        corrs, spreads, days = [], [], 1
        for rows in runs.values():
            if len(rows) < RANKING_MIN_TICKERS:
                continue
            days = rows[0]["horizon_days"]
            pairs = sorted(((r["prob_raw"], r["symbol_return"] - r["spy_return"], r["symbol"]) for r in rows),
                           key=lambda x: (-x[0], x[2]))
            excess = [e for _, e, _ in pairs]
            corrs.append(rank_correlation([p for p, _, _ in pairs], excess))
            spreads.append(mean(excess[:RANKING_TOP]) - mean(excess[RANKING_TOP:]))
        if not corrs:
            table.append({"horizon": h, "runs": 0, "independent": 0})
            continue
        table.append({"horizon": h, "runs": len(corrs), "independent": max(1, len(corrs) // days),
                      "correlation": mean(corrs), "spread": mean(spreads),
                      "positive": sum(c > 0 for c in corrs) / len(corrs)})
    return table


def calibration(conn: sqlite3.Connection, horizon: str | None = None, column: str = "prob_raw",
                bins: int = 10) -> list[dict]:
    if column not in ("prob_raw", "prob_adjusted"):
        raise ValueError(column)
    buckets: dict[int, list] = defaultdict(list)
    for r in scored_rows(conn, horizon):
        buckets[min(int(r[column] * bins), bins - 1)].append((r[column], r["beat"]))
    return [{"low": b / bins, "high": (b + 1) / bins, "n": len(v),
             "mean_prob": sum(p for p, _ in v) / len(v), "observed": sum(o for _, o in v) / len(v)}
            for b, v in sorted(buckets.items())]
