"""Telegram command handlers. Owner-gated: only TRADE_OWNER_ID gets replies."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.ext import ContextTypes

from . import auth
from .backtest import run_backtest
from .executor import is_market_hours

logger = logging.getLogger("tradebot.handlers")

HELP_TEXT = (
    "📈 *Paper Trading Bot* — Webull SANDBOX (play money)\n"
    "\n"
    "*Commands*\n"
    "/status — mode, equity, daily P&L, risk state\n"
    "/positions — open sandbox positions\n"
    "/log [n] — last n state changes (default 10)\n"
    "/backtest AAPL [fast] [slow] — SMA cross backtest with fees\n"
    "/kill — halt trading + cancel open orders (owner)\n"
    "/resume — clear the kill switch (owner)\n"
    "/help — this message\n"
    "\n"
    "*AI advisor*\n"
    "💬 Just send me a message — I answer from live sandbox state + a trained "
    "trading knowledge base. Advisory only; the AI never places orders.\n"
    "/research <question> — live web research (needs AI_WEB_SEARCH=1)\n"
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
    await update.effective_message.reply_text(HELP_TEXT, parse_mode="Markdown")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await cmd_start(update, context)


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

    killed = store.killed
    text = (
        "📈 *Paper trading status*\n"
        f"Mode: SANDBOX ({settings.region} · {settings.sandbox_host})\n"
        f"Market: {'OPEN' if is_market_hours() else 'closed'}\n"
        f"Kill switch: {'ACTIVE 🔴 (send /resume to arm)' if killed else 'off 🟢'}\n"
        f"Strategy: SMA({settings.fast}/{settings.slow}) on {settings.timespan}\n"
        f"Symbols: {', '.join(settings.symbols)}\n"
        f"Risk: max {settings.max_positions} positions · "
        f"{settings.per_trade_notional:,.0f}/trade · daily loss cap {settings.daily_max_loss:,.0f}\n"
        f"{equity_line}\n"
        f"Positions: {pos_line}"
    )
    await update.effective_message.reply_text(text, parse_mode="Markdown")


async def cmd_positions(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = _services(context)
    if not _can_read(update, services):
        return await _deny(update)
    try:
        positions = await asyncio.get_running_loop().run_in_executor(None, services.client.positions)
    except Exception as exc:  # noqa: BLE001
        return await update.effective_message.reply_text(f"Failed to fetch positions: {exc}")
    if not positions:
        return await update.effective_message.reply_text("No open sandbox positions.")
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
            client_order_id = order.get("clientOrderOrderId") or order.get("client_order_id") or order.get("clientOrderId")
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
