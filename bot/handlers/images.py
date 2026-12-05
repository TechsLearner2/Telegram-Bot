"""Photo Vision (read/solve photos) + /image generation."""
from __future__ import annotations

import logging
import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ..ai import AIError
from ..deps import get_services
from ..memory import load_context, maybe_compress
from ..util import md_escape, message_context, photo_data_url, reply
from .files import make_delivery_callbacks

log = logging.getLogger(__name__)

_PAINT_PREFIX = re.compile(r"^(/image\b|draw\b|paint\b|generate\s+an?\s+image\b)", re.IGNORECASE)
_VIDEO_PREFIX = re.compile(r"^(/video\b|animate\b|make\s+a?\s*video\b)", re.IGNORECASE)


def _image_keyboard(prompt: str) -> InlineKeyboardMarkup:
    short = prompt.encode("utf-8")[:52].decode("utf-8", errors="ignore")
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Another", callback_data=f"again:{short}"),
                InlineKeyboardButton("🧠 New chat", callback_data="newchat"),
            ]
        ]
    )


async def _quota_check(update: Update) -> bool:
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
            "_Tip: sending a regular photo examines/reads it with Vision!_",
        )
        return
    await _generate(update, context, prompt)


async def photo_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Examine incoming photos with Vision (or paint if explicitly asked to draw)."""
    services = get_services()
    settings = services.settings
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None or not message.photo:
        return

    services.db.touch_user(user.id, user.username, user.first_name, user.language_code)
    caption = (message.caption or "").strip()

    # Photo + "/video ..." or "animate ..." -> photo-to-video!
    if caption and _VIDEO_PREFIX.search(caption):
        from .videos import _render_and_send

        tg_file = await context.bot.get_file(message.photo[-1].file_id)
        init_bytes = bytes(await tg_file.download_as_bytearray())
        clean_vprompt = re.sub(r"^/video\s*", "", caption, flags=re.IGNORECASE).strip()
        await _render_and_send(
            update,
            context,
            clean_vprompt or "cinematic camera motion, atmospheric lighting",
            init_image_bytes=init_bytes,
        )
        return

    # Only generate art when explicitly requested ("draw ...", "paint ...", "/image ...")
    if caption and _PAINT_PREFIX.search(caption):
        clean_prompt = re.sub(r"^/image\s*", "", caption, flags=re.IGNORECASE).strip()
        await _generate(update, context, clean_prompt or caption)
        return

    try:
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
    except Exception:  # noqa: BLE001
        pass

    try:
        data_url = await photo_data_url(message, context.bot)
    except Exception:  # noqa: BLE001
        log.exception("Could not download photo")
        await message.reply_text("⚠️ Couldn't download that photo. Please resend it.")
        return

    if data_url is None:
        await message.reply_text("📸 That photo is too large (>4.5 MB) — send a slightly smaller shot.")
        return

    prompt_text = caption or (
        "Examine this photo carefully. If it shows an exam/homework problem, "
        "handwritten notes, code, or text, transcribe the key parts and solve/explain clearly."
    )
    full_prompt = message_context(message) + prompt_text
    system_prompt = services.db.get_setting("system_prompt") or settings.system_prompt
    history = await load_context(services.db, user.id, settings)
    send_msg, send_doc = make_delivery_callbacks(update, context, services)

    try:
        answer = await services.ai.chat(
            system_prompt,
            history,
            full_prompt,
            image_data_url=data_url,
            send_message=send_msg,
            send_document=send_doc,
            user_id=user.id,
        )
    except AIError as exc:
        await message.reply_text(f"⚠️ {exc}")
        return
    except Exception:  # noqa: BLE001
        log.exception("Vision chat failed")
        await message.reply_text("⚠️ Couldn't analyze that photo — make sure a vision-capable model is active.")
        return

    services.db.add_message(user.id, "user", f"[Photo] {caption or '(sent a photo)'}")
    services.db.add_message(user.id, "assistant", answer)
    services.db.bump_counter(user.id, "message_count")
    services.db.add_daily_usage(user.id, "chat", 1)
    await maybe_compress(services.db, services.ai, user.id, settings)

    await reply(update, context, answer)


async def again_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or not query.data:
        return
    prompt = query.data.removeprefix("again:").strip()
    await query.answer("Painting another…")
    if not prompt:
        return
    if update.effective_message is not None and update.effective_user is not None:
        await _generate(update, context, prompt)
