"""Validating and saving predictions, and recording their reference prices.

The question is always: "What is the probability that this ticker's total return beats SPY
over this horizon?"

Timeline of one prediction (created after the close of session D):
- reference session R = the first session that opens after the prediction was created
- reference price     = the opening price of R (the first price available after the prediction)
- end session         = the session `horizon_days` sessions after R
- outcome             = did the ticker's open-to-open return from R to the end session beat SPY's?
"""
from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .config import ALLOWED_HORIZONS
from .market import Session
from .timeutil import parse_utc_iso, to_utc_iso, utc_now_iso

BENCHMARK = "SPY"
GROUPS = ("screener", "control", "holding")


class ValidationError(Exception):
    pass


@dataclass
class PredictionIn:
    symbol: str
    horizon: str
    prob_raw: float
    prob_adjusted: float
    reasoning: str
    main_risk: str
    candidate_group: str
    sources: list[str] = field(default_factory=list)


def validate(items: list[PredictionIn], known_symbols: set[str], horizons: list[str]) -> list[PredictionIn]:
    """Return the items if every one is valid; otherwise raise with all problems listed."""
    problems, seen = [], set()
    for i, p in enumerate(items):
        where = f"#{i} {p.symbol}/{p.horizon}"
        if p.symbol not in known_symbols:
            problems.append(f"{where}: unknown ticker")
        if p.symbol == BENCHMARK:
            problems.append(f"{where}: cannot predict the benchmark against itself")
        if p.horizon not in horizons or p.horizon not in ALLOWED_HORIZONS:
            problems.append(f"{where}: horizon not allowed")
        for name in ("prob_raw", "prob_adjusted"):
            v = getattr(p, name)
            if not isinstance(v, (int, float)) or isinstance(v, bool) or math.isnan(v) or not 0 <= v <= 1:
                problems.append(f"{where}: {name}={v!r} is not a probability from 0 to 1")
        if not (isinstance(p.reasoning, str) and p.reasoning.strip()):
            problems.append(f"{where}: reasoning missing")
        if not (isinstance(p.main_risk, str) and p.main_risk.strip()):
            problems.append(f"{where}: main risk missing")
        if p.candidate_group not in GROUPS:
            problems.append(f"{where}: bad candidate group {p.candidate_group!r}")
        if not (isinstance(p.sources, list) and all(isinstance(s, str) for s in p.sources)):
            problems.append(f"{where}: sources must be a list of strings")
        if (p.symbol, p.horizon) in seen:
            problems.append(f"{where}: duplicate")
        seen.add((p.symbol, p.horizon))
    if problems:
        raise ValidationError("; ".join(problems))
    return items


# --- dates ------------------------------------------------------------------------------

def reference_session(sessions: list[Session], created_at: datetime) -> tuple[int, Session]:
    """Index and session of the first session opening after `created_at`."""
    for i, s in enumerate(sessions):
        if s.open > created_at:
            return i, s
    raise ValueError("calendar does not reach the next session")


def end_session(sessions: list[Session], created_at: datetime, horizon_days: int) -> Session | None:
    """The session `horizon_days` after the reference session, or None if beyond the calendar."""
    i, _ = reference_session(sessions, created_at)
    j = i + horizon_days
    return sessions[j] if j < len(sessions) else None


def due_date(sessions: list[Session], created_at: datetime, horizon_days: int) -> str:
    """Date of the end session. If the calendar is too short, an estimate (about 252 sessions a year),
    which resolution replaces with the real session count."""
    end = end_session(sessions, created_at, horizon_days)
    if end is not None:
        return end.date.isoformat()
    _, ref = reference_session(sessions, created_at)
    return (ref.date + timedelta(days=round(horizon_days * 365.25 / 252))).isoformat()


def save_samples(conn: sqlite3.Connection, ids: list[int], samples: list[dict[int, float]]) -> None:
    """The single-run probabilities behind each averaged prediction (to check later if averaging helps)."""
    with conn:
        conn.executemany("INSERT INTO prediction_samples (prediction_id, claude_run_id, prob) VALUES (?, ?, ?)",
                         [(pid, run, p) for pid, sample in zip(ids, samples, strict=True) for run, p in sample.items()])


# --- saving ---------------------------------------------------------------------------------

def save(conn: sqlite3.Connection, *, claude_run_id: int | None, created_at: datetime, data_as_of: datetime,
         model: str, prompt_version: str, lessons_version: str, items: list[PredictionIn],
         sessions: list[Session]) -> list[int]:
    """Insert validated predictions in one transaction. Never updates anything (append-only)."""
    if data_as_of > created_at:
        raise ValidationError("data_as_of is after created_at: that would be lookahead")
    rows = []
    for p in items:
        days = ALLOWED_HORIZONS[p.horizon]
        rows.append((to_utc_iso(created_at), to_utc_iso(data_as_of), claude_run_id, p.symbol, p.horizon, days,
                     float(p.prob_raw), float(p.prob_adjusted), p.reasoning.strip(), p.main_risk.strip(),
                     json.dumps(p.sources), p.candidate_group, model, prompt_version, lessons_version,
                     due_date(sessions, created_at, days)))
    ids = []
    with conn:
        for r in rows:
            cur = conn.execute(
                """INSERT INTO predictions (created_at, data_as_of, claude_run_id, symbol, horizon, horizon_days,
                       prob_raw, prob_adjusted, reasoning, main_risk, sources, candidate_group, model,
                       prompt_version, lessons_version, due_date)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", r)
            ids.append(cur.lastrowid)
    return ids


# --- reference prices ---------------------------------------------------------------------------

def needing_reference(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Predictions with neither a reference price nor an outcome yet."""
    return conn.execute(
        """SELECT p.* FROM predictions p
           WHERE NOT EXISTS (SELECT 1 FROM prediction_refs r WHERE r.prediction_id = p.id)
             AND NOT EXISTS (SELECT 1 FROM prediction_outcomes o WHERE o.prediction_id = p.id)
           ORDER BY p.id""").fetchall()


def latest_ref(conn: sqlite3.Connection, prediction_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM prediction_refs WHERE prediction_id = ? ORDER BY id DESC LIMIT 1",
                        (prediction_id,)).fetchone()


def latest_outcome(conn: sqlite3.Connection, prediction_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM prediction_outcomes WHERE prediction_id = ? ORDER BY id DESC LIMIT 1",
                        (prediction_id,)).fetchone()


def add_ref(conn: sqlite3.Connection, prediction_id: int, ref_time: datetime, symbol_price: float,
            spy_price: float, note: str | None = None) -> None:
    conn.execute(
        "INSERT INTO prediction_refs (prediction_id, recorded_at, ref_time, symbol_price, spy_price, note) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (prediction_id, utc_now_iso(), to_utc_iso(ref_time), symbol_price, spy_price, note))


def add_outcome(conn: sqlite3.Connection, prediction_id: int, status: str, *, symbol_return: float | None = None,
                spy_return: float | None = None, note: str | None = None) -> None:
    beat = None
    if status != "void":
        beat = int(symbol_return > spy_return)   # a tie does not beat SPY
    conn.execute(
        "INSERT INTO prediction_outcomes (prediction_id, resolved_at, status, symbol_return, spy_return, beat, note) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (prediction_id, utc_now_iso(), status, symbol_return, spy_return, beat, note))


def created(row: sqlite3.Row) -> datetime:
    return parse_utc_iso(row["created_at"])
