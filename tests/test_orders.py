import sqlite3

import pytest

from agent import db, orders


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


def plan(conn, cid="2026-12-23-manual-SPY-buy", **kw):
    args = dict(client_order_id=cid, trade_date="2026-12-23", portfolio="manual", symbol="SPY",
                side="buy", notional=1.0)
    args.update(kw)
    return orders.record_planned(conn, **args)


def test_planned_order_recorded_once(conn):
    assert plan(conn) is True
    assert plan(conn) is False  # a rerun does not create a second row
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
    assert orders.get(conn, "2026-12-23-manual-SPY-buy")["status"] == "planned"


def test_alpaca_status_and_fill_copied(conn):
    plan(conn)
    orders.record_alpaca_order(conn, {"id": "u1", "client_order_id": "2026-12-23-manual-SPY-buy",
                                      "status": "filled", "filled_qty": "0.0016", "filled_avg_price": "612.5",
                                      "filled_at": "2026-12-23T15:00:01Z"})
    row = orders.get(conn, "2026-12-23-manual-SPY-buy")
    assert (row["status"], row["filled_qty"], row["filled_avg_price"]) == ("filled", 0.0016, 612.5)


def test_error_recorded(conn):
    plan(conn)
    orders.record_error(conn, "2026-12-23-manual-SPY-buy", "rejected")
    assert orders.get(conn, "2026-12-23-manual-SPY-buy")["status"] == "error"


@pytest.mark.parametrize("kw", [{"side": "short"}, {"notional": 0}, {"notional": None}, {"qty": 1.0}])
def test_invalid_orders_rejected_by_schema(conn, kw):
    with pytest.raises(sqlite3.IntegrityError):
        plan(conn, **kw)
