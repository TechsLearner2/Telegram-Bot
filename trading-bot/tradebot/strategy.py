"""Trading strategies: explicit, boring, testable rules.

The bot is NOT restricted to one strategy — the owner switches live with
/strategy <name> (store key `strategy`; env STRATEGY is the boot default):

  sma_cross     SMA(fast/slow) crossover — momentum (default)
  ema_pullback  EMA(9/21) pullback — buy dips in uptrends, exit on breaks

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


# ── EMA(9/21) pullback strategy ─────────────────────────────

def ema_values(values: list[float], period: int) -> list[float]:
    """EMA aligned to closes[period-1:]; first point is the SMA seed."""
    if period <= 0 or len(values) < period:
        return []
    k = 2.0 / (period + 1)
    out = [sum(values[:period]) / period]
    for v in values[period:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def ema_pullback_signal(closes: list[float], fast: int = 9, slow: int = 21) -> Signal:
    """EMA(9/21) pullback:

    SELL — trend broken (close < slow EMA) or fast×slow death cross.
    BUY  — uptrend (fast EMA > slow EMA) AND yesterday closed at/below the
           fast EMA (the pullback) AND today reclaimed it (the bounce).
    HOLD — anything else.
    """
    if fast >= slow:
        raise ValueError("fast must be < slow")
    if len(closes) < slow + 2:
        return Signal(HOLD, closes[-1] if closes else 0.0)
    e_fast = ema_values(closes, fast)
    e_slow = ema_values(closes, slow)
    if not e_fast or not e_slow:
        return Signal(HOLD, closes[-1])
    price = closes[-1]
    f_now, s_now = e_fast[-1], e_slow[-1]
    f_prev, s_prev = e_fast[-2], e_slow[-2]

    # Exits first — safety direction always wins.
    if price < s_now or (f_prev >= s_prev and f_now < s_now):
        return Signal(SELL, price, f_now, s_now)
    # Entry: uptrend + pullback to the fast EMA + bounce back above it.
    if f_now > s_now and closes[-2] <= f_prev and price > f_now:
        return Signal(BUY, price, f_now, s_now)
    return Signal(HOLD, price, f_now, s_now)


# ── registry: resolve / describe / dispatch ─────────────────

DEFAULT_STRATEGY = "sma_cross"

STRATEGY_ALIASES = {
    "sma": "sma_cross",
    "sma_cross": "sma_cross",
    "sma2050": "sma_cross",
    "cross": "sma_cross",
    "ema": "ema_pullback",
    "ema921": "ema_pullback",
    "ema_pullback": "ema_pullback",
    "pullback": "ema_pullback",
}


def normalize_strategy(raw: str | None) -> str:
    """Alias → canonical name; anything unknown falls back to the default."""
    return STRATEGY_ALIASES.get((raw or "").strip().lower(), DEFAULT_STRATEGY)


def resolve_strategy(store, settings) -> str:
    """Active strategy: /strategy store override → env STRATEGY → default."""
    raw = store.get_state("strategy") or settings.strategy
    return normalize_strategy(raw)


def strategy_label(name: str, settings) -> str:
    if name == "ema_pullback":
        return "EMA(9/21) pullback"
    return f"SMA({settings.fast}/{settings.slow})"


def signal_param_names(name: str, settings) -> tuple[str, str]:
    """(fast, slow) display names for a Signal's MA values."""
    if name == "ema_pullback":
        return "EMA9", "EMA21"
    return f"SMA{settings.fast}", f"SMA{settings.slow}"


def generate_for(name: str, closes: list[float], settings) -> Signal:
    """Dispatch to the active strategy's signal function."""
    if name == "ema_pullback":
        return ema_pullback_signal(closes)  # fixed 9/21 — its own identity
    return generate_signal(closes, settings.fast, settings.slow)
