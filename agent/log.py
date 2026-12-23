"""Logging to stdout and logs/agent.log, with secret values masked (hard rule 7)."""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path


class RedactSecrets(logging.Filter):
    """Replace any secret value that appears in a log message with ***."""

    def __init__(self, secrets: list[str]):
        super().__init__()
        self.secrets = [s for s in secrets if s and len(s) >= 4]

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        for secret in self.secrets:
            message = message.replace(secret, "***")
        record.msg, record.args = message, None
        return True


def setup_logging(log_dir: Path, secrets: list[str], level: int = logging.INFO) -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    redact = RedactSecrets(secrets)
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()
    for handler in (
        logging.StreamHandler(),
        RotatingFileHandler(log_dir / "agent.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8"),
    ):
        handler.setFormatter(fmt)
        handler.addFilter(redact)
        root.addHandler(handler)
    return logging.getLogger("agent")
