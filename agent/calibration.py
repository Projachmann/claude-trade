"""Calibration: map stated probabilities to observed frequencies, using past data only.

Per horizon, probabilities fall into buckets of width 0.1. A new probability p in a bucket with
n past predictions, of which a share `observed` beat SPY, becomes

    (n * observed + k * p) / (n + k)

k ("pseudo_count") keeps thin buckets close to the stated probability. Calibration stays off for
a horizon until it has `min_samples` resolved predictions from `min_dates` different dates.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass


@dataclass
class Calibrator:
    horizon: str
    buckets: dict[int, tuple[int, float]]   # bucket -> (n, observed share)
    n: int
    pseudo_count: float
    bins: int

    def __call__(self, p: float) -> float:
        b = min(int(p * self.bins), self.bins - 1)
        n, observed = self.buckets.get(b, (0, p))
        return (n * observed + self.pseudo_count * p) / (n + self.pseudo_count)

    @property
    def version(self) -> str:
        return f"{self.horizon}:n{self.n}"


def fit(rows: list[tuple[float, int]], horizon: str, pseudo_count: float, bins: int = 10) -> Calibrator:
    acc: dict[int, list[int]] = {}
    for p, beat in rows:
        acc.setdefault(min(int(p * bins), bins - 1), []).append(beat)
    buckets = {b: (len(v), sum(v) / len(v)) for b, v in acc.items()}
    return Calibrator(horizon, buckets, len(rows), pseudo_count, bins)


def build(conn: sqlite3.Connection, horizon: str, known_before: str, cfg: dict) -> Calibrator | None:
    """A calibrator from outcomes resolved before `known_before` (UTC ISO), or None if data is too thin."""
    rows = conn.execute(
        """SELECT p.prob_raw, o.beat, substr(p.created_at, 1, 10) AS day
           FROM predictions p
           JOIN prediction_outcomes o ON o.id = (SELECT MAX(id) FROM prediction_outcomes WHERE prediction_id = p.id)
           WHERE p.horizon = ? AND o.status != 'void' AND o.resolved_at < ?""", (horizon, known_before)).fetchall()
    if len(rows) < cfg["min_samples"] or len({r["day"] for r in rows}) < cfg["min_dates"]:
        return None
    return fit([(r["prob_raw"], r["beat"]) for r in rows], horizon, cfg["pseudo_count"])
