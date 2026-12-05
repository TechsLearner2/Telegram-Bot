"""Spoken replies: the '🔊 Speak' button and per-user auto-voice mode."""
from __future__ import annotations

import logging

from telegram import InputFile, Update
from telegram.ext import ContextTypes

from ..ai import AIError
from ..deps import get_services
from ..util import speech_text

log = logging.getLogger(__name__)

AUTO_VOICE_KEY = "auto_voice"  # per-user setting in the settings table


def auto_voice_key(user_id: int) -> str:
    return f"user:{user_id}:auto_voice"


def auto_voice_enabled(user_id: int) -> bool:
    services = get_services()
    return services.db.get_setting(auto_voice_key(user_id)) == "1"


async def send_spoken(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    reply_to: bool = True,
) -> bool:
    """Synthesize `text` and send it as a voice note. Returns success."""
    services = get_services()
    if not services.settings.tts_enabled:
        return False
    message = update.effective_message
    if message is None:
        return False
    try:
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="record_voice")
    except Exception:  # noqa: BLE001
        pass
    try:
        audio = await services.ai.synthesize(speech_text(text))
    except AIError as exc:
        log.warning("TTS failed: %s", exc)
        return False
    except Exception:  # noqa: BLE001
        log.exception("TTS failed unexpectedly")
        return False
    from ..ai import ensure_telegram_voice_ogg

    voice_bytes, filename = await ensure_telegram_voice_ogg(audio)
    upload = InputFile(voice_bytes, filename=filename)
    reply_id = message.message_id if reply_to else None
    if filename.endswith(".ogg"):
        await message.reply_voice(voice=upload, reply_to_message_id=reply_id)
    else:
        # Graceful fallback for provider output that FFmpeg could not convert.
        await message.reply_audio(audio=upload, reply_to_message_id=reply_id)
    return True


async def speak_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """'🔊 Speak' inline button: re-speak a stored reply belonging to the caller."""
    query = update.callback_query
    user = update.effective_user
    if query is None or not query.data or user is None:
        return
    try:
        _, raw_id = query.data.split(":", 1)
        msg_id = int(raw_id)
    except ValueError:
        await query.answer("Nothing to speak.")
        return

    services = get_services()
    original = services.db.get_bot_message(msg_id, user_id=user.id)
    if not original:
        await query.answer("That reply is no longer in memory.", show_alert=False)
        return
    await query.answer("Speaking…")
    await send_spoken(update, context, original)


async def voice_mode_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Toggle auto-voice: JARVIS speaks every reply."""
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return
    services = get_services()
    key = auto_voice_key(user.id)
    current = services.db.get_setting(key) == "1"
    services.db.set_setting(key, "0" if current else "1")
    if current:
        await message.reply_text("🔇 Auto-voice disabled. I shall remain silent unless bidden.")
    else:
        await message.reply_text(
            "🔊 Auto-voice enabled. From now on I shall speak every reply aloud. "
            "Send /voice again to silence me."
        )
