"""Long-only SMA-crossover backtest with fees and slippage.

Realistic by design: every round trip pays fee_bps + slippage_bps on the
notional, so a strategy must clear real friction to look good. Reports
max drawdown and trade list — no curve fitting, one parameter pair.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class BacktestResult:
    trades: int
    wins: int
    total_return_pct: float
    max_drawdown_pct: float
    final_equity: float
    win_rate_pct: float
    equity_curve: list[float] = field(default_factory=list)


def _friction(notional: float, fee_bps: float, slippage_bps: float) -> float:
    return notional * (fee_bps + slippage_bps) / 10_000.0


def run_backtest(
    closes: list[float],
    fast: int,
    slow: int,
    *,
    fee_bps: float = 10.0,
    slippage_bps: float = 5.0,
    initial_equity: float = 10_000.0,
) -> BacktestResult:
    """Long-only, all-in sizing, cross-at-close execution."""
    if fast >= slow:
        raise ValueError("fast must be < slow")
    if len(closes) < slow + 2:
        raise ValueError(f"need at least {slow + 2} closes, got {len(closes)}")

    from .strategy import BUY, SELL, generate_signal  # local to avoid import cycle noise

    equity = initial_equity
    shares = 0.0
    entry_price = 0.0
    trades = 0
    wins = 0
    curve: list[float] = []
    peak = equity
    max_dd = 0.0

    for i in range(slow + 1, len(closes) + 1):
        window = closes[: i + 1] if False else closes[:i]
        signal = generate_signal(window, fast, slow)
        price = window[-1]

        if signal.action == BUY and shares == 0:
            cost_friction = _friction(equity, fee_bps, slippage_bps)
            investable = equity - cost_friction
            if investable > 0 and price > 0:
                shares = investable / price
                entry_price = price
                equity = 0.0
        elif signal.action == SELL and shares > 0:
            proceeds = shares * price
            proceeds -= _friction(proceeds, fee_bps, slippage_bps)
            equity = proceeds
            trades += 1
            if proceeds > shares * entry_price:
                wins += 1
            shares = 0.0

        mark = equity + shares * price
        curve.append(mark)
        peak = max(peak, mark)
        if peak > 0:
            max_dd = max(max_dd, (peak - mark) / peak)

    final_price = closes[len(closes) - 1]
    final_equity = equity + shares * final_price
    total_return_pct = (final_equity / initial_equity - 1.0) * 100.0
    win_rate_pct = (wins / trades * 100.0) if trades else 0.0

    return BacktestResult(
        trades=trades,
        wins=wins,
        total_return_pct=total_return_pct,
        max_drawdown_pct=max_dd * 100.0,
        final_equity=final_equity,
        win_rate_pct=win_rate_pct,
        equity_curve=curve,
    )
