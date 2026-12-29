# 📈 Telegram Paper Trading Bot — Moomoo OpenAPI

A separate, owner-operated Telegram bot for **US stocks and ETFs in Moomoo
simulated paper trading**. It keeps the existing strategy, risk controls,
SQLite journal, backtest, watchlist, authentication, and AI/research features.
The Telegram handle and hosting service are independent of the broker.

> **Paper money only.** The Moomoo client uses OAuth bearer authentication and
> the documented `/api/v1.0/sim-trade/` account, position, order, cancellation,
> and preflight paths. It does not call Moomoo's live-trading order endpoints.
> No live-money migration is enabled by this rebuild.

## Scope and safety

- **US stocks/ETFs first.** Moomoo quote symbols use `US.AAPL` form; simulated
  US accounts normally use `market_id=100`. `BMS`/Malaysia tickers and ambiguous
  bare numeric tickers are refused. The bot does **not** substitute US data for
  Bursa Malaysia data. Malaysian API support and account entitlement must be
  verified separately before any future expansion.
- **Simulated accounts only.** The client selects an account returned by
  `GET /api/v1.0/sim-trade/accounts` with the configured US market ID. A pinned
  `MOOMOO_ACCOUNT_ID` must match that simulated account list.
- **Preflight, not a fake preview.** Moomoo's simulated API has no Webull-style
  order-preview endpoint. Before placement the bot calls `max-buy-sell` to check
  available quantity. Final acceptance still depends on the place-order
  response and its `ret_code`; HTTP 200 alone is never treated as success.
- **No blind write retries.** After a timeout, authentication failure, or
  unknown order result, inspect Moomoo's Today's Orders before retrying.
- **Order rules:** owner `/buy` and `/sell` commands are **MARKET** orders and
  omit price. Strategy predicted-price entries and stop-losses remain **LIMIT**
  orders with a positive price.
- **Universe and controls:** `MAX_UNIVERSE` defaults to **20** (there is no
  three-stock clamp). Owner authorization, the kill switch, risk limits, and
  the stale-feed guard remain in the executor.

## Architecture

```
Telegram commands / owner messages
        │
        ▼
tradebot.executor  ── US market hours, TRADE_POLL_SECONDS
   Moomoo bars → strategy signal → risk checks → max-buy/sell preflight
        │                                             │
        │                                             ▼
        │                              Moomoo /sim-trade/ orders
        ▼
SQLite (events, orders, kill flag, day-start equity, runtime state)
```

The provider adapter is `tradebot/moomoo_paper.py`. Provider-neutral order
construction and response handling live in `paper_orders.py`; startup selects
the client through `paper_client.py`.

## Setup

1. Create a Telegram bot with [@BotFather](https://t.me/BotFather) and obtain
   its token. Set `TRADE_OWNER_ID` to your numeric Telegram user ID.
2. Follow the official [Moomoo Getting Started](https://open.moomoo.com/api/overview/getting-started)
   OAuth 2.1 + PKCE flow. Request these scopes:
   - `quote:read` — historical bars and quotes
   - `trade:read` — simulated funds, positions, orders, and preflight
   - `trade:write` — simulated order placement and cancellation
   - `quote:write` — only if you use Moomoo watchlist import
3. Exchange the authorization code for tokens. Store the access token and,
   for unattended operation, the refresh token and client ID in the hosting
   environment. Access tokens are short-lived; the refresh token is used to
   obtain a new access token. Do not put credentials in the repository, chat,
   URLs, or logs.
4. Copy `.env.example` to `.env` and fill in the Moomoo values. The important
   variables are:

   ```dotenv
   TELEGRAM_BOT_TOKEN=...
   TRADE_OWNER_ID=...
   TRADE_PROVIDER=moomoo
   MOOMOO_ACCESS_TOKEN=...
   MOOMOO_REFRESH_TOKEN=...
   MOOMOO_CLIENT_ID=...
   # Optional when the OAuth client is confidential:
   MOOMOO_CLIENT_SECRET=...
   # Optional; otherwise select the first US simulated account:
   MOOMOO_ACCOUNT_ID=...
   ```

   `MOOMOO_BASE_URL` is fixed to `https://webapi.moomoo.com` by validation.
   `MOOMOO_MARKET_PREFIX=US` and `MOOMOO_MARKET_ID=100` are intentional.
5. Run locally:

   ```bash
   cd trading-bot
   python -m venv .venv
   .venv/bin/pip install -r requirements.txt
   python main.py
   ```

6. For Render, use root directory `trading-bot` and set the same environment
   variables in the service. `GET /health` reports `mode=PAPER` and the selected
   provider. The bot boots halted on a fresh database; send `/resume` explicitly
   to arm it.

### Verify the connection

Use `/accounts` to inspect simulated accounts and `/status` for funds and
positions. These are read-only checks. No live order should be placed during
setup verification. Actual quote and trading entitlements depend on the Moomoo
account and the scopes granted during OAuth consent.

## Commands

| Command | Behavior |
|---|---|
| `/status` | Provider/mode, market state, equity, daily P&L, positions, risk state |
| `/accounts` | List simulated accounts and reconcile the selected account |
| `/positions` | Open simulated positions |
| `/buy <TICKER> <QTY>` | Owner MARKET buy; no limit price is sent |
| `/sell <TICKER> [QTY]` | Owner MARKET sell; omitted quantity means the held position |
| `/kill` / `/resume` | Halt/cancel open orders / re-arm the kill switch |
| `/backtest AAPL [fast] [slow]` | Historical strategy analysis with fees and slippage |
| `/symbols`, `/addsym`, `/delsym` | View or edit the auto-trading universe |
| `/watchlist [TSLA AMD …]` | Replace the whole universe; no three-symbol limit |
| `/watchlist moomoo [name]` | Import a US-stock/ETF-only Moomoo custom watchlist |
| `/strategy`, `/risk` | View or change the active strategy/risk settings (owner) |
| `/stats`, `/readiness` | Trading journal and paper-performance gates |
| `/patterns [SYM]` | Rule-based candlestick analysis |
| `/research <question>` | Live web research plus paper state when enabled |
| `/briefing`, `/autoresearch` | Owner-controlled research automation |
| `/help` | Command help with provider-specific safety wording |

Only the owner can perform privileged commands. The optional passcode lock
controls read access for other users; it never grants trading privileges.

## Strategy, backtest, and AI

The strategy framework remains intact. The default live rule is EMA(9/21)
pullback; legacy SMA settings and `/backtest` remain available as analysis
features. Manual commands are MARKET, while strategy entries and stop-losses
use LIMIT orders.

Plain messages and `/research` can use the configured OpenRouter-compatible
advisor and trained knowledge base. The advisor reads paper state and returns
analysis; it does not place orders. AI keys and model settings are optional and
are documented in `.env.example`.

## Legacy Webull compatibility

`TRADE_PROVIDER=webull` retains the old sandbox client and its fixed sandbox
host map. Existing deployments with Webull keys and no explicit provider are
auto-detected as legacy so they do not break during migration. New Moomoo
configurations should set `TRADE_PROVIDER=moomoo` explicitly. Webull remains
paper-only; selecting it does not enable live trading either.

## Known limitations

- US regular market hours are modeled as Monday–Friday 09:30–16:00 New York;
  the holiday calendar is not modeled.
- Quote and paper-account availability depends on the actual Moomoo account
  permissions. No live Moomoo account test is performed by the offline tests.
- This milestone is US stocks/ETFs, not Bursa Malaysia, crypto, options, or
  live trading. Other markets require separate verified API/entitlement work.
- Moomoo history pages are capped at 370 bars; the client follows documented
  cursors when a caller requests more.

## Tests

```bash
cd trading-bot
python -m pytest tests -q
```

Tests use fake HTTP transports and fake clients. They cover Moomoo account
selection, funds, positions, bars, watchlists, simulated order payloads,
MARKET/LIMIT behavior, token renewal, rejection handling, and the existing
strategy/risk/Telegram suites. They do not use real credentials or place orders.
