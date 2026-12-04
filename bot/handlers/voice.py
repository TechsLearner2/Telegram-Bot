"""Voice notes & audio: download → transcribe → answer → persist."""
from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import ContextTypes

from ..ai import AIError
from ..deps import get_services
from ..memory import load_context, maybe_compress
from ..util import md_escape, message_context, reply

log = logging.getLogger(__name__)


async def voice_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = get_services()
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return

    media = message.voice or message.audio
    if media is None:
        return

    services.db.touch_user(user.id, user.username, user.first_name, user.language_code)

    if not services.rate_limiter.is_allowed(user.id):
        wait = services.rate_limiter.retry_after(user.id)
        await message.reply_text(f"⏳ Slow down a moment — try again in about {wait}s.")
        return

    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")

    try:
        tg_file = await context.bot.get_file(media.file_id)
        audio = bytes(await tg_file.download_as_bytearray())
    except Exception:  # noqa: BLE001
        log.exception("Could not download voice file")
        await message.reply_text("⚠️ I couldn't download that voice note. Please resend it.")
        return

    filename = "voice.ogg" if message.voice else (media.file_name or "audio.mp3")

    try:
        transcript = await services.ai.transcribe(audio, filename)
    except AIError as exc:
        await message.reply_text(f"⚠️ {exc}")
        return
    except Exception:  # noqa: BLE001
        log.exception("Transcription failed")
        await message.reply_text("⚠️ I couldn't transcribe that audio. Please try again.")
        return

    settings = services.settings
    system_prompt = services.db.get_setting("system_prompt") or settings.system_prompt
    history = await load_context(services.db, user.id, settings)
    prompt = message_context(message) + transcript

    from .files import make_delivery_callbacks

    send_msg, send_doc = make_delivery_callbacks(update, context, services)
    try:
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
        answer = await services.ai.chat(
            system_prompt,
            history,
            prompt,
            send_message=send_msg,
            send_document=send_doc,
            user_id=user.id,
        )
    except AIError as exc:
        await message.reply_text(f"⚠️ {exc}")
        return

    services.db.add_message(user.id, "user", f"[voice] {transcript}")
    services.db.add_message(user.id, "assistant", answer)
    services.db.bump_counter(user.id, "message_count")
    await maybe_compress(services.db, services.ai, user.id, settings)

    from .speech import auto_voice_enabled, send_spoken

    escaped = md_escape(transcript if len(transcript) <= 900 else transcript[:900].rsplit(" ", 1)[0] + "…")
    await reply(update, context, f"🎤 _{escaped}_\n\n{answer}")

    # A voice conversation deserves a spoken answer.
    if auto_voice_enabled(user.id):
        await send_spoken(update, context, answer)
