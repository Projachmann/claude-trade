import json
import sqlite3
from datetime import date, timedelta

import pytest

from agent import calibration, db, lessons, review
from agent.predictions import ValidationError

CFG = {"lessons": {"max_active": 15, "min_samples": 30, "min_distinct_dates": 10, "max_shift": 0.15,
                   "max_proposals": 3},
       "calibration": {"min_samples": 100, "min_dates": 20, "pseudo_count": 20}}


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


def add(conn, day: date, prob: float, beat: int, *, horizon="1w", group="screener", momentum=0.5, symbol=None,
        adjusted=None, p_cal=None, lesson_ids=None, resolved_days=7):
    """A resolved prediction made on `day`, with screener numbers and (optionally) its D adjustment record."""
    d = day.isoformat()
    found = conn.execute("SELECT r.id, s.id FROM claude_runs r JOIN screens s ON s.trade_date = r.trading_date "
                         "WHERE r.trading_date = ?", (d,)).fetchone()
    if found is None:
        run = conn.execute("INSERT INTO claude_runs (created_at, trading_date, purpose, model, prompt_version, "
                           "lessons_version, data_as_of, status) VALUES (?, ?, 'daily', 'm', 'p', 'l', ?, 'ok')",
                           (f"{d}T22:00:00Z", d, f"{d}T21:00:00Z")).lastrowid
        screen = conn.execute("INSERT INTO screens (trade_date, created_at, data_as_of, seed, universe_count, "
                              "eligible_count, params) VALUES (?, 't', 't', 1, 1, 1, '{}')", (d,)).lastrowid
    else:
        run, screen = found
    symbol = symbol or f"S{conn.execute('SELECT COUNT(*) FROM predictions').fetchone()[0]}"
    conn.execute("INSERT OR IGNORE INTO screen_candidates (screen_id, symbol, candidate_group, momentum, trend, "
                 "volume_ratio) VALUES (?, ?, ?, ?, 0.1, 1.0)", (screen, symbol, group, momentum))
    pid = conn.execute(
        """INSERT INTO predictions (created_at, data_as_of, claude_run_id, symbol, horizon, horizon_days, prob_raw,
               prob_adjusted, reasoning, main_risk, candidate_group, model, prompt_version, lessons_version, due_date)
           VALUES (?, ?, ?, ?, ?, 5, ?, ?, 'r', 'k', ?, 'm', 'p', 'l', 'd')""",
        (f"{d}T22:00:00Z", f"{d}T21:00:00Z", run, symbol, horizon, prob, prob if adjusted is None else adjusted,
         group)).lastrowid
    resolved = (day + timedelta(days=resolved_days)).isoformat()
    conn.execute("INSERT INTO prediction_outcomes (prediction_id, resolved_at, status, beat) VALUES (?, ?, 'resolved', ?)",
                 (pid, f"{resolved}T22:00:00Z", beat))
    if p_cal is not None:
        conn.execute("INSERT INTO prediction_adjustments VALUES (?, ?, ?)", (pid, p_cal, json.dumps(lesson_ids or [])))
    conn.commit()
    return pid


def days(start=date(2027, 1, 4), n=12):
    return [start + timedelta(days=i) for i in range(n)]


def proposal(**kw):
    p = {"rule": "High momentum 1w calls are too optimistic", "evidence": "most missed",
         "conditions": {"horizons": ["1w"], "groups": None, "prob_min": None, "prob_max": None,
                        "momentum_min": 1.0, "momentum_max": None, "trend_min": None, "trend_max": None,
                        "volume_ratio_min": None, "volume_ratio_max": None},
         "action": {"type": "shift", "value": -0.1}}
    p.update(kw)
    return p


def candidate(conn, created="2027-01-01T00:00:00Z", **kw):
    [lid] = lessons.save_proposals(conn, [lessons.validate(proposal(**kw), 0.15)], None)
    conn.execute("UPDATE lessons SET created_at = ?, status_at = ? WHERE id = ?", (created, created, lid))
    conn.commit()
    return lid


# --- calibration -------------------------------------------------------------------------------------------

def test_calibrator_moves_toward_observed_frequency():
    rows = [(0.75, 1)] * 30 + [(0.75, 0)] * 70          # said 75%, happened 30%
    cal = calibration.fit(rows, "1w", pseudo_count=20)
    assert cal(0.75) == pytest.approx((100 * 0.30 + 20 * 0.75) / 120)
    assert cal(0.35) == pytest.approx(0.35)               # empty bucket: unchanged


def test_calibration_needs_enough_data_and_uses_only_the_past(conn):
    for i, d in enumerate(days(n=25)):
        for _ in range(5):
            add(conn, d, 0.7, 0)
    assert calibration.build(conn, "1w", "2027-02-28T00:00:00Z", CFG["calibration"]) is not None
    # outcomes resolve 7 days after each prediction: at Jan 20 only predictions up to Jan 12 are known
    assert calibration.build(conn, "1w", "2027-01-20T00:00:00Z", CFG["calibration"]) is None
    assert calibration.build(conn, "1d", "2027-02-28T00:00:00Z", CFG["calibration"]) is None


# --- rules ---------------------------------------------------------------------------------------------------

def test_matches_and_apply():
    cond = lessons.validate(proposal(), 0.15)["conditions"]
    assert lessons.matches(cond, {"horizon": "1w", "group": "screener", "prob": 0.6, "momentum": 1.5})
    assert not lessons.matches(cond, {"horizon": "1m", "prob": 0.6, "momentum": 1.5})
    assert not lessons.matches(cond, {"horizon": "1w", "prob": 0.6, "momentum": 0.2})
    assert not lessons.matches(cond, {"horizon": "1w", "prob": 0.6, "momentum": None})
    assert lessons.apply_action({"type": "shift", "value": -0.1}, 0.6) == pytest.approx(0.5)
    assert lessons.apply_action({"type": "shrink", "value": 0.5}, 0.7) == pytest.approx(0.6)
    assert lessons.apply_action({"type": "shift", "value": 0.15}, 0.95) == 0.99


@pytest.mark.parametrize("bad", [
    {"rule": ""},
    {"action": {"type": "shift", "value": 0.3}},
    {"action": {"type": "shift", "value": 0}},
    {"action": {"type": "shrink", "value": 1.0}},
    {"action": {"type": "flip", "value": 0.1}},
    {"action": {"type": "shift", "value": "big"}},
    {"conditions": {"horizons": []}},
    {"conditions": {"horizons": ["1h"]}},
    {"conditions": {"horizons": ["1w"], "groups": ["vip"]}},
    {"conditions": {"horizons": ["1w"], "momentum_min": 2, "momentum_max": 1}},
    {"conditions": {"horizons": ["1w"], "colour": "red"}},
])
def test_invalid_lessons_rejected(bad):
    with pytest.raises(ValueError):
        lessons.validate(proposal(**bad), 0.15)


# --- life cycle -------------------------------------------------------------------------------------------------

def test_candidate_waits_for_enough_new_evidence(conn):
    lid = candidate(conn)
    for d in days(n=9):                      # 9 dates x 4 = 36 predictions, but only 9 dates
        for _ in range(4):
            add(conn, d, 0.7, 0, momentum=1.5)
    assert lessons.update_statuses(conn, CFG) == []
    assert lessons.load(conn)[0]["status"] == "candidate"


def test_candidate_activated_when_it_helps_on_new_predictions(conn):
    lid = candidate(conn)
    for d in days(n=10):
        for _ in range(3):
            add(conn, d, 0.7, 0, momentum=1.5)          # too optimistic: shifting down helps
    [change] = lessons.update_statuses(conn, CFG)
    assert change.startswith(f"activated #{lid}")
    events = conn.execute("SELECT status, n, dates FROM lesson_events WHERE lesson_id = ? ORDER BY id", (lid,)).fetchall()
    assert [tuple(e) for e in events] == [("candidate", 0, 0), ("active", 30, 10)]


def test_old_predictions_do_not_count_as_new_evidence(conn):
    for d in days(start=date(2026, 12, 1), n=10):
        for _ in range(3):
            add(conn, d, 0.7, 0, momentum=1.5)          # made BEFORE the lesson
    candidate(conn, created="2027-01-01T00:00:00Z")
    assert lessons.update_statuses(conn, CFG) == []


def test_candidate_rejected_when_it_does_not_help(conn):
    candidate(conn)
    for d in days(n=10):
        for _ in range(3):
            add(conn, d, 0.7, 1, momentum=1.5)          # 0.7 was right: shifting down hurts
    [change] = lessons.update_statuses(conn, CFG)
    assert change.startswith("rejected")


def test_active_lesson_retired_when_it_stops_helping(conn):
    lid = candidate(conn)
    conn.execute("UPDATE lessons SET status = 'active', status_at = '2027-01-01T00:00:00Z' WHERE id = ?", (lid,))
    for d in days(n=10):
        for _ in range(3):
            add(conn, d, 0.7, 1, adjusted=0.6, p_cal=0.7, lesson_ids=[lid], momentum=1.5)
    [change] = lessons.update_statuses(conn, CFG)
    assert change.startswith(f"retired #{lid}")


def test_at_most_max_active(conn):
    cfg = {**CFG, "lessons": {**CFG["lessons"], "max_active": 1}}
    candidate(conn)
    candidate(conn, rule="Another one")
    for d in days(n=10):
        for _ in range(3):
            add(conn, d, 0.7, 0, momentum=1.5)
    changes = lessons.update_statuses(conn, cfg)
    assert [c.split()[0] for c in changes] == ["activated", "rejected"]


def test_lesson_events_are_append_only(conn):
    candidate(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM lesson_events")


# --- the adjuster (portfolio D) ------------------------------------------------------------------------------------

def test_adjuster_applies_active_lessons_and_records_them(conn):
    lid = candidate(conn)
    conn.execute("UPDATE lessons SET status = 'active' WHERE id = ?", (lid,))
    conn.commit()
    adj = lessons.Adjuster(conn, CFG, "2027-02-01T00:00:00Z",
                           {"HOT": {"group": "screener", "momentum": 1.5}, "COLD": {"group": "control", "momentum": 0.1}},
                           ["1w", "1m"])
    assert adj("HOT", "1w", 0.7) == pytest.approx(0.6)
    assert adj("HOT", "1m", 0.7) == 0.7                      # lesson is for 1w only
    assert adj("COLD", "1w", 0.7) == 0.7
    assert adj.version == f"cal[-] lessons[{lid}]"
    pid = add(conn, date(2027, 2, 1), 0.7, 1, symbol="HOT")
    adj.record(conn, [pid], [("HOT", "1w")])
    assert tuple(conn.execute("SELECT p_calibrated, lesson_ids FROM prediction_adjustments").fetchone()) == (0.7, f"[{lid}]")


def test_adjuster_without_anything_is_identity(conn):
    adj = lessons.Adjuster(conn, CFG, "2027-02-01T00:00:00Z", {}, ["1w"])
    assert adj("X", "1w", 0.63) == 0.63 and adj.version == "none"


# --- review parsing ----------------------------------------------------------------------------------------------

def test_review_drops_invalid_proposals_but_keeps_good_ones():
    out = {"summary": "s", "lessons": [proposal(), proposal(action={"type": "shift", "value": 0.9})]}
    summary, good = review.parse(out, 3, 0.15)
    assert summary == "s" and len(good) == 1


def test_review_without_lessons_list_is_invalid():
    with pytest.raises(ValidationError):
        review.parse({"summary": "s"}, 3, 0.15)


def test_review_schema_requires_all_condition_keys():
    s = review.output_schema(3)
    cond = s["properties"]["lessons"]["items"]["properties"]["conditions"]
    assert set(cond["required"]) == set(lessons.CONDITION_KEYS)
    assert s["properties"]["lessons"]["maxItems"] == 3


def test_review_prompt_builds(conn, tmp_path):
    from datetime import datetime, timezone
    from pathlib import Path
    add(conn, date(2027, 1, 4), 0.9, 0)
    template = (Path(__file__).resolve().parent.parent / "prompts" / "review_v1.md").read_text(encoding="utf-8")
    cfg = {**CFG, "lessons": {**CFG["lessons"]}}
    prompt = review.build_prompt(template, conn, now=datetime(2027, 1, 16, tzinfo=timezone.utc), horizons=["1w"], cfg=cfg)
    assert "{{" not in prompt and "did not beat" in prompt and "not independent" in prompt
