"""The comparison portfolios, simulated in SQLite with the same start, timing, fills and costs.

A  Index:             buy and hold SPY.
B  Rules only:        the screener's top 5 (no Claude). Sells when the horizon (1 month) ends or the
                      ticker leaves the top 10.
C  Claude:            Claude's raw probabilities.
D  Claude + lessons:  the same run, adjusted probabilities. D is also sent to Alpaca (see trader.py).
E  Claude's ranking:  the 5 tickers with Claude's highest raw 1-month probabilities, however low they
                      are. Same rules as B, except that a holding Claude did not rate today is kept.

Planning happens after the close; execution in the next session, ~30 minutes after the open,
at one live price per symbol shared by all portfolios.
"""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import date

from . import risk
from .config import ALLOWED_HORIZONS
from .market import Session
from .timeutil import utc_now_iso

log = logging.getLogger(__name__)

PORTFOLIOS = ("A", "B", "C", "D", "E")
INDEX = "SPY"
B_TOP = 5            # B and E both buy from a top 5
HOLD_TOP = 10        # and keep what they own while it is in the top 10 (less pointless trading)
B_HORIZON = "1m"     # and both use this horizon
PROB_COLUMN = {"C": "prob_raw", "D": "prob_adjusted"}
EPS = 1e-9


# --- state ------------------------------------------------------------------------------------

def is_started(conn: sqlite3.Connection, portfolio: str) -> bool:
    return conn.execute("SELECT 1 FROM ledger WHERE portfolio = ? AND kind = 'deposit'", (portfolio,)).fetchone() is not None


def start(conn: sqlite3.Connection, trade_date: str, balance: float, commit: bool = True) -> list[str]:
    """Give every portfolio its starting cash once. Returns the portfolios that were started now.
    With commit=False (dry runs) the caller rolls the deposits back."""
    started = []
    for p in PORTFOLIOS:
        if not is_started(conn, p):
            conn.execute("INSERT INTO ledger (created_at, trade_date, portfolio, kind, cash, note) "
                         "VALUES (?, ?, ?, 'deposit', ?, 'starting balance')", (utc_now_iso(), trade_date, p, balance))
            started.append(p)
    if commit:
        conn.commit()
    return started


def cash(conn: sqlite3.Connection, portfolio: str) -> float:
    return conn.execute("SELECT COALESCE(SUM(cash), 0) FROM ledger WHERE portfolio = ?", (portfolio,)).fetchone()[0]


def positions(conn: sqlite3.Connection, portfolio: str) -> dict[str, float]:
    rows = conn.execute("SELECT symbol, SUM(qty) FROM ledger WHERE portfolio = ? AND symbol IS NOT NULL "
                        "GROUP BY symbol", (portfolio,)).fetchall()
    return {s: q for s, q in rows if q > EPS}


def all_holdings(conn: sqlite3.Connection, portfolios=("C", "D")) -> set[str]:
    return {s for p in portfolios for s in positions(conn, p)}


def meta(conn: sqlite3.Connection, portfolio: str) -> dict[str, sqlite3.Row]:
    return {r["symbol"]: r for r in conn.execute("SELECT * FROM position_meta WHERE portfolio = ?", (portfolio,))}


def last_close(conn: sqlite3.Connection, symbol: str, on_or_before: str) -> float | None:
    row = conn.execute("SELECT close FROM daily_bars WHERE symbol = ? AND adjustment = 'all' AND date <= ? "
                       "ORDER BY date DESC LIMIT 1", (symbol, on_or_before)).fetchone()
    return row[0] if row else None


def closes(conn: sqlite3.Connection, symbol: str, on_or_before: str) -> list[float]:
    return [r[0] for r in conn.execute("SELECT close FROM daily_bars WHERE symbol = ? AND adjustment = 'all' "
                                       "AND date <= ? ORDER BY date", (symbol, on_or_before))]


def value(conn: sqlite3.Connection, portfolio: str, as_of: str) -> tuple[float, float, float]:
    """(cash, positions value, equity) at the last close on or before `as_of`."""
    c = cash(conn, portfolio)
    pv = 0.0
    for sym, qty in positions(conn, portfolio).items():
        price = last_close(conn, sym, as_of)
        if price is None:  # should not happen: holdings are always screened; fall back to cost
            row = conn.execute("SELECT price FROM ledger WHERE portfolio = ? AND symbol = ? AND kind = 'buy' "
                               "ORDER BY id DESC LIMIT 1", (portfolio, sym)).fetchone()
            price = row[0] if row else 0.0
            log.warning("%s %s: no close on %s, valued at entry price", portfolio, sym, as_of)
        pv += qty * price
    return c, pv, c + pv


def snapshot(conn: sqlite3.Connection, as_of: str) -> dict[str, float]:
    out = {}
    with conn:
        for p in PORTFOLIOS:
            if is_started(conn, p):
                c, pv, eq = value(conn, p, as_of)
                conn.execute("INSERT OR REPLACE INTO portfolio_values (portfolio, date, cash, positions_value, equity) "
                             "VALUES (?, ?, ?, ?, ?)", (p, as_of, c, pv, eq))
                out[p] = eq
    return out


def drawdown(conn: sqlite3.Connection, portfolio: str) -> tuple[float, float]:
    """(current drawdown, maximum drawdown) from daily equity values, as negative fractions."""
    peak, current, worst = 0.0, 0.0, 0.0
    for (eq,) in conn.execute("SELECT equity FROM portfolio_values WHERE portfolio = ? ORDER BY date", (portfolio,)):
        peak = max(peak, eq)
        current = eq / peak - 1 if peak else 0.0
        worst = min(worst, current)
    return current, worst


# --- planning ------------------------------------------------------------------------------------

@dataclass
class Plan:
    portfolio: str
    symbol: str
    side: str
    reason: str
    notional: float | None = None
    horizon: str | None = None
    prediction_id: int | None = None
    prob: float | None = None
    edge: float | None = None


@dataclass
class DayInputs:
    as_of: str                                   # the completed session that was analysed
    trade_session: Session                       # the session in which the plans execute
    sessions: list[Session]                      # calendar from as_of onwards (for exit dates)
    ranking: list[str]                           # screener ranks 1-10 (B buys the first 5)
    also_hold: list[str] = field(default_factory=list)   # near-duplicates of those: B may keep, not buy
    predictions: dict[tuple[str, str], sqlite3.Row] = field(default_factory=dict)  # (symbol, horizon) -> row
    skipped: list[tuple[str, str, str]] = field(default_factory=list)   # (portfolio, symbol, reason)


def exit_due(sessions: list[Session], entry: date, horizon: str) -> str:
    dates = [s.date for s in sessions]
    i = dates.index(entry) + ALLOWED_HORIZONS[horizon]
    return dates[i].isoformat() if i < len(dates) else dates[-1].isoformat()


def _book(conn, portfolio: str, as_of: str) -> risk.Book:
    c, _, eq = value(conn, portfolio, as_of)
    return risk.Book(equity=eq, cash=c, positions=len(positions(conn, portfolio)))


def edge_for(conn, symbol: str, horizon: str, prob: float, as_of: str) -> float | None:
    move = risk.typical_relative_move(closes(conn, symbol, as_of), closes(conn, INDEX, as_of), ALLOWED_HORIZONS[horizon])
    return risk.expected_edge(prob, move) if move is not None else None


def plan_index(conn, inputs: DayInputs, cfg: dict) -> list[Plan]:
    if positions(conn, "A").get(INDEX):
        return []
    notional = risk.floor_cents(cash(conn, "A") / (1 + cfg["risk"]["cost_per_side"]))
    return [Plan("A", INDEX, "buy", "buy and hold the index", notional=notional, horizon="10y")] \
        if notional >= cfg["risk"]["min_order_usd"] else []


def plan_ranked(conn, portfolio: str, ranking: list[str], keep: set[str], source: str, inputs: DayInputs, cfg: dict,
              preds: dict[str, sqlite3.Row] | None = None) -> list[Plan]:
    """Buy the first 5 of `ranking`; sell what is no longer in `keep` or reached its horizon.
    B and E share this code, so the only difference between them is who made the ranking."""
    held, m, plans = positions(conn, portfolio), meta(conn, portfolio), []
    preds = preds or {}
    trade_day = inputs.trade_session.date.isoformat()
    for sym in held:
        if sym not in keep:
            plans.append(Plan(portfolio, sym, "sell", f"left {source}'s top {HOLD_TOP}"))
        elif sym in m and m[sym]["exit_due"] <= trade_day:
            plans.append(Plan(portfolio, sym, "sell", f"horizon {m[sym]['horizon']} ended"))
    book = _book(conn, portfolio, inputs.as_of)
    book.positions -= len(plans)   # sold positions free a slot (their cash is not counted until sold)
    for rank, sym in enumerate(ranking[:B_TOP], start=1):
        if sym in held:
            continue
        notional, why = risk.size_buy(book, cfg["risk"])
        if not notional:
            inputs.skipped.append((portfolio, sym, why))
            continue
        pred = preds.get(sym)
        plans.append(Plan(portfolio, sym, "buy", f"{source} rank {rank}", notional=notional, horizon=B_HORIZON,
                          prediction_id=pred["id"] if pred is not None else None,
                          prob=pred["prob_raw"] if pred is not None else None))
        risk.take(book, notional, cfg["risk"])
    return plans


def plan_rules(conn, inputs: DayInputs, cfg: dict) -> list[Plan]:
    return plan_ranked(conn, "B", inputs.ranking, set(inputs.ranking) | set(inputs.also_hold), "screener", inputs, cfg)


def claude_ranking(inputs: DayInputs, held: dict[str, float]) -> list[str]:
    """Claude's 10 highest raw 1-month probabilities. Ties are common (two decimals), so they go to
    names already held (no pointless trading), then the higher 1-week probability, then the symbol."""
    month = {s: p["prob_raw"] for (s, h), p in inputs.predictions.items() if h == B_HORIZON}
    week = {s: p["prob_raw"] for (s, h), p in inputs.predictions.items() if h == "1w"}
    return sorted(month, key=lambda s: (-month[s], s not in held, -week.get(s, 0.0), s))[:HOLD_TOP]


def plan_ranking(conn, inputs: DayInputs, cfg: dict) -> list[Plan]:
    held = positions(conn, "E")
    ranking = claude_ranking(inputs, held)
    preds = {s: p for (s, h), p in inputs.predictions.items() if h == B_HORIZON}
    # Claude is not asked about every holding again (the random controls change daily). Without a new
    # opinion the 1-month one still stands, so an unrated holding stays until its horizon ends.
    keep = set(ranking) | (set(held) - set(preds))
    return plan_ranked(conn, "E", ranking, keep, "Claude", inputs, cfg, preds)


def plan_claude(conn, portfolio: str, inputs: DayInputs, cfg: dict) -> list[Plan]:
    col, rcfg = PROB_COLUMN[portfolio], cfg["risk"]
    held, m, plans = positions(conn, portfolio), meta(conn, portfolio), []
    trade_day = inputs.trade_session.date.isoformat()

    for sym in held:
        info = m.get(sym)
        horizon = info["horizon"] if info else "1w"
        pred = inputs.predictions.get((sym, horizon))
        if pred is not None and pred[col] < rcfg["sell_below"]:
            plans.append(Plan(portfolio, sym, "sell", f"{horizon} probability fell to {pred[col]:.2f}",
                              prediction_id=pred["id"], prob=pred[col]))
        elif info and info["exit_due"] <= trade_day:
            e = edge_for(conn, sym, horizon, pred[col], inputs.as_of) if pred is not None else None
            if pred is not None and risk.qualifies(pred[col], e, rcfg):
                new_due = exit_due(inputs.sessions, inputs.trade_session.date, horizon)
                log.info("%s %s: horizon ended but a fresh %s prediction (%.2f) still qualifies; held until %s",
                         portfolio, sym, horizon, pred[col], new_due)
                conn.execute("UPDATE position_meta SET exit_due = ?, prediction_id = ? WHERE portfolio = ? AND symbol = ?",
                             (new_due, pred["id"], portfolio, sym))
            else:
                plans.append(Plan(portfolio, sym, "sell", f"horizon {horizon} ended"))

    # Best qualifying horizon per symbol, then the biggest edges first.
    ideas = []
    for sym in sorted({s for s, _ in inputs.predictions} - set(held)):
        best = None
        for h in cfg["predictions"]["tradable_horizons"]:
            pred = inputs.predictions.get((sym, h))
            if pred is None:
                continue
            e = edge_for(conn, sym, h, pred[col], inputs.as_of)
            if risk.qualifies(pred[col], e, rcfg) and (best is None or e > best[1]):
                best = (h, e, pred)
        if best:
            ideas.append((sym, *best))
    ideas.sort(key=lambda x: (-x[2], x[0]))

    book = _book(conn, portfolio, inputs.as_of)
    book.positions -= sum(1 for p in plans if p.side == "sell")
    for sym, h, e, pred in ideas:
        notional, why = risk.size_buy(book, rcfg)
        if not notional:
            inputs.skipped.append((portfolio, sym, why))
            continue
        plans.append(Plan(portfolio, sym, "buy", f"{h} probability {pred[col]:.2f}, edge {e:.2%}", notional=notional,
                          horizon=h, prediction_id=pred["id"], prob=pred[col], edge=e))
        risk.take(book, notional, rcfg)
    return plans


def plan_day(conn, inputs: DayInputs, cfg: dict) -> list[Plan]:
    plans = plan_index(conn, inputs, cfg) + plan_rules(conn, inputs, cfg)
    for p in ("C", "D"):
        plans += plan_claude(conn, p, inputs, cfg)
    return plans + plan_ranking(conn, inputs, cfg)


def save_plans(conn, plans: list[Plan], trade_date: str) -> int:
    """Store plans for `trade_date`. A rerun adds nothing that already exists."""
    added = 0
    with conn:
        for p in plans:
            cur = conn.execute(
                """INSERT INTO planned_trades (created_at, trade_date, portfolio, symbol, side, notional, horizon,
                       prediction_id, prob, edge, reason)
                   SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                   WHERE NOT EXISTS (SELECT 1 FROM planned_trades WHERE trade_date = ? AND portfolio = ?
                                     AND symbol = ? AND side = ?)""",
                (utc_now_iso(), trade_date, p.portfolio, p.symbol, p.side, p.notional, p.horizon, p.prediction_id,
                 p.prob, p.edge, p.reason, trade_date, p.portfolio, p.symbol, p.side))
            added += cur.rowcount
    return added


# --- simulated execution -----------------------------------------------------------------------

def planned(conn, trade_date: str, portfolio: str | None = None) -> list[sqlite3.Row]:
    sql = "SELECT * FROM planned_trades WHERE trade_date = ? AND status = 'planned'"
    args: tuple = (trade_date,)
    if portfolio:
        sql += " AND portfolio = ?"
        args += (portfolio,)
    # sells first: they free cash and position slots
    return conn.execute(sql + " ORDER BY CASE side WHEN 'sell' THEN 0 ELSE 1 END, id", args).fetchall()


def skip(conn, trade_id: int, reason: str) -> None:
    conn.execute("UPDATE planned_trades SET status = 'skipped', skip_reason = ?, executed_at = ? WHERE id = ?",
                 (reason, utc_now_iso(), trade_id))


def fill(conn, trade: sqlite3.Row, price: float, cfg: dict, sessions: list[Session]) -> str | None:
    """Fill one planned trade in the simulation at `price`. Returns a skip reason, or None if filled."""
    rcfg, pf, sym = cfg["risk"], trade["portfolio"], trade["symbol"]
    held = positions(conn, pf)
    if trade["side"] == "sell":
        qty = held.get(sym, 0.0)
        if qty <= EPS:
            return "nothing to sell"
        proceeds = qty * price
        cost = proceeds * rcfg["cost_per_side"]
        conn.execute("""INSERT INTO ledger (created_at, trade_date, portfolio, kind, symbol, qty, price, cash, cost,
                            planned_trade_id) VALUES (?, ?, ?, 'sell', ?, ?, ?, ?, ?, ?)""",
                     (utc_now_iso(), trade["trade_date"], pf, sym, -qty, price, proceeds - cost, cost, trade["id"]))
        conn.execute("DELETE FROM position_meta WHERE portfolio = ? AND symbol = ?", (pf, sym))
        conn.execute("UPDATE planned_trades SET status = 'filled', fill_price = ?, fill_qty = ?, cost = ?, "
                     "executed_at = ? WHERE id = ?", (price, qty, cost, utc_now_iso(), trade["id"]))
        return None

    # buy: re-check every limit with the state as it is now
    if sym in held:
        return "already held"
    if pf != "A" and len(held) >= rcfg["max_positions"]:
        return f"already {len(held)} positions"
    notional = trade["notional"]
    cost = notional * rcfg["cost_per_side"]
    if notional + cost > cash(conn, pf) + EPS:
        return f"not enough cash for ${notional:.2f}"
    qty = notional / price
    conn.execute("""INSERT INTO ledger (created_at, trade_date, portfolio, kind, symbol, qty, price, cash, cost,
                        planned_trade_id) VALUES (?, ?, ?, 'buy', ?, ?, ?, ?, ?, ?)""",
                 (utc_now_iso(), trade["trade_date"], pf, sym, qty, price, -(notional + cost), cost, trade["id"]))
    entry = date.fromisoformat(trade["trade_date"])
    conn.execute("INSERT OR REPLACE INTO position_meta (portfolio, symbol, entry_date, horizon, exit_due, prediction_id) "
                 "VALUES (?, ?, ?, ?, ?, ?)",
                 (pf, sym, trade["trade_date"], trade["horizon"] or B_HORIZON,
                  exit_due(sessions, entry, trade["horizon"] or B_HORIZON), trade["prediction_id"]))
    conn.execute("UPDATE planned_trades SET status = 'filled', fill_price = ?, fill_qty = ?, cost = ?, executed_at = ? "
                 "WHERE id = ?", (price, qty, cost, utc_now_iso(), trade["id"]))
    return None


# --- corporate actions on simulated holdings ---------------------------------------------------------

def apply_corporate_actions(conn, actions: dict[str, list], as_of: str) -> list[str]:
    """Splits, cash dividends and cash mergers for simulated holdings. Each action is applied once
    per portfolio (UNIQUE portfolio/action_id). Returns notes on what was applied."""
    notes = []
    for pf in PORTFOLIOS:
        held = positions(conn, pf)
        entries = {s: r["entry_date"] for s, r in meta(conn, pf).items()}
        for kind, rows in actions.items():
            for a in rows:
                sym = a.get("symbol") or a.get("acquiree_symbol")
                when = a.get("ex_date") or a.get("effective_date") or a.get("process_date")
                if sym not in held or not when or when > as_of or when <= entries.get(sym, ""):
                    continue
                qty, aid = held[sym], f"{kind}:{a.get('id')}"
                if kind in ("forward_splits", "reverse_splits"):
                    factor = float(a["new_rate"]) / float(a["old_rate"])
                    row = ("split", sym, qty * (factor - 1), None, 0.0, f"{a['old_rate']}:{a['new_rate']} split")
                elif kind == "cash_dividends":
                    row = ("dividend", sym, 0.0, float(a["rate"]), qty * float(a["rate"]), f"dividend {a['rate']}/share")
                elif kind == "cash_mergers":
                    row = ("merger", sym, -qty, float(a["rate"]), qty * float(a["rate"]), f"cash merger at {a['rate']}")
                else:
                    log.warning("%s holds %s with an unhandled %s; check it by hand", pf, sym, kind)
                    continue
                if conn.execute("SELECT 1 FROM ledger WHERE portfolio = ? AND action_id = ?", (pf, aid)).fetchone():
                    continue   # already applied (plain INSERT, so a bad row fails loudly instead of vanishing)
                conn.execute(
                    """INSERT INTO ledger (created_at, trade_date, portfolio, kind, symbol, qty, price, cash,
                           action_id, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (utc_now_iso(), when, pf, row[0], row[1], row[2], row[3], row[4], aid, row[5]))
                notes.append(f"{pf} {sym}: {row[5]}")
                if row[0] == "merger":
                    conn.execute("DELETE FROM position_meta WHERE portfolio = ? AND symbol = ?", (pf, sym))
    conn.commit()
    return notes
