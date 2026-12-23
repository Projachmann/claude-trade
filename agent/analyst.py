"""The Claude analyst: builds the prompt, calls `claude -p`, validates the JSON.

Hard rules applied here:
- Rule 2: Claude only returns probabilities. Nothing here can place an order.
- Rule 3: the Claude Code CLI with the Pro subscription (CLAUDE_CODE_OAUTH_TOKEN). No SDK, no --bare,
  and ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN never reach the subprocess.
- Rule 7: the subprocess gets a minimal environment: no Alpaca keys, nothing from .env but the token.
- Rule 8: news and web pages are marked as untrusted data in the prompt.

The prompt never contains lessons: portfolio C uses the raw probabilities, and lessons are applied
afterwards, in code, for portfolio D.
"""
from __future__ import annotations

import json
import logging
import math
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from statistics import mean, pstdev
from typing import Callable

from .config import ALLOWED_HORIZONS
from .predictions import PredictionIn, ValidationError, validate
from .timeutil import to_utc_iso

log = logging.getLogger(__name__)

PROMPT_VERSION = "daily_v2"
NO_NEW_RUN_AFTER_S = 1800     # start no further run after 30 minutes, so the job always ends in time
LESSONS_VERSION_RAW = "none"
MAX_TEXT = {"thesis": 400, "case_against": 400, "main_risk": 200}
USAGE_LIMIT_MARKERS = ("usage limit", "limit reached", "rate limit", "rate_limit", "quota", "too many requests")


class AnalystSkipped(Exception):
    """Claude gave no usable answer after the allowed retries. The day is skipped."""


# --- prompt ----------------------------------------------------------------------------------

def horizon_lines(horizons: list[str]) -> str:
    names = {"1d": "1 day", "1w": "1 week", "1m": "1 month", "1y": "1 year", "5y": "5 years", "10y": "10 years"}
    return "\n".join(f"  - p_{h}: {names[h]} = {ALLOWED_HORIZONS[h]} trading days" for h in horizons)


def _ret(closes: list[float], n: int) -> float | None:
    return closes[-1] / closes[-1 - n] - 1 if len(closes) > n else None


def _volatility(closes: list[float]) -> float | None:
    if len(closes) < 21:
        return None
    daily = [closes[i] / closes[i - 1] - 1 for i in range(len(closes) - 20, len(closes))]
    return pstdev(daily) * math.sqrt(252)


def _pct(v: float | None) -> str:
    return f"{v:+.1%}" if v is not None else "n/a"


def ticker_table(conn: sqlite3.Connection, candidates: list[sqlite3.Row], as_of: str) -> str:
    lines = ["| symbol | name | close | $vol/day | 1w | 1m | mom 6-1 | trend | vol x | volat |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for c in candidates:
        closes = [r[0] for r in conn.execute(
            "SELECT close FROM daily_bars WHERE symbol = ? AND adjustment = 'all' AND date <= ? ORDER BY date",
            (c["symbol"], as_of))]
        name = conn.execute("SELECT name FROM assets WHERE symbol = ?", (c["symbol"],)).fetchone()
        name = (name[0] if name and name[0] else "")[:40].replace("|", "/")
        close = f"{closes[-1]:.2f}" if closes else "n/a"
        dv = f"${c['median_dollar_volume'] / 1e6:,.0f}M" if c["median_dollar_volume"] else "n/a"
        vol_x = f"{c['volume_ratio']:.2f}" if c["volume_ratio"] is not None else "n/a"
        volat = _volatility(closes)
        lines.append(f"| {c['symbol']} | {name} | {close} | {dv} | {_pct(_ret(closes, 5))} | {_pct(_ret(closes, 21))} "
                     f"| {_pct(c['momentum'])} | {_pct(c['trend'])} | {vol_x} | {f'{volat:.0%}' if volat else 'n/a'} |")
    return "\n".join(lines)


def _clean(text: str, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def news_block(news: list[dict], symbols: list[str], per_symbol: int = 3) -> str:
    by_symbol: dict[str, list[str]] = {s: [] for s in symbols}
    for item in news:
        for s in item.get("symbols") or []:
            if s in by_symbol and len(by_symbol[s]) < per_symbol:
                by_symbol[s].append(f"{item.get('created_at', '')[:10]} [{_clean(item.get('source'), 30)}] "
                                    f"{_clean(item.get('headline'), 200)}")
    out = []
    for s in symbols:
        out.append(f"{s}:")
        out.extend(f"  - {h}" for h in by_symbol[s]) if by_symbol[s] else out.append("  - (no headlines)")
    return "\n".join(out)


def build_prompt(template: str, *, now: datetime, session_date: str, horizons: list[str], table: str,
                 holdings: list[str], news: str, facts: str = "") -> str:
    held = ("Currently held by the agent (give these the same honest analysis; a low probability "
            "means the position will be sold): " + ", ".join(sorted(holdings))) if holdings else \
           "The agent currently holds none of these."
    parts = {"{{NOW}}": to_utc_iso(now), "{{SESSION_DATE}}": session_date, "{{HORIZON_LINES}}": horizon_lines(horizons),
             "{{TICKER_TABLE}}": table, "{{HOLDINGS}}": held, "{{NEWS}}": news,
             "{{FACTS}}": facts or "(not supplied today: look up what you need)"}
    for key, value in parts.items():
        template = template.replace(key, value)
    if "{{" in template:
        raise ValueError("unfilled placeholder in prompt template")
    return template


# Scored -2..+2 by Claude before it gives probabilities. Kept in claude_runs.raw_output, never traded on.
CHECKLIST = ("valuation", "growth", "financial_health", "price_trend", "news_and_catalysts", "sector_and_macro")


def output_schema(horizons: list[str]) -> dict:
    probs = {f"p_{h}": {"type": "number", "minimum": 0, "maximum": 1} for h in horizons}
    checklist = {name: {"type": "integer", "minimum": -2, "maximum": 2} for name in CHECKLIST}
    ticker = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string"},
            "thesis": {"type": "string"},
            "case_against": {"type": "string"},
            "main_risk": {"type": "string"},
            "sources": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
            "checklist": {"type": "object", "properties": checklist, "required": list(CHECKLIST),
                          "additionalProperties": False},
            **probs,
        },
        "required": ["symbol", "checklist", "thesis", "case_against", "main_risk", "sources", *probs],
        "additionalProperties": False,
    }
    return {"type": "object",
            "properties": {"market_view": {"type": "string"}, "tickers": {"type": "array", "items": ticker}},
            "required": ["market_view", "tickers"], "additionalProperties": False}


# --- calling claude -p --------------------------------------------------------------------------

def subprocess_env(token: str, base: dict[str, str] | None = None) -> dict[str, str]:
    """A minimal environment: PATH, HOME, locale and the subscription token. Nothing else."""
    base = os.environ if base is None else base
    env = {k: base[k] for k in ("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP") if k in base}
    env["LANG"] = "C.UTF-8"
    env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    for forbidden in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        env.pop(forbidden, None)
    return env


WEB_TOOLS = "WebSearch,WebFetch"


def claude_command(binary: str, model: str, schema: dict, effort: str, tools: str = WEB_TOOLS) -> list[str]:
    """`tools` is WEB_TOOLS for the daily research run and "" (no tools at all) for the weekend review."""
    cmd = [binary, "-p", "--model", model, "--output-format", "json", "--json-schema", json.dumps(schema),
           "--tools", tools]
    if tools:
        cmd += ["--allowedTools", tools]
    return cmd + ["--permission-mode", "dontAsk", "--no-session-persistence", "--strict-mcp-config", "--effort", effort]


@dataclass
class Attempt:
    status: str                 # ok, invalid, usage_limit, timeout, error
    output: dict | None = None  # structured_output when ok
    exit_code: int | None = None
    duration_s: float = 0.0
    input_tokens: int | None = None
    output_tokens: int | None = None
    error: str | None = None
    raw: str | None = None


def run_claude_once(cmd: list[str], prompt: str, env: dict[str, str], timeout: int,
                    runner: Callable = subprocess.run) -> Attempt:
    workdir = tempfile.mkdtemp(prefix="claude-run-")     # empty: no CLAUDE.md, no project settings
    started = time.monotonic()
    try:
        proc = runner(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                      timeout=timeout, cwd=workdir, env=env)
    except subprocess.TimeoutExpired:
        return Attempt("timeout", duration_s=time.monotonic() - started, error=f"no answer within {timeout}s")
    except OSError as e:
        return Attempt("error", duration_s=time.monotonic() - started, error=f"could not start claude: {e}")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    duration = time.monotonic() - started
    raw = proc.stdout or ""
    try:
        body = json.loads(raw)
    except ValueError:
        body = {}
    usage = body.get("usage") or {}
    tokens_in = sum(int(usage.get(k) or 0) for k in
                    ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")) or None
    attempt = Attempt("ok", exit_code=proc.returncode, duration_s=duration, input_tokens=tokens_in,
                      output_tokens=usage.get("output_tokens"), raw=raw[:200_000])
    text = f"{body.get('result', '')} {proc.stderr or ''}".lower()
    if proc.returncode != 0 or body.get("is_error") or not body:
        attempt.status = "usage_limit" if any(m in text for m in USAGE_LIMIT_MARKERS) else "error"
        attempt.error = (f"exit {proc.returncode}, is_error={body.get('is_error')}, subtype={body.get('subtype')}: "
                         f"{_clean(body.get('result') or proc.stderr, 300)}")
        return attempt
    if not isinstance(body.get("structured_output"), dict):
        attempt.status, attempt.error = "invalid", "structured_output missing"
        return attempt
    attempt.output = body["structured_output"]
    return attempt


# --- validating Claude's answer -----------------------------------------------------------------

def to_predictions(output: dict, groups: dict[str, str], horizons: list[str],
                   adjust: Callable[[str, str, float], float] = lambda symbol, horizon, p: p) -> list[PredictionIn]:
    """Turn Claude's JSON into validated predictions. Raises ValidationError on anything unexpected.

    `adjust` maps a raw probability to the adjusted one (portfolio D). Until calibration and lessons
    exist (step 8) it is the identity.
    """
    tickers = output.get("tickers")
    if not isinstance(tickers, list) or not tickers:
        raise ValidationError("no tickers in output")
    items: list[PredictionIn] = []
    for t in tickers:
        if not isinstance(t, dict):
            raise ValidationError("ticker entry is not an object")
        symbol = str(t.get("symbol", "")).strip().upper()
        thesis = _clean(t.get("thesis"), MAX_TEXT["thesis"])
        against = _clean(t.get("case_against"), MAX_TEXT["case_against"])
        if not against:
            raise ValidationError(f"{symbol}: case against is missing")
        sources = t.get("sources") if isinstance(t.get("sources"), list) else None
        for h in horizons:
            raw = t.get(f"p_{h}")
            items.append(PredictionIn(
                symbol=symbol, horizon=h, prob_raw=raw,
                prob_adjusted=adjust(symbol, h, raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else raw,
                reasoning=f"{thesis} | Against: {against}" if thesis else "",
                main_risk=_clean(t.get("main_risk"), MAX_TEXT["main_risk"]),
                candidate_group=groups.get(symbol, "unknown"),
                sources=[_clean(s, 500) for s in sources[:5]] if sources is not None else "missing"))
    validate(items, set(groups), horizons)
    missing = sorted(set(groups) - {i.symbol for i in items} - {"SPY"})
    if missing:
        log.warning("Claude skipped %d candidates: %s", len(missing), ", ".join(missing))
    return items


def record_attempt(conn: sqlite3.Connection, attempt: Attempt, *, number: int, trading_date: str, model: str,
                   data_as_of: datetime, created_at: datetime, note: str | None = None, purpose: str = "daily",
                   prompt_version: str = PROMPT_VERSION) -> int:
    cur = conn.execute(
        """INSERT INTO claude_runs (created_at, trading_date, purpose, attempt, model, prompt_version, lessons_version,
               data_as_of, status, exit_code, duration_s, input_tokens, output_tokens, error, raw_output)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (to_utc_iso(created_at), trading_date, purpose, number, model, prompt_version, LESSONS_VERSION_RAW,
         to_utc_iso(data_as_of), attempt.status, attempt.exit_code, round(attempt.duration_s, 1),
         attempt.input_tokens, attempt.output_tokens,
         "; ".join(x for x in (note, attempt.error) if x) or None, attempt.raw))
    conn.commit()
    return cur.lastrowid


def call_with_retries(conn: sqlite3.Connection, **kw):
    """Call Claude with at most `max_retries` retries; return (run id, parse(output), finished at)."""
    return call_repeatedly(conn, runs=1, **kw)[0]


def call_repeatedly(conn: sqlite3.Connection, *, runs: int, prompt: str, schema: dict,
                    parse: Callable[[dict], object], claude_cfg: dict, token: str, trading_date: str,
                    data_as_of: datetime, now: Callable[[], datetime], runner: Callable = subprocess.run,
                    note: str | None = None, purpose: str = "daily", prompt_version: str = PROMPT_VERSION,
                    tools: str = WEB_TOOLS) -> list[tuple[int, object, datetime]]:
    """Ask the same question until there are `runs` valid answers: [(run id, parse(output), finished at)].

    `parse` raises ValidationError on unusable output, which counts as a failed attempt. At most
    `max_retries` failures are retried in total. After that, or once a usage limit is hit, the answers
    so far are used; with no answer at all it raises AnalystSkipped. Nothing is invented on failure.
    """
    answers: list[tuple[int, object, datetime]] = []
    failures, started = 0, time.monotonic()
    cmd = claude_command(os.path.expanduser(claude_cfg["binary"]), claude_cfg["model"], schema, claude_cfg["effort"],
                         tools)
    env = subprocess_env(token)
    last_error, number = "", 0
    while len(answers) < runs and failures <= claude_cfg["max_retries"]:
        if answers and time.monotonic() - started > NO_NEW_RUN_AFTER_S:
            last_error = "out of time"
            break
        number += 1
        attempt = run_claude_once(cmd, prompt, env, claude_cfg["timeout_seconds"], runner)
        finished = now()
        parsed = None
        if attempt.status == "ok":
            try:
                parsed = parse(attempt.output)
            except ValidationError as e:
                attempt.status, attempt.error = "invalid", f"validation: {e}"[:1000]
        run_id = record_attempt(conn, attempt, number=number, trading_date=trading_date, model=claude_cfg["model"],
                                data_as_of=data_as_of, created_at=finished, note=note, purpose=purpose,
                                prompt_version=prompt_version)
        log.info("claude %s attempt %d: %s in %.0fs, tokens in=%s out=%s%s", purpose, number, attempt.status,
                 attempt.duration_s, attempt.input_tokens, attempt.output_tokens,
                 f" ({attempt.error})" if attempt.error else "")
        if attempt.status == "ok":
            answers.append((run_id, parsed, finished))
            continue
        failures += 1
        last_error = attempt.error or attempt.status
        if answers and attempt.status == "usage_limit":
            break
    if not answers:
        raise AnalystSkipped(f"no valid answer after {failures} attempts: {last_error}")
    if len(answers) < runs:
        log.warning("only %d of %d Claude runs succeeded; using those (%s)", len(answers), runs, last_error)
    return answers


def average(answers: list[tuple[int, list[PredictionIn], datetime]],
            adjust: Callable[[str, str, float], float]) -> tuple[list[PredictionIn], list[dict[int, float]]]:
    """One prediction per ticker and horizon: the mean of the runs that rated it. The words come from the
    run whose probability is closest to that mean. Also returns each prediction's {run id: probability}."""
    groups: dict[tuple[str, str], list[tuple[int, PredictionIn]]] = {}
    for run_id, items, _ in answers:
        for item in items:
            groups.setdefault((item.symbol, item.horizon), []).append((run_id, item))
    merged, samples = [], []
    for (symbol, horizon), found in groups.items():
        p = round(mean(i.prob_raw for _, i in found), 4)
        closest = min((i for _, i in found), key=lambda i: abs(i.prob_raw - p))
        merged.append(replace(closest, prob_raw=p, prob_adjusted=adjust(symbol, horizon, p)))
        samples.append({run_id: i.prob_raw for run_id, i in found})
    return merged, samples


def analyze(conn: sqlite3.Connection, *, prompt: str, schema: dict, groups: dict[str, str], horizons: list[str],
            claude_cfg: dict, token: str, trading_date: str, data_as_of: datetime,
            now: Callable[[], datetime], runner: Callable = subprocess.run, note: str | None = None,
            adjust: Callable[[str, str, float], float] = lambda symbol, horizon, p: p,
            prompt_version: str = PROMPT_VERSION,
            ) -> tuple[int, list[PredictionIn], datetime, list[dict[int, float]]]:
    """The daily research: asks `runs` times and averages. Returns (last run id, validated predictions,
    finished at, samples). `adjust` makes D's probability from the average."""
    answers = call_repeatedly(conn, runs=claude_cfg["runs"], prompt=prompt, schema=schema,
                              parse=lambda out: to_predictions(out, groups, horizons),
                              claude_cfg=claude_cfg, token=token, trading_date=trading_date, data_as_of=data_as_of,
                              now=now, runner=runner, note=note, prompt_version=prompt_version)
    items, samples = average(answers, adjust)
    run_id, _, finished = answers[-1]
    return run_id, validate(items, set(groups), horizons), finished, samples
