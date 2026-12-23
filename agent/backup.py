"""A compressed copy of the database on the USB stick, because the original lives on one SD card.

- The stick must really be mounted: otherwise the copy would silently land on the SD card itself.
- The copy is made with SQLite's own backup, checked, and only then given its final name.
- One file per day (a rerun replaces that day's). Only files named by this module are ever deleted.
"""
from __future__ import annotations

import gzip
import os
import re
import shutil
import sqlite3
from pathlib import Path

NAME = re.compile(r"agent-\d{4}-\d{2}-\d{2}\.db\.gz")


class BackupError(Exception):
    pass


def make_backup(db_path: Path, mount: Path, folder: str, keep: int, day: str) -> tuple[Path, list[str]]:
    """Back up `db_path` to <mount>/<folder>. Returns the new file and the names of deleted old ones."""
    if not db_path.exists():
        raise BackupError(f"{db_path} does not exist")
    if not os.path.ismount(mount):
        raise BackupError(f"{mount} is not mounted; is the USB stick plugged in?")
    target = mount / folder
    target.mkdir(parents=True, exist_ok=True)
    final = target / f"agent-{day}.db.gz"
    plain, packed = target / "unfinished.db", target / "unfinished.db.gz"
    try:
        plain.unlink(missing_ok=True)
        source, copy = sqlite3.connect(db_path), sqlite3.connect(plain)
        try:
            source.backup(copy)
            result = copy.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            copy.close()
            source.close()
        if result != "ok":
            raise BackupError(f"the copy is damaged: {result}")
        with plain.open("rb") as src, packed.open("wb") as raw:
            with gzip.GzipFile(filename="", fileobj=raw, mode="wb") as out:
                shutil.copyfileobj(src, out)
            raw.flush()
            os.fsync(raw.fileno())
        with gzip.open(packed, "rb") as f:          # reading it back checks the checksum
            while f.read(1 << 20):
                pass
        packed.replace(final)
    except (OSError, EOFError, sqlite3.Error) as e:
        raise BackupError(f"{type(e).__name__}: {e}") from e
    finally:
        for leftover in (plain, packed):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:                         # e.g. the stick was pulled out
                pass
    old = sorted(p for p in target.iterdir() if NAME.fullmatch(p.name))[:-keep]
    for p in old:
        p.unlink()
    return final, [p.name for p in old]
