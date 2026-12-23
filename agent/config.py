"""Settings from config.toml, secrets from .env, and the paper-only guard.

Hard rule 1: the only trading URL is PAPER_TRADING_URL. It is a constant, not a
setting, and anything that points somewhere else makes the agent refuse to start.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

PROJECT_ROOT = Path(__file__).resolve().parent.parent

PAPER_TRADING_URL = "https://paper-api.alpaca.markets"
DATA_URL = "https://data.alpaca.markets"
_PAPER_HOST = "paper-api.alpaca.markets"
_DATA_HOST = "data.alpaca.markets"

# Environment variables that Alpaca tools commonly read for a trading URL.
# If any of them is set to something other than the paper URL, we refuse.
_URL_ENV_VARS = ("APCA_API_BASE_URL", "ALPACA_BASE_URL", "ALPACA_API_BASE_URL", "ALPACA_TRADING_URL")

SECRET_NAMES = ("ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "NTFY_TOPIC", "SEC_CONTACT")

ALLOWED_HORIZONS = {"1d": 1, "1w": 5, "1m": 21, "1y": 252, "5y": 1260, "10y": 2520}  # trading days


class ConfigError(Exception):
    """The configuration is missing or invalid."""


class LiveTradingRefused(ConfigError):
    """Something tried to point the agent at a non-paper trading endpoint."""


# --- paper-only guard -------------------------------------------------------

def check_trading_url(url: str) -> None:
    """Raise unless `url` is on the Alpaca paper trading host, over https."""
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != _PAPER_HOST or parsed.port not in (None, 443):
        raise LiveTradingRefused(f"Refusing trading URL {url!r}: only {PAPER_TRADING_URL} is allowed")


def check_data_url(url: str) -> None:
    """Raise unless `url` is on the Alpaca market data host, over https."""
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != _DATA_HOST or parsed.port not in (None, 443):
        raise ConfigError(f"Refusing data URL {url!r}: only {DATA_URL} is allowed")


def check_environment(environ: dict[str, str] | None = None) -> None:
    """Refuse to start if an environment variable points at a non-paper trading URL."""
    environ = os.environ if environ is None else environ
    for name in _URL_ENV_VARS:
        value = environ.get(name)
        if value:
            check_trading_url(value)


def _check_config_urls(value, path: str = "") -> None:
    """Refuse any Alpaca URL in config.toml other than the paper and data hosts."""
    if isinstance(value, dict):
        for key, item in value.items():
            _check_config_urls(item, f"{path}.{key}" if path else key)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _check_config_urls(item, f"{path}[{i}]")
    elif isinstance(value, str) and "alpaca.markets" in value:
        host = urlparse(value).hostname
        if host not in (_PAPER_HOST, _DATA_HOST):
            raise LiveTradingRefused(f"config.toml {path} points at {value!r}; only paper trading is allowed")


# --- .env -------------------------------------------------------------------

def load_env_file(path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE .env file. Missing file -> empty dict."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line_no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        if "=" not in line:
            raise ConfigError(f"{path.name} line {line_no} is not KEY=VALUE")
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


# --- settings ---------------------------------------------------------------

@dataclass(frozen=True)
class Settings:
    root: Path
    config: dict
    # repr=False keeps secrets out of logs, tracebacks and print(settings).
    secrets: dict[str, str] = field(repr=False)

    def path(self, relative: str) -> Path:
        return self.root / relative

    @property
    def db_path(self) -> Path:
        return self.path(self.config["general"]["db_path"])

    @property
    def log_dir(self) -> Path:
        return self.path(self.config["general"]["log_dir"])

    def secret(self, name: str) -> str:
        value = self.secrets.get(name, "")
        if not value:
            raise ConfigError(f"{name} is not set in .env")
        return value

    def secret_status(self) -> dict[str, bool]:
        """Which secrets are set, without revealing them."""
        return {name: bool(self.secrets.get(name)) for name in SECRET_NAMES}


def _require(config: dict, section: str, key: str, kind, low=None, high=None):
    try:
        value = config[section][key]
    except KeyError:
        raise ConfigError(f"config.toml is missing [{section}] {key}") from None
    if kind is float and isinstance(value, int) and not isinstance(value, bool):
        value = float(value)
    if not isinstance(value, kind) or isinstance(value, bool) and kind is not bool:
        raise ConfigError(f"[{section}] {key} must be {kind.__name__}, got {value!r}")
    if low is not None and value < low or high is not None and value > high:
        raise ConfigError(f"[{section}] {key}={value!r} is outside {low}..{high}")
    return value


def validate_config(config: dict) -> None:
    _check_config_urls(config)

    _require(config, "general", "start_balance", float, 1, 1_000_000)
    if _require(config, "general", "market_timezone", str) != "America/New_York":
        raise ConfigError("[general] market_timezone must be America/New_York")
    _require(config, "general", "db_path", str)
    _require(config, "general", "log_dir", str)

    _require(config, "claude", "model", str)
    _require(config, "claude", "timeout_seconds", int, 30, 7200)
    _require(config, "claude", "max_retries", int, 0, 1)
    _require(config, "claude", "runs", int, 1, 5)
    _require(config, "claude", "binary", str)
    if _require(config, "claude", "effort", str) not in ("low", "medium", "high", "xhigh", "max"):
        raise ConfigError("[claude] effort must be low, medium, high, xhigh or max")
    _require(config, "claude", "news_days", int, 0, 30)

    _require(config, "screener", "min_price", float, 0)
    _require(config, "screener", "min_median_dollar_volume", int, 0)
    _require(config, "screener", "volume_lookback_days", int, 5, 250)
    candidates = _require(config, "screener", "candidates", int, 1, 100)
    _require(config, "screener", "control_count", int, 0, candidates)
    _require(config, "screener", "history_calendar_days", int, 300, 2000)
    _require(config, "screener", "max_similarity", float, 0.3, 1.0)
    excluded = _require(config, "screener", "exclude_symbols", list)
    if not all(isinstance(s, str) for s in excluded):
        raise ConfigError("[screener] exclude_symbols must be a list of symbols")

    horizons = _require(config, "predictions", "horizons", list)
    tradable = _require(config, "predictions", "tradable_horizons", list)
    for h in horizons + tradable:
        if h not in ALLOWED_HORIZONS:
            raise ConfigError(f"unknown horizon {h!r}; allowed: {', '.join(ALLOWED_HORIZONS)}")
    if not set(tradable) <= {"1w", "1m"}:
        raise ConfigError("only 1w and 1m horizons may trade")
    if not set(tradable) <= set(horizons):
        raise ConfigError("every tradable horizon must also be predicted")

    _require(config, "risk", "max_positions", int, 1, 5)
    _require(config, "risk", "max_position_pct", float, 0.01, 0.20)
    _require(config, "risk", "min_order_usd", float, 1.0)
    _require(config, "risk", "max_new_positions_per_day", int, 0, 3)
    _require(config, "risk", "buy_threshold", float, 0.5, 1.0)
    _require(config, "risk", "sell_below", float, 0.0, 1.0)
    _require(config, "risk", "cost_per_side", float, 0.0, 0.05)
    _require(config, "risk", "order_delay_minutes", int, 0, 300)
    _require(config, "risk", "max_price_age_minutes", int, 1, 1440)

    _require(config, "lessons", "max_active", int, 0, 15)
    _require(config, "lessons", "min_samples", int, 30)
    _require(config, "lessons", "min_distinct_dates", int, 10)
    _require(config, "lessons", "max_shift", float, 0.01, 0.25)
    _require(config, "lessons", "max_proposals", int, 0, 5)
    _require(config, "lessons", "review_min_resolved", int, 0)
    _require(config, "backup", "mount", str)
    folder = _require(config, "backup", "folder", str)
    if not folder or folder.startswith(("/", "\\")) or ".." in folder:
        raise ConfigError("[backup] folder must be a folder below the mount")
    _require(config, "backup", "keep", int, 1, 1000)
    drive = _require(config, "backup", "drive", str)
    if drive and not drive.partition(":")[2].strip("/"):
        raise ConfigError("[backup] drive must name a folder, like remote:folder")
    _require(config, "backup", "drive_keep_days", int, 7, 3650)
    _require(config, "calibration", "min_samples", int, 30)
    _require(config, "calibration", "min_dates", int, 10)
    _require(config, "calibration", "pseudo_count", float, 1, 1000)


def load_settings(root: Path = PROJECT_ROOT, environ: dict[str, str] | None = None) -> Settings:
    """Load and validate everything. Raises ConfigError / LiveTradingRefused."""
    check_environment(environ)
    config_path = root / "config.toml"
    if not config_path.exists():
        raise ConfigError(f"{config_path} not found")
    with config_path.open("rb") as f:
        config = tomllib.load(f)
    validate_config(config)
    secrets = load_env_file(root / ".env")
    unknown = set(secrets) - set(SECRET_NAMES)
    if unknown:
        raise ConfigError(f".env has unknown keys: {', '.join(sorted(unknown))}")
    return Settings(root=root, config=config, secrets=secrets)


# --- STOP switch ------------------------------------------------------------

def stop_file_present(root: Path = PROJECT_ROOT) -> bool:
    """A file named STOP in the project folder blocks all new orders."""
    return (root / "STOP").exists()
