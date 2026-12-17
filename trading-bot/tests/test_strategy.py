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
