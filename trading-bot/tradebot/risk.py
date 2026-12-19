"""Risk guardrails — pure decisions, easy to unit-test.

Enforced on every entry:
  * kill switch (persisted flag) blocks everything
  * max concurrent open positions
  * per-trade notional cap (sizes the quantity)
  * daily loss cap measured against the day-start equity
  * no re-entry into a symbol already held or pending
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import Settings


@dataclass(frozen=True)
class RiskCaps:
    """Effective caps for one cycle: fixed-$ OR equity-relative modes."""

    per_trade_notional: float
    daily_max_loss: float
    stop_loss_pct: float
    trade_pct: float   # 0 = fixed-$ mode
    daily_pct: float   # 0 = fixed-$ mode


def resolve_caps(store, settings: Settings, equity: float) -> RiskCaps:
    """Merge /risk store overrides → env Settings → legacy fixed $ values.

    Store keys (set by the owner's /risk command): risk_trade_pct,
    risk_daily_pct, risk_stop_pct. A pct > 0 sizes the cap as a percentage
    of current equity; 0 falls back to the fixed dollar amount (or turns
    the stop-loss off).
    """

    def pick(key: str, default: float) -> float:
        raw = store.get_state(key)
        if raw:
            try:
                value = float(raw)
            except ValueError:
                return float(default)
            if value >= 0:
                return value
        return float(default)

    trade_pct = pick("risk_trade_pct", settings.risk_per_trade_pct)
    daily_pct = pick("risk_daily_pct", settings.daily_loss_pct)
    stop_pct = pick("risk_stop_pct", settings.stop_loss_pct)

    notional = equity * trade_pct / 100.0 if trade_pct > 0 else settings.per_trade_notional
    daily_cap = equity * daily_pct / 100.0 if daily_pct > 0 else settings.daily_max_loss
    if notional <= 0:
        notional = settings.per_trade_notional
    if daily_cap <= 0:
        daily_cap = settings.daily_max_loss
    return RiskCaps(notional, daily_cap, stop_pct, trade_pct, daily_pct)


@dataclass(frozen=True)
class RiskDecision:
    allowed: bool
    reason: str
    quantity: int = 0


def size_quantity(price: float, notional: float) -> int:
    """Whole shares affordable with `notional` at `price` (min 1 if affordable)."""
    if price <= 0 or notional <= 0:
        return 0
    return int(notional // price)


def check_entry(
    *,
    settings: Settings,
    killed: bool,
    symbol: str,
    price: float,
    open_position_symbols: set[str],
    pending_symbols: set[str],
    day_start_equity: float | None,
    equity: float | None,
) -> RiskDecision:
    if killed:
        return RiskDecision(False, "kill switch is active")
    if symbol in open_position_symbols:
        return RiskDecision(False, f"already holding {symbol}")
    if symbol in pending_symbols:
        return RiskDecision(False, f"pending order for {symbol}")
    if len(open_position_symbols) >= settings.max_positions:
        return RiskDecision(
            False,
            f"max positions reached ({len(open_position_symbols)}/{settings.max_positions})",
        )
    if day_start_equity is not None and equity is not None:
        daily_pnl = equity - day_start_equity
        if daily_pnl <= -settings.daily_max_loss:
            return RiskDecision(
                False,
                f"daily loss cap hit ({daily_pnl:.2f} <= -{settings.daily_max_loss:.2f})",
            )
    qty = size_quantity(price, settings.per_trade_notional)
    if qty < 1:
        return RiskDecision(
            False,
            f"notional {settings.per_trade_notional:.0f} cannot afford 1 share at {price:.2f}",
        )
    return RiskDecision(True, "ok", qty)


def check_exit(
    *,
    killed: bool,
    symbol: str,
    positions: dict[str, float],
    pending_symbols: set[str],
) -> RiskDecision:
    """Exits are always permitted (liquidation is the safe direction) except
    while an order for the symbol is already in flight or the kill switch is
    mid-cancel — halting here would leave the loop re-sending sells."""
    if killed:
        return RiskDecision(False, "kill switch is active")
    if symbol not in positions:
        return RiskDecision(False, f"no position in {symbol}")
    if symbol in pending_symbols:
        return RiskDecision(False, f"pending order for {symbol}")
    qty = int(positions[symbol])
    if qty < 1:
        return RiskDecision(False, f"position in {symbol} rounds to zero shares")
    return RiskDecision(True, "ok", qty)
