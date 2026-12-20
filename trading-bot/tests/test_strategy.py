import pytest

from tradebot.strategy import BUY, HOLD, SELL, generate_signal, sma


def test_sma_basic():
    assert sma([1.0, 2.0, 3.0], 3) == pytest.approx(2.0)
    assert sma([1.0, 2.0], 3) is None
    assert sma([], 1) is None


def test_flat_series_holds():
    signal = generate_signal([10.0] * 10, fast=2, slow=3)
    assert signal.action == HOLD


def test_down_cross_is_sell_and_up_cross_is_buy():
    # Hand-computed with fast=2, slow=3:
    #   i=4 (price 5)  → fast crosses below slow → SELL
    #   i=6 (price 20) → fast crosses above slow → BUY
    closes = [10.0, 10.0, 10.0, 10.0, 5.0, 5.0, 20.0, 40.0, 60.0]
    actions = [
        generate_signal(closes[: i + 1], 2, 3).action for i in range(3, len(closes))
    ]
    assert actions[1] == SELL    # i == 4
    assert actions[3] == BUY     # i == 6
    assert BUY in actions and SELL in actions


def test_insufficient_data_holds():
    assert generate_signal([1.0, 2.0], 2, 3).action == HOLD


def test_fast_must_be_below_slow():
    with pytest.raises(ValueError):
        generate_signal([1.0] * 10, fast=3, slow=3)


def test_signal_carries_price_and_averages():
    closes = [10.0, 10.0, 10.0, 10.0, 5.0]
    signal = generate_signal(closes, 2, 3)
    assert signal.action == SELL
    assert signal.price == 5.0
    assert signal.fast_sma is not None and signal.slow_sma is not None
    assert signal.fast_sma < signal.slow_sma


# ── EMA(9/21) pullback strategy ─────────────────────────────

from types import SimpleNamespace  # noqa: E402

from tradebot.strategy import (  # noqa: E402
    DEFAULT_STRATEGY,
    STRATEGY_ALIASES,
    ema_pullback_signal,
    ema_values,
    generate_for,
    normalize_strategy,
    resolve_strategy,
    signal_param_names,
    strategy_label,
)


def test_ema_values_seed_and_shape():
    vals = [float(i) for i in range(1, 26)]           # 25 values, period 5
    e = ema_values(vals, 5)
    assert len(e) == len(vals) - 5 + 1                # aligned to closes[period-1:]
    assert e[0] == pytest.approx(sum(vals[:5]) / 5)   # SMA seed
    k = 2.0 / 6
    assert e[1] == pytest.approx(vals[5] * k + e[0] * (1 - k))
    assert ema_values(vals, 0) == []
    assert ema_values(vals, 99) == []


def test_ema_pullback_buys_the_bounce():
    # Flat base → rally (fast > slow) → dip below EMA9 → reclaim above it.
    closes = [100.0] * 30 + [101, 102, 103, 104, 105, 96.0, 102.0]
    sig = ema_pullback_signal(closes)
    assert sig.action == BUY
    assert sig.price == 102.0
    e9, e21 = ema_values(closes, 9), ema_values(closes, 21)
    assert sig.fast_sma == pytest.approx(e9[-1])
    assert sig.slow_sma == pytest.approx(e21[-1])
    assert e9[-1] > e21[-1]                           # uptrend precondition


def test_ema_pullback_sells_trend_break():
    closes = [100.0] * 30 + [95.0, 90.0]              # close < EMA21
    sig = ema_pullback_signal(closes)
    assert sig.action == SELL
    assert sig.slow_sma > sig.price


def test_ema_pullback_holds_on_flat_or_short_data():
    assert ema_pullback_signal([100.0] * 40).action == HOLD
    assert ema_pullback_signal([1.0, 2.0, 3.0]).action == HOLD   # < slow+2


def test_ema_pullback_rejects_bad_periods():
    with pytest.raises(ValueError):
        ema_pullback_signal([1.0] * 30, fast=21, slow=9)


# ── registry: aliases, resolve, dispatch ────────────────────

class _StateStore:
    def __init__(self, strategy=None):
        self._s = strategy

    def get_state(self, key):
        return self._s if key == "strategy" else None


def _ssettings(**over):
    base = dict(fast=20, slow=50, strategy="ema_pullback")
    base.update(over)
    return SimpleNamespace(**base)


def test_normalize_strategy_aliases_and_unknown():
    assert normalize_strategy("ema921") == "ema_pullback"
    assert normalize_strategy("EMA") == "ema_pullback"
    assert normalize_strategy("PULLBACK") == "ema_pullback"
    # legacy/unknown values (incl. the removed sma_cross) → the default
    assert normalize_strategy("sma_cross") == DEFAULT_STRATEGY
    assert normalize_strategy("sma") == DEFAULT_STRATEGY
    assert normalize_strategy("frobnicate") == DEFAULT_STRATEGY
    assert normalize_strategy(None) == DEFAULT_STRATEGY
    assert DEFAULT_STRATEGY == "ema_pullback"


def test_resolve_strategy_precedence_and_legacy_migration():
    settings = _ssettings()
    assert resolve_strategy(_StateStore(None), settings) == "ema_pullback"  # default
    assert resolve_strategy(_StateStore("ema921"), settings) == "ema_pullback"
    # env boot value when store has nothing
    assert resolve_strategy(
        _StateStore(None), _ssettings(strategy="ema_pullback")
    ) == "ema_pullback"
    # store wins over env (both normalize to the one live rule)
    assert resolve_strategy(
        _StateStore("pullback"), _ssettings(strategy="ema")
    ) == "ema_pullback"
    # legacy sma_cross left in store or env migrates to the live rule
    assert resolve_strategy(
        _StateStore("sma_cross"), _ssettings(strategy="sma_cross")
    ) == "ema_pullback"


def test_strategy_label_and_param_names():
    settings = _ssettings()
    assert strategy_label("ema_pullback", settings) == "EMA(9/21) pullback"
    assert strategy_label("sma_cross", settings) == "EMA(9/21) pullback"  # legacy name
    assert signal_param_names("ema_pullback", settings) == ("EMA9", "EMA21")
    assert signal_param_names("sma_cross", settings) == ("EMA9", "EMA21")  # legacy name


def test_generate_for_always_dispatches_to_ema():
    settings = _ssettings(fast=2, slow=3)
    closes = [100.0] * 40
    assert generate_for("ema_pullback", closes, settings) == ema_pullback_signal(closes)
    # legacy names are accepted at the call site but run the one live rule
    assert generate_for("sma_cross", closes, settings) == ema_pullback_signal(closes)
    assert generate_for("ema_pullback", closes, settings).action == HOLD
    # the SMA generator remains for /backtest only
    sma_closes = [10.0, 10.0, 10.0, 10.0, 5.0, 5.0, 20.0]
    assert generate_signal(sma_closes, 2, 3).action == BUY
    assert normalize_strategy("ema") == "ema_pullback"
    assert "ema_pullback" in STRATEGY_ALIASES
    assert "sma_cross" not in STRATEGY_ALIASES
