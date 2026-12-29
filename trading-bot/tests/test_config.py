import pytest

from tradebot.config import SANDBOX_HOSTS, load_settings


def _env(**overrides) -> dict[str, str]:
    env = {
        "TELEGRAM_BOT_TOKEN": "123:TEST",
        "TRADE_OWNER_ID": "7",
        "WEBULL_APP_KEY": "k",
        "WEBULL_APP_SECRET": "s",
    }
    env.update(overrides)
    return env


def test_minimal_env_loads_with_sandbox_defaults():
    settings = load_settings(_env())
    assert settings.environment == "sandbox"
    assert settings.region == "my"
    assert settings.sandbox_host == SANDBOX_HOSTS["my"]
    assert "uat" in settings.sandbox_host or "sandbox" in settings.sandbox_host
    assert settings.symbols == ("AAPL", "MSFT", "NVDA")
    assert settings.fast < settings.slow


def test_us_region_resolves_sandbox_host():
    settings = load_settings(_env(WEBULL_REGION="us"))
    assert settings.sandbox_host == "api.sandbox.webull.com"


def test_missing_token_refused():
    with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN"):
        load_settings(_env(TELEGRAM_BOT_TOKEN=""))


def test_missing_owner_refused():
    with pytest.raises(ValueError, match="TRADE_OWNER_ID"):
        load_settings(_env(TRADE_OWNER_ID="0"))


def test_missing_webull_keys_refused():
    with pytest.raises(ValueError, match="WEBULL_APP_KEY"):
        load_settings(_env(WEBULL_APP_KEY="", WEBULL_APP_SECRET=""))


@pytest.mark.parametrize("value", ["production", "prod", "live"])
def test_production_environment_refused(value):
    with pytest.raises(ValueError, match="sandbox"):
        load_settings(_env(WEBULL_ENVIRONMENT=value))


def test_unknown_region_refused():
    with pytest.raises(ValueError, match="sandbox host"):
        load_settings(_env(WEBULL_REGION="mars"))


def test_bad_sma_params_refused():
    with pytest.raises(ValueError, match="STRATEGY_FAST"):
        load_settings(_env(STRATEGY_FAST="50", STRATEGY_SLOW="20"))


def test_symbols_normalized_and_deduped():
    settings = load_settings(_env(STRATEGY_SYMBOLS="aapl, MSFT; aapl, nvda"))
    assert settings.symbols == ("AAPL", "MSFT", "NVDA")


def test_risk_limits_must_be_positive():
    with pytest.raises(ValueError, match="risk limits"):
        load_settings(_env(RISK_DAILY_MAX_LOSS="0"))


def test_risk_pack_env_values():
    settings = load_settings(
        _env(RISK_PER_TRADE_PCT="1.5", DAILY_LOSS_PCT="2", STOP_LOSS_PCT="3.5")
    )
    assert settings.risk_per_trade_pct == 1.5
    assert settings.daily_loss_pct == 2.0
    assert settings.stop_loss_pct == 3.5


def test_risk_pack_env_defaults():
    settings = load_settings(_env())
    assert settings.risk_per_trade_pct == 0.0   # fixed-$ mode by default
    assert settings.daily_loss_pct == 0.0
    assert settings.stop_loss_pct == 2.0        # stop-loss ON by default


def test_max_universe_env():
    assert load_settings(_env()).max_universe == 20
    assert load_settings(_env(MAX_UNIVERSE="50")).max_universe == 50


def test_render_sync_env_parsing():
    settings = load_settings(_env(RENDER_API_KEY="rk-1", RENDER_SERVICE_ID="svc-9"))
    assert settings.render_api_key == "rk-1"
    assert settings.render_service_id == "svc-9"
    defaults = load_settings(_env())
    assert defaults.render_api_key == ""
    assert defaults.render_service_id == ""


def test_strategy_env_parsing():
    settings = load_settings(_env())
    assert settings.strategy == "ema_pullback"                 # default (EMA 9/21)
    settings = load_settings(_env(STRATEGY="EMA921"))
    assert settings.strategy == "ema921"                       # lowercased raw
    # legacy values pass through config raw; resolve_strategy normalizes them
    settings = load_settings(_env(STRATEGY="sma_cross"))
    assert settings.strategy == "sma_cross"


def test_research_toggles_default_on_and_env_off():
    settings = load_settings(_env())
    assert settings.briefing is True
    assert settings.autoresearch is True

    off = load_settings(_env(BRIEFING="0", AUTORESEARCH="0"))
    assert off.briefing is False
    assert off.autoresearch is False

    on = load_settings(_env(BRIEFING="1", AUTORESEARCH="1"))
    assert on.briefing is True
    assert on.autoresearch is True


def test_readiness_gate_thresholds_default_and_env():
    settings = load_settings(_env())
    assert settings.ready_min_trades == 30
    assert settings.ready_min_win_rate == 45.0
    assert settings.ready_min_expectancy == 0.0
    assert settings.ready_min_profit_factor == 1.1
    assert settings.ready_max_dd_pct == 10.0
    assert settings.ready_min_days == 14

    tuned = load_settings(
        _env(
            READY_MIN_TRADES="5",
            READY_MIN_WIN_RATE="40",
            READY_MAX_DD_PCT="25",
            READY_MIN_DAYS="7",
        )
    )
    assert tuned.ready_min_trades == 5
    assert tuned.ready_min_win_rate == 40.0
    assert tuned.ready_max_dd_pct == 25.0
    assert tuned.ready_min_days == 7


def _moomoo_env(**overrides):
    env = {
        "TELEGRAM_BOT_TOKEN": "123:TEST",
        "TRADE_OWNER_ID": "7",
        "MOOMOO_ACCESS_TOKEN": "token-test",
    }
    env.update(overrides)
    return env


def test_moomoo_is_default_for_new_environment():
    settings = load_settings(_moomoo_env())
    assert settings.trade_provider == "moomoo"
    assert settings.region == "us"
    assert settings.sandbox_host == ""
    assert settings.moomoo_market_prefix == "US"
    assert settings.moomoo_market_id == 100
    assert settings.max_universe == 20


def test_explicit_moomoo_wins_over_legacy_webull_variables():
    settings = load_settings(
        _moomoo_env(TRADE_PROVIDER="moomoo", WEBULL_APP_KEY="old", WEBULL_APP_SECRET="old")
    )
    assert settings.trade_provider == "moomoo"
    assert settings.webull_account_id == ""


def test_moomoo_refresh_token_can_be_used_without_access_token():
    settings = load_settings(
        _moomoo_env(MOOMOO_ACCESS_TOKEN="", MOOMOO_REFRESH_TOKEN="refresh", MOOMOO_CLIENT_ID="client")
    )
    assert settings.moomoo_refresh_token == "refresh"
    assert settings.moomoo_client_id == "client"


def test_moomoo_requires_oauth_credential():
    with pytest.raises(ValueError, match="MOOMOO_ACCESS_TOKEN"):
        load_settings(_moomoo_env(MOOMOO_ACCESS_TOKEN=""))
    with pytest.raises(ValueError, match="MOOMOO_CLIENT_ID"):
        load_settings(_moomoo_env(MOOMOO_ACCESS_TOKEN="", MOOMOO_REFRESH_TOKEN="refresh"))


def test_moomoo_rejects_malaysia_and_ambiguous_symbols():
    with pytest.raises(ValueError, match="US stocks/ETFs only"):
        load_settings(_moomoo_env(MOOMOO_MARKET_PREFIX="BMS", MOOMOO_MARKET_ID="999"))
    with pytest.raises(ValueError, match="ambiguous"):
        load_settings(_moomoo_env(STRATEGY_SYMBOLS="1155"))
    with pytest.raises(ValueError, match="non-US"):
        load_settings(_moomoo_env(STRATEGY_SYMBOLS="BMS.1155"))


def test_moomoo_rejects_non_official_host():
    with pytest.raises(ValueError, match="official"):
        load_settings(_moomoo_env(MOOMOO_BASE_URL="https://example.com"))
