"""Entrypoint: health server + Telegram bot + executor loop."""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace

# Allow `python main.py` from the trading-bot directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from dotenv import load_dotenv  # noqa: E402

from tradebot import ai, auth, handlers  # noqa: E402
from tradebot.config import load_settings  # noqa: E402
from tradebot.executor import TradingExecutor  # noqa: E402
from tradebot.health import start_health_server  # noqa: E402
from tradebot.store import Store  # noqa: E402
from tradebot.webull_paper import PaperTradingError, WebullPaperClient  # noqa: E402

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("tradebot")


def main() -> int:
    load_dotenv()
    try:
        settings = load_settings()
    except ValueError as exc:
        log.error("configuration error: %s", exc)
        return 1

    # Keep SDK artifacts (2FA token cache, SDK logs) inside the git-ignored data dir.
    data_dir = Path(settings.db_path).resolve().parent
    data_dir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("WEBULL_OPENAPI_TOKEN_DIR", str(data_dir / "tokens"))

    try:
        client = WebullPaperClient(settings)
    except PaperTradingError as exc:
        log.error("cannot create sandbox client: %s", exc)
        return 1

    store = Store(settings.db_path)
    store.ensure_boot_halted()
    executor = TradingExecutor(settings, client, store)
    store.log_event("boot", f"sandbox region={settings.region} host={settings.sandbox_host}")

    start_health_server(
        settings.port,
        status_fn=lambda: (
            f"mode=SANDBOX region={settings.region} "
            f"killed={'1' if store.killed else '0'}"
        ),
    )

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
        .post_init(_make_post_init(executor, settings, store))
        .post_shutdown(_make_post_shutdown(store))
        .build()
    )
    application.bot_data["services"] = SimpleNamespace(
        settings=settings, client=client, store=store, executor=executor
    )
    # Zero-trust passcode gate (runs BEFORE all commands and messages).
    application.add_handler(TypeHandler(Update, auth.gate), group=-1)

    for name, fn in (
        ("start", handlers.cmd_start),
        ("help", handlers.cmd_help),
        ("status", handlers.cmd_status),
        ("positions", handlers.cmd_positions),
        ("log", handlers.cmd_log),
        ("kill", handlers.cmd_kill),
        ("resume", handlers.cmd_resume),
        ("backtest", handlers.cmd_backtest),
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
        "starting paper-trading bot (SANDBOX %s → %s, symbols=%s)",
        settings.region,
        settings.sandbox_host,
        ",".join(settings.symbols),
    )
    application.run_polling(allowed_updates=["message"])
    return 0


def _make_post_init(executor: TradingExecutor, settings, store: Store):
    async def post_init(application) -> None:
        # Plain asyncio task (kept in bot_data): Application.create_task in
        # post_init warns that it won't be auto-awaited, and we want an
        # explicit await in post_shutdown for a clean exit.
        task = asyncio.create_task(executor.run())
        application.bot_data["_executor_task"] = task
        if store.killed:
            state = "Trading is HALTED — send /resume to arm."
        else:
            state = "Trading is ARMED — signals evaluate during market hours."
        try:
            await application.bot.send_message(
                chat_id=settings.owner_id,
                text=f"🤖 Trading bot online (SANDBOX {settings.region}). {state} "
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
        store.log_event("shutdown", "bot shutting down")
        store.close()

    return post_shutdown


if __name__ == "__main__":
    raise SystemExit(main())
