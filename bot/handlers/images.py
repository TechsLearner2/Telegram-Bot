"""Image generation (DALL·E / gpt-image) with quota + 'another' buttons.

* /image <prompt>            → generate one image
* photo with caption         → generate an image from that caption
* '🔄 Another' button        → regenerate the same prompt the user used
"""
from __future__ import annotations

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ..ai import AIError
from ..deps import get_services
from ..util import md_escape, reply

log = logging.getLogger(__name__)


def _image_keyboard(prompt: str) -> InlineKeyboardMarkup:
    data = f"again:{prompt[:120]}"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Another", callback_data=data),
                InlineKeyboardButton("🧠 New chat", callback_data="newchat"),
            ]
        ]
    )


async def _quota_check(update: Update) -> bool:
    """Return True if the user may generate; otherwise send a notice and False.

    Disabled entirely when DAILY_IMAGE_LIMIT is 0 (the default).
    """
    services = get_services()
    user = update.effective_user
    message = update.effective_message
    assert user is not None and message is not None
    limit = services.settings.daily_image_limit
    if limit <= 0:
        return True
    used = services.db.daily_count(user.id, "image")
    if used >= limit:
        await message.reply_text(
            f"🎨 You've reached today's image limit ({limit}). "
            "The limit resets at midnight — see you tomorrow!"
        )
        return False
    return True


async def _generate(update: Update, context: ContextTypes.DEFAULT_TYPE, prompt: str) -> None:
    services = get_services()
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return

    prompt = prompt.strip()
    if not prompt:
        await message.reply_text(
            "🎨 Send me an image description, e.g.\n"
            "/image a cozy cabin in the snowy woods, watercolor style"
        )
        return
    if not await _quota_check(update):
        return

    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="upload_photo")
    status = await message.reply_text("🎨 Painting your image…")

    try:
        images = await services.ai.generate_image(prompt, count=1)
    except AIError as exc:
        await status.edit_text(f"⚠️ {exc}")
        return
    except Exception:  # noqa: BLE001
        log.exception("Image generation failed")
        await status.edit_text("⚠️ Image generation failed. Please try again.")
        return

    services.db.bump_counter(user.id, "image_count")
    services.db.add_daily_usage(user.id, "image", 1)

    try:
        await status.edit_text(f"🎨 *{md_escape(prompt[:300])}*", parse_mode="Markdown")
    except Exception:  # noqa: BLE001
        await status.edit_text(f"🎨 {prompt[:300]}")

    for data in images:
        await message.reply_photo(photo=data, reply_markup=_image_keyboard(prompt))

    context.user_data["pending_image_prompt"] = prompt


async def image_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    prompt = " ".join(context.args).strip()
    if not prompt:
        await reply(
            update,
            context,
            "🎨 *Image generator*\n\n"
            "Use me like this:\n"
            "`/image a neon cyberpunk street market at night`\n\n"
            "Or send me a *photo with a caption* — I'll paint the caption. 😉",
        )
        return
    await _generate(update, context, prompt)


async def photo_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A photo arrives: with a caption = generate image from it.
    Without caption = let the user know how to ask about it."""
    message = update.effective_message
    if message is None or not message.photo:
        return
    caption = (message.caption or "").strip()
    if caption:
        await _generate(update, context, caption)
    else:
        await message.reply_text(
            "📸 Nice photo! Reply to it with a question to ask me about it — "
            'or send a caption like "draw a futuristic version of this" to create an image.'
        )


async def again_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """'🔄 Another' button under a generated image."""
    query = update.callback_query
    if query is None or not query.data:
        return
    prompt = query.data.removeprefix("again:").strip()
    await query.answer("Painting another…")
    if not prompt:
        return
    # Reuse the same pipeline; route through the original message so replies land in chat.
    if update.effective_message is not None and update.effective_user is not None:
        await _generate(update, context, prompt)
