import gzip
import sqlite3

import pytest

from agent import backup, db


@pytest.fixture
def stick(tmp_path, monkeypatch):
    mount = tmp_path / "stick"
    mount.mkdir()
    monkeypatch.setattr(backup.os.path, "ismount", lambda p: p == mount)
    return mount


@pytest.fixture
def database(tmp_path):
    conn = db.connect(tmp_path / "agent.db")
    conn.execute("INSERT INTO job_runs (job, run_key, started_at, status) VALUES ('daily', 'd', 't', 'ok')")
    conn.commit()
    yield tmp_path / "agent.db"      # still open, as when another program reads it
    conn.close()


def test_backup_can_be_restored(stick, database, tmp_path):
    path, deleted = backup.make_backup(database, stick, "claude-trade/backups", 14, "2026-12-24")
    assert path == stick / "claude-trade" / "backups" / "agent-2026-12-24.db.gz" and deleted == []
    assert [p.name for p in path.parent.iterdir()] == [path.name]         # no leftovers
    restored = tmp_path / "restored.db"
    restored.write_bytes(gzip.decompress(path.read_bytes()))
    conn = sqlite3.connect(restored)
    assert conn.execute("SELECT job FROM job_runs").fetchall() == [("daily",)]
    conn.close()


def test_keeps_the_newest_and_touches_nothing_else(stick, database):
    folder = stick / "claude-trade"
    folder.mkdir()
    others = [folder / "notes.txt", folder / "agent-before-v6.db", stick / "schoolos.db"]
    for p in others:
        p.write_text("mine")
    for day in range(1, 6):
        path, deleted = backup.make_backup(database, stick, "claude-trade", 3, f"2026-12-{day:02}")
    assert deleted == ["agent-2026-12-02.db.gz"]
    assert sorted(p.name for p in folder.glob("*.gz")) == [f"agent-2026-12-{d:02}.db.gz" for d in (3, 4, 5)]
    assert all(p.read_text() == "mine" for p in others)


def test_same_day_replaces(stick, database):
    for _ in range(2):
        path, deleted = backup.make_backup(database, stick, "x", 1, "2026-12-24")
    assert deleted == [] and len(list(path.parent.iterdir())) == 1


def test_refuses_when_the_stick_is_missing(tmp_path, database):
    missing = tmp_path / "not-mounted"
    missing.mkdir()
    with pytest.raises(backup.BackupError, match="not mounted"):
        backup.make_backup(database, missing, "x", 14, "2026-12-24")
    assert list(missing.iterdir()) == []


def test_failed_backup_keeps_the_old_ones(stick, database, monkeypatch):
    path, _ = backup.make_backup(database, stick, "x", 1, "2026-12-23")

    def full(*a):
        raise OSError("No space left on device")

    monkeypatch.setattr(backup.shutil, "copyfileobj", full)
    with pytest.raises(backup.BackupError, match="No space"):
        backup.make_backup(database, stick, "x", 1, "2026-12-24")
    assert [p.name for p in path.parent.iterdir()] == [path.name]


def test_missing_database_is_an_error(stick, tmp_path):
    with pytest.raises(backup.BackupError, match="does not exist"):
        backup.make_backup(tmp_path / "none.db", stick, "x", 14, "2026-12-24")


class Rclone:
    def __init__(self, fail_on=None):
        self.calls, self.fail_on = [], fail_on

    def __call__(self, cmd, **kw):
        self.calls.append(cmd[1:])
        failed = cmd[1] == self.fail_on
        return type("R", (), {"returncode": int(failed), "stderr": "quota exceeded" if failed else ""})()


def test_upload_copies_checks_then_deletes_only_our_old_files(tmp_path):
    r, path = Rclone(), tmp_path / "agent-2026-12-24.db.gz"
    backup.upload(path, "gdrive:ClaudeTrade/backups", 30, runner=r)
    assert [c[0] for c in r.calls] == ["copy", "check", "delete"]
    assert r.calls[0][1:] == [str(path), "gdrive:ClaudeTrade/backups"]
    assert r.calls[2][1:] == ["gdrive:ClaudeTrade/backups", "--min-age", "30d", "--include", "agent-*.db.gz"]


@pytest.mark.parametrize("step, calls", [("copy", 1), ("check", 2)])
def test_nothing_is_deleted_on_drive_if_the_upload_failed(tmp_path, step, calls):
    r = Rclone(fail_on=step)
    with pytest.raises(backup.BackupError, match="quota exceeded"):
        backup.upload(tmp_path / "agent-2026-12-24.db.gz", "gdrive:x", 30, runner=r)
    assert len(r.calls) == calls
