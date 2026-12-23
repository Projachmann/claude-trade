import importlib.util
import io
import json
from pathlib import Path

import pytest

from agent import db

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("failure_alert", ROOT / "deploy" / "failure_alert.py")
alert = importlib.util.module_from_spec(spec)
spec.loader.exec_module(alert)


@pytest.fixture
def root(tmp_path):
    conn = db.connect(tmp_path / "data" / "agent.db")
    conn.execute("INSERT INTO screens (trade_date, created_at, data_as_of, seed, universe_count, eligible_count, params) "
                 "VALUES ('2026-12-24', 't', 't', 1, 1, 1, '{}')")
    conn.execute("INSERT INTO claude_runs (id, created_at, trading_date, purpose, model, prompt_version, lessons_version, "
                 "data_as_of, status) VALUES (1, 't', '2026-12-24', 'daily', 'm', 'p', 'l', 't', 'ok')")
    conn.commit()
    conn.close()
    return tmp_path


def add_prediction(root):
    conn = db.connect(root / "data" / "agent.db")
    conn.execute("""INSERT INTO predictions (created_at, data_as_of, claude_run_id, symbol, horizon, horizon_days, prob_raw,
                        prob_adjusted, reasoning, main_risk, candidate_group, model, prompt_version, lessons_version, due_date)
                    VALUES ('t', 't', 1, 'AAA', '1d', 1, 0.5, 0.5, 'r', 'k', 'screener', 'm', 'p', 'l', 'd')""")
    conn.commit()
    conn.close()


def test_daily_failure_says_whether_predictions_are_missing(root):
    title, text = alert.build(root, "claude-trade-daily")
    assert title == "Claude Trade: daily failed" and "No predictions were saved" in text
    assert "journalctl -u claude-trade-daily" in text
    add_prediction(root)
    assert "No predictions" not in alert.build(root, "claude-trade-daily")[1]


def test_stop_file_is_the_headline(root):
    (root / "STOP").write_text("reconciliation failed: AAA")
    title, text = alert.build(root, "claude-trade-execute")
    assert "STOPPED" in title and "until you delete it" in text


def test_alert_is_built_even_without_a_database(tmp_path):
    assert "could not be read" in alert.build(tmp_path, "claude-trade-daily")[1]


def test_topic_is_read_and_used_only_as_the_address(tmp_path):
    (tmp_path / ".env").write_text("ALPACA_API_SECRET_KEY=alpaca-secret\nNTFY_TOPIC='my-topic'\n")
    sent = []
    alert.send(alert.read_topic(tmp_path), "T", "M", opener=lambda req, timeout: sent.append(req) or io.BytesIO())
    body = json.loads(sent[0].data)
    assert (body["topic"], body["title"], body["message"]) == ("my-topic", "T", "M")
    assert "alpaca-secret" not in sent[0].data.decode()


def test_every_job_has_the_alert():
    units = [p for p in (ROOT / "deploy").glob("claude-trade-*.service") if "@" not in p.name]
    assert len(units) == 4
    assert all("OnFailure=claude-trade-alert@%N.service" in p.read_text(encoding="utf-8") for p in units)
