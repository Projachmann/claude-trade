"""Weekly report: a short Markdown file with the numbers that answer the project's questions.

- Does Claude add value?   Only if C beats B.
- Does learning add value? Only if D beats C.
- Does Claude rank tickers better than plain rules? Only if E beats B.

It says plainly when there is too little data, which will be the case for months.
"""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta

from . import lessons, portfolios as pf, scoring

# Below these, no conclusion is drawn (and the report says so).
MIN_TRADING_DAYS_FOR_PORTFOLIO_VERDICT = 120
MIN_RESOLVED_FOR_SKILL_VERDICT = 300
MIN_DATES_FOR_SKILL_VERDICT = 40
MIN_PERIODS_FOR_RANKING_VERDICT = 40


def _pct(v, spec="+.2%"):
    return format(v, spec) if v is not None else "n/a"


def portfolio_section(conn: sqlite3.Connection, start_balance: float, week_start: str) -> list[str]:
    lines = ["## Portfolios (after 0.10% costs per side)", "",
             "| | equity | return | vs. A | drawdown now | max drawdown | trades this week | costs paid |",
             "|---|---|---|---|---|---|---|---|"]
    equity = {}
    for p in pf.PORTFOLIOS:
        if not pf.is_started(conn, p):
            lines.append(f"| {p} | not started | | | | | | |")
            continue
        row = conn.execute("SELECT equity FROM portfolio_values WHERE portfolio = ? ORDER BY date DESC LIMIT 1",
                           (p,)).fetchone()
        equity[p] = row[0] if row else start_balance
    a_ret = equity["A"] / start_balance - 1 if "A" in equity else None
    for p, eq in equity.items():
        ret = eq / start_balance - 1
        cur, worst = pf.drawdown(conn, p)
        trades = conn.execute("SELECT COUNT(*) FROM planned_trades WHERE portfolio = ? AND status = 'filled' "
                              "AND trade_date >= ?", (p, week_start)).fetchone()[0]
        costs = conn.execute("SELECT COALESCE(SUM(cost), 0) FROM ledger WHERE portfolio = ?", (p,)).fetchone()[0]
        vs_a = _pct(ret - a_ret) if a_ret is not None and p != "A" else "-"
        lines.append(f"| {p} | ${eq:.2f} | {_pct(ret)} | {vs_a} | {_pct(cur)} | {_pct(worst)} | {trades} | ${costs:.2f} |")
    days = conn.execute("SELECT COUNT(DISTINCT date) FROM portfolio_values").fetchone()[0]
    lines += ["", f"Trading days measured: {days}."]
    if days < MIN_TRADING_DAYS_FOR_PORTFOLIO_VERDICT:
        lines.append(f"**Too little data for a conclusion** about A-E (fewer than "
                     f"{MIN_TRADING_DAYS_FOR_PORTFOLIO_VERDICT} trading days). Differences so far are mostly noise.")
    elif all(p in equity for p in "BCDE"):
        lines.append(f"C {'beats' if equity['C'] > equity['B'] else 'does not beat'} B, and D "
                     f"{'beats' if equity['D'] > equity['C'] else 'does not beat'} C so far. "
                     f"E {'beats' if equity['E'] > equity['B'] else 'does not beat'} B. "
                     "A few good months are not proof of an edge.")
    return lines


def skill_section(conn: sqlite3.Connection, horizons: list[str]) -> list[str]:
    lines = ["## Prediction skill (Brier score, lower is better)", "",
             "Base = always predicting the base rate known at the time. Skill > 0 means better than the base.", "",
             "| horizon | resolved | dates | beat rate | Brier C (raw) | Brier D (adjusted) | Brier base | skill C | skill D |",
             "|---|---|---|---|---|---|---|---|---|"]
    total_n = total_dates = 0
    for r in scoring.brier_table(conn, horizons):
        if not r["n"]:
            lines.append(f"| {r['horizon']} | 0 | 0 | | | | | | |")
            continue
        total_n += r["n"]
        total_dates = max(total_dates, r["dates"])
        lines.append(f"| {r['horizon']} | {r['n']} | {r['dates']} | {r['beat_rate']:.0%} | {r['brier_raw']:.4f} | "
                     f"{r['brier_adjusted']:.4f} | {r['brier_base']:.4f} | {_pct(r['skill_raw'], '+.1%')} | "
                     f"{_pct(r['skill_adjusted'], '+.1%')} |")
    lines.append("")
    by_group = []
    for g in ("screener", "control", "holding"):
        rows = [r for r in scoring.brier_table(conn, horizons, groups=(g,)) if r["n"]]
        n = sum(r["n"] for r in rows)
        if n:
            brier = sum(r["brier_raw"] * r["n"] for r in rows) / n
            base = sum(r["brier_base"] * r["n"] for r in rows) / n
            by_group.append(f"{g}: Brier {brier:.4f} vs base {base:.4f} (n={n})")
    if by_group:
        lines += ["By group (all horizons, raw): " + "; ".join(by_group) + ".", ""]
    if total_n < MIN_RESOLVED_FOR_SKILL_VERDICT or total_dates < MIN_DATES_FOR_SKILL_VERDICT:
        lines.append(f"**Too little data for a conclusion** about skill ({total_n} resolved predictions, at most "
                     f"{total_dates} dates per horizon). Same-day predictions are not independent, so the number of "
                     "dates matters more than the number of predictions.")
    return lines


def ranking_section(conn: sqlite3.Connection, horizons: list[str]) -> list[str]:
    lines = ["## Ranking skill (did higher-rated tickers return more?)", "",
             "Correlation: +1 = perfect order, 0 = no skill, below 0 = worse than chance. Top 5 minus rest: average "
             "return difference between Claude's 5 highest-rated tickers and the others, before costs.", "",
             "| horizon | runs | independent periods | rank correlation | runs above 0 | top 5 minus rest |",
             "|---|---|---|---|---|---|"]
    enough = []
    for r in scoring.ranking_table(conn, horizons):
        if not r["runs"]:
            lines.append(f"| {r['horizon']} | 0 | 0 | | | |")
            continue
        lines.append(f"| {r['horizon']} | {r['runs']} | {r['independent']} | {r['correlation']:+.3f} | "
                     f"{r['positive']:.0%} | {_pct(r['spread'])} |")
        if r["independent"] >= MIN_PERIODS_FOR_RANKING_VERDICT:
            enough.append(r["horizon"])
    lines.append("")
    if enough:
        lines.append(f"Only these horizons have enough data to read anything into: {', '.join(enough)}.")
    else:
        lines.append(f"**Too little data for a conclusion** about ranking (no horizon has "
                     f"{MIN_PERIODS_FOR_RANKING_VERDICT} independent periods yet).")
    return lines


def calibration_section(conn: sqlite3.Connection) -> list[str]:
    rows = scoring.calibration(conn)
    lines = ["## Calibration (raw probabilities, all horizons)", ""]
    if not rows:
        return lines + ["No resolved predictions yet."]
    lines += ["| stated | n | mean stated | happened |", "|---|---|---|---|"]
    lines += [f"| {b['low']:.1f}-{b['high']:.1f} | {b['n']} | {b['mean_prob']:.0%} | {b['observed']:.0%} |" for b in rows]
    return lines


def activity_section(conn: sqlite3.Connection, week_start: str, sessions: list[date]) -> list[str]:
    lines = ["## This week", ""]
    filled = conn.execute("SELECT * FROM planned_trades WHERE status = 'filled' AND trade_date >= ? "
                          "ORDER BY trade_date, portfolio", (week_start,)).fetchall()
    skipped = conn.execute("SELECT * FROM planned_trades WHERE status = 'skipped' AND trade_date >= ? "
                           "ORDER BY trade_date, portfolio", (week_start,)).fetchall()
    lines.append(f"**Trades:** {len(filled)} filled, {len(skipped)} skipped.")
    for t in filled:
        lines.append(f"- {t['trade_date']} {t['portfolio']} {t['side']} {t['symbol']} {t['fill_qty']:.4g} @ "
                     f"{t['fill_price']:.2f} ({t['reason']})")
    for t in skipped:
        lines.append(f"- skipped: {t['trade_date']} {t['portfolio']} {t['side']} {t['symbol']}: {t['skip_reason']}")
    real = conn.execute("SELECT * FROM orders WHERE portfolio = 'D' AND trade_date >= ? ORDER BY created_at",
                        (week_start,)).fetchall()
    if real:
        lines.append(f"\n**Real Alpaca orders (D):** {len(real)}")
        lines += [f"- {o['trade_date']} {o['side']} {o['symbol']}: {o['status']}"
                  + (f", {o['filled_qty']:.4g} @ {o['filled_avg_price']:.2f}" if o["filled_qty"] else "")
                  + (f" ({o['error']})" if o["error"] else "") for o in real]

    with_preds = {r[0] for r in conn.execute(
        "SELECT DISTINCT r.trading_date FROM claude_runs r JOIN predictions p ON p.claude_run_id = r.id")}
    missing = [d.isoformat() for d in sessions if d.isoformat() not in with_preds]
    lines.append(f"\n**Days without saved predictions:** {', '.join(missing) if missing else 'none'}.")

    usage = conn.execute("""SELECT purpose, COUNT(*), SUM(status = 'ok'), COALESCE(SUM(duration_s), 0),
                                   COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0)
                            FROM claude_runs WHERE created_at >= ? GROUP BY purpose""", (week_start,)).fetchall()
    lines.append("\n**Claude usage:** " + ("; ".join(
        f"{u[0]}: {u[1]} attempts ({u[2]} ok), {u[3] / 60:.0f} min, {u[4]:,} tokens in, {u[5]:,} out" for u in usage)
        or "no runs") + ".")

    failed = conn.execute("SELECT job, run_key, started_at, message FROM job_runs WHERE status = 'failed' "
                          "AND started_at >= ? ORDER BY started_at", (week_start,)).fetchall()
    bad_runs = conn.execute("SELECT trading_date, purpose, status, error FROM claude_runs WHERE status != 'ok' "
                            "AND created_at >= ? ORDER BY id", (week_start,)).fetchall()
    lines.append(f"\n**Errors:** {len(failed)} failed jobs, {len(bad_runs)} failed Claude attempts.")
    lines += [f"- job {f['job']} at {f['started_at'][:16]}: {f['message'] or 'failed'}" for f in failed]
    lines += [f"- Claude {r['purpose']} for {r['trading_date']}: {r['status']} ({(r['error'] or '')[:150]})"
              for r in bad_runs]
    return lines


def lessons_section(conn: sqlite3.Connection, week_start: str) -> list[str]:
    lines = ["## Lessons", ""]
    events = conn.execute("""SELECT e.status, e.lesson_id, e.note, e.n, e.brier_without, e.brier_with, l.rule
                             FROM lesson_events e JOIN lessons l ON l.id = e.lesson_id
                             WHERE e.at >= ? ORDER BY e.id""", (week_start,)).fetchall()
    names = {"candidate": "proposed", "active": "activated", "rejected": "rejected", "retired": "retired"}
    if not events:
        lines.append("No lessons proposed, activated, rejected or retired this week.")
    for e in events:
        extra = (f" (n={e['n']}, Brier {e['brier_with']:.4f} with vs {e['brier_without']:.4f} without)"
                 if e["brier_with"] is not None else "")
        lines.append(f"- {names.get(e['status'], e['status'])} #{e['lesson_id']}: {e['rule']}{extra}")
    lines.append(f"\nActive lessons: {len(lessons.load(conn, 'active'))} (max 15).")
    return lines


def build(conn: sqlite3.Connection, *, today: date, sessions: list[date], horizons: list[str], start_balance: float,
          stop_reason: str | None, real_account: dict | None) -> str:
    week_start = (today - timedelta(days=7)).isoformat()
    lines = [f"# Weekly report, {today.isoformat()}", "",
             f"Covers {week_start} to {today.isoformat()}. Paper trading only; forward results only."]
    if stop_reason:
        lines += ["", f"**TRADING IS STOPPED** (STOP file): {stop_reason.strip()[:500]}"]
    if real_account:
        lines += ["", f"Alpaca paper account (D): equity ${float(real_account['equity']):.2f}, "
                      f"cash ${float(real_account['cash']):.2f}."]
    for section in (portfolio_section(conn, start_balance, week_start), skill_section(conn, horizons),
                    ranking_section(conn, horizons), calibration_section(conn),
                    activity_section(conn, week_start, sessions), lessons_section(conn, week_start)):
        lines += [""] + section
    return "\n".join(lines) + "\n"
