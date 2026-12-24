"""Command line: python -m agent <command>."""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import analyst, backup, db, facts, lessons, market, notify, orders, portfolios, predictions, report, review, scoring, screener, trader
from .alpaca import AlpacaClient, AlpacaError, OrdersBlocked, make_client_order_id
from .config import ConfigError, load_settings, stop_file_present
from .lock import AlreadyRunning, run_lock
from .log import setup_logging
from .timeutil import parse_utc_iso, to_new_york, to_utc_iso, utc_now

MANUAL_ORDER_MAX_USD = 5.0   # hand-made test orders stay tiny


def make_client(settings) -> AlpacaClient:
    return AlpacaClient(settings.secret("ALPACA_API_KEY_ID"), settings.secret("ALPACA_API_SECRET_KEY"),
                        stop_check=lambda: stop_file_present(settings.root))


def cmd_check(settings, log, args) -> int:
    """Load settings, run the guards, open the database. Sends nothing anywhere."""
    conn = db.connect(settings.db_path)
    log.info("config ok, model=%s", settings.config["claude"]["model"])
    log.info("database %s at schema version %d", settings.db_path, db.schema_version(conn))
    for name, present in settings.secret_status().items():
        log.info("secret %-24s %s", name, "set" if present else "MISSING")
    log.info("STOP file: %s", "PRESENT, orders blocked" if stop_file_present(settings.root) else "absent")
    conn.close()
    return 0


def cmd_account(settings, log, args) -> int:
    """Read-only overview of the paper account, market clock and the next sessions."""
    client = make_client(settings)
    acct = client.get_account()
    log.info("account status=%s cash=%s equity=%s buying_power=%s multiplier=%s",
             acct["status"], acct["cash"], acct["equity"], acct["buying_power"], acct.get("multiplier"))
    log.info("blocks: trading_blocked=%s account_blocked=%s trade_suspended_by_user=%s",
             acct.get("trading_blocked"), acct.get("account_blocked"), acct.get("trade_suspended_by_user"))
    clock = client.get_clock()
    log.info("market open=%s next_open=%s next_close=%s", clock["is_open"], clock["next_open"], clock["next_close"])
    today = to_new_york(utc_now()).date()
    for day in client.get_calendar(today, today + timedelta(days=7)):
        log.info("session %s  %s -> %s", day["date"], day.get("core_start"), day.get("core_end"))
    for pos in client.list_positions():
        log.info("position %s qty=%s value=%s pl=%s", pos["symbol"], pos["qty"], pos["market_value"],
                 pos["unrealized_pl"])
    return 0


def cmd_order(settings, log, args) -> int:
    """One hand-made market order, for testing. Use --dry-run first."""
    symbol, side = args.symbol.upper(), args.side
    if args.all == (args.notional is not None) or (args.all and side != "sell"):
        log.error("give --notional for a buy or sell, or --all to sell a whole position")
        return 1
    notional = round(args.notional, 2) if args.notional is not None else None
    if notional is not None and not (settings.config["risk"]["min_order_usd"] <= notional <= MANUAL_ORDER_MAX_USD):
        log.error("manual orders must be between $%.2f and $%.2f", settings.config["risk"]["min_order_usd"],
                  MANUAL_ORDER_MAX_USD)
        return 1
    if stop_file_present(settings.root):
        log.error("STOP file present: no new orders")
        return 1

    client = make_client(settings)
    asset = client.get_asset(symbol)
    if asset["status"] != "active" or not asset["tradable"] or not asset["fractionable"]:
        log.error("%s is not active, tradable and fractionable: %s", symbol,
                  {k: asset[k] for k in ("status", "tradable", "fractionable")})
        return 1
    acct = client.get_account()
    if acct.get("trading_blocked") or acct.get("account_blocked") or acct.get("trade_suspended_by_user"):
        log.error("account blocks trading")
        return 1
    qty = None
    if args.all:
        held = {p["symbol"]: float(p["qty"]) for p in client.list_positions()}
        qty = held.get(symbol)
        if not qty:
            log.error("no %s position to sell", symbol)
            return 1
    if side == "buy" and float(acct["cash"]) < notional:
        log.error("not enough cash: %s < %.2f", acct["cash"], notional)
        return 1
    trade = client.get_latest_trades([symbol]).get(symbol, {})
    clock = client.get_clock()
    trade_date = to_new_york(utc_now()).date().isoformat()
    cid = make_client_order_id(trade_date, "manual", symbol, side)

    log.info("plan: %s %s of %s, market/day, client_order_id=%s", side,
             f"${notional:.2f}" if notional is not None else f"all {qty:g} shares", symbol, cid)
    log.info("last IEX trade %s at %s", trade.get("p"), trade.get("t"))
    if clock["is_open"]:
        log.info("market is open: the order fills now")
    else:
        log.info("market is closed: Alpaca queues the order for the next open, %s", clock["next_open"])
    if args.dry_run:
        log.info("dry run: nothing sent")
        return 0

    conn = db.connect(settings.db_path)
    is_new = orders.record_planned(conn, client_order_id=cid, trade_date=trade_date, portfolio="manual",
                                   symbol=symbol, side=side, notional=notional, qty=qty,
                                   reason="manual test order")
    if not is_new:
        log.info("order %s already recorded today; checking Alpaca instead of resending", cid)
    try:
        order = client.submit_order(symbol=symbol, side=side, notional=notional, qty=qty, client_order_id=cid)
    except (AlpacaError, OrdersBlocked) as e:
        orders.record_error(conn, cid, str(e))
        log.error("order failed: %s", e)
        return 1
    orders.record_alpaca_order(conn, order)
    log.info("%s: alpaca id=%s status=%s", "sent" if is_new else "existing order", order["id"], order["status"])
    return 0


def cmd_order_status(settings, log, args) -> int:
    """Refresh one order from Alpaca and store its status and fill."""
    client = make_client(settings)
    order = client.get_order_by_client_id(args.client_order_id)
    if order is None:
        log.error("Alpaca has no order %s", args.client_order_id)
        return 1
    conn = db.connect(settings.db_path)
    orders.record_alpaca_order(conn, order)
    log.info("%s: status=%s filled_qty=%s avg_price=%s filled_at=%s", args.client_order_id, order["status"],
             order.get("filled_qty"), order.get("filled_avg_price"), order.get("filled_at"))
    return 0


def cmd_screen(settings, log, args) -> int:
    """Screen the universe as of the last completed session and print the candidates."""
    client = make_client(settings)
    session = market.recent_complete_session(client, utc_now())
    # Holdings: the real paper account for now; the simulated portfolios join in step 6.
    conn = db.connect(settings.db_path)
    holdings = agent_holdings(client, conn)
    started = time.monotonic()
    screen_id = screener.run_screen(client, conn, settings.config, session, holdings)
    row = conn.execute("SELECT * FROM screens WHERE id = ?", (screen_id,)).fetchone()
    log.info("screen %d for %s (data as of %s): %d in universe, %d eligible, seed %d, %.0fs",
             screen_id, row["trade_date"], row["data_as_of"], row["universe_count"], row["eligible_count"],
             row["seed"], time.monotonic() - started)
    print(f"\n{'group':9} {'rank':>4} {'symbol':7} {'score':>6} {'close':>9} {'$vol(M)':>8} "
          f"{'mom':>7} {'trend':>7} {'vol x':>6}")
    for c in screener.candidates(conn, screen_id):
        def fmt(v, spec):
            return format(v, spec) if v is not None else "-"
        print(f"{c['candidate_group']:9} {fmt(c['rank'], '4d'):>4} {c['symbol']:7} {fmt(c['score'], '6.3f'):>6} "
              f"{fmt(c['last_close'], '9.2f'):>9} {fmt(c['median_dollar_volume'] and c['median_dollar_volume'] / 1e6, '8.0f'):>8} "
              f"{fmt(c['momentum'], '+7.1%'):>7} {fmt(c['trend'], '+7.1%'):>7} {fmt(c['volume_ratio'], '6.2f'):>6}")
    return 0


def resolve_all(client, conn, now) -> tuple[int, int]:
    """Record reference prices and outcomes that have become available. Safe to run any time."""
    oldest = conn.execute(
        """SELECT MIN(created_at) FROM predictions p
           WHERE NOT EXISTS (SELECT 1 FROM prediction_outcomes o WHERE o.prediction_id = p.id)""").fetchone()[0]
    if oldest is None:
        return 0, 0
    start = to_new_york(parse_utc_iso(oldest)).date() - timedelta(days=7)
    sessions = market.sessions_between(client, start, to_new_york(now).date() + timedelta(days=7))
    prices = scoring.Prices(client, now)
    return (scoring.record_references(conn, prices, sessions, now),
            scoring.resolve_due(conn, prices, sessions, now))


def cmd_resolve(settings, log, args) -> int:
    conn = db.connect(settings.db_path)
    refs, outcomes = resolve_all(make_client(settings), conn, utc_now())
    log.info("recorded %d reference prices and %d outcomes", refs, outcomes)
    return 0


def print_scores(conn, horizons) -> None:
    print(f"\n{'horizon':7} {'n':>5} {'dates':>5} {'beat%':>6} {'Brier C':>8} {'Brier D':>8} {'base':>7} "
          f"{'skill C':>8} {'skill D':>8}")
    for r in scoring.brier_table(conn, horizons):
        if not r["n"]:
            print(f"{r['horizon']:7} {0:>5} {0:>5}   (no resolved predictions yet)")
            continue
        print(f"{r['horizon']:7} {r['n']:>5} {r['dates']:>5} {r['beat_rate']:>6.0%} {r['brier_raw']:>8.4f} "
              f"{r['brier_adjusted']:>8.4f} {r['brier_base']:>7.4f} {r['skill_raw']:>+8.1%} {r['skill_adjusted']:>+8.1%}")
    print("\nRanking (did higher-rated tickers return more? correlation 0 = no skill):")
    print(f"{'horizon':7} {'runs':>5} {'indep.':>6} {'corr':>7} {'top5-rest':>10}")
    for r in scoring.ranking_table(conn, horizons):
        if r["runs"]:
            print(f"{r['horizon']:7} {r['runs']:>5} {r['independent']:>6} {r['correlation']:>+7.3f} {r['spread']:>+10.2%}")
        else:
            print(f"{r['horizon']:7} {0:>5} {0:>6}   (no resolved runs yet)")
    print("\nCalibration (raw probabilities, all horizons):")
    print(f"{'bucket':>11} {'n':>5} {'said':>6} {'happened':>9}")
    for b in scoring.calibration(conn):
        print(f"{b['low']:.1f} - {b['high']:.1f} {b['n']:>5} {b['mean_prob']:>6.0%} {b['observed']:>9.0%}")
    print("\nSkill > 0 means better than always predicting the base rate. Small samples prove nothing.")


def cmd_scores(settings, log, args) -> int:
    print_scores(db.connect(settings.db_path), settings.config["predictions"]["horizons"])
    return 0


def cmd_analyze(settings, log, args) -> int:
    """Screen (if not done yet), ask Claude, validate, and save the predictions. Never places orders."""
    cfg = settings.config
    client = make_client(settings)
    conn = db.connect(settings.db_path)
    started = utc_now()
    session = market.recent_complete_session(client, started)
    if not args.no_save and not args.show_prompt:
        # Safe to run twice: one saved run per session, and no new attempts once the day was skipped.
        if todays_predictions(conn, session.date.isoformat()):
            log.info("predictions for %s are already saved; not asking Claude again", session.date)
            return 0
        failed = conn.execute("""SELECT COUNT(*) FROM claude_runs WHERE trading_date = ? AND purpose = 'daily'
                                 AND status != 'ok' AND (error IS NULL OR error NOT LIKE 'no-save%')""",
                              (session.date.isoformat(),)).fetchone()[0]
        if failed >= cfg["claude"]["max_retries"] + 1:
            log.info("%s was already skipped after %d failed attempts; not retrying", session.date, failed)
            return 1
    holdings = agent_holdings(client, conn)
    screen_id = screener.run_screen(client, conn, cfg, session, holdings)
    # SPY is the benchmark: never asked about (it cannot beat itself).
    candidates = [c for c in screener.candidates(conn, screen_id) if c["symbol"] != predictions.BENCHMARK]
    groups = {c["symbol"]: c["candidate_group"] for c in candidates}
    symbols = list(groups)

    news_start = started - timedelta(days=cfg["claude"]["news_days"])
    news = client.get_news(symbols, news_start, started, max_items=150) if cfg["claude"]["news_days"] else []
    template = (settings.root / "prompts" / f"{analyst.PROMPT_VERSION}.md").read_text(encoding="utf-8")
    horizons = cfg["predictions"]["horizons"]
    contact = settings.secrets.get("SEC_CONTACT", "")
    company_facts = facts.block(conn, symbols, contact, session.date.isoformat())
    prompt_version = analyst.PROMPT_VERSION + ("+sec" if company_facts else "")   # scored apart if it matters
    log.info("company facts from SEC filings: %s", "included" if company_facts else "not included")
    prompt = analyst.build_prompt(
        template, now=started, session_date=session.date.isoformat(), horizons=horizons,
        table=analyst.ticker_table(conn, candidates, session.date.isoformat()),
        holdings=[s for s in holdings if s in groups], news=analyst.news_block(news, symbols),
        facts=company_facts)
    if args.show_prompt:
        print(prompt)
        return 0
    log.info("asking %s about %d tickers x %d horizons (prompt %d chars)", cfg["claude"]["model"], len(symbols),
             len(horizons), len(prompt))
    # D's probability = raw -> calibration -> active lessons, all in code (Claude never sees lessons).
    contexts = {c["symbol"]: {"group": c["candidate_group"], "momentum": c["momentum"], "trend": c["trend"],
                              "volume_ratio": c["volume_ratio"]} for c in candidates}
    adjuster = lessons.Adjuster(conn, cfg, to_utc_iso(started), contexts, horizons)
    log.info("adjustments for D: %s", adjuster.version)
    try:
        run_id, items, finished, samples = analyst.analyze(
            conn, prompt=prompt, schema=analyst.output_schema(horizons), groups=groups, horizons=horizons,
            claude_cfg=cfg["claude"], token=settings.secret("CLAUDE_CODE_OAUTH_TOKEN"),
            trading_date=session.date.isoformat(), data_as_of=started, now=utc_now, adjust=adjuster,
            prompt_version=prompt_version,
            note="no-save dry run: predictions not stored" if args.no_save else None)
    except analyst.AnalystSkipped as e:
        log.error("day skipped: %s", e)
        return 1

    print(f"\n{'symbol':7} {'group':9} " + " ".join(f"{h:>5}" for h in horizons) + "  thesis")
    for sym in symbols:
        row = {i.horizon: i for i in items if i.symbol == sym}
        if row:
            first = next(iter(row.values()))
            print(f"{sym:7} {groups[sym]:9} " + " ".join(f"{row[h].prob_raw:>5.2f}" for h in horizons)
                  + f"  {first.reasoning[:110]}")
    if args.no_save:
        log.info("--no-save: %d predictions NOT stored (Claude run %d logged)", len(items), run_id)
        return 0
    sessions = market.sessions_between(client, session.date, (finished + timedelta(days=3700)).date())
    ids = predictions.save(conn, claude_run_id=run_id, created_at=finished, data_as_of=started,
                           model=cfg["claude"]["model"], prompt_version=prompt_version,
                           lessons_version=adjuster.version, items=items, sessions=sessions)
    predictions.save_samples(conn, ids, samples)
    adjuster.record(conn, ids, [(i.symbol, i.horizon) for i in items])
    log.info("saved %d predictions (ids %d-%d)", len(ids), ids[0], ids[-1])
    return 0


def agent_holdings(client, conn) -> list[str]:
    """Symbols Claude must re-examine: real Alpaca positions plus simulated C and D holdings."""
    return sorted({p["symbol"] for p in client.list_positions()} | portfolios.all_holdings(conn))


def todays_predictions(conn, as_of: str) -> dict:
    """(symbol, horizon) -> prediction row from the latest saved, successful Claude run for `as_of`."""
    run = conn.execute("""SELECT MAX(r.id) FROM claude_runs r WHERE r.trading_date = ? AND r.status = 'ok'
                          AND EXISTS (SELECT 1 FROM predictions p WHERE p.claude_run_id = r.id)""", (as_of,)).fetchone()[0]
    if run is None:
        return {}
    return {(r["symbol"], r["horizon"]): r for r in
            conn.execute("SELECT * FROM predictions WHERE claude_run_id = ?", (run,))}


def cmd_plan(settings, log, args) -> int:
    """After the close: value the portfolios and plan the next session's trades (A-E)."""
    cfg = settings.config
    client = make_client(settings)
    conn = db.connect(settings.db_path)
    now = utc_now()
    session = market.recent_complete_session(client, now)
    as_of = session.date.isoformat()
    screen = screener.existing_screen(conn, session.date)
    if screen is None:
        log.error("no screen for %s yet: run `analyze` first", as_of)
        return 1
    sessions = market.sessions_between(client, session.date, session.date + timedelta(days=500))
    trade_session = next(s for s in sessions if s.date > session.date)

    if not args.dry_run:
        started = portfolios.start(conn, trade_session.date.isoformat(), cfg["general"]["start_balance"])
        if started:
            log.warning("measurement period starts: portfolios %s opened with $%.2f each for %s",
                        ", ".join(started), cfg["general"]["start_balance"], trade_session.date)
        held = sorted({s for p in portfolios.PORTFOLIOS for s in portfolios.positions(conn, p)})
        if held:
            first = conn.execute("SELECT MIN(entry_date) FROM position_meta").fetchone()[0] or as_of
            notes = portfolios.apply_corporate_actions(conn, client.get_corporate_actions(held, first, as_of), as_of)
            for n in notes:
                log.info("corporate action applied: %s", n)
        values = portfolios.snapshot(conn, as_of)
        log.info("equity at the %s close: %s", as_of, ", ".join(f"{p} ${v:.2f}" for p, v in values.items()))
    elif not all(portfolios.is_started(conn, p) for p in portfolios.PORTFOLIOS):
        log.info("dry run: some portfolios not started yet; planning as if each of those had $%.2f", cfg["general"]["start_balance"])
        portfolios.start(conn, trade_session.date.isoformat(), cfg["general"]["start_balance"], commit=False)

    preds = todays_predictions(conn, as_of)
    if not preds:
        log.warning("no saved Claude predictions for %s: C, D and E only sell expired positions today", as_of)
    ranking = screener.top_ranked(conn, screen["id"], portfolios.HOLD_TOP)
    inputs = portfolios.DayInputs(as_of=as_of, trade_session=trade_session, sessions=sessions, ranking=ranking,
                                  also_hold=screener.duplicates_of(conn, screen["id"], ranking), predictions=preds)
    plans = portfolios.plan_day(conn, inputs, cfg)

    print(f"\nPlans for {trade_session.date} ({'DRY RUN, nothing saved' if args.dry_run else 'saved'}):")
    for p in plans:
        amount = f"${p.notional:.2f}" if p.notional else "all"
        print(f"  {p.portfolio} {p.side:4} {p.symbol:6} {amount:>8}  {p.reason}")
    if not plans:
        print("  nothing to do (doing nothing is a valid result)")
    for portfolio, sym, why in inputs.skipped:
        print(f"  {portfolio} skip {sym:6} {why}")
    if args.dry_run:
        conn.rollback()
        return 0
    added = portfolios.save_plans(conn, plans, trade_session.date.isoformat())
    log.info("saved %d new planned trades for %s", added, trade_session.date)
    return 0


def cmd_execute(settings, log, args) -> int:
    """In the session, after the open delay: check prices, fill A-E in the simulation, send D to Alpaca."""
    cfg = settings.config
    client = make_client(settings)
    conn = db.connect(settings.db_path)
    now = utc_now()
    today = to_new_york(now).date()
    sessions = market.sessions_between(client, today - timedelta(days=10), today + timedelta(days=500))
    session = next((s for s in sessions if s.date == today), None)
    if session is None:
        log.info("%s is not a trading day: nothing to execute", today)
        return 0
    if not (session.open + timedelta(minutes=cfg["risk"]["order_delay_minutes"]) <= now
                               < session.close - timedelta(minutes=5)):
        log.error("not inside today's trading window (open + %d min until 5 min before the close)",
                  cfg["risk"]["order_delay_minutes"])
        return 1
    as_of = max(s.date for s in sessions if s.date < today).isoformat()
    report = trader.execute(conn, client, cfg, settings.root, session, as_of, sessions, now, dry_run=args.dry_run)
    title = "DRY RUN (nothing filled or sent)" if args.dry_run else "Executed"
    print(f"\n{title} for {today}:")
    for line in report.sim_filled:
        print(f"  sim  ok    {line}")
    for line in report.sim_skipped:
        print(f"  sim  skip  {line}")
    for line in report.real_sent:
        print(f"  real sent  {line}")
    for line in report.real_skipped:
        print(f"  real skip  {line}")
    for c in report.closed:
        print(f"  closed D {c['symbol']}: {c['return']:+.2%} ({c['reason']})")
        if not args.dry_run:
            notify.closed_position(settings.secrets.get("NTFY_TOPIC", ""), c["symbol"], c["return"], c["reason"])
    for line in report.problems:
        log.error("problem: %s", line)
    return 1 if report.problems else 0


def cmd_daily(settings, log, args) -> int:
    """The after-close job: resolve due predictions, ask Claude, plan the next session.
    Each part is safe to run twice. A failed Claude run does not stop planning (A and B still trade)."""
    status = 0
    try:
        cmd_resolve(settings, log, args)
    except Exception as e:      # scoring must never block the day's predictions and plans
        log.exception("resolve failed: %s", e)
        status = 1
    analyze_args = argparse.Namespace(no_save=False, show_prompt=False)
    if cmd_analyze(settings, log, analyze_args) != 0:
        log.warning("analysis did not produce predictions; planning without them")
        status = 1
    plan_args = argparse.Namespace(dry_run=False)
    if cmd_plan(settings, log, plan_args) != 0:
        status = 1
    try:
        notify.daily_summary(db.connect(settings.db_path), settings.secrets.get("NTFY_TOPIC", ""),
                             to_new_york(utc_now()).date(), ok=status == 0)
    except Exception as e:      # a summary must never make a good run fail
        log.exception("evening summary not sent: %s", e)
    return status


def cmd_review(settings, log, args) -> int:
    """Weekend review: update lesson statuses from new evidence, then (with enough data) ask Claude
    for new lesson candidates. Writes lessons.md."""
    cfg = settings.config
    client = make_client(settings)
    conn = db.connect(settings.db_path)
    now = utc_now()
    resolve_all(client, conn, now)
    for change in lessons.update_statuses(conn, cfg):
        log.info("lesson %s", change)
    status = 0
    n = review.resolved_count(conn)
    if n < cfg["lessons"]["review_min_resolved"]:
        log.info("only %d resolved predictions (< %d): too little data for a review; no Claude call", n,
                 cfg["lessons"]["review_min_resolved"])
    else:
        template = (settings.root / "prompts" / f"{review.PROMPT_VERSION}.md").read_text(encoding="utf-8")
        prompt = review.build_prompt(template, conn, now=now, horizons=cfg["predictions"]["horizons"], cfg=cfg)
        if args.show_prompt:
            print(prompt)
            return 0
        lc = cfg["lessons"]
        session = market.recent_complete_session(client, now)
        try:
            run_id, (summary, proposals), _ = analyst.call_with_retries(
                conn, prompt=prompt, schema=review.output_schema(lc["max_proposals"]),
                parse=lambda out: review.parse(out, lc["max_proposals"], lc["max_shift"]),
                claude_cfg=cfg["claude"], token=settings.secret("CLAUDE_CODE_OAUTH_TOKEN"),
                trading_date=session.date.isoformat(), data_as_of=now, now=utc_now, purpose="review",
                prompt_version=review.PROMPT_VERSION, tools="")
            log.info("review summary: %s", summary)
            for lid in lessons.save_proposals(conn, proposals, run_id):
                log.info("new candidate lesson #%d", lid)
        except analyst.AnalystSkipped as e:
            log.error("review skipped: %s", e)
            status = 1
    lessons.write_markdown(conn, settings.root / "lessons.md")
    return status


def cmd_lessons(settings, log, args) -> int:
    conn = db.connect(settings.db_path)
    lessons.write_markdown(conn, settings.root / "lessons.md")
    print((settings.root / "lessons.md").read_text(encoding="utf-8"))
    return 0


def cmd_report(settings, log, args) -> int:
    """Write the weekly Markdown report to reports/<date>.md (and print it)."""
    cfg = settings.config
    client = make_client(settings)
    conn = db.connect(settings.db_path)
    today = to_new_york(utc_now()).date()
    week = [s.date for s in market.sessions_between(client, today - timedelta(days=7), today)
            if s.close + market.SIP_DELAY <= utc_now()]
    stop = settings.root / "STOP"
    try:
        account = client.get_account()
    except AlpacaError as e:
        log.warning("could not read the Alpaca account: %s", e)
        account = None
    text = report.build(conn, today=today, sessions=week, horizons=cfg["predictions"]["horizons"],
                        start_balance=cfg["general"]["start_balance"],
                        stop_reason=stop.read_text(encoding="utf-8") if stop.exists() else None, real_account=account)
    out = settings.root / "reports" / f"{today.isoformat()}.md"
    out.parent.mkdir(exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(text)
    log.info("report written to %s", out)
    return 0


def cmd_portfolios(settings, log, args) -> int:
    conn = db.connect(settings.db_path)
    print(f"\n{'pf':3} {'equity':>9} {'cash':>9} {'return':>8} {'drawdown':>9} {'max dd':>8}  positions")
    for p in portfolios.PORTFOLIOS:
        if not portfolios.is_started(conn, p):
            print(f"{p:3}  (not started)")
            continue
        row = conn.execute("SELECT * FROM portfolio_values WHERE portfolio = ? ORDER BY date DESC LIMIT 1", (p,)).fetchone()
        eq = row["equity"] if row else settings.config["general"]["start_balance"]
        cur, worst = portfolios.drawdown(conn, p)
        held = ", ".join(f"{s} {q:.4g}" for s, q in portfolios.positions(conn, p).items()) or "-"
        print(f"{p:3} {eq:>9.2f} {portfolios.cash(conn, p):>9.2f} "
              f"{eq / settings.config['general']['start_balance'] - 1:>+8.2%} {cur:>+9.2%} {worst:>+8.2%}  {held}")
    return 0


def cmd_backup(settings, log, args) -> int:
    """Copy the database to the USB stick and Google Drive, and delete old copies."""
    cfg = settings.config["backup"]
    try:
        path, deleted = backup.make_backup(settings.db_path, Path(cfg["mount"]), cfg["folder"], cfg["keep"],
                                           datetime.now().date().isoformat())
    except backup.BackupError as e:
        log.error("backup failed: %s", e)
        return 1
    log.info("backup written: %s (%.1f MB)%s", path, path.stat().st_size / 1e6,
             f"; deleted {', '.join(deleted)}" if deleted else "")
    if cfg["drive"]:
        try:
            backup.upload(path, cfg["drive"], cfg["drive_keep_days"])
        except backup.BackupError as e:
            log.error("the USB copy is fine, but the Google Drive copy failed: %s", e)
            return 1
        log.info("copied to %s", cfg["drive"])
    return 0


COMMANDS = {"check": cmd_check, "account": cmd_account, "order": cmd_order, "order-status": cmd_order_status,
            "screen": cmd_screen, "resolve": cmd_resolve, "scores": cmd_scores,
            "analyze": cmd_analyze, "plan": cmd_plan, "execute": cmd_execute, "portfolios": cmd_portfolios,
            "daily": cmd_daily, "review": cmd_review, "lessons": cmd_lessons,
            "report": cmd_report, "backup": cmd_backup}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent", description="Paper-trading research agent")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="validate config, guards and database")
    sub.add_parser("account", help="show paper account, clock and calendar (read-only)")
    sub.add_parser("screen", help="screen all tickers down to the daily candidates (read-only)")
    sub.add_parser("resolve", help="record reference prices and outcomes of due predictions")
    sub.add_parser("scores", help="print Brier scores and calibration")
    p = sub.add_parser("analyze", help="ask Claude for today's predictions (never places orders)")
    p.add_argument("--no-save", action="store_true", help="show the predictions but do not store them")
    p.add_argument("--show-prompt", action="store_true", help="print the prompt and stop (no Claude call)")
    p = sub.add_parser("plan", help="after the close: value portfolios A-E and plan the next session")
    p.add_argument("--dry-run", action="store_true", help="show the plan, save nothing")
    p = sub.add_parser("execute", help="in the session: fill A-E (simulated) and send D to Alpaca")
    p.add_argument("--dry-run", action="store_true", help="check prices and show what would happen; send nothing")
    sub.add_parser("portfolios", help="show A-E: equity, cash, drawdown, positions")
    sub.add_parser("daily", help="after-close job: resolve, analyze, plan (the timer runs this)")
    p = sub.add_parser("review", help="weekend review: test lessons, ask Claude for new candidates")
    p.add_argument("--show-prompt", action="store_true", help="print the review prompt and stop")
    sub.add_parser("lessons", help="show all lessons (also writes lessons.md)")
    sub.add_parser("report", help="write the weekly report to reports/<date>.md")
    sub.add_parser("backup", help="copy the database to the USB stick and Google Drive")
    p = sub.add_parser("order", help="send one small manual paper order")
    p.add_argument("symbol")
    p.add_argument("--side", choices=["buy", "sell"], default="buy")
    p.add_argument("--notional", type=float, help="US dollars")
    p.add_argument("--all", action="store_true", help="sell the whole position")
    p.add_argument("--dry-run", action="store_true", help="check everything, send nothing")
    p = sub.add_parser("order-status", help="refresh an order from Alpaca")
    p.add_argument("client_order_id")
    args = parser.parse_args(argv)

    try:
        settings = load_settings()
    except ConfigError as e:
        print(f"refusing to start: {e}", file=sys.stderr)
        return 2
    log = setup_logging(settings.log_dir, list(settings.secrets.values()))

    try:
        with run_lock(settings.path("data/agent.lock")):
            if args.command not in SCHEDULED_JOBS:
                return COMMANDS[args.command](settings, log, args)
            return run_recorded(settings, log, args)
    except AlreadyRunning as e:
        log.warning("%s; exiting", e)
        return 3
    except (AlpacaError, ConfigError) as e:
        log.error("%s", e)
        return 1


SCHEDULED_JOBS = {"daily", "execute", "review", "report", "backup"}


def run_recorded(settings, log, args) -> int:
    """Run a scheduled job and record its start, end and outcome in job_runs (for the weekly report)."""
    conn = db.connect(settings.db_path)
    run_id = conn.execute("INSERT INTO job_runs (job, run_key, started_at, status) VALUES (?, ?, ?, 'running')",
                          (args.command, to_new_york(utc_now()).date().isoformat(), to_utc_iso(utc_now()))).lastrowid
    conn.commit()
    message = None
    try:
        code = COMMANDS[args.command](settings, log, args)
    except Exception as e:          # record it, then let the exit code say "failed"
        log.exception("job %s crashed", args.command)
        code, message = 1, f"{type(e).__name__}: {e}"[:500]
    conn.execute("UPDATE job_runs SET finished_at = ?, status = ?, message = ? WHERE id = ?",
                 (to_utc_iso(utc_now()), "ok" if code == 0 else "failed",
                  message or (None if code == 0 else f"exit code {code}; see logs/agent.log"), run_id))
    conn.commit()
    return code


if __name__ == "__main__":
    sys.exit(main())
