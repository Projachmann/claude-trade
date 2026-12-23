"""Command line: python -m agent <command>."""
from __future__ import annotations

import argparse
import sys

from . import db
from .config import ConfigError, load_settings, stop_file_present
from .lock import AlreadyRunning, run_lock
from .log import setup_logging


def cmd_check(settings, log) -> int:
    """Load settings, run the guards, open the database. Sends nothing anywhere."""
    with run_lock(settings.path("data/agent.lock")):
        conn = db.connect(settings.db_path)
        log.info("config ok, model=%s", settings.config["claude"]["model"])
        log.info("database %s at schema version %d", settings.db_path, db.schema_version(conn))
        for name, present in settings.secret_status().items():
            log.info("secret %-24s %s", name, "set" if present else "MISSING")
        log.info("STOP file: %s", "PRESENT, orders blocked" if stop_file_present(settings.root) else "absent")
        conn.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent", description="Paper-trading research agent")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="validate config, guards and database")
    args = parser.parse_args(argv)

    try:
        settings = load_settings()
    except ConfigError as e:
        print(f"refusing to start: {e}", file=sys.stderr)
        return 2
    log = setup_logging(settings.log_dir, list(settings.secrets.values()))

    try:
        if args.command == "check":
            return cmd_check(settings, log)
    except AlreadyRunning as e:
        log.warning("%s; exiting", e)
        return 3
    return 1


if __name__ == "__main__":
    sys.exit(main())
