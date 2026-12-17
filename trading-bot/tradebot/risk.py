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
