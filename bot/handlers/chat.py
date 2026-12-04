"""Plain-text messages: rate limit → history → AI reply → persist."""
from __future__ import annotations

import asyncio
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ..ai import AIError
from ..deps import get_services
from ..memory import load_context, maybe_compress
from ..util import message_context, photo_data_url, reply
from .speech import auto_voice_enabled, send_spoken

log = logging.getLogger(__name__)

WELCOME_NUDGE = (
    "👋 I'm your AI assistant. Just send me a message — or try /help to see what I can do."
)


def speak_keyboard(message_row_id: int) -> InlineKeyboardMarkup:
    """'🔊 Speak' button beneath an AI reply."""
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔊 Speak", callback_data=f"speak:{message_row_id}")]]
    )


async def text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = get_services()
    settings = services.settings
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None or not message.text:
        return

    text = message.text.strip()
    if not text:
        return

    services.db.touch_user(user.id, user.username, user.first_name, user.language_code)

    # Only enforced when RATE_LIMIT_MESSAGES > 0 (disabled by default).
    if not services.rate_limiter.is_allowed(user.id):
        wait = services.rate_limiter.retry_after(user.id)
        await message.reply_text(
            f"⏳ You're chatting faster than I can think! "
            f"Give me about {wait}s and try again."
        )
        return

    # Only enforced when MAX_INPUT_CHARS > 0 (no cap by default).
    if settings.max_input_chars > 0 and len(text) > settings.max_input_chars:
        await message.reply_text(
            f"📏 That message is too long ({len(text):,} chars). "
            f"The limit is {settings.max_input_chars:,} characters — please trim it a little."
        )
        return

    prompt = message_context(message) + text

    # If the user replied to a photo, show it to the vision model.
    image_data_url = None
    replied = message.reply_to_message
    if replied is not None and replied.photo:
        try:
            image_data_url = await photo_data_url(replied, context.bot)
        except Exception:  # noqa: BLE001 - vision is an enhancement, never fatal
            log.exception("Could not fetch replied photo")
        if image_data_url is None:
            await message.reply_text(
                "📸 That photo is a little too large for me to examine — "
                "try sending a smaller version."
            )
            return

    # Empty by default → no system message at all (unrestricted model).
    system_prompt = services.db.get_setting("system_prompt") or settings.system_prompt
    history = await load_context(services.db, user.id, settings)

    try:
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
    except Exception:  # noqa: BLE001
        pass

    async def _send_to_user(text: str) -> None:
        """Used by the reminder tool to deliver messages later."""
        await context.bot.send_message(
            chat_id=update.effective_chat.id, text=text, parse_mode="Markdown"
        )

    async def _send_document_to_user(path: str, filename: str) -> None:
        """Used by the create_document tool to deliver .docx/.xlsx files."""
        import os

        with open(path, "rb") as handle:
            await context.bot.send_document(
                chat_id=update.effective_chat.id,
                document=handle,
                filename=filename,
                caption="📄 As requested, sir.",
            )
        try:
            os.remove(path)
        except OSError:
            pass

    try:
        answer = await services.ai.chat(
            system_prompt,
            history,
            prompt,
            image_data_url=image_data_url,
            send_message=_send_to_user,
            send_document=_send_document_to_user,
            user_id=user.id,
        )
    except AIError as exc:
        await message.reply_text(f"⚠️ {exc}")
        return
    except Exception:  # noqa: BLE001
        log.exception("Unexpected AI failure")
        await message.reply_text("⚠️ Something unexpected went wrong. Please try again.")
        return

    services.db.add_message(user.id, "user", text)
    reply_id = services.db.add_message(user.id, "assistant", answer)
    services.db.bump_counter(user.id, "message_count")
    services.db.add_daily_usage(user.id, "chat", 1)
    await maybe_compress(services.db, services.ai, user.id, settings)

    message_obj = update.effective_message
    if message_obj is not None and settings.tts_enabled and reply_id:
        # Send with a speak button (Markdown, plain-text fallback).
        for chunk in [answer] if len(answer) <= 4000 else [answer[:4000]]:
            try:
                await message_obj.reply_text(
                    chunk,
                    parse_mode="Markdown",
                    disable_web_page_preview=True,
                    reply_markup=speak_keyboard(reply_id),
                )
            except Exception:  # noqa: BLE001
                await message_obj.reply_text(
                    chunk,
                    disable_web_page_preview=True,
                    reply_markup=speak_keyboard(reply_id),
                )
    else:
        await reply(update, context, answer)

    if auto_voice_enabled(user.id):
        await send_spoken(update, context, answer)


async def unknown(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Catch-all for non-text, non-media content (stickers, documents…)."""
    message = update.effective_message
    if message is None:
        return
    await message.reply_text(
        "I can work with text, voice notes and photos 🙂 "
        "Send me one of those — or /help for ideas."
    )
