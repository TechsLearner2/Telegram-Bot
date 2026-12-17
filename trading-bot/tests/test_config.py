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
