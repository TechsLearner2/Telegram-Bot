"""Run the Telegram bot and WAR CHAT web UI in one Render service."""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time

import keepalive
from app_web import serve

log = logging.getLogger("telegram-ai-bot")


def _run_bot() -> None:
    """Run PTB's async lifecycle without installing signal handlers in a worker thread."""
    from bot.app import build_application

    while True:
        application = None
        try:
            application = build_application()
            asyncio.run(_bot_forever(application))
        except SystemExit as exc:
            log.critical("Telegram bot stopped due to configuration/startup error: %s", exc)
            return
        except Exception:  # noqa: BLE001 — keep the Telegram lane alive after transient failures
            log.exception("Telegram bot stopped unexpectedly; restarting in 5 seconds")
            time.sleep(5)


async def _bot_forever(application) -> None:
    """Manually run Application because run_polling cannot own signals in a worker thread."""
    initialized = False
    started = False
    polling = False
    try:
        await application.initialize()
        initialized = True
        if application.post_init:
            await application.post_init(application)
        await application.start()
        started = True
        await application.updater.start_polling(
            allowed_updates=["message", "callback_query"]
        )
        polling = True
        log.info("Telegram bot polling started")
        await asyncio.Event().wait()
    finally:
        if polling:
            await application.updater.stop()
        if started:
            await application.stop()
            if application.post_stop:
                await application.post_stop(application)
        if initialized:
            await application.shutdown()
            if application.post_shutdown:
                await application.post_shutdown(application)


def main() -> None:
    logging.basicConfig(
        format="%(asctime)s %(levelname)-8s %(name)s — %(message)s",
        level=logging.INFO,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram.ext.Application").setLevel(logging.WARNING)

    port = int(os.environ.get("PORT", "10000"))
    threading.Thread(target=_run_bot, name="telegram-bot", daemon=True).start()
    keepalive.start()  # ping our own /health so Render never spins the service down
    serve(port)  # the main thread owns the web listener


if __name__ == "__main__":
    main()
