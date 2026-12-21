"""Rule-based candlestick & structure pattern flags — deterministic.

Flags are short strings for /patterns and the AI state block: analysis
only, never a trade instruction. Needs >= 21 bars for structure and
breakout checks; with fewer bars only last-candle shapes are reported.
"""
from __future__ import annotations


def analyze(bars: list[dict]) -> list[str]:
    """Return pattern flags for a bar series (OHLCV dicts), best-first."""
    flags: list[str] = []
    if not bars:
        return flags
    closes = [float(b["close"]) for b in bars]
    opens = [float(b.get("open") or b["close"]) for b in bars]
    highs = [float(b.get("high") or b["close"]) for b in bars]
    lows = [float(b.get("low") or b["close"]) for b in bars]
    n = len(bars)

    # ── last-candle shapes ──
    o, c, h, l = opens[-1], closes[-1], highs[-1], lows[-1]
    body = abs(c - o)
    rng = h - l
    upper = h - max(o, c)
    lower = min(o, c) - l
    if rng > 0:
        if body <= 0.10 * rng:
            flags.append("doji")
        elif body > 0 and lower >= 2 * body and upper <= body:
            flags.append("hammer")
        elif body > 0 and upper >= 2 * body and lower <= body:
            flags.append("shooting star")

    # ── two-candle engulfing ──
    if n >= 2:
        po, pc = opens[-2], closes[-2]
        prev_body = abs(pc - po)
        if prev_body > 0 and body > prev_body:
            if pc < po and c > o and min(o, c) <= po and max(o, c) >= pc:
                flags.append("bullish engulfing")
            elif pc > po and c < o and min(o, c) <= pc and max(o, c) >= po:
                flags.append("bearish engulfing")

    # ── structure over the prior 20 bars (current bar excluded) ──
    if n >= 21:
        hi20 = max(highs[-21:-1])
        lo20 = min(lows[-21:-1])
        if closes[-1] > hi20:
            flags.append("20-bar high breakout")
        elif closes[-1] < lo20:
            flags.append("20-bar low breakdown")
        elif closes[-1] >= hi20 * 0.98:
            flags.append("near 20-bar high")
        elif closes[-1] <= lo20 * 1.02:
            flags.append("near 20-bar low")
        # trend structure: second vs first half of the same 20-bar window
        first_hi = max(highs[-20:-10])
        second_hi = max(highs[-11:-1])
        first_lo = min(lows[-20:-10])
        second_lo = min(lows[-11:-1])
        if second_hi > first_hi and second_lo > first_lo:
            flags.append("uptrend HH/HL")
        elif second_hi < first_hi and second_lo < first_lo:
            flags.append("downtrend LH/LL")

    # ── 5-bar momentum burst ──
    if n >= 6 and closes[-6] > 0:
        chg = (closes[-1] / closes[-6] - 1.0) * 100.0
        if chg >= 3:
            flags.append("5-bar surge")
        elif chg <= -3:
            flags.append("5-bar drop")

    return flags
