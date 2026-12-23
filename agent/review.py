"""Weekend review: Claude reads the resolved record and proposes lessons (as candidates).

No web tools: the review only looks at our own data. Proposals are validated in code; invalid ones
are dropped and logged. New lessons always start as candidates and are tested on future predictions.
"""
from __future__ import annotations

import logging
import random
import sqlite3
from datetime import datetime

from . import lessons, scoring
from .config import ALLOWED_HORIZONS
from .predictions import GROUPS, ValidationError
from .timeutil import to_utc_iso

log = logging.getLogger(__name__)

PROMPT_VERSION = "review_v1"
MAX_MISSES, MAX_RANDOM = 40, 20


def output_schema(max_proposals: int) -> dict:
    nullable_num = {"type": ["number", "null"]}
    conditions = {
        "type": "object",
        "properties": {
            "horizons": {"type": "array", "items": {"type": "string", "enum": list(ALLOWED_HORIZONS)}, "minItems": 1},
            "groups": {"type": ["array", "null"], "items": {"type": "string", "enum": list(GROUPS)}},
            **{k: nullable_num for k in lessons.CONDITION_KEYS if k not in ("horizons", "groups")},
        },
        "required": list(lessons.CONDITION_KEYS),
        "additionalProperties": False,
    }
    lesson = {
        "type": "object",
        "properties": {
            "rule": {"type": "string"},
            "evidence": {"type": "string"},
            "conditions": conditions,
            "action": {"type": "object",
                       "properties": {"type": {"type": "string", "enum": ["shift", "shrink"]}, "value": {"type": "number"}},
                       "required": ["type", "value"], "additionalProperties": False},
        },
        "required": ["rule", "evidence", "conditions", "action"],
        "additionalProperties": False,
    }
    return {"type": "object",
            "properties": {"summary": {"type": "string"},
                           "lessons": {"type": "array", "items": lesson, "maxItems": max_proposals}},
            "required": ["summary", "lessons"], "additionalProperties": False}


def parse(output: dict, max_proposals: int, max_shift: float) -> tuple[str, list[dict]]:
    if not isinstance(output.get("lessons"), list):
        raise ValidationError("no lessons list in output")
    good = []
    for i, p in enumerate(output["lessons"][:max_proposals]):
        try:
            good.append(lessons.validate(p, max_shift))
        except ValueError as e:
            log.warning("proposed lesson %d dropped: %s", i, e)
    return " ".join(str(output.get("summary", "")).split())[:1000], good


# --- prompt -----------------------------------------------------------------------------------------------

def _fmt(v, spec):
    return format(v, spec) if v is not None else "n/a"


def scores_block(conn: sqlite3.Connection, horizons: list[str]) -> str:
    lines = ["| horizon | n | dates | beat rate | Brier raw | Brier base | skill |", "|---|---|---|---|---|---|---|"]
    for r in scoring.brier_table(conn, horizons):
        if r["n"]:
            lines.append(f"| {r['horizon']} | {r['n']} | {r['dates']} | {r['beat_rate']:.0%} | {r['brier_raw']:.4f} "
                         f"| {r['brier_base']:.4f} | {r['skill_raw']:+.1%} |")
        else:
            lines.append(f"| {r['horizon']} | 0 | 0 | - | - | - | - |")
    return "\n".join(lines)


def calibration_block(conn: sqlite3.Connection) -> str:
    rows = scoring.calibration(conn)
    if not rows:
        return "(no resolved predictions yet)"
    return "\n".join(["| stated | n | mean stated | happened |", "|---|---|---|---|"] +
                     [f"| {b['low']:.1f}-{b['high']:.1f} | {b['n']} | {b['mean_prob']:.0%} | {b['observed']:.0%} |"
                      for b in rows])


def lessons_block(conn: sqlite3.Connection) -> str:
    out = []
    for l in lessons.load(conn):
        cond = {k: v for k, v in l["conditions"].items() if v not in (None, [])}
        out.append(f"- #{l['id']} [{l['status']}] {l['rule']} | action {l['action']['type']} "
                   f"{l['action']['value']:+g} | conditions {cond}")
    return "\n".join(out) or "(none yet)"


def predictions_block(conn: sqlite3.Connection, seed: int) -> str:
    rows = conn.execute(
        """SELECT p.id, p.created_at, p.symbol, p.horizon, p.candidate_group, p.prob_raw, p.reasoning,
                  o.beat, o.symbol_return, o.spy_return, sc.momentum, sc.trend, sc.volume_ratio
           FROM predictions p
           JOIN prediction_outcomes o ON o.id = (SELECT MAX(id) FROM prediction_outcomes WHERE prediction_id = p.id)
           LEFT JOIN claude_runs r ON r.id = p.claude_run_id
           LEFT JOIN screens s ON s.trade_date = r.trading_date
           LEFT JOIN screen_candidates sc ON sc.screen_id = s.id AND sc.symbol = p.symbol
           WHERE o.status != 'void'""").fetchall()
    misses = sorted(rows, key=lambda r: -abs(r["prob_raw"] - r["beat"]))[:MAX_MISSES]
    chosen = {r["id"] for r in misses}
    rest = [r for r in rows if r["id"] not in chosen]
    sample = random.Random(seed).sample(rest, min(MAX_RANDOM, len(rest)))
    lines = []
    for r in misses + sample:
        reason = " ".join(str(r["reasoning"]).split())[:250]
        lines.append(f"{r['created_at'][:10]} | {r['symbol']} | {r['horizon']} | {r['candidate_group']} | "
                     f"{r['prob_raw']:.2f} | {'beat' if r['beat'] else 'did not beat'} | "
                     f"{_fmt(r['symbol_return'], '+.1%')} vs {_fmt(r['spy_return'], '+.1%')} | "
                     f"{_fmt(r['momentum'], '+.2f')} | {_fmt(r['trend'], '+.2f')} | {_fmt(r['volume_ratio'], '.2f')} | "
                     f"{reason}")
    return "\n".join(lines) or "(none yet)"


def build_prompt(template: str, conn: sqlite3.Connection, *, now: datetime, horizons: list[str], cfg: dict) -> str:
    parts = {"{{NOW}}": to_utc_iso(now), "{{MAX_PROPOSALS}}": str(cfg["lessons"]["max_proposals"]),
             "{{MAX_SHIFT}}": f"{cfg['lessons']['max_shift']:g}", "{{SCORES}}": scores_block(conn, horizons),
             "{{CALIBRATION}}": calibration_block(conn), "{{LESSONS}}": lessons_block(conn),
             "{{PREDICTIONS}}": predictions_block(conn, seed=int(now.strftime("%Y%m%d")))}
    for k, v in parts.items():
        template = template.replace(k, v)
    if "{{" in template:
        raise ValueError("unfilled placeholder in review prompt")
    return template


def resolved_count(conn: sqlite3.Connection) -> int:
    return conn.execute("""SELECT COUNT(*) FROM predictions p JOIN prediction_outcomes o
                           ON o.id = (SELECT MAX(id) FROM prediction_outcomes WHERE prediction_id = p.id)
                           WHERE o.status != 'void'""").fetchone()[0]
