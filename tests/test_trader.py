from datetime import datetime, timedelta, timezone

import pytest

from agent import db, orders, portfolios as pf, trader
from tests.test_portfolios import AS_OF, CFG, SESSIONS, TRADE, seed_bars

UTC = timezone.utc
NOW = TRADE.open + timedelta(minutes=35)
TD = TRADE.date.isoformat()


class FakeAccount:
    """A tiny paper account: market orders fill at once at the given prices."""

    def __init__(self, prices, cash=100.0, positions=None, price_age_min=1):
        self.prices, self.cash = prices, cash
        self.held = dict(positions or {})
        self.orders = {}
        self.age = price_age_min
        self.now = NOW

    def get_latest_trades(self, symbols, feed="iex"):
        at = (self.now - timedelta(minutes=self.age)).strftime("%Y-%m-%dT%H:%M:%S.123456Z")
        return {s: {"p": self.prices[s], "t": at} for s in symbols if s in self.prices}

    def get_account(self):
        return {"cash": str(self.cash), "trading_blocked": False, "account_blocked": False}

    def list_positions(self):
        return [{"symbol": s, "qty": str(q)} for s, q in self.held.items() if q > 0]

    def get_order_by_client_id(self, cid):
        return self.orders.get(cid)

    def submit_order(self, *, symbol, side, client_order_id, notional=None, qty=None):
        if client_order_id in self.orders:
            return self.orders[client_order_id]
        price = self.prices[symbol]
        qty = qty if qty is not None else notional / price
        self.held[symbol] = self.held.get(symbol, 0) + (qty if side == "buy" else -qty)
        self.cash += -qty * price if side == "buy" else qty * price
        order = {"id": f"id-{client_order_id}", "client_order_id": client_order_id, "status": "filled",
                 "filled_qty": str(qty), "filled_avg_price": str(price), "filled_at": "t"}
        self.orders[client_order_id] = order
        return order


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    pf.start(c, TD, 100.0)
    for s, px in {"SPY": 700.0, "AAA": 50.0, "BBB": 20.0}.items():
        seed_bars(c, s, [px] * 10)
    yield c
    c.close()


def plan(conn, *plans):
    pf.save_plans(conn, list(plans), TD)


def run(conn, client, root, dry_run=False):
    return trader.execute(conn, client, CFG, root, TRADE, AS_OF.isoformat(), SESSIONS, NOW, dry_run=dry_run,
                          sleep=lambda s: None)


def test_full_day_fills_simulation_and_sends_d(conn, tmp_path):
    plan(conn, pf.Plan("A", "SPY", "buy", "index", notional=99.9, horizon="10y"),
         pf.Plan("C", "AAA", "buy", "idea", notional=20.0, horizon="1w"),
         pf.Plan("D", "AAA", "buy", "idea", notional=20.0, horizon="1w"))
    client = FakeAccount({"SPY": 701.0, "AAA": 50.5})
    report = run(conn, client, tmp_path)
    assert report.problems == []
    assert len(report.sim_filled) == 3
    assert pf.positions(conn, "C") == {"AAA": pytest.approx(20 / 50.5)}
    assert report.real_sent == ["buy AAA $20.00"]
    assert client.held["AAA"] == pytest.approx(20 / 50.5)
    assert orders.get(conn, f"{TD}-D-AAA-buy")["status"] == "filled"
    assert not (tmp_path / "STOP").exists()


def test_rerun_does_not_double_anything(conn, tmp_path):
    plan(conn, pf.Plan("D", "AAA", "buy", "idea", notional=20.0, horizon="1w"))
    client = FakeAccount({"AAA": 50.0})
    run(conn, client, tmp_path)
    run(conn, client, tmp_path)
    assert len(client.orders) == 1
    assert conn.execute("SELECT COUNT(*) FROM ledger WHERE kind = 'buy'").fetchone()[0] == 1


def test_stop_file_blocks_everything(conn, tmp_path):
    (tmp_path / "STOP").write_text("manual stop")
    plan(conn, pf.Plan("D", "AAA", "buy", "idea", notional=20.0, horizon="1w"))
    client = FakeAccount({"AAA": 50.0})
    report = run(conn, client, tmp_path)
    assert "STOP" in report.problems[0]
    assert client.orders == {} and pf.positions(conn, "D") == {}
    assert conn.execute("SELECT status FROM planned_trades").fetchone()[0] == "skipped"


def test_dry_run_changes_nothing(conn, tmp_path):
    plan(conn, pf.Plan("D", "AAA", "buy", "idea", notional=20.0, horizon="1w"))
    client = FakeAccount({"AAA": 50.0})
    report = run(conn, client, tmp_path, dry_run=True)
    assert report.sim_filled == ["D buy AAA $20.00 @ 50.0"]
    assert client.orders == {} and pf.positions(conn, "D") == {}
    assert conn.execute("SELECT status FROM planned_trades").fetchone()[0] == "planned"


@pytest.mark.parametrize("prices, age, why", [
    ({"AAA": 50.0}, 45, "stale"),
    ({"AAA": 99.0}, 1, "implausible"),
    ({}, 1, "no price"),
])
def test_bad_prices_skip_the_trade(conn, tmp_path, prices, age, why):
    plan(conn, pf.Plan("D", "AAA", "buy", "idea", notional=20.0, horizon="1w"))
    client = FakeAccount(prices, price_age_min=age)
    report = run(conn, client, tmp_path)
    assert client.orders == {}
    assert why in conn.execute("SELECT skip_reason FROM planned_trades").fetchone()[0]
    assert why in report.sim_skipped[0]


def test_sell_closes_real_and_simulated_position_and_reports_it(conn, tmp_path):
    plan(conn, pf.Plan("D", "AAA", "buy", "idea", notional=20.0, horizon="1w"))
    client = FakeAccount({"AAA": 50.0})
    run(conn, client, tmp_path)
    # next day: sell
    next_day = SESSIONS[[s.date for s in SESSIONS].index(TRADE.date) + 1]
    pf.save_plans(conn, [pf.Plan("D", "AAA", "sell", "probability fell to 0.45")], next_day.date.isoformat())
    client.prices["AAA"] = 55.0
    client.now = next_day.open + timedelta(minutes=35)
    report = trader.execute(conn, client, CFG, tmp_path, next_day, TD, SESSIONS, client.now, sleep=lambda s: None)
    assert report.problems == []
    assert client.held["AAA"] == pytest.approx(0)
    assert pf.positions(conn, "D") == {}
    assert report.closed[0]["return"] == pytest.approx(0.10)


def test_real_buys_capped_by_virtual_ledger(conn, tmp_path):
    # Alpaca shows more cash than the $100 virtual ledger allows
    for i, s in enumerate(["AAA", "BBB"]):
        plan(conn, pf.Plan("D", s, "buy", "idea", notional=60.0, horizon="1w"))
    conn.execute("INSERT INTO ledger (created_at, trade_date, portfolio, kind, cash, note) "
                 "VALUES ('t', ?, 'D', 'deposit', 100, 'test top-up so the simulation can afford both')", (TD,))
    conn.commit()
    client = FakeAccount({"AAA": 50.0, "BBB": 20.0}, cash=100_000.0)
    run(conn, client, tmp_path)
    spent = sum(float(o["filled_qty"]) * float(o["filled_avg_price"]) for o in client.orders.values())
    assert spent <= 100.0 + 1e-9
    assert trader.virtual_cash(conn, 100.0) >= -1e-9


def test_reconciliation_mismatch_creates_stop(conn, tmp_path):
    client = FakeAccount({"AAA": 50.0}, positions={"ZZZ": 3.0})      # Alpaca holds something we never bought
    report = run(conn, client, tmp_path)
    assert any("ZZZ" in p for p in report.problems)
    assert "reconciliation failed" in (tmp_path / "STOP").read_text()


def test_reconcile_counts_manual_orders(conn):
    orders.record_planned(conn, client_order_id="m1", trade_date=TD, portfolio="manual", symbol="SPY", side="buy",
                          notional=1.0)
    orders.record_alpaca_order(conn, {"id": "x", "client_order_id": "m1", "status": "filled", "filled_qty": "0.0014",
                                      "filled_avg_price": "700"})
    assert trader.reconcile(conn, FakeAccount({}, positions={"SPY": 0.0014})) == []
    assert trader.reconcile(conn, FakeAccount({}, positions={})) != []
