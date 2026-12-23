"""Recording orders in SQLite and keeping them in step with Alpaca."""
from __future__ import annotations

import sqlite3

from .timeutil import utc_now_iso


def _num(value):
    return float(value) if value not in (None, "") else None


def record_planned(conn: sqlite3.Connection, *, client_order_id: str, trade_date: str, portfolio: str,
                   symbol: str, side: str, notional: float | None = None, qty: float | None = None,
                   reason: str = "") -> bool:
    """Insert a planned order. Returns False if it already exists (rerun), True if new."""
    # Not "INSERT OR IGNORE": that would also silently skip rows breaking a CHECK rule.
    if get(conn, client_order_id) is not None:
        return False
    now = utc_now_iso()
    conn.execute(
        """INSERT INTO orders (client_order_id, created_at, trade_date, portfolio, symbol, side,
               notional, qty, reason, status, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'planned', ?)""",
        (client_order_id, now, trade_date, portfolio, symbol, side, notional, qty, reason, now))
    conn.commit()
    return True


def record_alpaca_order(conn: sqlite3.Connection, order: dict) -> None:
    """Copy Alpaca's view of an order (status, fills) into our row."""
    conn.execute(
        """UPDATE orders SET status = ?, alpaca_order_id = ?, filled_qty = ?, filled_avg_price = ?,
               filled_at = ?, updated_at = ?, error = NULL
           WHERE client_order_id = ?""",
        (order.get("status"), order.get("id"), _num(order.get("filled_qty")), _num(order.get("filled_avg_price")),
         order.get("filled_at"), utc_now_iso(), order.get("client_order_id")))
    conn.commit()


def record_error(conn: sqlite3.Connection, client_order_id: str, error: str) -> None:
    conn.execute("UPDATE orders SET status = 'error', error = ?, updated_at = ? WHERE client_order_id = ?",
                 (error[:500], utc_now_iso(), client_order_id))
    conn.commit()


def get(conn: sqlite3.Connection, client_order_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM orders WHERE client_order_id = ?", (client_order_id,)).fetchone()
