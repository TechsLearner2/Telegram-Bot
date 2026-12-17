import pytest

from tradebot.backtest import run_backtest


def _uptrend(n=40, start=100.0, step=1.0):
    return [start + step * i for i in range(n)]


def _wave():
    # down then up — gives the cross strategy something to do
    down = [100 - i * 2 for i in range(20)]       # 100 → 62
    up = [down[-1] + i * 3 for i in range(30)]    # 62 → 149
    return down + up


def test_round_trip_gains_money():
    # dip → rally → sell-off: one full cross-in and cross-out round trip
    dip = [100 - 2 * i for i in range(10)]         # 100 → 82
    rally = [82 + i for i in range(30)]            # 82 → 111
    sell_off = [111 - 2 * i for i in range(15)]    # 111 → 82
    result = run_backtest(dip + rally + sell_off, fast=3, slow=5,
                          fee_bps=0, slippage_bps=0)
    assert result.trades == 1
    assert result.wins == 1
    assert result.total_return_pct > 0
    assert result.final_equity > 10_000
    assert 0 <= result.win_rate_pct <= 100
    assert result.max_drawdown_pct >= 0


def test_fees_and_slippage_reduce_returns():
    clean = run_backtest(_wave(), 3, 5, fee_bps=0, slippage_bps=0)
    costly = run_backtest(_wave(), 3, 5, fee_bps=50, slippage_bps=50)
    assert costly.final_equity < clean.final_equity


def test_no_trades_when_never_long_enough():
    # Monotonic decline never produces an up-cross → flat equity, 0% return
    declines = [100 - i for i in range(40)]
    result = run_backtest(declines, 3, 5)
    assert result.trades == 0
    assert result.total_return_pct == pytest.approx(0.0)
    assert result.final_equity == pytest.approx(10_000.0)


def test_curve_is_recorded():
    result = run_backtest(_wave(), 3, 5)
    assert len(result.equity_curve) > 0


def test_validates_params_and_length():
    with pytest.raises(ValueError):
        run_backtest(_uptrend(), fast=5, slow=5)
    with pytest.raises(ValueError):
        run_backtest([1.0, 2.0], fast=2, slow=3)
