"""SMA crossover strategy: explicit, boring, testable rules.

Entry: fast SMA crosses above slow SMA (momentum up).
Exit : fast SMA crosses below slow SMA (momentum down).
Sizing and caps live in risk.py — this module only decides direction.
"""
from __future__ import annotations

from dataclasses import dataclass

BUY = "BUY"
SELL = "SELL"
HOLD = "HOLD"


@dataclass(frozen=True)
class Signal:
    action: str          # BUY | SELL | HOLD
    price: float         # close used for the decision
    fast_sma: float | None = None
    slow_sma: float | None = None


def sma(values: list[float], window: int) -> float | None:
    """Simple moving average of the last `window` values, or None if too short."""
    if window <= 0 or len(values) < window:
        return None
    return sum(values[-window:]) / window


def generate_signal(closes: list[float], fast: int, slow: int) -> Signal:
    """Cross detection over a close-price series (oldest → newest)."""
    if fast >= slow:
        raise ValueError("fast must be < slow")
    if len(closes) < slow + 1:
        return Signal(HOLD, closes[-1] if closes else 0.0)

    now_fast = sma(closes, fast)
    now_slow = sma(closes, slow)
    prev_fast = sma(closes[:-1], fast)
    prev_slow = sma(closes[:-1], slow)
    price = closes[-1]

    if None in (now_fast, now_slow, prev_fast, prev_slow):
        return Signal(HOLD, price)

    if prev_fast <= prev_slow and now_fast > now_slow:
        return Signal(BUY, price, now_fast, now_slow)
    if prev_fast >= prev_slow and now_fast < now_slow:
        return Signal(SELL, price, now_fast, now_slow)
    return Signal(HOLD, price, now_fast, now_slow)
