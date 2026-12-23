import argparse
import logging
from datetime import date

from agent import __main__ as cli
from agent import db, portfolios as pf, report
from tests.test_lessons import add, candidate

TODAY = date(2027, 1, 16)


def build(conn, **kw):
    args = dict(today=TODAY, sessions=[date(2027, 1, 11), date(2027, 1, 12)], horizons=["1d", "1w"],
                start_balance=100.0, stop_reason=None, real_account={"equity": "101.5", "cash": "60"})
    args.update(kw)
    return report.build(conn, **args)


def test_empty_database_report_is_honest(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    text = build(conn)
    assert "| A | not started |" in text
    assert "Too little data for a conclusion" in text
    assert "No resolved predictions yet." in text
    assert "Days without saved predictions:** 2027-01-11, 2027-01-12" in text
    assert "equity $101.50" in text


def test_report_with_data(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    pf.start(conn, "2027-01-11", 100.0)
    for p, eq in {"A": 101.0, "B": 99.0, "C": 102.0, "D": 100.5, "E": 98.0}.items():
        conn.execute("INSERT INTO portfolio_values VALUES (?, '2027-01-12', 0, 0, ?)", (p, eq))
    add(conn, date(2027, 1, 4), 0.7, 1)
    add(conn, date(2027, 1, 5), 0.6, 0, group="control")
    lid = candidate(conn, created="2027-01-14T00:00:00Z")
    proposed_on = date.fromisoformat(conn.execute("SELECT at FROM lesson_events").fetchone()[0][:10])
    conn.execute("INSERT INTO job_runs (job, run_key, started_at, status, message) "
                 "VALUES ('daily', 'd', ?, 'failed', 'exit code 1')", (f"{proposed_on}T21:20:00Z",))
    conn.commit()
    text = build(conn, today=proposed_on)   # lesson events are append-only, so the report follows their real date
    assert "| C | $102.00 | +2.00% | +1.00% |" in text
    assert "| 1w | 2 | 2 |" in text
    assert "control: Brier" in text and "screener: Brier" in text
    assert f"proposed #{lid}" in text
    assert "1 failed jobs" in text
    assert "Too little data for a conclusion** about A-E" in text


def test_stop_file_is_shown_first(tmp_path):
    text = build(db.connect(tmp_path / "t.db"), stop_reason="reconciliation failed: ZZZ")
    assert text.index("TRADING IS STOPPED") < text.index("## Portfolios")


def test_crashing_job_is_recorded_as_failed(tmp_path, monkeypatch):
    settings = type("S", (), {"db_path": tmp_path / "t.db"})()

    def boom(settings, log, args):
        raise RuntimeError("disk full")

    monkeypatch.setitem(cli.COMMANDS, "daily", boom)
    code = cli.run_recorded(settings, logging.getLogger("t"), argparse.Namespace(command="daily"))
    row = db.connect(tmp_path / "t.db").execute("SELECT job, status, message, finished_at FROM job_runs").fetchone()
    assert code == 1
    assert (row["job"], row["status"]) == ("daily", "failed") and "disk full" in row["message"]
    assert row["finished_at"]
