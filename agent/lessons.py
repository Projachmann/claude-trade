"""Lessons: explicit, testable adjustments applied in code AFTER Claude's raw prediction.

Portfolio C uses the raw probability. Portfolio D uses:  raw -> calibration -> active lessons (in id order).
Claude never sees the lessons, so C stays "Claude without lessons".

A lesson has
- conditions: which predictions it applies to (horizons, groups, probability range, and ranges of the
  screener's momentum / trend / volume_ratio for that ticker on that day). Empty conditions are ignored.
- an action:  "shift"  -> p + value             (|value| <= max_shift)
              "shrink" -> 0.5 + (p - 0.5) * value (0 <= value < 1: pull toward 0.5)

Life cycle (CLAUDE.md, "Learning from mistakes"):
  candidate -> active    if, on predictions made AFTER it was proposed, at least `min_samples` resolved
                         matching predictions from `min_distinct_dates` dates score better with it
  candidate -> rejected  if that test fails
  active    -> retired   if, after activation, it no longer improves the score
At most `max_active` lessons are active.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from . import calibration
from .config import ALLOWED_HORIZONS
from .predictions import GROUPS
from .timeutil import utc_now_iso

RANGE_FIELDS = ("prob", "momentum", "trend", "volume_ratio")
CONDITION_KEYS = ("horizons", "groups") + tuple(f"{f}_{e}" for f in RANGE_FIELDS for e in ("min", "max"))
P_MIN, P_MAX = 0.01, 0.99


# --- rules -----------------------------------------------------------------------------------------

def matches(cond: dict, ctx: dict) -> bool:
    if cond.get("horizons") and ctx["horizon"] not in cond["horizons"]:
        return False
    if cond.get("groups") and ctx.get("group") not in cond["groups"]:
        return False
    for f in RANGE_FIELDS:
        lo, hi = cond.get(f"{f}_min"), cond.get(f"{f}_max")
        if lo is None and hi is None:
            continue
        v = ctx.get(f)
        if v is None or (lo is not None and v < lo) or (hi is not None and v > hi):
            return False
    return True


def apply_action(action: dict, p: float) -> float:
    if action["type"] == "shift":
        q = p + action["value"]
    else:
        q = 0.5 + (p - 0.5) * action["value"]
    return min(max(q, P_MIN), P_MAX)


def validate(proposal: dict, max_shift: float) -> dict:
    """Clean one proposed lesson or raise ValueError."""
    rule = " ".join(str(proposal.get("rule", "")).split())[:300]
    evidence = " ".join(str(proposal.get("evidence", "")).split())[:600]
    if not rule:
        raise ValueError("lesson without a rule")
    raw_cond = proposal.get("conditions") or {}
    unknown = set(raw_cond) - set(CONDITION_KEYS)
    if unknown:
        raise ValueError(f"unknown condition keys {sorted(unknown)}")
    cond = {k: raw_cond.get(k) for k in CONDITION_KEYS}
    if not cond["horizons"] or not set(cond["horizons"]) <= set(ALLOWED_HORIZONS):
        raise ValueError(f"lesson needs horizons from {list(ALLOWED_HORIZONS)}")
    if cond["groups"] and not set(cond["groups"]) <= set(GROUPS):
        raise ValueError(f"groups must be from {GROUPS}")
    for f in RANGE_FIELDS:
        lo, hi = cond[f"{f}_min"], cond[f"{f}_max"]
        for v in (lo, hi):
            if v is not None and (not isinstance(v, (int, float)) or isinstance(v, bool) or v != v):
                raise ValueError(f"{f} bounds must be numbers")
        if lo is not None and hi is not None and lo > hi:
            raise ValueError(f"{f}_min > {f}_max")
    action = proposal.get("action") or {}
    kind, value = action.get("type"), action.get("value")
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value != value:
        raise ValueError("action value must be a number")
    if kind == "shift" and not (0 < abs(value) <= max_shift):
        raise ValueError(f"shift must be non-zero and at most {max_shift}")
    if kind == "shrink" and not (0 <= value < 1):
        raise ValueError("shrink must be from 0 to below 1")
    if kind not in ("shift", "shrink"):
        raise ValueError("action type must be shift or shrink")
    return {"rule": rule, "evidence": evidence, "conditions": cond, "action": {"type": kind, "value": float(value)}}


# --- data ----------------------------------------------------------------------------------------------

def resolved_contexts(conn: sqlite3.Connection) -> list[dict]:
    """Every resolved (non-void) prediction with the screener's numbers for that ticker that day."""
    rows = conn.execute(
        """SELECT p.id, p.created_at, p.horizon, p.candidate_group AS grp, p.prob_raw, p.prob_adjusted, o.beat,
                  sc.momentum, sc.trend, sc.volume_ratio, pa.p_calibrated, pa.lesson_ids
           FROM predictions p
           JOIN prediction_outcomes o ON o.id = (SELECT MAX(id) FROM prediction_outcomes WHERE prediction_id = p.id)
           LEFT JOIN claude_runs r ON r.id = p.claude_run_id
           LEFT JOIN screens s ON s.trade_date = r.trading_date
           LEFT JOIN screen_candidates sc ON sc.screen_id = s.id AND sc.symbol = p.symbol
           LEFT JOIN prediction_adjustments pa ON pa.prediction_id = p.id
           WHERE o.status != 'void' ORDER BY p.created_at, p.id""").fetchall()
    return [{"id": r["id"], "created_at": r["created_at"], "day": r["created_at"][:10], "horizon": r["horizon"],
             "group": r["grp"], "prob_raw": r["prob_raw"], "prob_adjusted": r["prob_adjusted"], "beat": r["beat"],
             "momentum": r["momentum"], "trend": r["trend"], "volume_ratio": r["volume_ratio"],
             "p_calibrated": r["p_calibrated"] if r["p_calibrated"] is not None else r["prob_raw"],
             "lesson_ids": json.loads(r["lesson_ids"]) if r["lesson_ids"] else []} for r in rows]


def load(conn: sqlite3.Connection, status: str | None = None) -> list[dict]:
    sql, args = "SELECT * FROM lessons", ()
    if status:
        sql, args = sql + " WHERE status = ?", (status,)
    return [{**dict(r), "conditions": json.loads(r["conditions"]), "action": json.loads(r["action"])}
            for r in conn.execute(sql + " ORDER BY id", args)]


def _brier(pairs: list[tuple[float, int]]) -> float:
    return sum((p - y) ** 2 for p, y in pairs) / len(pairs)


# --- evaluation ----------------------------------------------------------------------------------------

def evaluate_candidate(lesson: dict, contexts: list[dict]) -> tuple[int, int, float | None, float | None]:
    """On predictions made after the lesson was proposed: (n, dates, Brier without, Brier with)."""
    rows = [c for c in contexts if c["created_at"] > lesson["created_at"]
            and matches(lesson["conditions"], {**c, "prob": c["prob_adjusted"]})]
    if not rows:
        return 0, 0, None, None
    without = _brier([(c["prob_adjusted"], c["beat"]) for c in rows])
    with_ = _brier([(apply_action(lesson["action"], c["prob_adjusted"]), c["beat"]) for c in rows])
    return len(rows), len({c["day"] for c in rows}), without, with_


def evaluate_active(lesson: dict, contexts: list[dict], all_lessons: dict[int, dict]):
    """On predictions made after activation that used the lesson: (n, dates, Brier without, Brier with)."""
    rows = [c for c in contexts if c["created_at"] > lesson["status_at"] and lesson["id"] in c["lesson_ids"]]
    if not rows:
        return 0, 0, None, None
    without_pairs = []
    for c in rows:
        q = c["p_calibrated"]
        for lid in c["lesson_ids"]:
            other = all_lessons.get(lid)
            if lid != lesson["id"] and other and matches(other["conditions"], {**c, "prob": q}):
                q = apply_action(other["action"], q)
        without_pairs.append((q, c["beat"]))
    return (len(rows), len({c["day"] for c in rows}), _brier(without_pairs),
            _brier([(c["prob_adjusted"], c["beat"]) for c in rows]))


def _set_status(conn, lesson_id: int, status: str, n, dates, without, with_, note: str) -> None:
    now = utc_now_iso()
    conn.execute("UPDATE lessons SET status = ?, status_at = ? WHERE id = ?", (status, now, lesson_id))
    conn.execute("INSERT INTO lesson_events (lesson_id, at, status, n, dates, brier_without, brier_with, note) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (lesson_id, now, status, n, dates, without, with_, note))


def update_statuses(conn: sqlite3.Connection, cfg: dict) -> list[str]:
    """Activate, reject and retire lessons from new evidence. Returns one line per change."""
    lcfg, changes = cfg["lessons"], []
    contexts = resolved_contexts(conn)
    everything = {l["id"]: l for l in load(conn)}
    with conn:
        for l in load(conn, "active"):
            n, dates, without, with_ = evaluate_active(l, contexts, everything)
            if n >= lcfg["min_samples"] and dates >= lcfg["min_distinct_dates"] and with_ >= without:
                _set_status(conn, l["id"], "retired", n, dates, without, with_, "stopped improving the Brier score")
                changes.append(f"retired #{l['id']}: Brier {with_:.4f} with vs {without:.4f} without (n={n})")
        active = len(load(conn, "active"))
        for l in load(conn, "candidate"):
            n, dates, without, with_ = evaluate_candidate(l, contexts)
            if n < lcfg["min_samples"] or dates < lcfg["min_distinct_dates"]:
                continue
            if with_ < without and active < lcfg["max_active"]:
                _set_status(conn, l["id"], "active", n, dates, without, with_, "improved the score on new predictions")
                active += 1
                changes.append(f"activated #{l['id']}: Brier {with_:.4f} vs {without:.4f} (n={n}, {dates} dates)")
            else:
                why = "did not improve the score" if with_ >= without else f"already {active} active lessons"
                _set_status(conn, l["id"], "rejected", n, dates, without, with_, why)
                changes.append(f"rejected #{l['id']}: {why} (n={n})")
    return changes


def save_proposals(conn: sqlite3.Connection, proposals: list[dict], run_id: int | None) -> list[int]:
    """Store validated proposals as candidates, with how much past data they match."""
    contexts = resolved_contexts(conn)
    ids, now = [], utc_now_iso()
    with conn:
        for p in proposals:
            past = [c for c in contexts if matches(p["conditions"], {**c, "prob": c["prob_raw"]})]
            cur = conn.execute(
                """INSERT INTO lessons (created_at, claude_run_id, rule, evidence, conditions, action, past_n,
                       past_dates, status, status_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'candidate', ?)""",
                (now, run_id, p["rule"], p["evidence"], json.dumps(p["conditions"]), json.dumps(p["action"]),
                 len(past), len({c["day"] for c in past}), now))
            conn.execute("INSERT INTO lesson_events (lesson_id, at, status, n, dates, note) VALUES (?, ?, 'candidate', ?, ?, ?)",
                         (cur.lastrowid, now, len(past), len({c["day"] for c in past}), "proposed in weekend review"))
            ids.append(cur.lastrowid)
    return ids


# --- applying them (portfolio D) ----------------------------------------------------------------------------

class Adjuster:
    """raw -> calibrated -> active lessons. Used as the `adjust` hook when saving predictions."""

    def __init__(self, conn: sqlite3.Connection, cfg: dict, known_before: str, contexts: dict[str, dict],
                 horizons: list[str]):
        self.calibrators = {h: c for h in horizons if (c := calibration.build(conn, h, known_before, cfg["calibration"]))}
        self.lessons = load(conn, "active")
        self.contexts = contexts
        self.details: dict[tuple[str, str], tuple[float, list[int]]] = {}

    @property
    def version(self) -> str:
        if not self.calibrators and not self.lessons:
            return "none"
        cal = ",".join(c.version for c in self.calibrators.values()) or "-"
        return f"cal[{cal}] lessons[{','.join(str(l['id']) for l in self.lessons) or '-'}]"

    def __call__(self, symbol: str, horizon: str, p: float) -> float:
        cal = self.calibrators.get(horizon)
        pc = cal(p) if cal else p
        q, used = pc, []
        ctx = {**self.contexts.get(symbol, {}), "horizon": horizon}
        for l in self.lessons:
            if matches(l["conditions"], {**ctx, "prob": q}):
                q = apply_action(l["action"], q)
                used.append(l["id"])
        self.details[(symbol, horizon)] = (pc, used)
        return q

    def record(self, conn: sqlite3.Connection, prediction_ids: list[int], keys: list[tuple[str, str]]) -> None:
        with conn:
            for pid, key in zip(prediction_ids, keys):
                pc, used = self.details.get(key, (None, []))
                if pc is not None:
                    conn.execute("INSERT INTO prediction_adjustments (prediction_id, p_calibrated, lesson_ids) "
                                 "VALUES (?, ?, ?)", (pid, pc, json.dumps(used)))


# --- lessons.md ----------------------------------------------------------------------------------------------

def write_markdown(conn: sqlite3.Connection, path: Path) -> None:
    """A readable copy for the owner. Generated from the database; Claude never reads it."""
    lines = ["# Lessons", "", "Generated from the database. Applied in code to portfolio D only; Claude never sees them.", ""]
    for status in ("active", "candidate", "retired", "rejected"):
        group = load(conn, status)
        lines += [f"## {status.capitalize()} ({len(group)})", ""]
        for l in group:
            cond = {k: v for k, v in l["conditions"].items() if v not in (None, [], "")}
            lines += [f"- **#{l['id']}** {l['rule']}",
                      f"  - action: {l['action']['type']} {l['action']['value']:+g}; conditions: {json.dumps(cond)}",
                      f"  - evidence: {l['evidence']}",
                      f"  - proposed {l['created_at'][:10]} with {l['past_n']} past matches on {l['past_dates']} dates; "
                      f"status since {l['status_at'][:10]}"]
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
