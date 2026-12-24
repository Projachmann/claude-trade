"""Phone alerts through ntfy (https://ntfy.sh): install the ntfy app and subscribe to the topic
in NTFY_TOPIC. Sent from here: closed positions of portfolio D with their profit or loss, and a short
summary after every evening run, even when nothing happened. Failed jobs: deploy/failure_alert.py.

An alert that cannot be sent is logged and never stops the agent.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import date

import requests

from . import portfolios

log = logging.getLogger(__name__)

NTFY_SERVER = "https://ntfy.sh"


def send(topic: str, title: str, message: str, tags: str = "", session=requests) -> bool:
    if not topic:
        log.info("no NTFY_TOPIC set; alert not sent: %s", title)
        return False
    try:
        resp = session.post(f"{NTFY_SERVER}/{topic}", data=message.encode("utf-8"),
                            headers={"Title": title, "Tags": tags}, timeout=15)
        resp.raise_for_status()
        return True
    except requests.RequestException as e:
        log.warning("alert not sent (%s): %s", type(e).__name__, title)
        return False


def closed_position(topic: str, symbol: str, ret: float, reason: str, session=requests) -> bool:
    """One alert per closed position: a win or a loss, before the 0.10% costs."""
    won = ret > 0
    title = f"{'WIN' if won else 'LOSS'} {symbol} {ret:+.2%}"
    return send(topic, title, f"Portfolio D closed {symbol}: {ret:+.2%}. Reason: {reason}",
                tags="chart_with_upwards_trend" if won else "chart_with_downwards_trend", session=session)


def daily_message(conn: sqlite3.Connection, today: date, ok: bool) -> tuple[str, str]:
    """Title and text of the evening summary. `today` is the New York date; `ok` is False after a problem."""
    as_of = conn.execute("SELECT MAX(date) FROM portfolio_values").fetchone()[0]
    values = dict(conn.execute("SELECT portfolio, equity FROM portfolio_values WHERE date = ?", (as_of,)).fetchall())
    lines = [] if ok else ["The evening run had a problem, see the other alert."]
    if as_of != today.isoformat():
        lines.append(f"No trading today. Values from {as_of}.")
    else:
        done = conn.execute("""SELECT side, symbol FROM planned_trades WHERE portfolio = 'D' AND trade_date = ?
                               AND status = 'filled' ORDER BY id""", (as_of,)).fetchall()
        lines.append("D today: " + (", ".join(f"{t['side']} {t['symbol']}" for t in done) or "no trades"))
        saved = conn.execute("""SELECT COUNT(*) FROM predictions p JOIN claude_runs r ON r.id = p.claude_run_id
                                WHERE r.trading_date = ?""", (as_of,)).fetchone()[0]
        lines.append(f"Predictions saved: {saved}")
    lines.append("D holds: " + (", ".join(portfolios.positions(conn, "D")) or "only cash"))
    plans = conn.execute("""SELECT side, symbol FROM planned_trades WHERE portfolio = 'D' AND trade_date > ?
                            AND status = 'planned' ORDER BY id""", (as_of,)).fetchall()
    lines.append("D next session: " + (", ".join(f"{t['side']} {t['symbol']}" for t in plans) or "nothing planned"))
    lines.append("  ".join(f"{p} ${v:.2f}" for p, v in sorted(values.items())))
    return f"Claude Trade: {'all OK' if ok else 'problem'}, D ${values['D']:.2f}", "\n".join(lines)


def daily_summary(conn: sqlite3.Connection, topic: str, today: date, ok: bool, session=requests) -> bool:
    title, message = daily_message(conn, today, ok)
    return send(topic, title, message, tags="white_check_mark" if ok else "warning", session=session)
