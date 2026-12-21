"""Rule-based candlestick & structure pattern flags (task-25)."""
from __future__ import annotations

from tradebot.patterns import analyze


def _bar(o: float, h: float, l: float, c: float, t: int = 0) -> dict:
    return {"time": t, "open": o, "high": h, "low": l, "close": c, "volume": 100}


def test_empty_and_single_bar_return_no_flags():
    assert analyze([]) == []
    # small body, small wicks: not a doji/hammer/star, too short for structure
    assert analyze([_bar(100, 101, 99.5, 100.5)]) == []


def test_doji_flag():
    flags = analyze([_bar(100, 102, 98, 100.05)])
    assert "doji" in flags


def test_hammer_flag():
    # long lower wick (2x body), small upper wick
    flags = analyze([_bar(100, 102.5, 96, 102)])
    assert "hammer" in flags
    assert "doji" not in flags


def test_shooting_star_flag():
    # long upper wick, small lower wick
    flags = analyze([_bar(102, 108, 99.5, 100)])
    assert "shooting star" in flags


def test_bullish_engulfing_flag():
    prev = _bar(101, 101.5, 100.2, 100.5, t=0)   # small red candle
    curr = _bar(100, 102.2, 99.8, 102, t=1)      # big green engulfs it
    flags = analyze([prev, curr])
    assert "bullish engulfing" in flags


def test_bearish_engulfing_flag():
    prev = _bar(100, 101.5, 99.8, 101, t=0)      # small green candle
    curr = _bar(101.5, 102, 99, 99.5, t=1)       # big red engulfs it
    flags = analyze([prev, curr])
    assert "bearish engulfing" in flags


def test_20_bar_high_breakout():
    bars = [_bar(100, 100.5, 99.5, 100, t=i) for i in range(20)]
    bars.append(_bar(100, 105.5, 99.5, 105, t=20))  # close above prior 20-bar high
    flags = analyze(bars)
    assert "20-bar high breakout" in flags


def test_uptrend_hh_hl_structure():
    bars = [
        _bar(99 + i, 100.5 + i, 98.5 + i, 100 + i, t=i)
        for i in range(21)
    ]
    flags = analyze(bars)
    assert "uptrend HH/HL" in flags


def test_downtrend_lh_ll_structure():
    bars = [
        _bar(121 - i, 122.5 - i, 119.5 - i, 120 - i, t=i)
        for i in range(21)
    ]
    flags = analyze(bars)
    assert "downtrend LH/LL" in flags


def test_five_bar_surge_and_drop():
    surge = [_bar(100, 101, 99, 100, t=i) for i in range(5)]
    surge.append(_bar(100, 104.5, 99.5, 104, t=5))
    assert analyze(surge) == ["5-bar surge"]

    drop = [_bar(100, 101, 99, 100, t=i) for i in range(5)]
    drop.append(_bar(100, 100.5, 95.5, 96, t=5))
    assert analyze(drop) == ["5-bar drop"]


def test_no_engulfing_without_a_real_previous_body():
    prev = _bar(100, 101, 99, 100, t=0)      # zero-body candle
    curr = _bar(100, 102.2, 99.8, 102, t=1)  # cannot engulf a zero body
    flags = analyze([prev, curr])
    assert "bullish engulfing" not in flags
    assert "bearish engulfing" not in flags
