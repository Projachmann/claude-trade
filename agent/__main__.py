"""Command line: python -m agent <command>."""
from __future__ import annotations

import argparse
import sys
import time
from datetime import timedelta

from . import analyst, db, market, orders, predictions, scoring, screener
from .alpaca import AlpacaClient, AlpacaError, OrdersBlocked, make_client_order_id
from .config import ConfigError, load_settings, stop_file_present
from .lock import AlreadyRunning, run_lock
from .log import setup_logging
from .timeutil import parse_utc_iso, to_new_york, utc_now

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
    symbol, side, notional = args.symbol.upper(), args.side, round(args.notional, 2)
    if not (settings.config["risk"]["min_order_usd"] <= notional <= MANUAL_ORDER_MAX_USD):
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
    if side == "buy" and float(acct["cash"]) < notional:
        log.error("not enough cash: %s < %.2f", acct["cash"], notional)
        return 1
    trade = client.get_latest_trades([symbol]).get(symbol, {})
    clock = client.get_clock()
    trade_date = to_new_york(utc_now()).date().isoformat()
    cid = make_client_order_id(trade_date, "manual", symbol, side)

    log.info("plan: %s $%.2f of %s, market/day, client_order_id=%s", side, notional, symbol, cid)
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
                                   symbol=symbol, side=side, notional=notional, reason="manual test order")
    if not is_new:
        log.info("order %s already recorded today; checking Alpaca instead of resending", cid)
    try:
        order = client.submit_order(symbol=symbol, side=side, notional=notional, client_order_id=cid)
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
    holdings = [p["symbol"] for p in client.list_positions()]
    conn = db.connect(settings.db_path)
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
    prices = scoring.Prices(client)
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
    holdings = [p["symbol"] for p in client.list_positions()]
    screen_id = screener.run_screen(client, conn, cfg, session, holdings)
    # SPY is the benchmark: never asked about (it cannot beat itself).
    candidates = [c for c in screener.candidates(conn, screen_id) if c["symbol"] != predictions.BENCHMARK]
    groups = {c["symbol"]: c["candidate_group"] for c in candidates}
    symbols = list(groups)

    news_start = started - timedelta(days=cfg["claude"]["news_days"])
    news = client.get_news(symbols, news_start, started, max_items=150) if cfg["claude"]["news_days"] else []
    template = (settings.root / "prompts" / f"{analyst.PROMPT_VERSION}.md").read_text(encoding="utf-8")
    horizons = cfg["predictions"]["horizons"]
    prompt = analyst.build_prompt(
        template, now=started, session_date=session.date.isoformat(), horizons=horizons,
        table=analyst.ticker_table(conn, candidates, session.date.isoformat()),
        holdings=[s for s in holdings if s in groups], news=analyst.news_block(news, symbols))
    if args.show_prompt:
        print(prompt)
        return 0
    log.info("asking %s about %d tickers x %d horizons (prompt %d chars)", cfg["claude"]["model"], len(symbols),
             len(horizons), len(prompt))
    try:
        run_id, items, finished = analyst.analyze(
            conn, prompt=prompt, schema=analyst.output_schema(horizons), groups=groups, horizons=horizons,
            claude_cfg=cfg["claude"], token=settings.secret("CLAUDE_CODE_OAUTH_TOKEN"),
            trading_date=session.date.isoformat(), data_as_of=started, now=utc_now,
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
                           model=cfg["claude"]["model"], prompt_version=analyst.PROMPT_VERSION,
                           lessons_version=analyst.LESSONS_VERSION_RAW, items=items, sessions=sessions)
    log.info("saved %d predictions (ids %d-%d)", len(ids), ids[0], ids[-1])
    return 0


COMMANDS = {"check": cmd_check, "account": cmd_account, "order": cmd_order, "order-status": cmd_order_status,
            "screen": cmd_screen, "resolve": cmd_resolve, "scores": cmd_scores,
            "analyze": cmd_analyze}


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
    p = sub.add_parser("order", help="send one small manual paper order")
    p.add_argument("symbol")
    p.add_argument("--side", choices=["buy", "sell"], default="buy")
    p.add_argument("--notional", type=float, required=True, help="US dollars")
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
            return COMMANDS[args.command](settings, log, args)
    except AlreadyRunning as e:
        log.warning("%s; exiting", e)
        return 3
    except (AlpacaError, ConfigError) as e:
        log.error("%s", e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
