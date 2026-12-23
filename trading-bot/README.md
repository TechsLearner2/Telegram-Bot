# 📈 Paper Trading Bot (Webull sandbox)

A **separate Telegram bot** that auto-trades a simple, explicit strategy in
Webull's **paper-trading sandbox** (play money, simulated fills) and reports
to you in chat. Shares this repo with ADHITHIYA but is a standalone process
with its own token, Dockerfile and Render service.

> **This bot cannot touch real money.** The API host is picked from a
> hard-coded sandbox-only map; production Webull endpoints are not in the
> map, and `WEBULL_ENVIRONMENT` must name the sandbox or the bot refuses
> to start.

## How it works

```
Telegram (/status /positions /kill /backtest …)
        │
        ▼
tradebot.executor  ── every TRADE_POLL_SECONDS, US market hours only:
   bars → strategy signal (EMA 9/21) → risk checks → preview order → place order
        │
        ▼
Webull OpenAPI sandbox (api.sandbox.webull.com / my-api.uat.webullbroker.com)
        +
SQLite (events, orders, kill flag, day-start equity)
```

* **Strategy** — EMA(9/21) pullback on hourly bars, long-only, explicit
  entry/exit rules (`tradebot/strategy.py`).
* **Risk guardrails** (`tradebot/risk.py`) — kill switch, max concurrent
  positions, per-trade notional sizing, daily loss cap vs day-start equity,
  no duplicate orders per symbol.
* **Preview first** — every order is previewed; only a clean preview is
  followed by a place. Every state change is logged.
* **Backtest** — `/backtest AAPL` runs the same rules over daily bars with
  fees (10 bps) + slippage (5 bps) per side and reports return, max
  drawdown, and win rate.

## Setup

1. **Bot token** — talk to [@BotFather](https://t.me/BotFather) → `/newbot`
   → copy the token.
2. **Webull sandbox keys** (auto-approved in minutes):
   * Log in at your broker's developer console
     (US: webull.com → avatar → **Developer Tool** → My Application;
     MY: webull.com.my/open-api-management).
   * Switch the console to **paperTrade / UAT** → *Apply for OpenAPI* →
     **API Keys Management** → *Generate Key* → copy App Key + App Secret.
3. **Env vars** — copy `.env.example` → `.env` and fill in
   (`TELEGRAM_BOT_TOKEN`, `TRADE_OWNER_ID`, `WEBULL_APP_KEY`,
   `WEBULL_APP_SECRET`, region). `TRADE_OWNER_ID` is your numeric user ID
   (ask `@userinfobot`).
4. **Run locally**:
   ```bash
   cd trading-bot
   python -m venv .venv && .venv/bin/pip install -r requirements.txt
   python main.py
   ```
5. **Deploy (Render)** — new Web Service → this repo → **Root Directory:
   `trading-bot`** → Docker → set the env vars above → deploy. `GET /health`
   returns `trading-bot alive | mode=SANDBOX …`.

## Commands

| Command | What it does |
|---|---|
| `/status` | Mode, market state, kill switch, equity, daily P&L, positions |
| `/positions` | Open sandbox positions |
| `/log [n]` | Last *n* state changes (default 10) |
| `/backtest AAPL [fast] [low]` | SMA cross backtest with fees/slippage |
| `/symbols` | active auto-trading universe |
| `/watchlist [TSLA AMD …]` | **set your whole list in one message** (owner) — view with no args, `clear` to reset |
| `/watchlist webull [name]` | **import your Webull app watchlist via API** — US UAT data only: non-US/OTC tickers in the list error out (bot suggests a US-only list or manual set) |
| `/addsym TSLA [AMD …]` | trade **any** stock (owner; same risk caps, max 20) |
| `/delsym TSLA` | stop auto-trading a symbol (owner) |
| `/strategy [ema921]` | view/confirm the live strategy (owner) — EMA(9/21) pullback, the only rule |
| `/risk [trade\|daily\|stop <pct>]` | view/set **equity-% risk caps** + stop-loss (owner) |
| `/stats` | trading journal: win rate, expectancy, realized P&L, open lots |
| `/readiness` | **paper→live gate**: 7 PASS/FAIL thresholds + go-live checklist (owner) |\n| *(any message)* | AI advisor replies with **live-state analysis** + trained knowledge — advisory only, never executes |
| `/research <question>` | **Live web research** (OpenRouter web-search plugin) + sandbox state — needs `AI_WEB_SEARCH=1` |
| `/patterns [SYM]` | **candlestick pattern scan** — doji/hammer/engulfing/breakouts/trend structure (owner) |
| `/briefing on\|off` | weekday **08:00 New York auto pre-market research DM** (owner) |
| `/autoresearch on\|off` | **event-driven deep dive** when a watchlist name moves ≥3% (owner) |
| `/kill` | Halt trading **and cancel open orders** |
| `/resume` | Clear the kill switch |

Only `TRADE_OWNER_ID` is obeyed; everyone else gets "Not authorized."

### AI advisor — plain messages (no command)

Just **send the bot a message**: it answers with a live snapshot (equity,
daily P&L, positions, current signals per symbol, kill-switch state,
recent event log) **plus a trained trading knowledge base**
(`TRADING_BRAIN.md` — market structure, TA, strategy mechanics, risk
management, backtest literacy, behavioral finance) to an OpenRouter-
compatible model. Replies are cooldown-limited (`AI_COOLDOWN_SECONDS`,
default 5 s) and audit-logged.
Configure it with three env vars (see `.env.example`):

| Var | Default | Purpose |
|---|---|---|
| `AI_KEY` | *(empty = disabled)* | API key; without it plain messages reply "not configured" and boot is unaffected |
| `AI_BASE_URL` | `https://openrouter.ai/api/v1` | any OpenRouter-compatible endpoint |
| `AI_MODEL` | `openrouter/free` | model id — prefer a concrete one (e.g. `openai/gpt-4o-mini`); the free auto-router can return empty answers |
| `AI_WEB_SEARCH` | `0` | `1` = web-search plugin for `/research` (and plain answers) |
| `RISK_PER_TRADE_PCT` | `0` | % of equity per trade (0 = fixed `RISK_PER_TRADE_NOTIONAL`) |
| `DAILY_LOSS_PCT` | `0` | % of equity daily loss cap (0 = fixed `RISK_DAILY_MAX_LOSS`) |
| `STOP_LOSS_PCT` | `2` | hard stop-loss % from entry (0 = off); `/risk stop` overrides |
| `RENDER_API_KEY` | *(empty = off)* | Render API key (Account Settings → API Keys) enables **auto-persist** of universe changes |
| `RENDER_SERVICE_ID` | *(empty = off)* | your service id from the Render dashboard URL (`svc-…`) |

### Pattern analysis, local ML & auto-research (task-25)

Three research layers that run **without any extra AI spend** unless
fired:

- **`/patterns [SYM]`** — pure-rule candlestick scan of the last ~60
  bars: doji, hammer, shooting star, engulfing, 20-bar high/low
  breakouts & proximity, HH/HL vs LH/LL structure, 5-bar surge/drop.
- **AI state block** now includes `- Time:` (UTC + New York + session +
  countdown to the next 09:30 open), `- Patterns SYM: …` and
  `- ML SYM: P(up)=… walk-forward acc …` lines per watchlist symbol.
  The local model is a **dependency-free logistic regression**
  (`tradebot/ml.py` — 5 features, 70/30 walk-forward split, trained in
  milliseconds; no scikit-learn so the 512 MB Render free instance
  can't OOM). It is analysis only, never an order trigger.
- **`/briefing on|off`** — weekdays at 08:00 New York the bot DMs a
  research-desk pre-market brief: market regime + levels + watchlist
  reads (last price, prior-bar change, signal, patterns) fed through
  the researcher model. `BRIEFING=0` disables the default.
- **`/autoresearch on|off`** — event-driven: any watchlist symbol whose
  move vs the previous session close reaches **±3%**
  (`AUTORESEARCH_MOVE_PCT`) fires an automatic deep dive DM: what drove
  the move, whether the thesis changed, levels that matter, what would
  invalidate it. Guarded by a per-symbol per-NY-day cooldown and a
  global 30-minute quiet period, and it never runs concurrently with
  `/ai`. `AUTORESEARCH=0` disables the default.

Both toggles are store-first (persist in state.json), Render-synced to
`BRIEFING`/`AUTORESEARCH` when configured, and the loops are plain
asyncio tasks cancelled cleanly on shutdown.

**Chat log & memory.** Every plain message and every bot reply is stored
in SQLite (newest 2,000 rows kept) — `/chatlog [n]` reads the
conversation back inside Telegram (owner-only, plain text, paged to
respect the 4096-char message cap). The advisor also sees the recent
thread (~last 10 messages, bounded to ~1,800 chars) on every reply, so
follow-ups like "Why?" continue the previous explanation instead of
starting fresh. Recording starts at the next deploy — the Bot API cannot
fetch history from before the bot saw it.

**Paper→live verification (`/readiness`).** Before any live money,
one report card answers "is the record good enough?": seven gates —
closed trades ≥30, win rate ≥45%, expectancy >$0/trade, profit factor
≥1.10, max drawdown ≤10%, paper age ≥14 days, zero daily-loss-cap
breaches — each PASS/FAIL with its own fix hint, all tunable via
`READY_*` env vars. Plus a go-live checklist (risk caps, concrete
AI_MODEL, sandbox-only build, owner confirmations). Verdict is
honest: gates measure what happened on paper, never what will happen.

**Recursive learning.** Every day at 21:00 New York a digest pass reads
the chat messages since its last run (cursor in state, newest 200) and
asks the model to return the *complete updated* learning set — durable
facts only: your preferences, corrections you made, standing
instructions, recurring mistakes to avoid. Because the current learnings
are fed back into the digest each time, every cycle merges into the
previous one's output instead of starting over (stale items get revised
or dropped). The set is capped at 40 items and injected into the system
prompt of **every** future AI call as `LEARNINGS FROM THE OWNER'S CHAT`.
Owner DM only fires when the set actually changed; `/learn` shows
what's stored, `/chatlog` shows the raw conversation behind it. A
malformed digest keeps the old learnings (never wipes on bad output),
and provider failures retry the next day.

### One rule — EMA(9/21) pullback (SMA removed)

The bot trades a **single live strategy** (SMA crossover was removed at
the owner's request):

- **EMA(9/21) pullback** — BUY a bounce off EMA9 in an uptrend
  (EMA9 > EMA21, dip to the fast EMA, reclaim); SELL on close < EMA21 or
  the EMA9×EMA21 death cross.

`/strategy` shows the active rule; `/strategy ema921` re-applies it
(owner-only). It drives the executor, every signal ping, and the AI's
state block (`EMA9=…, EMA21=…` params, `EMA(9/21) pullback` label).
Applied from the next cycle; existing positions follow the rule's exits.
Persisted via `STRATEGY` (env + Render auto-sync when configured);
legacy `STRATEGY=sma_cross` values normalize to EMA automatically.
`/backtest` still runs an SMA cross simulation as a historical analysis
tool (its own `fast`/`slow` args) — it is not the live rule.

### Safety & risk pack

- **Strategy-error pings** — a repeating `cycle failed` DMs you (throttled
  1/30 min) instead of hiding in logs
- **Daily-loss-cap auto-halt** — when the cap trips the bot cancels open
  orders, kills trading, and pings you (`/resume` to re-arm)
- **Signal pings** — every new BUY/SELL signal DMs you once, with the
  blocked reason when risk gates it (never repeats a held signal)
- **Equity-% risk caps** — `/risk trade 0.5` sizes each trade as 0.5% of
  equity (auto-fits any account balance); `/risk daily 2` the daily cap;
  `0` falls back to the fixed $ values
- **Stop-loss** — hard % exit from your recorded entry (default 2%,
  `/risk stop 1.5`, `0` = off) with a 🛑 ping — independent of the strategy rules
- **`/stats` journal** — FIFO-matched win rate, avg win/loss, expectancy,
  best/worst, open lots — straight from the order log

### Unlimited universe + AI on any ticker + pings

- **Auto-persist to Render env** — with `RENDER_API_KEY` + `RENDER_SERVICE_ID`
  set, every universe change (`/watchlist`, `/addsym`, `/delsym`) is saved to
  the service's `STRATEGY_SYMBOLS` env var via Render's Public API
  (single-key `PUT` — never the bulk replace). Nothing restarts immediately;
  the value applies on your next deploy and survives every redeploy after.
- **Pull your Webull app watchlist** — `/watchlist webull` calls Webull's
  official watchlist API with the bot's existing app credentials (same call
  as the official SDK sample) and imports every ticker: signals, pings, AI
  and auto-trades follow immediately. Multiple lists → the bot lists them and
  you pick by name or number (`/watchlist webull Tech`).
- **Your watchlist, one command** — `/watchlist TSLA AMD COIN …` replaces the
  whole list at once; every listed ticker gets **signals, pings, AI analysis
  and auto-trading** (the AI state block and `/status` follow the runtime
  list, not just the boot default). Runtime lists live in the bot's SQLite
  state, which Render's free tier wipes on redeploy — the reply includes the
  exact `STRATEGY_SYMBOLS=…` line to make it permanent.
- **Auto-trading universe is runtime-editable** — `/addsym`/`/delsym` change
  what the strategy trades *live* (no redeploy); boot default stays
  `STRATEGY_SYMBOLS`. Risk caps ($1,000/trade, 3 positions, $200/day) apply
  unchanged to every symbol.
- **The AI analyzes any ticker you mention** — write `$NVDA`, "analyze TSLA",
  or any uppercase ticker and the bot fetches that stock's live sandbox bars
  and strategy signals and folds them into the answer (up to 4 per message).
- **Pings (DMs to the owner):**
  - 🔔 every **submitted paper order** — `PAPER TRADE: BUY AAPL x3 @ 250.10`
  - 📊 **daily summary at 16:10 New York** (after the US close) — equity,
    daily P&L, positions, universe, kill-switch state

**Research (`/research`)** — same pattern as ADHITHIYA's `/research`: queries
go through OpenRouter's **web-search plugin** (`plugins:[{type:"web"}]`) so
answers cite current information, while the prompt still carries live sandbox
state. Gated by `AI_WEB_SEARCH=1` (off by default — web-search calls cost
extra per query). If the configured model can't use the plugin, the bot says
so and names the fix. Plain messages also get web context when the flag is on.

**Advisory only, by construction:** the advisor module has no import of — and
no reference to — order placement, cancellation, or the kill switch. It reads
state and returns text; execution stays exclusively with the strategy loop and
the explicit `/kill` / `/resume` commands.

### Security — ADHITHIYA-style passcode lock (optional)

Same zero-trust system as ADHITHIYA, scoped to this bot:

| Piece | Behavior |
|---|---|
| `BOT_PASSCODE` unset | lock OFF → owner-only (previous behavior) |
| `BOT_PASSCODE` set | strangers must send the passcode (or `/unlock <code>`) for **read** access: help/status/positions/log/backtest + AI chat |
| Privileged | `/kill`, `/resume`, `/setpasscode`, `/allow`, `/revoke`, `/ban`, `/unban` — **owner only, always** |
| Brute force | `PASSCODE_MAX_ATTEMPTS` (5) → `PASSCODE_LOCKOUT_SECONDS` (900 s) lockout |
| Breaches | every probe, wrong code and unlock is logged (`/breaches`) and the owner gets a throttled alert DM |
| Bans | `/ban <id>` blocks permanently even with the lock off |

Commands: `/lockstatus` · `/setpasscode <code|off>` · `/allow` · `/revoke` ·
`/ban` · `/unban` · `/breaches` · `/unlock` (aliases `/pass` `/passcode` `/login`).

## Known limitations (v1, by design)

* US market hours only (Mon–Fri 9:30–16:00 ET) — **holiday calendar not
  modelled**; the bot simply skips closed days.
* Sandbox market data is delayed (~15 min) and fills are simulated by
  Webull — backtest ≠ live results.
* One signal per symbol per poll; no partial exits, no shorting, no options.
* Rate limits: sandbox allows ~30 requests/min — the default 3-symbol /
  60 s poll uses well under that.

## Staying alive 24/7 on Render (free tier)

Free Render instances are killed after ~15 min without **inbound** HTTP
traffic — the bot's outbound Telegram polling does not count. Two layers
keep this bot up (same design as the ADHITHIYA service):

1. **In-app keep-alive** (`tradebot/keepalive.py`, armed in `main.py`) —
   a daemon thread pings the service's own public `/health` every 10
   minutes via `RENDER_EXTERNAL_URL` (set automatically by Render), so the
   instance never idles out while the process runs. Zero configuration;
   set `KEEP_ALIVE_URL=off` on the service to disable it.
2. **External wake pings** — the repo's `Keep Render awake` GitHub Actions
   workflow pings `/health` every 10 minutes and retries through cold
   starts (502/503) to wake a sleeping service. Needs repo variables
   `KEEP_ALIVE_URL` + `TRADING_KEEP_ALIVE_URL` (GitHub → Settings →
   Secrets and variables → Actions → Variables). Caveat: GitHub's schedule
   service is currently known to delay or drop cron runs for hours
   (platform-side), so layer 1 is what holds uptime — layer 2 only needs
   to land one successful ping to wake the bot after a sleep.

**`/health` endpoint** — served by the bot itself (port `PORT`).

### Boot safety (ephemeral disk)

Render's free disk **resets on every restart**, which would silently clear
the kill switch. So the bot **boots HALTED**: a fresh database always starts
with the kill switch on, and you get a Telegram boot notice
(`Trading is HALTED — send /resume to arm`). Only an explicit `/resume`
arms trading; on a persistent disk that arm survives restarts. The
daily-loss baseline re-derives after a restart, from the equity at the
first cycle after you re-arm.

## Tests

```bash
python -m pytest trading-bot/tests -q
```

All tests run offline against fake SDK objects — no keys, no network.
