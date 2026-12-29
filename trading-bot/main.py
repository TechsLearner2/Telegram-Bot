"""Entrypoint: health server + Telegram bot + executor loop."""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

# Allow `python main.py` from the trading-bot directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from dotenv import load_dotenv  # noqa: E402

from tradebot import ai, auth, handlers, keepalive  # noqa: E402
from tradebot.config import load_settings  # noqa: E402
from tradebot.executor import TradingExecutor  # noqa: E402
from tradebot.health import start_health_server  # noqa: E402
from tradebot.paper_client import create_paper_client  # noqa: E402
from tradebot.paper_errors import PaperTradingError  # noqa: E402
from tradebot.store import Store  # noqa: E402

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("tradebot")
NEW_YORK = ZoneInfo("America/New_York")


def main() -> int:
    load_dotenv()
    try:
        settings = load_settings()
    except ValueError as exc:
        log.error("configuration error: %s", exc)
        return 1

    # Keep legacy Webull SDK artifacts inside the git-ignored data dir.  The
    # Moomoo path uses OAuth bearer tokens and does not create SDK cache files.
    data_dir = Path(settings.db_path).resolve().parent
    data_dir.mkdir(parents=True, exist_ok=True)
    if settings.trade_provider == "webull":
        os.environ.setdefault("WEBULL_OPENAPI_TOKEN_DIR", str(data_dir / "tokens"))

    try:
        client = create_paper_client(settings)
    except PaperTradingError as exc:
        log.error("cannot create paper client: %s", exc)
        return 1

    store = Store(settings.db_path)
    store.ensure_boot_halted()
    executor = TradingExecutor(settings, client, store)
    store.log_event(
        "boot",
        f"provider={settings.trade_provider} region={settings.region} "
        f"paper_only=true host={settings.sandbox_host or settings.moomoo_base_url}",
    )

    start_health_server(
        settings.port,
        status_fn=lambda: (
            f"mode=PAPER provider={settings.trade_provider} "
            f"region={settings.region} killed={'1' if store.killed else '0'}"
        ),
    )
    # Ping our own public /health every 10 min so Render never spins the
    # service down (outbound Telegram polling doesn't count as traffic).
    keepalive.start()

    from telegram import Update
    from telegram.ext import (
        ApplicationBuilder,
        CommandHandler,
        MessageHandler,
        TypeHandler,
        filters,
    )

    application = (
        ApplicationBuilder()
        .token(settings.telegram_token)
        # Process up to 4 updates at once: a slow AI reply (state gather +
        # model call, up to ~80s) must not queue commands and chat behind it.
        .concurrent_updates(4)
        .post_init(_make_post_init(executor, settings, store))
        .post_shutdown(_make_post_shutdown(store))
        .build()
    )
    application.bot_data["services"] = SimpleNamespace(
        settings=settings, client=client, store=store, executor=executor
    )
    # Trade pings: executor DMs the owner on every submitted paper order.
    if settings.owner_id > 0:
        async def _ping(text: str) -> None:
            await application.bot.send_message(chat_id=settings.owner_id, text=text)

        executor.notifier = _ping
    # Zero-trust passcode gate (runs BEFORE all commands and messages).
    application.add_handler(TypeHandler(Update, auth.gate), group=-1)

    for name, fn in (
        ("start", handlers.cmd_start),
        ("help", handlers.cmd_help),
        ("status", handlers.cmd_status),
        ("accounts", handlers.cmd_accounts),
        ("positions", handlers.cmd_positions),
        ("buy", handlers.cmd_buy),
        ("sell", handlers.cmd_sell),
        ("log", handlers.cmd_log),
        ("chatlog", handlers.cmd_chatlog),
        ("learn", handlers.cmd_learn),
        ("kill", handlers.cmd_kill),
        ("resume", handlers.cmd_resume),
        ("backtest", handlers.cmd_backtest),
        ("symbols", handlers.cmd_symbols),
        ("watchlist", handlers.cmd_watchlist),
        ("addsym", handlers.cmd_addsym),
        ("delsym", handlers.cmd_delsym),
        ("risk", handlers.cmd_risk),
        ("stats", handlers.cmd_stats),
        ("readiness", handlers.cmd_readiness),
        ("strategy", handlers.cmd_strategy),
        ("patterns", handlers.cmd_patterns),
        ("briefing", handlers.cmd_briefing),
        ("autoresearch", handlers.cmd_autoresearch),
        ("research", ai.cmd_research),
        ("lockstatus", auth.lock_status),
        ("setpasscode", auth.set_passcode),
        ("allow", auth.allow_command),
        ("revoke", auth.revoke_command),
        ("ban", auth.ban_command),
        ("unban", auth.unban_command),
        ("breaches", auth.breaches_command),
    ):
        application.add_handler(CommandHandler(name, fn))
    application.add_handler(
        CommandHandler(["unlock", "pass", "passcode", "login"], auth.unlock_command)
    )
    # Plain messages → the AI advisor (no /ai command).
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, ai.text_message))

    log.info(
        "starting paper-trading bot (provider=%s region=%s host=%s, symbols=%s)",
        settings.trade_provider,
        settings.region,
        settings.sandbox_host or settings.moomoo_base_url,
        ",".join(store.get_symbols(settings.symbols)),
    )
    application.run_polling(allowed_updates=["message"])
    return 0


async def _daily_summary_loop(application, settings, store: Store) -> None:
    """Ping the owner with equity/P&L every day at 16:10 New York (post-close)."""
    while True:
        now = datetime.now(NEW_YORK)
        target = handlers.next_summary_run(now)
        await asyncio.sleep((target - now).total_seconds())
        if settings.owner_id <= 0:
            continue
        try:
            services = application.bot_data.get("services")
            if services is None:
                continue
            text = await handlers.build_daily_summary(services)
            await application.bot.send_message(chat_id=settings.owner_id, text=text)
            store.log_event("daily_summary", "post-close ping sent")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — a failed ping must not kill the bot
            log.warning("daily summary ping failed", exc_info=True)


def _make_post_init(executor: TradingExecutor, settings, store: Store):
    async def post_init(application) -> None:
        # Plain asyncio task (kept in bot_data): Application.create_task in
        # post_init warns that it won't be auto-awaited, and we want an
        # explicit await in post_shutdown for a clean exit.
        task = asyncio.create_task(executor.run())
        application.bot_data["_executor_task"] = task
        summary_task = asyncio.create_task(
            _daily_summary_loop(application, settings, store)
        )
        application.bot_data["_summary_task"] = summary_task
        # Weekday 08:00 NY pre-market research briefing DM (task-25).
        briefing_task = asyncio.create_task(
            ai.briefing_loop(
                services=application.bot_data.get("services"),
                send=lambda text: application.bot.send_message(
                    chat_id=settings.owner_id, text=text
                ),
            )
        )
        application.bot_data["_briefing_task"] = briefing_task
        # Daily 21:00 NY recursive learning: chat log → learnings → prompt.
        learning_task = asyncio.create_task(
            ai.learning_loop(
                services=application.bot_data.get("services"),
                send=lambda text: application.bot.send_message(
                    chat_id=settings.owner_id, text=text
                ),
            )
        )
        application.bot_data["_learning_task"] = learning_task
        # Event-driven auto-research: executor fires this on >=3% moves.
        async def _on_big_move(symbol: str, move_pct: float) -> None:
            services = application.bot_data.get("services")
            if services is None or settings.owner_id <= 0:
                return
            await ai.maybe_autoresearch(
                services,
                symbol,
                move_pct,
                send=lambda text: application.bot.send_message(
                    chat_id=settings.owner_id, text=text
                ),
            )

        executor.on_big_move = _on_big_move
        if store.killed:
            state = "Trading is HALTED — send /resume to arm."
        else:
            state = "Trading is ARMED — signals evaluate during market hours."
        mode = (
            "MOOMOO SIMULATED US"
            if settings.trade_provider == "moomoo"
            else f"SANDBOX {settings.region}"
        )
        try:
            await application.bot.send_message(
                chat_id=settings.owner_id,
                text=f"🤖 Trading bot online ({mode}). {state} "
                "Use /status for details.",
            )
        except Exception:  # noqa: BLE001 — owner may not have opened the bot yet
            log.info("boot notice not delivered (owner has not started the bot yet)")

    return post_init


def _make_post_shutdown(store: Store):
    async def post_shutdown(application) -> None:
        services = application.bot_data.get("services")
        if services is not None and getattr(services, "executor", None):
            services.executor.stop()
        task = application.bot_data.get("_executor_task")
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
                task.cancel()
        for task_key in ("_summary_task", "_briefing_task", "_learning_task"):
            bg_task = application.bot_data.get(task_key)
            if bg_task is not None:
                bg_task.cancel()
                try:
                    await asyncio.wait_for(bg_task, timeout=3)
                except (asyncio.TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
        store.log_event("shutdown", "bot shutting down")
        store.close()

    return post_shutdown


if __name__ == "__main__":
    raise SystemExit(main())
