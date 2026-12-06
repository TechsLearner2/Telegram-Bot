"""Entry point: wires services and starts long polling."""
from __future__ import annotations

import logging
import time

from telegram import BotCommand, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    TypeHandler,
    ContextTypes,
    filters,
)

from . import __version__
from .ai import AIClient
from .config import settings
from .deps import Services, set_services
from .handlers import admin, auth, chat, commands, files, images, speech, videos, voice
from . import lab
from .storage import Database

log = logging.getLogger("telegram-ai-bot")

COMMANDS = [
    BotCommand("start", "Boot sequence"),
    BotCommand("help", "System capabilities"),
    BotCommand("video", "Generate an MP4 video from a prompt"),
    BotCommand("image", "Generate an image from a prompt"),
    BotCommand("files", "List workspace & uploaded files"),
    BotCommand("newchat", "Fresh session"),
    BotCommand("clear", "Purge conversation memory"),
    BotCommand("status", "System diagnostics"),
    BotCommand("voice", "Toggle spoken replies"),
    BotCommand("memory", "See what ADHITHIYA remembers"),
    BotCommand("lockstatus", "Passcode & security status"),
    BotCommand("id", "Show your Telegram user ID"),
]


async def _post_init(application: Application) -> None:
    await application.bot.set_my_commands(COMMANDS)
    me = await application.bot.get_me()
    log.info("Bot online as @%s (%s)", me.username, __version__)


async def _error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log unexpected update failures and give the user a safe generic response."""
    if isinstance(update, Update) and lab.is_active(context, update):
        error = context.error
        if error is not None:
            log.warning("Private lab update failed (%s)", type(error).__name__)
        await lab.ephemeral_reply(
            update, context, "⚠️ Something went wrong in the private lab session. Please try again."
        )
        return
    if isinstance(update, Update) and lab.consume_expired(context):
        lab.track_input(update, context)
        await lab.ephemeral_reply(
            update, context, "Lab mode expired; that message was not processed. Use /lab to opt in again."
        )
        return
    error = context.error
    if error is not None:
        log.error(
            "Unhandled exception while processing an update",
            exc_info=(type(error), error, error.__traceback__),
        )
    message = getattr(update, "effective_message", None)
    if message is not None:
        try:
            await message.reply_text("⚠️ Something went wrong while handling that message. Please try again.")
        except Exception:  # noqa: BLE001 - never recurse from the error handler
            log.warning("Could not send generic error response to the user")


def build_application() -> Application:
    problems = settings.validate()
    if problems:
        raise SystemExit(
            "❌ Configuration problem(s) found:\n  - " + "\n  - ".join(problems) +
            "\n\nCopy .env.example to .env and fill it in."
        )

    db = Database(settings.database_path)
    ai = AIClient(settings)
    services = Services(settings, db, ai)
    services.started_at_monotonic = time.monotonic()
    set_services(services)

    application = (
        Application.builder()
        .token(settings.telegram_token)
        .post_init(_post_init)
        .build()
    )
    application.add_error_handler(_error_handler)

    # Private ethical lab guard runs before all persistent bot handlers.
    application.add_handler(TypeHandler(Update, lab.guard), group=-2)

    # Zero-trust passcode gate (runs BEFORE all commands, buttons, media & chat)
    application.add_handler(TypeHandler(Update, auth.gate), group=-1)

    # Commands
    application.add_handler(CommandHandler("start", commands.start))
    application.add_handler(CommandHandler("help", commands.help_command))
    application.add_handler(CommandHandler("files", files.files_command))
    application.add_handler(CommandHandler(["clear", "newchat", "reset"], commands.clear_history))
    application.add_handler(CommandHandler("id", commands.show_id))
    application.add_handler(CommandHandler("status", commands.status_command))
    application.add_handler(CommandHandler("memory", commands.memory_command))
    application.add_handler(CommandHandler("forget", commands.forget_summary))
    application.add_handler(CommandHandler("voice", speech.voice_mode_command))
    # Intentionally hidden from the public command list/help: owner-only private lab mode.
    application.add_handler(CommandHandler("lab", lab.command))
    application.add_handler(CommandHandler("image", images.image_command))
    application.add_handler(CommandHandler(["video", "animate"], videos.video_command))
    application.add_handler(CommandHandler(["unlock", "pass", "passcode", "login"], auth.unlock_command))
    application.add_handler(CommandHandler("lockstatus", auth.lock_status))
    application.add_handler(CommandHandler("setpasscode", auth.set_passcode))
    application.add_handler(CommandHandler("allow", auth.allow_command))
    application.add_handler(CommandHandler("revoke", auth.revoke_command))
    application.add_handler(CommandHandler("ban", auth.ban_command))
    application.add_handler(CommandHandler("unban", auth.unban_command))
    application.add_handler(CommandHandler("breaches", auth.breaches_command))
    application.add_handler(CommandHandler("stats", admin.stats))
    application.add_handler(CommandHandler("diag", admin.diag))
    application.add_handler(CommandHandler("broadcast", admin.broadcast))

    # Inline buttons
    application.add_handler(CallbackQueryHandler(lab.callback, pattern="^lab:"))
    application.add_handler(CallbackQueryHandler(commands.menu_callback, pattern="^(newchat|help)$"))
    application.add_handler(CallbackQueryHandler(images.again_callback, pattern="^again:"))
    application.add_handler(CallbackQueryHandler(videos.video_again_callback, pattern="^vagain:"))
    application.add_handler(CallbackQueryHandler(speech.speak_callback, pattern="^speak:"))

    # Media, files & text
    application.add_handler(MessageHandler(filters.VIDEO | filters.VIDEO_NOTE, videos.incoming_video_message))
    application.add_handler(MessageHandler(filters.Document.ALL, files.document_message))
    application.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, voice.voice_message))
    application.add_handler(MessageHandler(filters.PHOTO, images.photo_message))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, chat.text_message))
    application.add_handler(MessageHandler(~filters.COMMAND, chat.unknown))

    return application


def main() -> None:
    logging.basicConfig(
        format="%(asctime)s %(levelname)-8s %(name)s — %(message)s",
        level=logging.INFO,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram.ext.Application").setLevel(logging.WARNING)

    application = build_application()
    log.info("Starting long polling…")
    application.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
