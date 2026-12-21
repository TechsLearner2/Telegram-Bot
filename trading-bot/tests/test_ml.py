"""Local walk-forward logistic model (task-25) — deterministic, dependency-free."""
from __future__ import annotations

from tradebot.ml import MIN_BARS, analyze


def _uptrend(n: int = 80) -> list[float]:
    # rising with a small oscillation so both up/down labels exist
    return [100 + 0.3 * i + (1.0 if i % 7 == 0 else -0.5) for i in range(n)]


def _downtrend(n: int = 80) -> list[float]:
    return [200 - 0.3 * i + (1.0 if i % 7 == 0 else -0.5) for i in range(n)]


def test_uptrend_predicts_up_with_walkforward_accuracy():
    result = analyze(_uptrend(), [1000.0] * 80)
    assert result is not None
    assert result.p_up > 0.5
    assert 0.0 <= result.accuracy <= 1.0
    assert result.holdout_n >= 10
    assert result.train_accuracy > 0.5
    assert result.n == 79


def test_downtrend_predicts_down():
    result = analyze(_downtrend(), [1000.0] * 80)
    assert result is not None
    assert result.p_up < 0.5


def test_too_few_bars_returns_none():
    assert analyze([100.0] * (MIN_BARS - 1)) is None


def test_constant_series_is_degenerate():
    assert analyze([100.0] * 80) is None


def test_deterministic_on_same_input():
    closes = _uptrend()
    first = analyze(closes, [500.0] * 80)
    second = analyze(closes, [500.0] * 80)
    assert first is not None and second is not None
    assert first == second


def test_volumes_optional_and_tolerated():
    closes = _uptrend()
    with_vols = analyze(closes, [1000.0] * 80)
    without = analyze(closes)
    mismatched = analyze(closes, [1.0] * 5)
    assert with_vols is not None and without is not None and mismatched is not None
