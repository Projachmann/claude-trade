import logging
from datetime import date
from types import SimpleNamespace

import pytest
import requests

from agent import __main__ as main, db, notify, portfolios


class FakeSession:
    def __init__(self, fail=False):
        self.posts, self.fail = [], fail

    def post(self, url, data=None, headers=None, timeout=None):
        if self.fail:
            raise requests.ConnectionError("offline")
        self.posts.append({"url": url, "data": data.decode(), "headers": headers})
        return type("R", (), {"raise_for_status": lambda self: None})()


def test_win_alert():
    s = FakeSession()
    assert notify.closed_position("my-topic", "AAA", 0.031, "horizon 1w ended", session=s)
    post = s.posts[0]
    assert post["url"] == "https://ntfy.sh/my-topic"
    assert post["headers"]["Title"] == "WIN AAA +3.10%"
    assert "horizon 1w ended" in post["data"]


def test_loss_alert():
    s = FakeSession()
    notify.closed_position("t", "BBB", -0.02, "probability fell to 0.45", session=s)
    assert s.posts[0]["headers"]["Title"] == "LOSS BBB -2.00%"


def test_no_topic_sends_nothing():
    s = FakeSession()
    assert notify.closed_position("", "AAA", 0.01, "x", session=s) is False
    assert s.posts == []


def test_network_failure_never_raises():
    assert notify.closed_position("t", "AAA", 0.01, "x", session=FakeSession(fail=True)) is False


# --- evening summary ---------------------------------------------------------------------------------

@pytest.fixture
def summary_db(tmp_path):
    conn = db.connect(tmp_path / "agent.db")
    portfolios.start(conn, "2026-12-24", 100.0)
    portfolios.snapshot(conn, "2026-12-24")
    return conn


def add_trade(conn, portfolio, symbol, trade_date, status):
    conn.execute("""INSERT INTO planned_trades (created_at, trade_date, portfolio, symbol, side, notional, reason, status)
                    VALUES ('2026-12-23T22:00:00Z', ?, ?, ?, 'buy', 20, 'test', ?)""",
                 (trade_date, portfolio, symbol, status))
    conn.commit()


def test_summary_is_sent_when_nothing_happened(summary_db):
    s = FakeSession()
    assert notify.daily_summary(summary_db, "t", date(2026, 12, 24), ok=True, session=s)
    post = s.posts[0]
    assert post["headers"]["Title"] == "Claude Trade: all OK, D $100.00"
    assert "D today: no trades" in post["data"]
    assert "D holds: only cash" in post["data"]
    assert "D next session: nothing planned" in post["data"]
    assert "A $100.00  B $100.00  C $100.00  D $100.00  E $100.00" in post["data"]


def test_summary_lists_only_trades_of_d(summary_db):
    add_trade(summary_db, "D", "AAA", "2026-12-24", "filled")
    add_trade(summary_db, "D", "BAD", "2026-12-24", "skipped")
    add_trade(summary_db, "D", "BBB", "2026-12-28", "planned")
    add_trade(summary_db, "B", "CCC", "2026-12-28", "planned")
    _, text = notify.daily_message(summary_db, date(2026, 12, 24), ok=True)
    assert "D today: buy AAA\n" in text
    assert "D next session: buy BBB\n" in text
    assert "BAD" not in text and "CCC" not in text


def test_summary_on_a_holiday_and_after_a_problem(summary_db):
    title, text = notify.daily_message(summary_db, date(2026, 12, 25), ok=False)
    assert "problem" in title and "all OK" not in title
    assert "see the other alert" in text
    assert "No trading today. Values from 2026-12-24." in text


@pytest.mark.parametrize("resolve_fails, summary_fails, code", [(False, False, 0), (True, False, 1), (False, True, 0)])
def test_evening_job_always_tries_the_summary(monkeypatch, tmp_path, resolve_fails, summary_fails, code):
    calls = []

    def resolve(*a):
        if resolve_fails:
            raise RuntimeError("no prices")
        return 0

    def summary(conn, topic, today, ok):
        calls.append(ok)
        if summary_fails:
            raise RuntimeError("broken")

    monkeypatch.setattr(main, "cmd_resolve", resolve)
    monkeypatch.setattr(main, "cmd_analyze", lambda *a: 0)
    monkeypatch.setattr(main, "cmd_plan", lambda *a: 0)
    monkeypatch.setattr(main.notify, "daily_summary", summary)
    settings = SimpleNamespace(db_path=tmp_path / "agent.db", secrets={})
    assert main.cmd_daily(settings, logging.getLogger("test"), None) == code
    assert calls == [not resolve_fails]
