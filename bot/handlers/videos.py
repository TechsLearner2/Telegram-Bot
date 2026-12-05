"""Video generation (/video, photo-to-video, 'Another' button) & incoming video understanding."""
from __future__ import annotations

import asyncio
import hashlib
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ..ai import AIError
from ..deps import get_services
from ..memory import load_context, maybe_compress
from ..util import md_escape, message_context, reply
from ..video import extract_video_storyboard_and_audio
from .files import TELEGRAM_BOT_DOWNLOAD_LIMIT, make_delivery_callbacks

log = logging.getLogger(__name__)
_USER_VIDEO_LOCKS: dict[int, asyncio.Lock] = {}


def _get_video_lock(user_id: int) -> asyncio.Lock:
    lock = _USER_VIDEO_LOCKS.get(user_id)
    if lock is None:
        if len(_USER_VIDEO_LOCKS) >= 4096:
            stale = [uid for uid, lk in _USER_VIDEO_LOCKS.items() if not lk.locked()]
            for uid in stale[:2048]:
                _USER_VIDEO_LOCKS.pop(uid, None)
        lock = asyncio.Lock()
        _USER_VIDEO_LOCKS[user_id] = lock
    return lock


def _video_keyboard(prompt: str, user_data: dict | None = None) -> InlineKeyboardMarkup:
    if len(prompt.encode("utf-8")) <= 52:
        token = prompt
    else:
        digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:12]
        token = f"#k:{digest}"
        if isinstance(user_data, dict):
            store = user_data.setdefault("video_prompt_cache", {})
            if len(store) >= 64:
                store.clear()
            store[digest] = prompt
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Another take", callback_data=f"vagain:{token}"),
                InlineKeyboardButton("🧠 New chat", callback_data="newchat"),
            ]
        ]
    )


async def _render_and_send(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    prompt: str,
    init_image_bytes: bytes | None = None,
) -> None:
    services = get_services()
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return

    prompt = prompt.strip()
    if not prompt:
        await reply(
            update,
            context,
            "🎬 *Video generator*\n\n"
            "Use me like this:\n"
            "`/video cyberpunk Kuala Lumpur Twin Towers in neon rain at night`\n\n"
            "_Tip: reply to any photo with `/video <motion description>` to animate that photo!_",
        )
        return

    user_lock = _get_video_lock(user.id)
    if user_lock.locked():
        await message.reply_text("⏳ Finishing your current video render first — hang tight!")
        return

    async with user_lock:
        limit = services.settings.daily_image_limit
        if limit > 0 and services.db.daily_count(user.id, "video") >= limit:
            await message.reply_text(
                f"🎬 You've reached today's video limit ({limit}). "
                "The limit resets at midnight — see you tomorrow!"
            )
            return

        try:
            await context.bot.send_chat_action(
                chat_id=update.effective_chat.id, action="record_video"
            )
        except Exception:  # noqa: BLE001
            pass

        status = await message.reply_text("🎬 Rendering your video… (~15–25s)")

        try:
            mp4_bytes = await services.ai.generate_video(prompt, init_image_bytes=init_image_bytes)
        except AIError as exc:
            await status.edit_text(f"⚠️ {exc}")
            return
        except Exception:  # noqa: BLE001
            log.exception("Video generation failed")
            await status.edit_text("⚠️ Video generation failed. Please try again.")
            return

        services.db.add_daily_usage(user.id, "video", 1)

    try:
        await status.delete()
    except Exception:  # noqa: BLE001
        pass

    ud = getattr(context, "user_data", None)
    kb = _video_keyboard(prompt, ud)
    if isinstance(ud, dict):
        ud["pending_video_prompt"] = prompt

    try:
        caption = f"🎬 *{md_escape(prompt[:220])}*"
        await message.reply_video(
            video=mp4_bytes,
            filename="adhithiya_video.mp4",
            caption=caption,
            parse_mode="Markdown",
            supports_streaming=True,
            width=1280,
            height=720,
            reply_markup=kb,
        )
    except Exception:  # noqa: BLE001
        await message.reply_video(
            video=mp4_bytes,
            filename="adhithiya_video.mp4",
            caption=f"🎬 {prompt[:220]}",
            supports_streaming=True,
            width=1280,
            height=720,
            reply_markup=kb,
        )


async def video_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/video <prompt>` (supports replying to a photo for photo-to-video!)."""
    message = update.effective_message
    if message is None:
        return

    prompt = " ".join(context.args).strip()
    init_bytes: bytes | None = None

    replied = message.reply_to_message
    if replied and replied.photo:
        try:
            tg_file = await context.bot.get_file(replied.photo[-1].file_id)
            init_bytes = bytes(await tg_file.download_as_bytearray())
            if not prompt:
                prompt = (replied.caption or "").strip() or "cinematic camera push in, atmospheric motion"
        except Exception:  # noqa: BLE001
            log.warning("Could not fetch replied photo for video")

    await _render_and_send(update, context, prompt, init_image_bytes=init_bytes)


async def video_again_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or not query.data:
        return
    raw_token = query.data.removeprefix("vagain:").strip()
    ud = getattr(context, "user_data", None)
    if raw_token.startswith("#k:") and isinstance(ud, dict):
        prompt = (ud.get("video_prompt_cache") or {}).get(raw_token[3:], "") or ud.get(
            "pending_video_prompt", ""
        )
    else:
        prompt = raw_token
    if not prompt:
        await query.answer("Prompt expired — send /video <description> again.")
        return
    await query.answer("🎬 Rendering another take…")
    if update.effective_message is not None and update.effective_user is not None:
        await _render_and_send(update, context, prompt)


async def incoming_video_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Watch & understand videos (`filters.VIDEO | filters.VIDEO_NOTE`) sent by the user."""
    services = get_services()
    settings = services.settings
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return

    media = message.video or message.video_note
    if media is None:
        return

    services.db.touch_user(user.id, user.username, user.first_name, user.language_code)

    if media.file_size and media.file_size > TELEGRAM_BOT_DOWNLOAD_LIMIT:
        await message.reply_text("⚠️ That video is over Telegram's 20 MB bot download limit — send a shorter clip!")
        return

    try:
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
    except Exception:  # noqa: BLE001
        pass

    try:
        tg_file = await context.bot.get_file(media.file_id)
        raw_video = bytes(await tg_file.download_as_bytearray())
    except Exception as exc:  # noqa: BLE001
        await message.reply_text(f"⚠️ Couldn't download that video: {exc}")
        return

    storyboard_url, audio_bytes = await asyncio.to_thread(
        extract_video_storyboard_and_audio, raw_video
    )

    transcript = ""
    if audio_bytes:
        try:
            transcript = await services.ai.transcribe(audio_bytes, "video_audio.ogg")
        except Exception:  # noqa: BLE001
            transcript = ""

    caption = (message.caption or "").strip() or "Describe what happens in this video and answer any question in it."
    prompt_parts = [message_context(message)]
    if transcript:
        prompt_parts.append(f"[Spoken audio in video]: {transcript}\n")
    prompt_parts.append(
        "[Attached image is a vertical storyboard of sequential frames from the user's video.]\n"
        f"User request: {caption}"
    )

    system_prompt = services.db.get_setting("system_prompt") or settings.system_prompt
    history = await load_context(services.db, user.id, settings)
    send_msg, send_doc = make_delivery_callbacks(update, context, services)

    try:
        answer = await services.ai.chat(
            system_prompt,
            history,
            "\n".join(prompt_parts),
            image_data_url=storyboard_url,
            send_message=send_msg,
            send_document=send_doc,
            user_id=user.id,
        )
    except AIError as exc:
        await message.reply_text(f"⚠️ {exc}")
        return

    services.db.add_message(user.id, "user", f"[Sent video] {caption}")
    services.db.add_message(user.id, "assistant", answer)
    services.db.bump_counter(user.id, "message_count")
    await maybe_compress(services.db, services.ai, user.id, settings)
    await reply(update, context, answer)
