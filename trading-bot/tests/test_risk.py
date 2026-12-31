from tradebot.config import Settings
from tradebot.risk import check_entry, check_exit, size_quantity


def _settings(**overrides) -> Settings:
    base = dict(
        telegram_token="t",
        owner_id=7,
        trade_provider="moomoo",
        moomoo_access_token="token-test",
        per_trade_notional=1000.0,
        max_positions=2,
        daily_max_loss=100.0,
    )
    base.update(overrides)
    return Settings(**base)


def _entry(settings, **overrides):
    kwargs = dict(
        settings=settings,
        killed=False,
        symbol="AAPL",
        price=50.0,
        open_position_symbols=set(),
        pending_symbols=set(),
        day_start_equity=10_000.0,
        equity=10_100.0,
    )
    kwargs.update(overrides)
    return check_entry(**kwargs)


def test_size_quantity():
    assert size_quantity(50.0, 1000.0) == 20
    assert size_quantity(0, 1000.0) == 0
    assert size_quantity(50.0, 0) == 0
    assert size_quantity(1500.0, 1000.0) == 0


def test_happy_path_allows_with_size():
    decision = _entry(_settings())
    assert decision.allowed and decision.quantity == 20


def test_kill_switch_blocks_entry():
    decision = _entry(_settings(), killed=True)
    assert not decision.allowed and "kill" in decision.reason


def test_already_holding_blocks_reentry():
    decision = _entry(_settings(), open_position_symbols={"AAPL"})
    assert not decision.allowed and "holding" in decision.reason


def test_pending_order_blocks_entry():
    decision = _entry(_settings(), pending_symbols={"AAPL"})
    assert not decision.allowed and "pending" in decision.reason


def test_max_positions_blocks_entry():
    decision = _entry(_settings(), open_position_symbols={"MSFT", "NVDA"})
    assert not decision.allowed and "max positions" in decision.reason


def test_daily_loss_cap_blocks_entry():
    decision = _entry(_settings(), day_start_equity=10_000.0, equity=9_850.0)
    assert not decision.allowed and "daily loss cap" in decision.reason


def test_daily_loss_cap_ignores_missing_equity():
    decision = _entry(_settings(), day_start_equity=None, equity=None)
    assert decision.allowed


def test_notional_too_small_blocks_entry():
    decision = _entry(_settings(per_trade_notional=10.0), price=50.0)
    assert not decision.allowed and "cannot afford" in decision.reason


def test_exit_allowed_when_held():
    decision = check_exit(
        killed=False, symbol="AAPL", positions={"AAPL": 10.0}, pending_symbols=set()
    )
    assert decision.allowed and decision.quantity == 10


def test_exit_blocked_when_kill_or_pending_or_absent():
    assert not check_exit(killed=True, symbol="AAPL", positions={"AAPL": 10.0}, pending_symbols=set()).allowed
    assert not check_exit(killed=False, symbol="AAPL", positions={"AAPL": 10.0}, pending_symbols={"AAPL"}).allowed
    assert not check_exit(killed=False, symbol="AAPL", positions={}, pending_symbols=set()).allowed


# ── resolve_caps: fixed $ vs equity-% vs /risk overrides ────

class _StateStore:
    def __init__(self, state=None):
        self.state = dict(state or {})

    def get_state(self, key):
        return self.state.get(key)


def test_resolve_caps_fixed_defaults():
    from tradebot.config import Settings
    from tradebot.risk import resolve_caps

    caps = resolve_caps(_StateStore(), Settings(), 50_000.0)
    assert caps.per_trade_notional == 1000.0
    assert caps.daily_max_loss == 200.0
    assert caps.stop_loss_pct == 2.0
    assert caps.trade_pct == 0.0 and caps.daily_pct == 0.0


def test_resolve_caps_env_percentages():
    from tradebot.config import Settings
    from tradebot.risk import resolve_caps

    settings = Settings(risk_per_trade_pct=1.5, daily_loss_pct=3.0, stop_loss_pct=4.0)
    caps = resolve_caps(_StateStore(), settings, 100_000.0)
    assert caps.per_trade_notional == 1500.0     # 1.5% of 100k
    assert caps.daily_max_loss == 3000.0        # 3% of 100k
    assert caps.stop_loss_pct == 4.0


def test_resolve_caps_store_overrides_win():
    from tradebot.config import Settings
    from tradebot.risk import resolve_caps

    store = _StateStore(
        {"risk_trade_pct": "0.5", "risk_daily_pct": "2", "risk_stop_pct": "1.5"}
    )
    settings = Settings(risk_per_trade_pct=9.9)  # env must lose to /risk
    caps = resolve_caps(store, settings, 200_000.0)
    assert caps.per_trade_notional == 1000.0     # 0.5% of 200k
    assert caps.daily_max_loss == 4000.0        # 2% of 200k
    assert caps.stop_loss_pct == 1.5


def test_resolve_caps_zero_means_fixed_or_off():
    from tradebot.config import Settings
    from tradebot.risk import resolve_caps

    store = _StateStore({"risk_trade_pct": "0", "risk_daily_pct": "0", "risk_stop_pct": "0"})
    caps = resolve_caps(store, Settings(), 100_000.0)
    assert caps.per_trade_notional == 1000.0     # back to fixed $
    assert caps.daily_max_loss == 200.0
    assert caps.stop_loss_pct == 0.0            # stop-loss off
