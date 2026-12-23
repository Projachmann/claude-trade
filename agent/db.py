"""SQLite schema and access.

The schema grows through numbered migrations; each build step adds its own.
PRAGMA user_version records which migrations have run, so migrate() is safe to
call on every start.

Hard rule 4: predictions are append-only. Triggers make the database itself
refuse UPDATE and DELETE on the prediction tables. A correction is a new row.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

APPEND_ONLY_TABLES = ("predictions", "prediction_refs", "prediction_outcomes")


def _append_only_triggers(table: str) -> str:
    return f"""
    CREATE TRIGGER {table}_no_update BEFORE UPDATE ON {table}
    BEGIN SELECT RAISE(ABORT, '{table} is append-only: add a correction row instead'); END;
    CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table}
    BEGIN SELECT RAISE(ABORT, '{table} is append-only: add a correction row instead'); END;
    """


# All timestamps are ISO 8601 UTC text ("...Z"). Dates are New York trading dates (YYYY-MM-DD).
MIGRATIONS: list[str] = [
    # 1: job log, assets, prices, Claude runs, predictions
    """
    CREATE TABLE job_runs (
        id          INTEGER PRIMARY KEY,
        job         TEXT NOT NULL,              -- e.g. 'after_close', 'send_orders'
        run_key     TEXT NOT NULL,              -- usually the trading date
        started_at  TEXT NOT NULL,
        finished_at TEXT,
        status      TEXT NOT NULL CHECK (status IN ('running', 'ok', 'skipped', 'failed')),
        message     TEXT
    );
    CREATE INDEX job_runs_job_key ON job_runs (job, run_key);

    CREATE TABLE assets (
        symbol       TEXT PRIMARY KEY,
        name         TEXT,
        exchange     TEXT,
        asset_class  TEXT,
        status       TEXT,
        tradable     INTEGER NOT NULL,
        fractionable INTEGER NOT NULL,
        updated_at   TEXT NOT NULL
    );

    CREATE TABLE daily_bars (
        symbol     TEXT NOT NULL,
        date       TEXT NOT NULL,
        adjustment TEXT NOT NULL,              -- 'raw' or 'all' (split + dividend adjusted)
        open       REAL,
        high       REAL,
        low        REAL,
        close      REAL NOT NULL CHECK (close > 0),
        volume     REAL,
        vwap       REAL,
        fetched_at TEXT NOT NULL,
        PRIMARY KEY (symbol, date, adjustment)
    );

    CREATE TABLE claude_runs (
        id              INTEGER PRIMARY KEY,
        created_at      TEXT NOT NULL,
        trading_date    TEXT NOT NULL,
        purpose         TEXT NOT NULL CHECK (purpose IN ('daily', 'review')),
        attempt         INTEGER NOT NULL DEFAULT 1,
        model           TEXT NOT NULL,
        prompt_version  TEXT NOT NULL,
        lessons_version TEXT NOT NULL,
        data_as_of      TEXT NOT NULL,          -- newest data the prompt was allowed to use
        status          TEXT NOT NULL CHECK (status IN ('ok', 'invalid', 'usage_limit', 'timeout', 'error')),
        exit_code       INTEGER,
        duration_s      REAL,
        input_tokens    INTEGER,
        output_tokens   INTEGER,
        error           TEXT,
        raw_output      TEXT
    );

    CREATE TABLE predictions (
        id              INTEGER PRIMARY KEY,
        created_at      TEXT NOT NULL,
        data_as_of      TEXT NOT NULL,          -- rule 5: inputs were available at this time
        claude_run_id   INTEGER REFERENCES claude_runs (id),
        symbol          TEXT NOT NULL,
        horizon         TEXT NOT NULL CHECK (horizon IN ('1d', '1w', '1m', '1y', '5y', '10y')),
        horizon_days    INTEGER NOT NULL CHECK (horizon_days > 0),
        prob_raw        REAL NOT NULL CHECK (prob_raw BETWEEN 0 AND 1),       -- portfolio C
        prob_adjusted   REAL NOT NULL CHECK (prob_adjusted BETWEEN 0 AND 1),  -- portfolio D
        reasoning       TEXT NOT NULL,
        main_risk       TEXT NOT NULL,
        sources         TEXT NOT NULL DEFAULT '[]',  -- JSON list
        candidate_group TEXT NOT NULL CHECK (candidate_group IN ('screener', 'control', 'holding')),
        model           TEXT NOT NULL,
        prompt_version  TEXT NOT NULL,
        lessons_version TEXT NOT NULL,
        due_date        TEXT NOT NULL,
        UNIQUE (claude_run_id, symbol, horizon)
    );
    CREATE INDEX predictions_due ON predictions (due_date);

    -- The reference price is the first price AFTER the prediction, so it is
    -- recorded later, in its own append-only table. Latest row per prediction wins.
    CREATE TABLE prediction_refs (
        id            INTEGER PRIMARY KEY,
        prediction_id INTEGER NOT NULL REFERENCES predictions (id),
        recorded_at   TEXT NOT NULL,
        ref_time      TEXT NOT NULL,
        symbol_price  REAL NOT NULL CHECK (symbol_price > 0),
        spy_price     REAL NOT NULL CHECK (spy_price > 0),
        note          TEXT
    );
    CREATE INDEX prediction_refs_pid ON prediction_refs (prediction_id);

    CREATE TABLE prediction_outcomes (
        id            INTEGER PRIMARY KEY,
        prediction_id INTEGER NOT NULL REFERENCES predictions (id),
        resolved_at   TEXT NOT NULL,
        status        TEXT NOT NULL CHECK (status IN
                          ('resolved', 'delisted', 'merged', 'ticker_changed', 'void')),
        symbol_return REAL,
        spy_return    REAL,
        beat          INTEGER CHECK (beat IN (0, 1)),   -- NULL only when void
        note          TEXT,
        CHECK (status = 'void' OR beat IS NOT NULL)
    );
    CREATE INDEX prediction_outcomes_pid ON prediction_outcomes (prediction_id);
    """
    + "".join(_append_only_triggers(t) for t in APPEND_ONLY_TABLES),

    # 2: orders sent to Alpaca (mutable: status changes as Alpaca reports fills)
    """
    CREATE TABLE orders (
        client_order_id  TEXT PRIMARY KEY,      -- date-portfolio-symbol-side, makes reruns safe
        created_at       TEXT NOT NULL,
        trade_date       TEXT NOT NULL,
        portfolio        TEXT NOT NULL,         -- 'D' for the agent, 'manual' for hand-made test orders
        symbol           TEXT NOT NULL,
        side             TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
        notional         REAL CHECK (notional > 0),
        qty              REAL CHECK (qty > 0),
        reason           TEXT,
        status           TEXT NOT NULL,         -- 'planned', 'error', or Alpaca's order status
        alpaca_order_id  TEXT,
        filled_qty       REAL,
        filled_avg_price REAL,
        filled_at        TEXT,
        updated_at       TEXT NOT NULL,
        error            TEXT,
        CHECK ((notional IS NULL) <> (qty IS NULL))
    );
    CREATE INDEX orders_date ON orders (trade_date, portfolio);
    """,

    # 3: daily screens and their candidates
    """
    CREATE TABLE screens (
        id             INTEGER PRIMARY KEY,
        trade_date     TEXT NOT NULL UNIQUE,    -- the completed session that was screened
        created_at     TEXT NOT NULL,
        data_as_of     TEXT NOT NULL,           -- close of that session (UTC): no data after this
        seed           INTEGER NOT NULL,        -- random seed for the control group
        universe_count INTEGER NOT NULL,
        eligible_count INTEGER NOT NULL,
        params         TEXT NOT NULL            -- JSON: the settings and rules used
    );

    CREATE TABLE screen_candidates (
        screen_id            INTEGER NOT NULL REFERENCES screens (id),
        symbol               TEXT NOT NULL,
        candidate_group      TEXT NOT NULL CHECK (candidate_group IN ('screener', 'control', 'holding')),
        rank                 INTEGER,           -- 1 = best; only for the 'screener' group
        score                REAL,
        last_close           REAL,
        median_dollar_volume REAL,
        momentum             REAL,
        trend                REAL,
        volume_ratio         REAL,
        PRIMARY KEY (screen_id, symbol)
    );
    """,

    # 4: comparison portfolios A-D (simulated) and their planned trades
    """
    CREATE TABLE planned_trades (
        id            INTEGER PRIMARY KEY,
        created_at    TEXT NOT NULL,
        trade_date    TEXT NOT NULL,            -- the session in which it should execute
        portfolio     TEXT NOT NULL CHECK (portfolio IN ('A', 'B', 'C', 'D')),
        symbol        TEXT NOT NULL,
        side          TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
        notional      REAL CHECK (notional > 0),     -- buys: dollars to spend before costs
        horizon       TEXT,                          -- buys: the horizon that justified it
        prediction_id INTEGER REFERENCES predictions (id),
        prob          REAL,
        edge          REAL,
        reason        TEXT NOT NULL,
        status        TEXT NOT NULL DEFAULT 'planned' CHECK (status IN ('planned', 'filled', 'skipped')),
        fill_price    REAL,
        fill_qty      REAL,
        cost          REAL,
        executed_at   TEXT,
        skip_reason   TEXT,
        UNIQUE (trade_date, portfolio, symbol, side)
    );

    -- Every movement of cash or shares in a simulated portfolio. Cash and positions are sums.
    CREATE TABLE ledger (
        id               INTEGER PRIMARY KEY,
        created_at       TEXT NOT NULL,
        trade_date       TEXT NOT NULL,
        portfolio        TEXT NOT NULL CHECK (portfolio IN ('A', 'B', 'C', 'D')),
        kind             TEXT NOT NULL CHECK (kind IN ('deposit', 'buy', 'sell', 'dividend', 'split', 'merger')),
        symbol           TEXT,
        qty              REAL NOT NULL DEFAULT 0,   -- change in shares
        price            REAL,
        cash             REAL NOT NULL,             -- change in cash, costs included
        cost             REAL NOT NULL DEFAULT 0,
        planned_trade_id INTEGER UNIQUE REFERENCES planned_trades (id),
        action_id        TEXT,                      -- corporate action applied (splits, dividends, mergers)
        note             TEXT,
        UNIQUE (portfolio, action_id)
    );
    CREATE INDEX ledger_portfolio ON ledger (portfolio, symbol);

    -- Why, and until when, each simulated position is held.
    CREATE TABLE position_meta (
        portfolio     TEXT NOT NULL,
        symbol        TEXT NOT NULL,
        entry_date    TEXT NOT NULL,
        horizon       TEXT NOT NULL,
        exit_due      TEXT NOT NULL,
        prediction_id INTEGER,
        PRIMARY KEY (portfolio, symbol)
    );

    CREATE TABLE portfolio_values (
        portfolio       TEXT NOT NULL,
        date            TEXT NOT NULL,
        cash            REAL NOT NULL,
        positions_value REAL NOT NULL,
        equity          REAL NOT NULL,
        PRIMARY KEY (portfolio, date)
    );
    """
    + _append_only_triggers("ledger"),

    # 5: lessons, their status history, and how each D probability was adjusted
    """
    CREATE TABLE lessons (
        id            INTEGER PRIMARY KEY,
        created_at    TEXT NOT NULL,
        claude_run_id INTEGER REFERENCES claude_runs (id),
        rule          TEXT NOT NULL,            -- the lesson in words
        evidence      TEXT NOT NULL,            -- why Claude proposed it
        conditions    TEXT NOT NULL,            -- JSON: which predictions it applies to
        action        TEXT NOT NULL,            -- JSON: {"type": "shift"|"shrink", "value": x}
        past_n        INTEGER NOT NULL,         -- matching resolved predictions when proposed
        past_dates    INTEGER NOT NULL,
        status        TEXT NOT NULL CHECK (status IN ('candidate', 'active', 'rejected', 'retired')),
        status_at     TEXT NOT NULL
    );

    CREATE TABLE lesson_events (
        id         INTEGER PRIMARY KEY,
        lesson_id  INTEGER NOT NULL REFERENCES lessons (id),
        at         TEXT NOT NULL,
        status     TEXT NOT NULL,
        n          INTEGER,
        dates      INTEGER,
        brier_without REAL,
        brier_with    REAL,
        note       TEXT
    );

    -- For every prediction: D's probability after calibration (before lessons) and the lessons applied.
    CREATE TABLE prediction_adjustments (
        prediction_id INTEGER PRIMARY KEY REFERENCES predictions (id),
        p_calibrated  REAL NOT NULL CHECK (p_calibrated BETWEEN 0 AND 1),
        lesson_ids    TEXT NOT NULL DEFAULT '[]'
    );
    """
    + _append_only_triggers("lesson_events")
    + _append_only_triggers("prediction_adjustments"),

    # 6: portfolio E. SQLite cannot change a CHECK, so both tables are rebuilt with every row kept.
    # The renames at the end also update the ledger's reference to planned_trades.
    """
    CREATE TABLE planned_trades_new (
        id            INTEGER PRIMARY KEY,
        created_at    TEXT NOT NULL,
        trade_date    TEXT NOT NULL,            -- the session in which it should execute
        portfolio     TEXT NOT NULL CHECK (portfolio IN ('A', 'B', 'C', 'D', 'E')),
        symbol        TEXT NOT NULL,
        side          TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
        notional      REAL CHECK (notional > 0),     -- buys: dollars to spend before costs
        horizon       TEXT,                          -- buys: the horizon that justified it
        prediction_id INTEGER REFERENCES predictions (id),
        prob          REAL,
        edge          REAL,
        reason        TEXT NOT NULL,
        status        TEXT NOT NULL DEFAULT 'planned' CHECK (status IN ('planned', 'filled', 'skipped')),
        fill_price    REAL,
        fill_qty      REAL,
        cost          REAL,
        executed_at   TEXT,
        skip_reason   TEXT,
        UNIQUE (trade_date, portfolio, symbol, side)
    );
    INSERT INTO planned_trades_new SELECT * FROM planned_trades;

    CREATE TABLE ledger_new (
        id               INTEGER PRIMARY KEY,
        created_at       TEXT NOT NULL,
        trade_date       TEXT NOT NULL,
        portfolio        TEXT NOT NULL CHECK (portfolio IN ('A', 'B', 'C', 'D', 'E')),
        kind             TEXT NOT NULL CHECK (kind IN ('deposit', 'buy', 'sell', 'dividend', 'split', 'merger')),
        symbol           TEXT,
        qty              REAL NOT NULL DEFAULT 0,   -- change in shares
        price            REAL,
        cash             REAL NOT NULL,             -- change in cash, costs included
        cost             REAL NOT NULL DEFAULT 0,
        planned_trade_id INTEGER UNIQUE REFERENCES planned_trades_new (id),
        action_id        TEXT,                      -- corporate action applied (splits, dividends, mergers)
        note             TEXT,
        UNIQUE (portfolio, action_id)
    );
    INSERT INTO ledger_new SELECT * FROM ledger;

    DROP TABLE ledger;
    DROP TABLE planned_trades;
    ALTER TABLE planned_trades_new RENAME TO planned_trades;
    ALTER TABLE ledger_new RENAME TO ledger;
    CREATE INDEX ledger_portfolio ON ledger (portfolio, symbol);
    """
    + _append_only_triggers("ledger"),

    # 7: the separate Claude answers behind an averaged prediction
    """
    CREATE TABLE prediction_samples (
        prediction_id INTEGER NOT NULL REFERENCES predictions (id),
        claude_run_id INTEGER NOT NULL REFERENCES claude_runs (id),
        prob          REAL NOT NULL CHECK (prob BETWEEN 0 AND 1),
        PRIMARY KEY (prediction_id, claude_run_id)
    );
    """
    + _append_only_triggers("prediction_samples"),
]


def connect(path: Path | str) -> sqlite3.Connection:
    """Open the database (creating its folder) and bring the schema up to date."""
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    migrate(conn)
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def migrate(conn: sqlite3.Connection) -> int:
    """Run any migrations that have not run yet. Returns the new version."""
    version = schema_version(conn)
    for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
        # executescript commits first; wrap the migration and its version bump in one transaction.
        conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")
    return schema_version(conn)
