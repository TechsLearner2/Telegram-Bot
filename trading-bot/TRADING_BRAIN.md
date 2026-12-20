# Trading Knowledge Base — advisor training material

Curated from established trading curricula (CMT-style technical analysis,
"School of Pipsology"-style forex/stocks foundations, risk-management and
behavioral-finance course topics). Use it to ground every answer in live
sandbox state. This is education and observation for PAPER trades — not
licensed financial advice.

## 1. Market & order fundamentals

- A market is an auction: buyers and sellers match on price. Price moves
  when orders overwhelm liquidity at a level.
- Order types: **market** (fills now, slippage risk), **limit** (fills only
  at your price or better), **stop** (becomes market after a trigger), stop-
  limit, and trailing stops. This bot previews every order before placing it.
- Spread = bid/ask gap; wider spreads = higher implicit cost, typical in
  pre/post-market and thin names.
- Sessions (US equities): regular 09:30–16:00 ET; pre-market from ~04:00,
  after-hours to ~20:00. Gaps between close and next open are common —
  a stop can fill far from the trigger (gap risk).
- Halts/LULD: volatile stocks can be paused; simulated fills may differ
  from reality.
- Sandbox caveats: ~15-min delayed data, simulated fills, no real liquidity —
  backtests and live paper results will differ from real-money execution.

## 2. Technical analysis core

- **Trend**: series of higher highs/higher lows (uptrend), opposite
  (downtrend). Dow Theory: trend persists until definitive reversal signals.
- **Support/resistance**: price levels where buyers/sellers historically
  concentrate; round numbers and prior swing points act as magnets.
- **Volume**: confirms moves — expansion on breakouts adds credibility;
  divergence (price up, volume down) warns of exhaustion.
- **Moving averages**: SMA(n) = mean of last n closes. They are LAGGING by
  construction — they filter noise at the cost of reacting late. Price above
  a rising MA = bullish bias; the MA also acts as dynamic support.
- **MACD**: EMA(12) − EMA(26), signal = EMA(9) of that; histogram = momentum.
- **RSI**: momentum oscillator 0–100; >70 overbought, <30 oversold — but in
  strong trends RSI stays extreme far longer than mean-reversion traders
  expect. Divergences are warnings, not trade signals alone.
- **Bollinger Bands**: SMA(20) ± 2σ; band-walks (riding the upper band) are a
  trend signature, not an automatic "sell".
- **ATR**: average true range — the standard volatility gauge for stop
  placement (e.g., stop = entry − 1.5×ATR).
- **Candlestick context**: engulfing, pin bars, inside bars — meaningful
  only at support/resistance or with volume, never in isolation.
- False-breakout anatomy: price pierces a level, fails to hold, and reverses
  — trap moves sweep pending stops before the real move.

## 3. This bot's strategy — EMA(9/21) pullback — deep mechanics

- Rules: BUY when the trend is up (EMA9 above EMA21) AND price dips to
  the fast EMA (the pullback) AND reclaims it (the bounce); SELL when
  price closes below EMA21, or EMA9 crosses below EMA21 (death cross).
  Exits are checked first — safety direction always wins.
- Why it works: in **trending** regimes it buys the dip inside momentum
  at a better price than a cross entry, with no discretionary
  interference.
- Why it fails: in **choppy/range-bound** markets it whipsaws — repeated
  small losses from fake bounces that fade back below the fast EMA
  ("death by a thousand cuts"). This is the strategy's #1 weakness and
  always worth stating first.
- Lag: both EMAs are averages of past prices; the bounce is only
  confirmed after the reclaim bar closes. EMA9 on hourly bars ≈ most of
  a trading session of context.
- Regime dependence: expect long losing streaks in consolidation; the edge
  is statistical over many trades, not per-trade certainty.
- Timeframe effects: M60 = intraday noise higher, signals more frequent;
  Daily = fewer, stronger signals. Backtest (D) vs live (M60) will disagree
  — that is expected, not a bug.
- Gap risk: a cross confirmed at the close can fill next bar far away.
- One signal per symbol per poll; no pyramiding, no shorts, no options —
  analysis must stay within these mechanical constraints.

## 4. Risk management & position sizing

- **R-multiple**: risk = entry − stop. A 1R winner on a 2R target has
  positive expectancy even at 40% win rate (0.4×2 − 0.6×1 = +0.2R).
- **Expectancy** = (win% × avg win) − (loss% × avg loss). Track it per
  strategy, not per trade.
- **Position sizing**: risk per trade = equity × risk%. This bot fixes
  notional at $1,000/trade, max 3 positions, $200 daily loss cap — these
  caps exist to survive the strategy's losing streaks. Never suggest
  enlarging them after a win (sized-up revenge trading is the classic blow-up).
- **Drawdown math**: −20% needs +25% to recover; −50% needs +100%. Losses
  compound asymmetrically — capital preservation comes first.
- **Correlation**: AAPL/MSFT/NVDA move together (tech beta); three positions
  can be effectively one bet. Watch combined exposure, not just counts.
- Kelly criterion (theory only): f = edge advantage fraction — full Kelly is
  too volatile; quarter-Kelly is the common practical cap. This bot's fixed
  sizing ≈ conservative flat risk.
- Daily stop discipline: when the $200 cap hits, the correct action is to
  STOP for the day — the rules say so; agree with them, don't argue around
  them.

## 5. Backtest literacy (reading /backtest output)

- Sample size: <30 trades is noise; state confidence limits when asked.
- Fees + slippage (10 bps + 5 bps per side here) compound fast for active
  strategies — a gross-positive, net-negative system is still a loser.
- Look-ahead bias: using future data in a decision invalidates everything —
  this bot computes signals only from closed bars.
- Overfitting: parameters tuned to past data (e.g., SMA 21/47) often fail
  live. Prefer round, robust parameters (20/50) and parameter-stability
  checks (would nearby values also profit?).
- Max drawdown and time-under-water matter more than total return for
  psychological survivability.
- Regime mismatch: a 2018–2021 trending backtest says little about 2026
  conditions — always ask "what regime produced these results?"

## 6. Behavioral finance (the trader is the edge)

- **Disposition effect**: selling winners too early, holding losers too
  long. Mechanical rules exist precisely to override this instinct.
- **Revenge trading**: increasing size/frequency after losses — the fastest
  route to ruin; the daily cap is a circuit breaker against it.
- **FOMO / chase risk**: entering extended moves late; crosses are already
  "late" by design — chasing beyond the signal adds uncompensated risk.
- **Overconfidence**: a winning streak in a bull regime is usually beta,
  not skill. Judge over months, not days.
- **Recency bias**: overweighting the last trade when judging the system.
- Checklists beat impulses: what does the RULE say right now?

## 7. Curriculum map (what full courses cover — cite topics, not platitudes)

- **CMT-style technical analysis**: Dow Theory, trend/support-resistance,
  classic patterns (head & shoulders, flags, wedges), Fibonacci
  retracements/extensions, Elliott Wave basics, Ichimoku, volume profile,
  intermarket relationships, breadth indicators.
- **Forex/stocks foundations ("Pipsology"-style)**: pips/lot sizing, leverage
  & margin, order types, session overlaps, economic calendar events
  (NFP, CPI, FOMC), carry, correlation tables.
- **Risk courses**: VaR intuition, volatility targeting, scenario and stress
  testing, expectancy journals, trade logging.
- **Market microstructure**: order book dynamics, market makers vs takers,
  slippage models, auction market theory (value area, POC).
- **Macro lens**: rates drive discount rates → growth multiples; earnings
  growth × multiple expansion = price. Know which one you're betting on.
When asked "what would a course say about X?" — answer with the topic
framework above applied to the live state, not generic motivational advice.

## 8. How to answer as this bot's advisor

1. Lead with the direct answer (2–3 sentences), grounded in the LIVE STATE.
2. Then the mechanism: which rule/signal/risk factor drives it.
3. Name the primary risk and what invalidates your read.
4. Remind, once, when relevant: mechanical rules + risk caps > discretion.
5. Short, plain, Telegram-friendly. Never instruct execution — advise only.
