"""Next-session execution: price checks, simulated fills for A-D, real paper orders for D,
and reconciliation with Alpaca.

If Alpaca's positions disagree with what our order records say we should hold, this module
creates the STOP file (blocking all further orders) and reports the difference.
"""
from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from . import orders as order_log
from . import portfolios as pf
from . import risk
from .alpaca import AlpacaError, OrdersBlocked, make_client_order_id
from .config import stop_file_present
from .market import Session
from .timeutil import parse_utc_iso, utc_now

log = logging.getLogger(__name__)

TERMINAL = {"filled", "canceled", "expired", "rejected", "done_for_day", "replaced"}
QTY_TOLERANCE = 1e-6


@dataclass
class Report:
    sim_filled: list[str] = field(default_factory=list)
    sim_skipped: list[str] = field(default_factory=list)
    real_sent: list[str] = field(default_factory=list)
    real_skipped: list[str] = field(default_factory=list)
    closed: list[dict] = field(default_factory=list)     # positions closed in D (for alerts)
    problems: list[str] = field(default_factory=list)


# --- prices -------------------------------------------------------------------------------------------

def live_prices(client, symbols: list[str]) -> dict[str, tuple[float, datetime]]:
    """Latest trade per symbol: IEX in real time, else the 15-minute delayed full-market feed."""
    out = {}
    for feed in ("iex", "delayed_sip"):
        missing = [s for s in symbols if s not in out]
        if not missing:
            break
        try:
            trades = client.get_latest_trades(missing, feed=feed)
        except AlpacaError as e:
            log.warning("latest trades (%s) failed: %s", feed, e)
            continue
        for sym, t in trades.items():
            if t.get("p") and t.get("t"):
                at = parse_utc_iso(t["t"][:19] + "Z")
                if sym not in out or at > out[sym][1]:
                    out[sym] = (float(t["p"]), at)
    return out


def checked_prices(conn, client, symbols: list[str], as_of: str, now: datetime, max_age: int):
    raw = live_prices(client, symbols)
    good, bad = {}, {}
    for sym in symbols:
        price, at = raw.get(sym, (None, None))
        problem = risk.check_price(price, at, now, pf.last_close(conn, sym, as_of), max_age)
        if problem:
            bad[sym] = problem
        else:
            good[sym] = price
    return good, bad


# --- real account (portfolio D on Alpaca) -----------------------------------------------------------

def expected_holdings(conn) -> dict[str, float]:
    """What Alpaca should hold according to our order records (all portfolios, incl. manual tests)."""
    held: dict[str, float] = {}
    for r in conn.execute("SELECT symbol, side, filled_qty FROM orders WHERE filled_qty > 0"):
        held[r["symbol"]] = held.get(r["symbol"], 0.0) + (r["filled_qty"] if r["side"] == "buy" else -r["filled_qty"])
    return {s: q for s, q in held.items() if abs(q) > QTY_TOLERANCE}


def virtual_cash(conn, start_balance: float) -> float:
    """The $100 virtual ledger for the real account: starting balance minus filled buys plus filled sells
    (portfolio D only), minus buys still pending."""
    spent = conn.execute("""SELECT COALESCE(SUM(CASE side WHEN 'buy' THEN filled_qty * filled_avg_price
                                                       ELSE -filled_qty * filled_avg_price END), 0)
                            FROM orders WHERE portfolio = 'D' AND filled_qty > 0""").fetchone()[0]
    pending = conn.execute("SELECT COALESCE(SUM(notional), 0) FROM orders WHERE portfolio = 'D' AND side = 'buy' "
                           "AND status NOT IN ('filled', 'canceled', 'expired', 'rejected', 'error')").fetchone()[0]
    return start_balance - spent - pending


def reconcile(conn, client) -> list[str]:
    """Differences between Alpaca's positions and our records. Empty list = all good."""
    actual = {p["symbol"]: float(p["qty"]) for p in client.list_positions()}
    expected = expected_holdings(conn)
    diffs = []
    for sym in sorted(set(actual) | set(expected)):
        a, e = actual.get(sym, 0.0), expected.get(sym, 0.0)
        if abs(a - e) > QTY_TOLERANCE + 1e-4 * max(abs(a), abs(e)):
            diffs.append(f"{sym}: Alpaca holds {a:g}, records say {e:g}")
    return diffs


def stop_trading(root: Path, reason: str) -> None:
    path = root / "STOP"
    with path.open("a", encoding="utf-8") as f:
        f.write(f"{utc_now().isoformat()} {reason}\n")
    log.error("STOP file created: %s", reason)


def wait_for_fills(conn, client, cids: list[str], timeout_s: float = 90, sleep=time.sleep) -> None:
    deadline = time.monotonic() + timeout_s
    pending = list(cids)
    while pending and time.monotonic() < deadline:
        for cid in list(pending):
            order = client.get_order_by_client_id(cid)
            if order:
                order_log.record_alpaca_order(conn, order)
                if order.get("status") in TERMINAL:
                    pending.remove(cid)
        if pending:
            sleep(3)
    for cid in pending:
        log.warning("order %s not final after %.0fs; reconcile again later", cid, timeout_s)


def send_real(conn, client, trades: list[sqlite3.Row], prices: dict[str, float], cfg: dict, report: Report,
              sleep=time.sleep) -> None:
    """Send D's planned trades to the Alpaca paper account: sells first, then buys."""
    rcfg = cfg["risk"]
    acct = client.get_account()
    if acct.get("trading_blocked") or acct.get("account_blocked") or acct.get("trade_suspended_by_user"):
        report.problems.append("Alpaca account blocks trading; no real orders sent")
        return
    real_positions = {p["symbol"]: float(p["qty"]) for p in client.list_positions()}

    sells = [t for t in trades if t["side"] == "sell"]
    buys = [t for t in trades if t["side"] == "buy"]
    sent = []
    for t in sells:
        qty = real_positions.get(t["symbol"], 0.0)
        if qty <= 0:
            report.real_skipped.append(f"sell {t['symbol']}: not held on Alpaca")
            continue
        sent.append(_submit(conn, client, t, report, qty=qty))
    wait_for_fills(conn, client, [c for c in sent if c], sleep=sleep)

    acct = client.get_account()
    available = min(float(acct["cash"]), virtual_cash(conn, cfg["general"]["start_balance"]))
    sent = []
    for t in buys:
        if t["symbol"] not in prices:
            continue
        notional = risk.floor_cents(min(t["notional"], available))
        if notional < rcfg["min_order_usd"]:
            report.real_skipped.append(f"buy {t['symbol']}: only ${max(notional, 0):.2f} available")
            continue
        cid = _submit(conn, client, t, report, notional=notional)
        if cid:
            available -= notional
            sent.append(cid)
    wait_for_fills(conn, client, sent, sleep=sleep)


def _submit(conn, client, t: sqlite3.Row, report: Report, *, qty: float | None = None,
            notional: float | None = None) -> str | None:
    cid = make_client_order_id(t["trade_date"], "D", t["symbol"], t["side"])
    order_log.record_planned(conn, client_order_id=cid, trade_date=t["trade_date"], portfolio="D", symbol=t["symbol"],
                             side=t["side"], qty=qty, notional=notional, reason=t["reason"])
    try:
        order = client.submit_order(symbol=t["symbol"], side=t["side"], client_order_id=cid, qty=qty, notional=notional)
    except (AlpacaError, OrdersBlocked, ValueError) as e:
        order_log.record_error(conn, cid, str(e))
        report.problems.append(f"order {cid} failed: {e}")
        return None
    order_log.record_alpaca_order(conn, order)
    report.real_sent.append(f"{t['side']} {t['symbol']} " + (f"qty {qty:g}" if qty else f"${notional:.2f}"))
    return cid


# --- the whole execution step ---------------------------------------------------------------------------

def execute(conn, client, cfg: dict, root: Path, session: Session, as_of: str, sessions: list[Session],
            now: datetime, dry_run: bool = False, sleep=time.sleep) -> Report:
    report = Report()
    trade_date = session.date.isoformat()
    trades = pf.planned(conn, trade_date)
    if not trades:
        log.info("no planned trades for %s", trade_date)
    if stop_file_present(root):
        report.problems.append("STOP file present: no orders, simulated or real")
        if not dry_run:
            with conn:
                for t in trades:
                    pf.skip(conn, t["id"], "STOP file present")
        return report

    symbols = sorted({t["symbol"] for t in trades})
    prices, bad = checked_prices(conn, client, symbols, as_of, now, cfg["risk"]["max_price_age_minutes"])
    if dry_run:
        for t in trades:
            what = f"{t['portfolio']} {t['side']} {t['symbol']}" + (f" ${t['notional']:.2f}" if t["notional"] else "")
            (report.sim_skipped if t["symbol"] in bad else report.sim_filled).append(
                what + (f" -> skip: {bad[t['symbol']]}" if t["symbol"] in bad else f" @ {prices[t['symbol']]}"))
        return report

    d_trades = [t for t in trades if t["portfolio"] == "D" and t["symbol"] in prices]
    for t in trades:
        with conn:
            if t["symbol"] in bad:
                pf.skip(conn, t["id"], bad[t["symbol"]])
                report.sim_skipped.append(f"{t['portfolio']} {t['side']} {t['symbol']}: {bad[t['symbol']]}")
                continue
            if t["side"] == "sell" and t["portfolio"] == "D":
                entry = conn.execute("SELECT price, qty FROM ledger WHERE portfolio = 'D' AND symbol = ? AND kind = 'buy' "
                                     "ORDER BY id DESC LIMIT 1", (t["symbol"],)).fetchone()
            why = pf.fill(conn, t, prices[t["symbol"]], cfg, sessions)
            if why:
                pf.skip(conn, t["id"], why)
                report.sim_skipped.append(f"{t['portfolio']} {t['side']} {t['symbol']}: {why}")
            else:
                report.sim_filled.append(f"{t['portfolio']} {t['side']} {t['symbol']} @ {prices[t['symbol']]}")
                if t["side"] == "sell" and t["portfolio"] == "D" and entry:
                    report.closed.append({"symbol": t["symbol"], "entry": entry["price"], "exit": prices[t["symbol"]],
                                          "return": prices[t["symbol"]] / entry["price"] - 1, "reason": t["reason"]})

    if d_trades:
        send_real(conn, client, d_trades, prices, cfg, report, sleep=sleep)
    diffs = reconcile(conn, client)
    if diffs:
        report.problems.extend(diffs)
        stop_trading(root, "reconciliation failed: " + "; ".join(diffs))
    return report
