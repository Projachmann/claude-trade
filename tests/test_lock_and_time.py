from datetime import datetime, timezone

import pytest

from agent.lock import AlreadyRunning, run_lock
from agent.timeutil import parse_utc_iso, to_new_york, to_utc_iso


def test_second_run_is_refused(tmp_path):
    lock = tmp_path / "agent.lock"
    with run_lock(lock):
        with pytest.raises(AlreadyRunning):
            with run_lock(lock):
                pass
    with run_lock(lock):  # released after the first run finishes
        pass


def test_lock_released_after_exception(tmp_path):
    lock = tmp_path / "agent.lock"
    with pytest.raises(RuntimeError):
        with run_lock(lock):
            raise RuntimeError("boom")
    with run_lock(lock):
        pass


def test_utc_round_trip():
    dt = datetime(2026, 12, 23, 14, 30, tzinfo=timezone.utc)
    assert to_utc_iso(dt) == "2026-12-23T14:30:00Z"
    assert parse_utc_iso("2026-12-23T14:30:00Z") == dt


def test_naive_datetime_rejected():
    with pytest.raises(ValueError):
        to_utc_iso(datetime(2026, 12, 23, 14, 30))


@pytest.mark.parametrize("utc_hour,expected_ny_hour", [
    # Winter: New York is UTC-5.
    ((2026, 1, 15, 14, 30), 9),
    # US already on summer time (second Sunday of March), Europe not yet: UTC-4.
    ((2026, 3, 16, 13, 30), 9),
    # Summer: UTC-4.
    ((2026, 7, 1, 13, 30), 9),
])
def test_new_york_open_across_clock_changes(utc_hour, expected_ny_hour):
    ny = to_new_york(datetime(*utc_hour, tzinfo=timezone.utc))
    assert (ny.hour, ny.minute) == (expected_ny_hour, 30)
