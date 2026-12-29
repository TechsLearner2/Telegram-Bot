"""Telegram command handlers. Owner-gated: only TRADE_OWNER_ID gets replies."""
from __future__ import annotations

import asyncio
import logging
import re

import httpx
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.ext import ContextTypes

from . import auth, verify
from .backtest import run_backtest
from .patterns import analyze as analyze_patterns
from .risk import resolve_caps
from .strategy import STRATEGY_ALIASES, resolve_strategy, strategy_label
from .executor import is_market_hours
from .paper_orders import cancellation_id

logger = logging.getLogger("tradebot.handlers")

HELP_TEXT = (
    "📈 *Paper Trading Bot* — Webull SANDBOX (play money)\n"
    "\n"
    "*Commands*\n"
    "/status — mode, equity, daily P&L, risk state\n"
    "/accounts — list sandbox accounts (match the app, pin the right one)\n"
    "/positions — open sandbox positions\n"
    "/log [n] — last n state changes (default 10)\n"
    "/chatlog [n] — read the stored conversation, user + bot (owner)\n"
    "/learn — what the bot learned from your chats (owner)\n"
    "/backtest AAPL [fast] [slow] — SMA cross backtest with fees\n"
    "/symbols — active trading universe\n"
    "/watchlist — view or SET your whole list in one message (owner)\n"
    "/watchlist webull [name] — import your Webull app watchlist via API\n"
    "/strategy [ema921] — view/confirm the live strategy (owner)\n"
    "/risk — view/set % risk caps + stop-loss (owner)\n"
    "/stats — trading journal: win rate, expectancy, P&L\n"
    "/readiness — paper→live gate: 7 PASS/FAIL thresholds (owner)\n"
    "/addsym TSLA [AMD …] · /delsym TSLA — trade ANY stock (owner)\n"
    "/buy <TICKER> <QTY> — market-buy ANY stock right now (owner)\n"
    "/sell <TICKER> [QTY] — market-sell now, all if QTY omitted (owner)\n"
    "/kill — halt trading + cancel open orders (owner)\n"
    "/resume — clear the kill switch (owner)\n"
    "/help — this message\n"
    "\n"
    "*AI advisor*\n"
    "💬 Just send me a message — I answer from live sandbox state + a trained "
    "trading knowledge base. Advisory only; the AI never places orders.\n"
    "/research <question> — live web research (needs AI_WEB_SEARCH=1)\n"
    "/patterns [SYM] — candlestick pattern scan of a ticker (owner)\n"
    "/briefing on|off — weekday 08:00 NY auto pre-market research DM (owner)\n"
    "/autoresearch on|off — auto deep-dive when a watchlist name moves ≥3% (owner)\n"
    "💬 Mention any ticker ($NVDA, “analyze TSLA”) — the AI fetches live data for it\n"
    "\n"
    "*Security (owner)*\n"
    "/lockstatus — passcode & breach status\n"
    "/setpasscode <code|off> · /allow <id> · /revoke <id>\n"
    "/ban <id> · /unban <id> · /breaches\n"
    "\n"
    "_Every order is previewed before it is placed. This bot cannot reach "
    "production Webull endpoints — sandbox hosts only._"
)


def _services(context: ContextTypes.DEFAULT_TYPE) -> SimpleNamespace:
    return context.bot_data["services"]


def _provider(settings) -> str:
    return str(getattr(settings, "trade_provider", "moomoo") or "moomoo").lower()


def _help_text(settings) -> str:
    """Keep legacy help stable while describing Moomoo's actual guarantees."""
    if _provider(settings) != "moomoo":
        return HELP_TEXT
    return (
        HELP_TEXT.replace("Webull SANDBOX", "Moomoo SIMULATED")
        .replace("list sandbox accounts", "list simulated accounts")
        .replace("open sandbox positions", "open simulated positions")
        .replace("/watchlist webull", "/watchlist moomoo")
        .replace("your Webull app watchlist", "your Moomoo app watchlist")
        .replace("live sandbox state", "live simulated state")
        .replace(
            "_Every order is previewed before it is placed. This bot cannot reach "
            "production Webull endpoints — sandbox hosts only._",
            "_Every order gets a Moomoo max-buy/sell preflight before simulated "
            "placement. Only /api/v1.0/sim-trade/ order endpoints are used; "
            "live trading is disabled._",
        )
    )


def _authorized(update: Update, services: SimpleNamespace) -> bool:
    """Privileged actions (kill/resume/...) — owner only, always."""
    user = update.effective_user
    return bool(user and user.id == services.settings.owner_id)


def _can_read(update: Update, services: SimpleNamespace) -> bool:
    """Read surface: owner, or an unlocked guest when the passcode lock is on."""
    user = update.effective_user
    return bool(user and auth.can_access(services, user.id))


async def _deny(update: Update) -> None:
    if update.effective_message:
        await update.effective_message.reply_text("Not authorized.")


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = _services(context)
    if not _can_read(update, services):
        return await _deny(update)
    await update.effective_message.reply_text(_help_text(services.settings), parse_mode="Markdown")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await cmd_start(update, context)


async def cmd_patterns(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner: rule-based candlestick pattern scan for a ticker."""
    services = _services(context)
    if not _authorized(update, services):
        return await _deny(update)
    settings = services.settings
    symbol = ""
    if context.args:
        symbol = context.args[0].strip().upper()
    if not symbol:
        symbol = settings.symbols[0]
    if not _SYM_RE.match(symbol):
        return await update.effective_message.reply_text(
            f"❌ Not a valid ticker: {symbol}"
        )
    try:
        loop = asyncio.get_running_loop()
        bars = await loop.run_in_executor(
            None,
            lambda s=symbol: services.client.bars(s, settings.timespan, settings.slow + 40),
        )
    except Exception as exc:  # noqa: BLE001 — surface the API error, don't crash
        return await update.effective_message.reply_text(
            f"❌ Could not fetch {symbol} bars: {str(exc)[:200]}"
        )
    if not bars:
        return await update.effective_message.reply_text(f"❌ No bars returned for {symbol}.")
    closes = [float(b["close"]) for b in bars]
    flags = analyze_patterns(bars)
    text = f"🕯 *{symbol}* — {len(bars)} bars, last {closes[-1]:,.2f}\n"
    if flags:
        text += "\n".join(f"• {f}" for f in flags[:8])
    else:
        text += "• No recognized patterns in this window."
    text += "\n_Research aid only — not a trade recommendation._"
    await update.effective_message.reply_text(text, parse_mode="Markdown")


def _toggle_reply(services: SimpleNamespace, key: str, default: bool, want: bool) -> str:
    """Flip a boolean store toggle. Returns '' on change, or a no-op note."""
    store = services.store
    raw = store.get_state(key)
    current = default if raw not in {"0", "1"} else raw == "1"
    if want == current:
        return f"💡 Already {'ON' if current else 'OFF'} — nothing changed."
    store.set_state(key, "1" if want else "0")
    store.log_event(f"{key}_toggle", "on" if want else "off")
    return ""


async def cmd_briefing(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner: toggle the weekday 08:00 NY pre-market research briefing."""
    services = _services(context)
    if not _authorized(update, services):
        return await _deny(update)
    settings = services.settings
    if not context.args or context.args[0].lower() not in {"on", "off"}:
        raw = services.store.get_state("briefing")
        current = settings.briefing if raw not in {"0", "1"} else raw == "1"
        return await update.effective_message.reply_text(
            f"Usage: /briefing on|off — currently {'ON' if current else 'OFF'}"
        )
    want = context.args[0].lower() == "on"
    msg = _toggle_reply(services, "briefing", settings.briefing, want)
    if msg.startswith("💡"):
        return await update.effective_message.reply_text(msg)
    sync = await sync_render_env_value(services, "BRIEFING", "1" if want else "0")
    text = (
        "✅ Pre-market briefing ENABLED — weekdays 08:00 New York"
        if want
        else "🔕 Pre-market briefing disabled."
    )
    if sync:
        text += f"\n{sync}"
    await update.effective_message.reply_text(text)


async def cmd_autoresearch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner: toggle event-driven auto deep-dives on >=3% watchlist moves."""
    services = _services(context)
    if not _authorized(update, services):
        return await _deny(update)
    settings = services.settings
    if not context.args or context.args[0].lower() not in {"on", "off"}:
        raw = services.store.get_state("autoresearch")
        current = settings.autoresearch if raw not in {"0", "1"} else raw == "1"
        return await update.effective_message.reply_text(
            f"Usage: /autoresearch on|off — currently {'ON' if current else 'OFF'}"
        )
    want = context.args[0].lower() == "on"
    msg = _toggle_reply(services, "autoresearch", settings.autoresearch, want)
    if msg.startswith("💡"):
        return await update.effective_message.reply_text(msg)
    sync = await sync_render_env_value(services, "AUTORESEARCH", "1" if want else "0")
    text = (
        "✅ Auto-research ENABLED — deep-dive DM when a watchlist name moves ≥3% "
        "(once per symbol per day, 30-min quiet period)"
        if want
        else "🔕 Auto-research disabled."
    )
    if sync:
        text += f"\n{sync}"
    await update.effective_message.reply_text(text)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = _services(context)
    if not _can_read(update, services):
        return await _deny(update)
    settings = services.settings
    store = services.store

    try:
        equity = await asyncio.get_running_loop().run_in_executor(None, services.client.balance)
        equity_line = f"Equity: {equity:,.2f} USD"
        day = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
        day_start = store.day_start_equity(day)
        if day_start is not None:
            pnl = equity - day_start
            equity_line += f"\nDaily P&L: {pnl:+,.2f} (start {day_start:,.2f})"
    except Exception as exc:  # noqa: BLE001 — status must never crash
        equity_line = f"Equity: unavailable ({exc})"

    try:
        positions = await asyncio.get_running_loop().run_in_executor(None, services.client.positions)
        pos_line = ", ".join(f"{s}×{q:g}" for s, q in positions.items()) or "none"
    except Exception as exc:  # noqa: BLE001
        pos_line = f"unavailable ({exc})"

    acct_line = ""
    resolve = getattr(services.client, "resolve_account", None)
    provider = _provider(settings)
    if callable(resolve):
        try:
            account_pin = (
                getattr(settings, "moomoo_account_id", "")
                if provider == "moomoo"
                else getattr(settings, "webull_account_id", "")
            )
            pinned = " (pinned)" if account_pin else ""
            acct_line = f"Account: {resolve()}{pinned}\n"
        except Exception:  # noqa: BLE001 — diagnostic only
            acct_line = ""

    killed = store.killed
    mode = (
        "SIMULATED · Moomoo US (market_id=100)"
        if provider == "moomoo"
        else f"SANDBOX ({settings.region} · {settings.sandbox_host})"
    )
    text = (
        "📈 *Paper trading status*\n"
        f"Mode: {mode}\n"
        f"{acct_line}"
        f"Market: {'OPEN' if is_market_hours() else 'closed'}\n"
        f"Kill switch: {'ACTIVE 🔴 (send /resume to arm)' if killed else 'off 🟢'}\n"
        f"Strategy: {strategy_label(resolve_strategy(store, settings), settings)} "
        f"on {settings.timespan}\n"
        f"Symbols: {', '.join(store.get_symbols(settings.symbols))}\n"
        f"Risk: max {settings.max_positions} positions · "
        f"{settings.per_trade_notional:,.0f}/trade · daily loss cap {settings.daily_max_loss:,.0f}\n"
        f"{equity_line}\n"
        f"Positions: {pos_line}"
    )
    await update.effective_message.reply_text(text, parse_mode="Markdown")


async def cmd_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner: list paper accounts so app-vs-bot mismatches are visible."""
    services = _services(context)
    provider = _provider(services.settings)
    account_env = "MOOMOO_ACCOUNT_ID" if provider == "moomoo" else "WEBULL_ACCOUNT_ID"
    account_label = "Simulated" if provider == "moomoo" else "Sandbox"
    app_provider = "Moomoo" if provider == "moomoo" else "Webull"
    if not _authorized(update, services):
        return await _deny(update)
    message = update.effective_message
    if message is None:
        return
    try:
        accounts = await asyncio.get_running_loop().run_in_executor(
            None, services.client.list_accounts
        )
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).warning("accounts failed: %s", exc)
        return await message.reply_text(f"⚠️ Could not list accounts: {exc}")
    if not accounts:
        return await message.reply_text(
            f"No {account_label.lower()} accounts returned for these credentials."
        )
    current = ""
    resolve = getattr(services.client, "resolve_account", None)
    if callable(resolve):
        try:
            current = await asyncio.get_running_loop().run_in_executor(
                None, resolve
            )
        except Exception:  # noqa: BLE001
            current = ""
    lines = [f"🏦 *{account_label} accounts* (bot credentials)", ""]
    for i, acc in enumerate(accounts, 1):
        aid = str(acc.get("accountId", "?"))
        mark = "  ← bot uses" if aid == current else ""
        eq = acc.get("equity")
        if isinstance(eq, (int, float)):
            eq_s = f" · equity {eq:,.2f}"
        else:
            err = str(acc.get("equity_err") or "")
            # backticks: the payload repr contains _key_ names that
            # Markdown would render as italics and mangle
            eq_s = f" · equity unavailable (`{err}`)" if err else ""
        pos = acc.get("positions")
        pos_s = ""
        pos_err = str(acc.get("pos_err") or "")
        if isinstance(pos, dict) and pos:
            pos_s = " · positions: " + ", ".join(
                f"{s} x{q:g}" for s, q in pos.items()
            )
        elif pos_err:
            pos_s = f" · positions unavailable (`{pos_err}`)"
        lines.append(f"{i}) `{aid}`{eq_s}{pos_s}{mark}")
    lines += ["", f"Bot resolves: `{current}`"]
    holders = [
        a for a in accounts
        if isinstance(a.get("positions"), dict) and a["positions"]
    ]
    if len(holders) == 1:
        hid = str(holders[0].get("accountId", ""))
        if hid and hid != current:
            lines += [
                "",
                f"👉 Exactly one account holds positions — likely your app's: `{hid}`",
                f"   Pin it: `{account_env}={hid}`",
            ]
    elif not holders and len(accounts) > 1:
        lines += [
            "",
            "🤔 None of these accounts holds ANY position — if the app still",
            f"shows NVDA, it is logged into a different {app_provider} user than these",
            "API keys (or the demo was reset since you last looked).",
            "Compare the app's account id against the list above.",
        ]
    if len(accounts) > 1:
        lines += [
            "",
            "App showing a different account? Send me its id — I'll pin it "
            f"via `{account_env}` so bot and app watch the same money.",
        ]
    text = "\n".join(lines)
    if len(text) > 3900:
        text = text[:3900]
    await message.reply_text(text, parse_mode="Markdown")


async def _last_price(services: SimpleNamespace, symbol: str) -> float:
    """Latest close for the journal — MARKET orders carry no price."""
    try:
        bars = await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: services.client.bars(symbol, services.settings.timespan, 2),
        )
        closes = [float(b["close"]) for b in bars if b.get("close") is not None]
        return closes[-1] if closes else 0.0
    except Exception:  # noqa: BLE001 — reference price never blocks a trade
        return 0.0


def _ensure_managed(services: SimpleNamespace, symbol: str) -> str:
    """A manually bought ticker joins the universe so stop-loss manages it."""
    active = list(services.store.get_symbols(services.settings.symbols))
    if symbol in active:
        return ""
    if len(active) >= services.settings.max_universe:
        return (
            f"\n⚠️ Universe cap ({services.settings.max_universe}) — {symbol} NOT "
            "auto-managed: no stop-loss until you /delsym something."
        )
    active.append(symbol)
    services.store.set_symbols(active)
    services.store.log_event("symbol_added", f"{symbol} (manual /buy)")
    return f"\n🤖 {symbol} added to auto-trading — stop-loss now manages it."


def _manual_result_text(side: str, symbol: str, qty: int, result: str) -> str:
    verb = "MARKET BUY" if side == "BUY" else "MARKET SELL"
    if result.startswith("submitted"):
        return f"✅ {verb} {symbol} x{qty} — submitted"
    if result.startswith(("preview_rejected", "place_rejected")):
        reason = result.split(":", 1)[1].strip() if ":" in result else "see /log"
        return f"❌ {verb} {symbol} x{qty} rejected — {reason}"
    if result.startswith(("preview_error", "place_error")):
        return f"⚠️ {verb} {symbol} x{qty} failed (network) — nothing placed, see /log"
    return f"ℹ️ {verb} {symbol} x{qty} — {result}"


async def cmd_buy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner: market-buy any ticker right now, outside the strategy."""
    services = _services(context)
    if not _authorized(update, services):
        return await _deny(update)
    message = update.effective_message
    args = [a.strip().upper() for a in context.args if a and a.strip()]
    if len(args) != 2 or not _SYM_RE.match(args[0]):
        return await message.reply_text(
            "Usage: /buy <TICKER> <QTY> — e.g. /buy NVDA 10 (market order, any stock)"
        )
    symbol, qty_raw = args
    try:
        qty = int(qty_raw)
    except ValueError:
        qty = 0
    if qty < 1:
        return await message.reply_text(
            "❌ QTY must be a whole number ≥ 1 — e.g. /buy NVDA 10"
        )
    if services.store.killed:
        return await message.reply_text("🛑 Kill switch is ON — /resume before buying.")
    price = await _last_price(services, symbol)
    result = await services.executor.submit_market(symbol, "BUY", qty, price)
    text = _manual_result_text("BUY", symbol, qty, result)
    if result.startswith("submitted"):
        note = _ensure_managed(services, symbol)
        if note:
            text += note
        if not is_market_hours():
            text += "\n⚠️ US market closed — order may queue until the open."
    await message.reply_text(text)


async def cmd_sell(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner: market-sell now (default: the whole position). Allowed even
    when the kill switch is on — flattening is protective, not exposure."""
    services = _services(context)
    if not _authorized(update, services):
        return await _deny(update)
    message = update.effective_message
    args = [a.strip().upper() for a in context.args if a and a.strip()]
    if not args or not _SYM_RE.match(args[0]):
        return await message.reply_text(
            "Usage: /sell <TICKER> [QTY] — e.g. /sell NVDA (whole position) "
            "or /sell NVDA 5"
        )
    symbol = args[0]
    try:
        positions = await asyncio.get_running_loop().run_in_executor(
            None, services.client.positions
        )
    except Exception as exc:  # noqa: BLE001
        return await message.reply_text(f"⚠️ Could not read positions: {exc}")
    held = float(positions.get(symbol) or 0.0)
    if held < 1:
        return await message.reply_text(
            f"❌ No {symbol} position to sell (held: {held:g})."
        )
    clamped = False
    if len(args) == 1:
        qty = int(held)
    else:
        try:
            qty = int(args[1])
        except ValueError:
            qty = 0
        if qty < 1:
            return await message.reply_text(
                "❌ QTY must be a whole number ≥ 1 — e.g. /sell NVDA 5"
            )
        if qty > held:
            qty, clamped = int(held), True  # no shorting via typo
    if qty < 1:
        return await message.reply_text(
            f"❌ {symbol} position ({held:g}) is below one whole share."
        )
    price = await _last_price(services, symbol)
    result = await services.executor.submit_market(symbol, "SELL", qty, price)
    text = _manual_result_text("SELL", symbol, qty, result)
    if clamped:
        text += f"\n(clamped to held {int(held)} — no shorting)"
    if result.startswith("submitted") and not is_market_hours():
        text += "\n⚠️ US market closed — order may queue until the open."
    await message.reply_text(text)


async def cmd_positions(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = _services(context)
    if not _can_read(update, services):
        return await _deny(update)
    try:
        positions = await asyncio.get_running_loop().run_in_executor(None, services.client.positions)
    except Exception as exc:  # noqa: BLE001
        return await update.effective_message.reply_text(f"Failed to fetch positions: {exc}")
    if not positions:
        label = "simulated" if _provider(services.settings) == "moomoo" else "sandbox"
        return await update.effective_message.reply_text(f"No open {label} positions.")
    lines = [f"• {symbol}: {qty:g} share(s)" for symbol, qty in sorted(positions.items())]
    await update.effective_message.reply_text("Open positions:\n" + "\n".join(lines))


async def cmd_log(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = _services(context)
    if not _can_read(update, services):
        return await _deny(update)
    try:
        limit = int(context.args[0]) if context.args else 10
    except ValueError:
        limit = 10
    events = services.store.recent_events(limit)
    if not events:
        return await update.effective_message.reply_text("No events yet.")
    lines = [
        f"{datetime.fromtimestamp(ts).strftime('%H:%M:%S')} [{kind}] {detail}"
        for ts, kind, detail in events
    ]
    await update.effective_message.reply_text("Recent events:\n" + "\n".join(lines))


async def cmd_chatlog(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner: read back the stored conversation (user messages + bot replies)."""
    services = _services(context)
    if not _authorized(update, services):
        return await _deny(update)
    try:
        limit = int(context.args[0]) if context.args else 20
    except ValueError:
        limit = 20
    limit = max(1, min(limit, 100))
    rows = services.store.recent_messages(limit)
    if not rows:
        return await update.effective_message.reply_text(
            "No chat log yet — messages are recorded from the next deploy onward."
        )
    lines = []
    for ts, _uid, role, text in rows:
        stamp = datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
        who = "You" if role == "user" else "Bot"
        body = text.replace("\n", " ").strip()[:500]
        lines.append(f"[{stamp}] {who}: {body}")

    # Telegram caps messages at 4096 chars: keep the NEWEST lines that fit
    # in at most 3 pages (chronological within the window) and say how many
    # older ones were omitted — showing the oldest page of a long log would
    # hide exactly what the owner asked to see. Page count is measured with
    # the real splitter (a char budget alone undercounts break waste).
    def _split(rows: list[str], head: str) -> list[str]:
        out: list[str] = []
        current = head
        for row in rows:
            if len(current) + len(row) + 1 > 3900:
                out.append(current)
                current = row
            else:
                current += "\n" + row
        out.append(current)
        return out

    omitted = 0
    header = f"💬 Chat log (last {len(lines)}):"
    pages = _split(lines, header)
    while len(pages) > 3 and lines:
        lines.pop(0)
        omitted += 1
        header = (
            f"💬 Chat log ({omitted} older messages omitted — "
            "use /chatlog 10 for a shorter window):"
        )
        pages = _split(lines, header)
    for page in pages:
        await update.effective_message.reply_text(page)


async def cmd_learn(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner: view learnings distilled from the chat log (daily digest)."""
    services = _services(context)
    if not _authorized(update, services):
        return await _deny(update)
    items = [text for _ts, text in services.store.recent_learnings(40)]
    if not items:
        return await update.effective_message.reply_text(
            "🧠 No learnings yet — the daily digest reads the chat log at "
            "21:00 New York and stores what it learns here."
        )
    lines = [f"• {text}" for text in items]
    # Same newest-window paging idea as /chatlog: keep the last 3 pages.
    def _split(rows: list[str], head: str) -> list[str]:
        out: list[str] = []
        current = head
        for row in rows:
            if len(current) + len(row) + 1 > 3900:
                out.append(current)
                current = row
            else:
                current += "\n" + row
        out.append(current)
        return out

    omitted = 0
    header = f"🧠 Learnings ({len(lines)}):"
    pages = _split(lines, header)
    while len(pages) > 3 and lines:
        lines.pop(0)
        omitted += 1
        header = f"🧠 Learnings ({len(lines)}, {omitted} older omitted):"
        pages = _split(lines, header)
    for page in pages:
        await update.effective_message.reply_text(page)


async def cmd_kill(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = _services(context)
    if not _authorized(update, services):
        return await _deny(update)
    services.store.set_kill(True)
    services.store.log_event("kill", "kill switch engaged via /kill")

    cancelled = 0
    try:
        open_orders = await asyncio.get_running_loop().run_in_executor(None, services.client.open_orders)
        for order in open_orders:
            client_order_id = cancellation_id(
                order, provider=_provider(services.settings)
            )
            if not client_order_id:
                continue
            ok, _ = await asyncio.get_running_loop().run_in_executor(
                None, services.client.cancel, str(client_order_id)
            )
            if ok:
                cancelled += 1
    except Exception as exc:  # noqa: BLE001 — kill must still report success
        services.store.log_event("kill_cancel_error", str(exc)[:300])

    services.store.log_event("kill_cancelled", f"{cancelled} open order(s) cancelled")
    await update.effective_message.reply_text(
        f"🛑 Kill switch ENGAGED — trading halted, {cancelled} open order(s) cancelled. "
        "Use /resume to clear."
    )


async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = _services(context)
    if not _authorized(update, services):
        return await _deny(update)
    services.store.set_kill(False)
    services.store.log_event("resume", "kill switch cleared via /resume")
    await update.effective_message.reply_text(
        "✅ Kill switch cleared — the loop will trade again on its next cycle "
        "(market hours permitting)."
    )


async def cmd_backtest(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = _services(context)
    if not _can_read(update, services):
        return await _deny(update)
    settings = services.settings
    if not context.args:
        return await update.effective_message.reply_text(
            "Usage: /backtest AAPL [fast] [slow]  (defaults "
            f"{settings.fast}/{settings.slow})"
        )
    symbol = context.args[0].upper()
    fast, slow = settings.fast, settings.slow
    try:
        if len(context.args) >= 3:
            fast, slow = int(context.args[1]), int(context.args[2])
        elif len(context.args) == 2:
            fast = int(context.args[1])
    except ValueError:
        return await update.effective_message.reply_text("fast/slow must be integers.")
    if fast >= slow:
        return await update.effective_message.reply_text("fast must be < slow.")

    await update.effective_message.chat.send_action("typing")
    try:
        bars = await asyncio.get_running_loop().run_in_executor(
            None, lambda: services.client.bars(symbol, settings.backtest_timespan, 400)
        )
    except Exception as exc:  # noqa: BLE001
        return await update.effective_message.reply_text(f"Failed to fetch {symbol} bars: {exc}")
    closes = [float(b["close"]) for b in bars]
    try:
        result = run_backtest(
            closes,
            fast,
            slow,
            fee_bps=settings.fee_bps,
            slippage_bps=settings.slippage_bps,
            initial_equity=settings.initial_equity,
        )
    except ValueError as exc:
        return await update.effective_message.reply_text(f"Backtest not possible: {exc}")

    await update.effective_message.reply_text(
        f"🧪 *Backtest {symbol}* — SMA({fast}/{slow}) {settings.backtest_timespan}\n"
        f"Bars: {len(closes)}\n"
        f"Return: {result.total_return_pct:+.2f}%  ·  "
        f"Final: {result.final_equity:,.2f} USD\n"
        f"Max drawdown: {result.max_drawdown_pct:.2f}%\n"
        f"Trades: {result.trades}  ·  Wins: {result.wins} "
        f"({result.win_rate_pct:.0f}%)\n"
        f"Fees {settings.fee_bps:g} bps + slippage {settings.slippage_bps:g} bps per side",
        parse_mode="Markdown",
    )


_SYM_RE = re.compile(r"^[A-Z]{1,6}(?:\.[A-Z])?$")


def _persist_line(sync: str, symbols) -> str:
    """Merge the Render sync result into a reply: success replaces the manual
    copy-paste line; failure keeps both; unconfigured keeps the manual line."""
    manual = f"To survive redeploys, set on Render:\n`STRATEGY_SYMBOLS={','.join(symbols)}`"
    if sync.startswith("💾"):
        return sync
    if sync:
        return f"{sync}\nManual fallback: `STRATEGY_SYMBOLS={','.join(symbols)}`"
    return manual


async def sync_render_env_value(services, key: str, value: str) -> str:
    """Upsert one env var on the Render service via the Public API.

    Uses PUT /v1/services/{id}/env-vars/{key} (single-key upsert — never the
    bulk PUT, which replaces ALL vars). Render applies env changes on the
    next deploy, so nothing restarts now; the value survives future redeploys.
    Returns a reply line ('' = not configured).
    """
    settings = services.settings
    if not settings.render_api_key or not settings.render_service_id:
        return ""
    url = (
        f"https://api.render.com/v1/services/{settings.render_service_id}"
        f"/env-vars/{key}"
    )
    headers = {
        "Authorization": f"Bearer {settings.render_api_key}",
        "Accept": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.put(url, headers=headers, json={"value": value})
    except Exception as exc:  # noqa: BLE001 — sync must never break the command
        return f"⚠️ Render sync failed: {str(exc)[:120]}"
    if res.status_code in (200, 201):
        try:
            services.store.log_event("render_sync", f"{key}={value}")
        except Exception:  # noqa: BLE001
            pass
        return "💾 Saved to Render env — survives redeploys (applies on next deploy)."
    if res.status_code == 401:
        return "⚠️ Render sync failed: API key rejected (RENDER_API_KEY)."
    if res.status_code == 404:
        return "⚠️ Render sync failed: service not found (RENDER_SERVICE_ID)."
    return f"⚠️ Render sync failed (HTTP {res.status_code})."


async def sync_render_env(services, symbols) -> str:
    """Upsert the trading universe (STRATEGY_SYMBOLS) — see sync_render_env_value."""
    return await sync_render_env_value(
        services, "STRATEGY_SYMBOLS", ",".join(symbols)
    )


async def cmd_symbols(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List the active strategy universe (unlimited additions via /addsym)."""
    services = _services(context)
    if not _can_read(update, services):
        return await _deny(update)
    active = services.store.get_symbols(services.settings.symbols)
    text = (
        "📚 *Strategy universe*\n"
        f"Active: {', '.join(active)}\n"
        f"Boot default: {', '.join(services.settings.symbols)} · "
        f"cap {services.settings.max_universe}\n"
        "\nThe AI analyzes *any* ticker you mention — /addsym adds a stock to "
        "*auto-trading* (same risk caps).\n"
        "Owner: `/addsym TSLA [AMD …]` · `/delsym TSLA`"
    )
    await update.effective_message.reply_text(text, parse_mode="Markdown")


async def cmd_addsym(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner: add any ticker to the live strategy universe."""
    services = _services(context)
    if not _authorized(update, services):
        return await _deny(update)
    args = [a.strip().upper() for a in context.args if a and a.strip()]
    if not args:
        return await update.effective_message.reply_text(
            "Usage: /addsym <TICKER> [more tickers] — e.g. /addsym TSLA AMD"
        )
    invalid = [a for a in args if not _SYM_RE.match(a)]
    if invalid:
        return await update.effective_message.reply_text(
            f"❌ Not a valid ticker: {', '.join(invalid)} "
            "(letters, optional .A class share — e.g. BRK.B)"
        )
    active = list(services.store.get_symbols(services.settings.symbols))
    to_add = [s for s in args if s not in active]
    dupes = [s for s in args if s in active]
    max_universe = services.settings.max_universe
    if len(active) + len(to_add) > max_universe:
        return await update.effective_message.reply_text(
            f"❌ Universe cap is {max_universe} symbols — /delsym some first."
        )
    active.extend(to_add)
    services.store.set_symbols(active)
    if to_add:
        services.store.log_event("symbol_added", ", ".join(to_add))
        msg = f"✅ Added to auto-trading: {', '.join(to_add)}"
    else:
        msg = "ℹ️ All requested symbols already in the universe."
    if dupes and to_add:
        msg += f" (already present: {', '.join(dupes)})"
    sync = await sync_render_env(services, active)
    if sync:
        msg += f"\n{sync}"
    await update.effective_message.reply_text(f"{msg}\nUniverse: {', '.join(active)}")


async def cmd_delsym(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner: remove tickers from the live strategy universe."""
    services = _services(context)
    if not _authorized(update, services):
        return await _deny(update)
    args = [a.strip().upper() for a in context.args if a and a.strip()]
    if not args:
        return await update.effective_message.reply_text(
            "Usage: /delsym <TICKER> [more tickers] — e.g. /delsym TSLA"
        )
    active = list(services.store.get_symbols(services.settings.symbols))
    remaining = [s for s in active if s not in args]
    if not remaining:
        return await update.effective_message.reply_text(
            "❌ Keep at least one symbol in the universe."
        )
    removed = [s for s in active if s in args]
    missing = [s for s in args if s not in active]
    services.store.set_symbols(remaining)
    if removed:
        services.store.log_event("symbol_removed", ", ".join(removed))
    msg = f"🛑 Removed from auto-trading: {', '.join(removed)}" if removed else "ℹ️ None of those were in the universe."
    if missing and removed:
        msg += f" (not found: {', '.join(missing)})"
    sync = await sync_render_env(services, remaining)
    if sync:
        msg += f"\n{sync}"
    await update.effective_message.reply_text(f"{msg}\nUniverse: {', '.join(remaining)}")


async def cmd_watchlist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner: view or REPLACE the whole trading/watch universe in one message.

    This is the 'my watchlist' command: every listed ticker gets signals,
    pings, AI analysis and auto-trading (same risk caps).
    """
    services = _services(context)
    if not _authorized(update, services):
        return await _deny(update)
    store = services.store
    settings = services.settings
    default = settings.symbols
    active = store.get_symbols(default)
    provider = _provider(settings)
    provider_name = "Moomoo" if provider == "moomoo" else "Webull"
    watchlist_command = "moomoo" if provider == "moomoo" else "webull"
    args = list(context.args or [])

    if not args:
        text = (
            "👁 *Watchlist* (signals + pings + AI + auto-trading)\n"
            f"Active: {', '.join(active)}\n"
            f"Default: {', '.join(default)} · cap {settings.max_universe}\n\n"
            "Set (replaces the list): `/watchlist TSLA AMD COIN …`\n"
            f"Import from your {provider_name} app: `/watchlist {watchlist_command} [name]`\n"
            "Reset: `/watchlist clear`\n"
            + (
                "_Auto-sync: 💾 ON — universe changes are saved to Render env "
                "automatically._"
                if settings.render_api_key and settings.render_service_id
                else "_Runtime lists reset on redeploy — set `STRATEGY_SYMBOLS` "
                "on Render for a permanent list (or set RENDER_API_KEY + "
                "RENDER_SERVICE_ID for auto-sync)._"
            )
        )
        return await update.effective_message.reply_text(text, parse_mode="Markdown")

    if len(args) == 1 and args[0].lower() in {"clear", "reset", "default"}:
        store.set_symbols([])
        store.log_event("watchlist_set", "cleared -> env default")
        sync = await sync_render_env(services, default)
        text = f"👁 Watchlist reset to default: {', '.join(default)}"
        if sync:
            text += f"\n{sync}"
        return await update.effective_message.reply_text(text)

    head = args[0].lower()
    if head in {"webull", "moomoo", "pull", "import"}:
        if head in {"webull", "moomoo"} and head != watchlist_command:
            return await update.effective_message.reply_text(
                f"This bot is configured for {provider_name}; use "
                f"`/watchlist {watchlist_command} [name]`."
            )
        loop = asyncio.get_running_loop()
        client = services.client
        try:
            watchlists = await loop.run_in_executor(None, client.list_watchlists)
        except Exception as exc:  # noqa: BLE001 — surface the API error, never crash
            return await update.effective_message.reply_text(
                f"❌ Could not list your {provider_name} watchlists:\n{str(exc)[:300]}\n\n"
                "The paper account may not expose watchlists on this account.\n"
                "Set your list manually instead: /watchlist AAPL MSFT TSLA …"
            )
        if not watchlists:
            return await update.effective_message.reply_text(
                f"No {provider_name} watchlists found on this account."
            )

        def _listing() -> str:
            return "\n".join(
                f"  {i}. {wl.get('name') or wl.get('watchlist_id') or wl.get('id')}"
                for i, wl in enumerate(watchlists, 1)
            )

        chosen = None
        want = " ".join(args[1:]).strip().lower()
        if want:
            for i, wl in enumerate(watchlists, 1):
                name = str(wl.get("name") or "")
                wl_id = str(wl.get("watchlist_id") or wl.get("id") or "")
                if want in {name.lower(), str(i), wl_id}:
                    chosen = wl
                    break
            if chosen is None:
                return await update.effective_message.reply_text(
                    f"❌ No watchlist matches '{' '.join(args[1:])}'.\n"
                    f"I found:\n{_listing()}\n\n"
                    f"Send: /watchlist {watchlist_command} <name or number>"
                )
        elif len(watchlists) == 1:
            chosen = watchlists[0]
        else:
            return await update.effective_message.reply_text(
                f"I found {len(watchlists)} {provider_name} watchlists — pick one:\n"
                f"{_listing()}\n\n"
                f"Send: /watchlist {watchlist_command} <name or number>"
            )

        wl_name = str(chosen.get("name") or chosen.get("watchlist_id") or "watchlist")
        wl_id = str(chosen.get("watchlist_id") or chosen.get("id") or "")
        if not wl_id:
            return await update.effective_message.reply_text(
                "❌ That watchlist has no id — cannot import."
            )
        try:
            symbols = await loop.run_in_executor(None, client.watchlist_symbols, wl_id)
        except Exception as exc:  # noqa: BLE001
            detail = str(exc)[:300]
            if provider == "moomoo":
                hint = (
                    "Moomoo US paper quotes cannot resolve every instrument; "
                    "use a US-stock/ETF-only watchlist. Non-US entries are not "
                    "relabeled as US securities."
                )
            elif "INVALID_SYMBOL" in detail or "get_instruments" in detail:
                hint = (
                    "The US sandbox data can't resolve every instrument in "
                    "that watchlist — common for non-US, OTC or crypto "
                    "tickers (UAT carries US equities)."
                )
            else:
                hint = "The sandbox couldn't read that watchlist's contents."
            return await update.effective_message.reply_text(
                f"❌ Watchlist import failed:\n{detail}\n\n"
                f"{hint}\n\nOptions:\n"
                f"• Make a US-only watchlist in the {provider_name} app, then: "
                f"/watchlist {watchlist_command} <name>\n"
                "• Or set it manually: /watchlist AAPL MSFT TSLA …"
            )
        clean: list[str] = []
        for sym in symbols:
            sym = str(sym).strip().upper()
            if _SYM_RE.match(sym) and sym not in clean:
                clean.append(sym)
        if not clean:
            return await update.effective_message.reply_text(
                "That watchlist has no importable US tickers."
            )
        cap = settings.max_universe
        total = len(clean)
        truncated = total > cap
        clean = clean[:cap]
        store.set_symbols(clean)
        store.log_event("watchlist_import", f"{wl_name}: {total} -> {len(clean)}")
        msg = (
            f"👁 *Watchlist imported from {provider_name}*\n"
            f"Source: {wl_name} ({total} tickers)\n"
            f"Now watching + executing: {', '.join(clean)}"
        )
        if truncated:
            msg += f"\n⚠️ Cap {cap} — first {cap} of {total} imported."
        msg += "\n\nSignals, pings, AI and auto-trades cover this list.\n"
        sync = await sync_render_env(services, clean)
        msg += _persist_line(sync, clean).replace(
            "To survive redeploys, set on Render:\n", "To survive redeploys: "
        )
        return await update.effective_message.reply_text(msg, parse_mode="Markdown")

    syms = [a.strip().upper() for a in args if a and a.strip()]
    invalid = [s for s in syms if not _SYM_RE.match(s)]
    if invalid:
        return await update.effective_message.reply_text(
            f"❌ Not valid tickers: {', '.join(invalid)} (letters, optional .A class)"
        )
    seen: list[str] = []
    for sym in syms:
        if sym not in seen:
            seen.append(sym)
    if len(seen) > settings.max_universe:
        return await update.effective_message.reply_text(
            f"❌ Watchlist cap is {settings.max_universe} tickers."
        )
    store.set_symbols(seen)
    store.log_event("watchlist_set", ", ".join(seen))
    sync = await sync_render_env(services, seen)
    await update.effective_message.reply_text(
        "👁 *Watchlist set* — now watching + executing:\n"
        f"{', '.join(seen)}\n\n"
        "Signals, pings, the AI and auto-trades all cover this list "
        "(same risk caps).\n"
        + _persist_line(sync, seen),
        parse_mode="Markdown",
    )


def next_summary_run(now: datetime) -> datetime:
    """Next 16:10 America/New_York at or after `now` (post-close ping)."""
    target = now.replace(hour=16, minute=10, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


async def build_daily_summary(services: SimpleNamespace) -> str:
    """Owner daily ping: equity, daily P&L, positions, universe, kill state."""
    settings = services.settings
    store = services.store
    summary_mode = "SIMULATED" if _provider(services.settings) == "moomoo" else "SANDBOX"
    lines = [f"📊 *Daily summary* (paper · {summary_mode})"]
    loop = asyncio.get_running_loop()
    try:
        equity = await loop.run_in_executor(None, services.client.balance)
        lines.append(f"Equity: {equity:,.2f} USD")
        day = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
        day_start = store.day_start_equity(day)
        if day_start is not None:
            lines.append(f"Daily P&L: {equity - day_start:+,.2f} (start {day_start:,.2f})")
        else:
            lines.append("Daily P&L: no session start recorded today")
    except Exception as exc:  # noqa: BLE001 — summary must degrade, not fail
        lines.append(f"Equity: unavailable ({exc})")
    try:
        positions = await loop.run_in_executor(None, services.client.positions)
        pos = ", ".join(f"{s}×{q:g}" for s, q in positions.items()) or "none"
        lines.append(f"Positions: {pos}")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"Positions: unavailable ({exc})")
    lines.append(f"Universe: {', '.join(store.get_symbols(settings.symbols))}")
    lines.append(f"Kill switch: {'ACTIVE 🔴 (send /resume)' if store.killed else 'off 🟢'}")
    return "\n".join(lines)


async def cmd_risk(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner: view or set equity-relative risk caps and the stop-loss."""
    services = _services(context)
    if not _authorized(update, services):
        return await _deny(update)
    store = services.store
    settings = services.settings
    usage = (
        "Usage:\n"
        "/risk — show current settings\n"
        "/risk trade <pct> — % of equity per trade (0 = fixed $)\n"
        "/risk daily <pct> — % daily loss cap (0 = fixed $)\n"
        "/risk stop <pct> — hard stop-loss % (0 = off)"
    )
    args = list(context.args or [])

    if not args:
        equity = 0.0
        try:
            equity = await asyncio.get_running_loop().run_in_executor(
                None, services.client.balance
            )
        except Exception:  # noqa: BLE001 — show pct config even if the API is down
            pass
        caps = resolve_caps(store, settings, equity)
        trade_line = (
            f"{caps.trade_pct:g}% of equity ≈ {caps.per_trade_notional:,.0f} USD"
            if caps.trade_pct > 0
            else f"fixed {settings.per_trade_notional:,.0f} USD"
        )
        daily_line = (
            f"{caps.daily_pct:g}% of equity ≈ {caps.daily_max_loss:,.0f} USD"
            if caps.daily_pct > 0
            else f"fixed {settings.daily_max_loss:,.0f} USD"
        )
        stop_line = f"{caps.stop_loss_pct:g}%" if caps.stop_loss_pct > 0 else "off"
        text = (
            "⚖️ *Risk configuration*\n"
            f"Per trade: {trade_line}\n"
            f"Daily cap: {daily_line}\n"
            f"Stop-loss: {stop_line}\n"
            f"Max positions: {settings.max_positions} (env)\n"
            "\n*Set:* `/risk trade|daily|stop <pct>` (0 = off/fixed)\n"
            "_Auto-halts + pings you when the daily cap trips._"
        )
        return await update.effective_message.reply_text(text, parse_mode="Markdown")

    if len(args) != 2:
        return await update.effective_message.reply_text(usage)
    kind = args[0].lower()
    bounds = {"trade": 50.0, "daily": 20.0, "stop": 50.0}
    if kind not in bounds:
        return await update.effective_message.reply_text(usage)
    try:
        value = float(args[1])
    except ValueError:
        return await update.effective_message.reply_text("❌ Percentage must be a number.")
    if not 0.0 <= value <= bounds[kind]:
        return await update.effective_message.reply_text(
            f"❌ Out of range: use 0–{bounds[kind]:g}%."
        )
    store.set_state(f"risk_{kind}_pct", str(value))
    store.log_event("risk_change", f"{kind} pct = {value:g}%")
    note = " (0 = off → fixed $ fallback)" if value == 0 and kind in {"trade", "daily"} else ""
    if kind == "stop" and value == 0:
        note = " (stop-loss disabled)"
    await update.effective_message.reply_text(
        f"✅ {kind} risk = {value:g}%{note}\nSend /risk to review."
    )


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Trading journal: FIFO-matched P&L from the recorded order log."""
    services = _services(context)
    if not _can_read(update, services):
        return await _deny(update)
    rows = services.store.order_history(1000)
    if not rows:
        return await update.effective_message.reply_text("📊 No orders yet — nothing to journal.")

    # FIFO journal shared with /readiness — one implementation, two views.
    m = verify.journal_metrics(services.store)
    realized = m["realized"]
    open_lots = m["open_lots"]
    lines = ["📊 *Trading journal*"]
    if realized:
        lines += [
            f"Closed trades: {m['n']} · win rate {m['win_rate']:.0f}% "
            f"({m['wins']}W/{m['losses']}L/{m['flats']}E)",
            f"Avg win {m['avg_win']:+,.2f} · avg loss {m['avg_loss']:+,.2f} · "
            f"expectancy {m['expectancy']:+,.2f}/trade",
            f"Realized P&L: {m['total']:+,.2f} USD",
            f"Best: {m['best'][0]:+,.2f} ({m['best'][1]}) · "
            f"Worst: {m['worst'][0]:+,.2f} ({m['worst'][1]})",
        ]
    else:
        lines.append("No closed trades yet — open lots only.")
    if open_lots:
        cost = sum(q * p for _, q, p in open_lots)
        lines.append(
            "Open lots: "
            + ", ".join(f"{s} x{q:g} @ {p:,.2f}" for s, q, p in open_lots)
            + f" (cost {cost:,.2f})"
        )
    lines.append("_Paper only — expectancy is a sample statistic, not a promise._")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")


async def cmd_readiness(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner: paper→live readiness report card (seven gated thresholds)."""
    services = _services(context)
    if not _authorized(update, services):
        return await _deny(update)
    try:
        text = verify.build_report(services)
    except Exception as exc:  # noqa: BLE001 — report must never crash the bot
        return await update.effective_message.reply_text(
            f"❌ Readiness check failed: {str(exc)[:200]}"
        )
    await update.effective_message.reply_text(text)


async def cmd_strategy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner: view or re-apply the active strategy (EMA 9/21 — the only rule)."""
    services = _services(context)
    if not _authorized(update, services):
        return await _deny(update)
    store = services.store
    settings = services.settings
    args = list(context.args or [])

    if not args:
        active = resolve_strategy(store, settings)
        text = (
            "🧪 *Active strategy*\n"
            f"Current: {strategy_label(active, settings)}\n\n"
            "*The rule:*\n"
            "• BUY — bounce off EMA9 in an uptrend "
            "(EMA9 > EMA21, dip to the fast EMA, reclaim)\n"
            "• SELL — close < EMA21, or EMA9 crosses below EMA21\n\n"
            "Re-apply: `/strategy ema921` — applies from the next cycle; "
            "existing positions follow the rule's exits."
        )
        return await update.effective_message.reply_text(text, parse_mode="Markdown")

    key = args[0].strip().lower()
    if key not in STRATEGY_ALIASES:
        return await update.effective_message.reply_text(
            f"❌ Unknown strategy '{args[0]}'. Try: /strategy ema921"
        )
    name = STRATEGY_ALIASES[key]
    store.set_state("strategy", name)
    store.log_event("strategy_set", strategy_label(name, settings))
    sync = await sync_render_env_value(services, "STRATEGY", name)
    msg = (
        f"✅ Strategy set — the bot now follows: {strategy_label(name, settings)}\n"
        "BUY: bounce off EMA9 in an uptrend · "
        "SELL: close < EMA21 or EMA9 crosses below EMA21\n"
        "Existing positions follow the new strategy's exits."
    )
    if sync:
        msg += f"\n{sync}"
    await update.effective_message.reply_text(msg)
