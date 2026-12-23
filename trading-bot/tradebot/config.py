"""Configuration for the paper-trading bot.

Every value comes from the environment. Production trading is impossible by
construction: the environment must be explicitly set to the sandbox and the
API host is looked up from a hard-coded sandbox-only map — no env var can
point this bot at a production Webull endpoint.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

# Sandbox / UAT hosts only. Production hosts are deliberately absent:
# selecting a region outside this map refuses to start.
SANDBOX_HOSTS: dict[str, str] = {
    "us": "api.sandbox.webull.com",
    "hk": "api.sandbox.webull.hk",
    "my": "my-api.uat.webullbroker.com",
    "sg": "sg-api.uat.webullbroker.com",
    "au": "au-api.uat.webullbroker.com",
    "uk": "uk-api.uat.webullbroker.com",
    "th": "th-api.uat.webullbroker.com",
}

_SANDBOX_ALIASES = {"sandbox", "uat", "paper", "papertrade", "paper_trade"}


def _env(environ: dict[str, str], name: str, default: str = "") -> str:
    return (environ.get(name) or default).strip()


def _env_int(environ: dict[str, str], name: str, default: int) -> int:
    raw = _env(environ, name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


def _env_float(environ: dict[str, str], name: str, default: float) -> float:
    raw = _env(environ, name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


def _env_symbols(environ: dict[str, str]) -> tuple[str, ...]:
    raw = _env(environ, "STRATEGY_SYMBOLS", "AAPL,MSFT,NVDA")
    seen: list[str] = []
    for part in raw.replace(";", ",").split(","):
        sym = part.strip().upper()
        if sym and sym not in seen:
            seen.append(sym)
    if not seen:
        raise ValueError("STRATEGY_SYMBOLS must contain at least one symbol")
    return tuple(seen)


@dataclass(frozen=True)
class Settings:
    telegram_token: str = ""
    owner_id: int = 0
    webull_app_key: str = ""
    webull_app_secret: str = ""
    webull_account_id: str = ""   # optional pin — else first account returned
    region: str = "my"
    environment: str = "sandbox"
    sandbox_host: str = ""
    symbols: tuple[str, ...] = ("AAPL", "MSFT", "NVDA")
    fast: int = 20
    slow: int = 50
    timespan: str = "M60"          # bar granularity for live signals
    backtest_timespan: str = "D"   # bar granularity for /backtest
    per_trade_notional: float = 1000.0
    max_positions: int = 3
    daily_max_loss: float = 200.0
    # Equity-relative risk (0 = off → use the fixed $ values above).
    # Overridable at runtime via /risk (store state wins over these).
    risk_per_trade_pct: float = 0.0
    daily_loss_pct: float = 0.0
    stop_loss_pct: float = 2.0  # per-position hard stop; 0 = off
    max_universe: int = 20      # symbols the strategy may watch/trade
    strategy: str = "ema_pullback"  # boot rule (EMA 9/21); /strategy overrides
    # Render Public API — auto-persist STRATEGY_SYMBOLS on universe changes
    # (Account Settings → API Keys; service id from the dashboard URL, svc-…)
    render_api_key: str = ""
    render_service_id: str = ""
    poll_seconds: int = 60
    fee_bps: float = 10.0
    slippage_bps: float = 5.0
    initial_equity: float = 10_000.0
    db_path: str = "data/tradebot.db"
    port: int = 8080
    # Optional /ai advisor (OpenRouter-compatible). Empty ai_key = /ai replies
    # "not configured"; boot is unaffected either way.
    ai_key: str = ""
    ai_base_url: str = "https://openrouter.ai/api/v1"
    ai_model: str = "openrouter/free"
    ai_cooldown_seconds: float = 5.0
    ai_web_search: bool = False
    # Self-research (both owner-toggleable at runtime via /briefing and
    # /autoresearch; store overrides these boot defaults)
    briefing: bool = True        # weekday 08:00 NY pre-market research DM
    autoresearch: bool = True    # research WHY when a symbol moves >= 3%
    # Paper→live readiness gates (/readiness) — tunable via READY_* env:
    ready_min_trades: int = 30
    ready_min_win_rate: float = 45.0
    ready_min_expectancy: float = 0.0
    ready_min_profit_factor: float = 1.1
    ready_max_dd_pct: float = 10.0
    ready_min_days: int = 14
    # ADHITHIYA-style passcode lock (empty = lock off → owner-only, as before)
    bot_passcode: str = ""
    max_passcode_attempts: int = 5
    passcode_lockout_seconds: int = 900


def load_settings(environ: dict[str, str] | None = None) -> Settings:
    """Build and validate Settings from the environment (or an injected map)."""
    env = dict(os.environ if environ is None else environ)

    telegram_token = _env(env, "TELEGRAM_BOT_TOKEN")
    if not telegram_token:
        raise ValueError("TELEGRAM_BOT_TOKEN is not set (get one from @BotFather)")

    owner_id = _env_int(env, "TRADE_OWNER_ID", 0)
    if owner_id <= 0:
        raise ValueError("TRADE_OWNER_ID must be your numeric Telegram user ID")

    app_key = _env(env, "WEBULL_APP_KEY")
    app_secret = _env(env, "WEBULL_APP_SECRET")
    if not app_key or not app_secret:
        raise ValueError(
            "WEBULL_APP_KEY / WEBULL_APP_SECRET are not set — generate sandbox keys "
            "in the Webull Developer Console (paperTrade / UAT)"
        )

    account_id = _env(env, "WEBULL_ACCOUNT_ID", "").strip()

    environment = _env(env, "WEBULL_ENVIRONMENT", "sandbox").lower()
    if environment not in _SANDBOX_ALIASES:
        raise ValueError(
            "WEBULL_ENVIRONMENT must name the sandbox (sandbox/uat/paper). "
            "This bot refuses to run against production — real trading is out of scope."
        )

    region = _env(env, "WEBULL_REGION", "my").lower()
    if region not in SANDBOX_HOSTS:
        raise ValueError(
            f"WEBULL_REGION={region!r} has no sandbox host configured "
            f"(supported: {', '.join(sorted(SANDBOX_HOSTS))})"
        )

    fast = _env_int(env, "STRATEGY_FAST", 20)
    slow = _env_int(env, "STRATEGY_SLOW", 50)
    if fast < 2 or slow < 2 or fast >= slow:
        raise ValueError("STRATEGY_FAST/STRATEGY_SLOW must satisfy 2 <= fast < slow")

    per_trade_notional = _env_float(env, "RISK_PER_TRADE_NOTIONAL", 1000.0)
    max_positions = _env_int(env, "RISK_MAX_POSITIONS", 3)
    daily_loss = _env_float(env, "RISK_DAILY_MAX_LOSS", 200.0)
    risk_per_trade_pct = _env_float(env, "RISK_PER_TRADE_PCT", 0.0)
    daily_loss_pct = _env_float(env, "DAILY_LOSS_PCT", 0.0)
    stop_loss_pct = _env_float(env, "STOP_LOSS_PCT", 2.0)
    max_universe = max(1, _env_int(env, "MAX_UNIVERSE", 20))
    strategy = _env(env, "STRATEGY", "ema_pullback").strip().lower()
    render_api_key = _env(env, "RENDER_API_KEY")
    render_service_id = _env(env, "RENDER_SERVICE_ID")
    if (
        per_trade_notional <= 0
        or max_positions < 1
        or daily_loss <= 0
        or risk_per_trade_pct < 0
        or daily_loss_pct < 0
        or stop_loss_pct < 0
    ):
        raise ValueError("risk limits must be positive (notional > 0, positions >= 1, loss > 0)")

    return Settings(
        telegram_token=telegram_token,
        owner_id=owner_id,
        webull_app_key=app_key,
        webull_app_secret=app_secret,
        webull_account_id=account_id,
        region=region,
        environment="sandbox",
        sandbox_host=SANDBOX_HOSTS[region],
        symbols=_env_symbols(env),
        fast=fast,
        slow=slow,
        timespan=_env(env, "STRATEGY_TIMESPAN", "M60").upper(),
        backtest_timespan=_env(env, "BACKTEST_TIMESPAN", "D").upper(),
        per_trade_notional=per_trade_notional,
        max_positions=max_positions,
        daily_max_loss=daily_loss,
        risk_per_trade_pct=risk_per_trade_pct,
        daily_loss_pct=daily_loss_pct,
        stop_loss_pct=stop_loss_pct,
        max_universe=max_universe,
        strategy=strategy,
        render_api_key=render_api_key,
        render_service_id=render_service_id,
        poll_seconds=max(15, _env_int(env, "TRADE_POLL_SECONDS", 60)),
        fee_bps=_env_float(env, "BACKTEST_FEE_BPS", 10.0),
        slippage_bps=_env_float(env, "BACKTEST_SLIPPAGE_BPS", 5.0),
        initial_equity=_env_float(env, "BACKTEST_INITIAL_EQUITY", 10_000.0),
        db_path=_env(env, "DB_PATH", "data/tradebot.db"),
        port=max(1, _env_int(env, "PORT", 8080)),
        ai_key=_env(env, "AI_KEY"),
        ai_base_url=_env(env, "AI_BASE_URL", "https://openrouter.ai/api/v1"),
        ai_model=_env(env, "AI_MODEL", "openrouter/free"),
        ai_cooldown_seconds=max(0.0, _env_float(env, "AI_COOLDOWN_SECONDS", 5.0)),
        ai_web_search=_env(env, "AI_WEB_SEARCH", "").strip().lower() in {"1", "true", "yes", "on"},
        briefing=_env(env, "BRIEFING", "1").strip().lower() in {"1", "true", "yes", "on"},
        autoresearch=_env(env, "AUTORESEARCH", "1").strip().lower() in {"1", "true", "yes", "on"},
        ready_min_trades=_env_int(env, "READY_MIN_TRADES", 30),
        ready_min_win_rate=_env_float(env, "READY_MIN_WIN_RATE", 45.0),
        ready_min_expectancy=_env_float(env, "READY_MIN_EXPECTANCY", 0.0),
        ready_min_profit_factor=_env_float(env, "READY_MIN_PROFIT_FACTOR", 1.1),
        ready_max_dd_pct=_env_float(env, "READY_MAX_DD_PCT", 10.0),
        ready_min_days=_env_int(env, "READY_MIN_DAYS", 14),
        bot_passcode=_env(env, "BOT_PASSCODE"),
        max_passcode_attempts=max(1, _env_int(env, "PASSCODE_MAX_ATTEMPTS", 5)),
        passcode_lockout_seconds=max(30, _env_int(env, "PASSCODE_LOCKOUT_SECONDS", 900)),
    )
