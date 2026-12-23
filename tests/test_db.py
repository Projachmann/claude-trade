import sqlite3

import pytest

from agent import db


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "test.db")
    yield c
    c.close()


def add_prediction(conn, symbol="AAPL", horizon="1w", prob=0.6, run_id=None):
    cur = conn.execute(
        """INSERT INTO predictions (created_at, data_as_of, claude_run_id, symbol, horizon, horizon_days,
               prob_raw, prob_adjusted, reasoning, main_risk, candidate_group, model,
               prompt_version, lessons_version, due_date)
           VALUES ('2026-12-22T21:30:00Z', '2026-12-22T21:00:00Z', ?, ?, ?, 5, ?, ?, 'r', 'risk',
                   'screener', 'm', 'p1', 'l0', '2026-12-30')""",
        (run_id, symbol, horizon, prob, prob),
    )
    conn.commit()
    return cur.lastrowid


def test_migrate_is_idempotent(tmp_path):
    path = tmp_path / "x.db"
    c1 = db.connect(path)
    version = db.schema_version(c1)
    assert version == len(db.MIGRATIONS)
    c1.close()
    c2 = db.connect(path)  # second start must not fail or re-run migrations
    assert db.schema_version(c2) == version
    c2.close()


@pytest.mark.parametrize("table", db.APPEND_ONLY_TABLES)
def test_append_only_tables_refuse_update_and_delete(conn, table):
    pid = add_prediction(conn)
    conn.execute(
        "INSERT INTO prediction_refs (prediction_id, recorded_at, ref_time, symbol_price, spy_price) "
        "VALUES (?, 't', 't', 10, 500)", (pid,))
    conn.execute(
        "INSERT INTO prediction_outcomes (prediction_id, resolved_at, status, beat) VALUES (?, 't', 'resolved', 1)",
        (pid,))
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute(f"UPDATE {table} SET id = id")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute(f"DELETE FROM {table}")


@pytest.mark.parametrize("prob", [-0.01, 1.01])
def test_probability_must_be_between_0_and_1(conn, prob):
    with pytest.raises(sqlite3.IntegrityError):
        add_prediction(conn, prob=prob)


def test_unknown_horizon_rejected(conn):
    with pytest.raises(sqlite3.IntegrityError):
        add_prediction(conn, horizon="1h")


def test_duplicate_prediction_in_same_run_rejected(conn):
    conn.execute(
        "INSERT INTO claude_runs (id, created_at, trading_date, purpose, model, prompt_version, "
        "lessons_version, data_as_of, status) VALUES (1, 't', 'd', 'daily', 'm', 'p', 'l', 't', 'ok')")
    add_prediction(conn, run_id=1)
    with pytest.raises(sqlite3.IntegrityError):
        add_prediction(conn, run_id=1)


def test_outcome_needs_beat_unless_void(conn):
    pid = add_prediction(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO prediction_outcomes (prediction_id, resolved_at, status) VALUES (?, 't', 'resolved')",
                     (pid,))
    conn.execute("INSERT INTO prediction_outcomes (prediction_id, resolved_at, status) VALUES (?, 't', 'void')", (pid,))


def test_ref_for_missing_prediction_rejected(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO prediction_refs (prediction_id, recorded_at, ref_time, symbol_price, spy_price) "
            "VALUES (999, 't', 't', 10, 500)")
