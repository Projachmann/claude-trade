import pytest

from agent.config import (
    PAPER_TRADING_URL,
    ConfigError,
    LiveTradingRefused,
    check_data_url,
    check_trading_url,
    load_env_file,
    load_settings,
    stop_file_present,
)


# --- paper-only guard --------------------------------------------------------

@pytest.mark.parametrize("url", [
    PAPER_TRADING_URL,
    PAPER_TRADING_URL + "/v2/orders",
    "https://paper-api.alpaca.markets:443/v2/account",
])
def test_paper_url_allowed(url):
    check_trading_url(url)


@pytest.mark.parametrize("url", [
    "https://api.alpaca.markets",                       # live trading
    "https://api.alpaca.markets/v2/orders",
    "http://paper-api.alpaca.markets",                  # not https
    "https://paper-api.alpaca.markets.evil.com",        # look-alike host
    "https://evil.com/paper-api.alpaca.markets",
    "https://paper-api.alpaca.markets:8443",
    "https://data.alpaca.markets",                      # data host is not for orders
    "",
])
def test_other_trading_urls_refused(url):
    with pytest.raises(LiveTradingRefused):
        check_trading_url(url)


def test_data_url_guard():
    check_data_url("https://data.alpaca.markets/v2/stocks/bars")
    with pytest.raises(ConfigError):
        check_data_url("https://api.alpaca.markets/v2/stocks/bars")


def test_live_url_in_environment_refuses_start(project):
    with pytest.raises(LiveTradingRefused):
        load_settings(project, environ={"APCA_API_BASE_URL": "https://api.alpaca.markets"})


def test_paper_url_in_environment_is_fine(project):
    load_settings(project, environ={"APCA_API_BASE_URL": PAPER_TRADING_URL})


def test_live_url_in_config_refuses_start(project):
    cfg = project / "config.toml"
    cfg.write_text(cfg.read_text() + '\n[alpaca]\nbase_url = "https://api.alpaca.markets"\n')
    with pytest.raises(LiveTradingRefused):
        load_settings(project, environ={})


# --- settings ----------------------------------------------------------------

def test_real_config_loads(project):
    s = load_settings(project, environ={})
    assert s.config["claude"]["model"] == "claude-opus-5-6"
    assert s.db_path == project / "data" / "agent.db"


@pytest.mark.parametrize("old,new", [
    ("max_positions = 5", "max_positions = 6"),
    ("max_position_pct = 0.20", "max_position_pct = 0.5"),
    ("max_new_positions_per_day = 3", "max_new_positions_per_day = 4"),
    ("buy_threshold = 0.58", "buy_threshold = 0.4"),
    ("max_retries = 1", "max_retries = 3"),
    ('tradable_horizons = ["1w", "1m"]', 'tradable_horizons = ["1d", "1w"]'),
    ('"1y", "5y", "10y"]', '"1y", "1h"]'),
    ('market_timezone = "America/New_York"', 'market_timezone = "Europe/Berlin"'),
])
def test_out_of_range_settings_rejected(project, old, new):
    cfg = project / "config.toml"
    text = cfg.read_text()
    assert old in text
    cfg.write_text(text.replace(old, new))
    with pytest.raises(ConfigError):
        load_settings(project, environ={})


def test_missing_setting_rejected(project):
    cfg = project / "config.toml"
    cfg.write_text(cfg.read_text().replace("min_order_usd = 1.0", ""))
    with pytest.raises(ConfigError, match="min_order_usd"):
        load_settings(project, environ={})


# --- secrets -----------------------------------------------------------------

def test_env_file_parsing(tmp_path):
    env = tmp_path / ".env"
    env.write_text('# comment\n\nALPACA_API_KEY_ID=abc\nexport ALPACA_API_SECRET_KEY="s3 cret"\nNTFY_TOPIC=\n')
    assert load_env_file(env) == {"ALPACA_API_KEY_ID": "abc", "ALPACA_API_SECRET_KEY": "s3 cret", "NTFY_TOPIC": ""}


def test_missing_env_file_is_empty(tmp_path):
    assert load_env_file(tmp_path / ".env") == {}


def test_secrets_never_in_repr(project):
    (project / ".env").write_text("ALPACA_API_SECRET_KEY=supersecretvalue\n")
    s = load_settings(project, environ={})
    assert "supersecretvalue" not in repr(s)
    assert "supersecretvalue" not in str(s)
    assert s.secret_status()["ALPACA_API_SECRET_KEY"] is True
    assert s.secret_status()["ALPACA_API_KEY_ID"] is False


def test_missing_secret_raises(project):
    s = load_settings(project, environ={})
    with pytest.raises(ConfigError, match="ALPACA_API_KEY_ID"):
        s.secret("ALPACA_API_KEY_ID")


def test_unknown_env_key_rejected(project):
    (project / ".env").write_text("ANTHROPIC_API_KEY=x\n")
    with pytest.raises(ConfigError, match="unknown"):
        load_settings(project, environ={})


# --- STOP --------------------------------------------------------------------

def test_stop_file(tmp_path):
    assert not stop_file_present(tmp_path)
    (tmp_path / "STOP").touch()
    assert stop_file_present(tmp_path)
