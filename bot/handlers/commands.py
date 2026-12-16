"""/start, /help, /clear, /newchat, /status and the inline buttons."""
from __future__ import annotations

import logging
import platform
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from .. import __version__
from ..deps import get_services
from ..util import reply, user_label

log = logging.getLogger(__name__)


def _title() -> str:
    return get_services().settings.user_title


def _boot_lines() -> list[str]:
    lines = [
        "⚡ *Powering up…*",
        "🔷 Arc reactor: *stable*",
        "🛰 Systems online.",
        "🤖 All services operational.",
    ]
    return lines


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = get_services()
    user = update.effective_user
    if user:
        services.db.touch_user(user.id, user.username, user.first_name, user.language_code)

    title = _title()
    await reply(
        update,
        context,
        "⚡ *Initializing…*\n"
        "🔷 Arc reactor: stable\n"
        "🛰 Systems online.\n\n"
        f"Good day, {title}. *{services.settings.bot_name}* at your service — "
        "at least, a considerably more compact edition of it.\n\n"
        "I can assist with the following:\n\n"
        "💬 *Conversation & Web* — ask anything; live web search & Python execution built in.\n"
        "📊 *Data & ML* — Python sandbox with NumPy, SciPy, pandas, scikit-learn, joblib & matplotlib.\n"
        "🎬 *Video Studio* — `/video <prompt>` to render MP4 clips, reply `/video` to animate any photo, or send me a video to analyze.\n"
        "🖼 *Vision & Art* — send a photo of questions/notes/code to solve, or `/image <prompt>` to paint.\n"
        "📄 *Any File* — drop PDFs, Word, Excel, PowerPoint, ZIPs, CSV, HTML, or code files.\n"
        "🎤 *Voice* — send a voice note or tap *🔊 Speak* for spoken replies.\n"
        "📤 *Create & Send* — ask me to generate `.mp4`, `.pdf`, `.docx`, `.xlsx`, charts, or code files!\n\n"
        "How may I be of service?",
    )
    message = update.effective_message
    if message:
        await message.reply_text(
            "Quick access, if I may 👇",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("🧠 New session", callback_data="newchat"),
                        InlineKeyboardButton("❓ Help", callback_data="help"),
                    ],
                ]
            ),
        )


HELP_TEXT = (
    "*System capabilities*\n"
    "• *Video generation* — `/video <prompt>` (or ask in chat) to generate a 720p MP4 clip; reply `/video` to a photo to animate it!\n"
    "• *Watch videos* — send any video clip or video note and ask questions about it\n"
    "• *Read any file* — drop `.pdf`, `.docx`, `.xlsx`, `.pptx`, `.zip`, `.csv`, `.html`, `.ipynb`, `.db`, or any code/text file\n"
    "• *Snap & solve* — send a *photo* (with or without a caption) and I'll read & solve it\n"
    "• *Create & send files* — ask for a `.pdf`, `.docx`, `.xlsx`, Python plot/chart, or code file\n"
    "• *Live web & Python* — built-in web search, webpage/PDF link reader, and Python sandbox\n"
    "• *Ethical hacking lab* — `/lab` opens my private, MFA-gated lab (sandboxed Python, live research & browser eyes)\n"
    "• *Machine learning* — NumPy, SciPy, pandas, scikit-learn, joblib & matplotlib in the isolated Python sandbox\n"
    "• *Voice notes* — send audio/voice notes for transcription & reply; neural text-to-speech is available on demand\n\n"
    "*Commands*\n"
    "/start — boot sequence\n"
    "/help — this briefing\n"
    "/video _prompt_ — generate an MP4 video (or reply to a photo)\n"
    "/image _prompt_ — generate AI imagery\n"
    "/files — list uploaded & workspace files\n"
    "/newchat — fresh session, memory purged\n"
    "/voice — toggle spoken replies\n"
    "/status — system diagnostics\n"
    "/memory — what I remember about you\n"
    "/lockstatus — security & passcode status\n"
    "/lab — private ethical hacking lab (owner only; /lab status for details)\n"
    "/id — your Telegram user ID"
)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await reply(update, context, HELP_TEXT)


async def clear_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = get_services()
    user = update.effective_user
    if user is None:
        return
    services.db.clear_history(user.id)
    context.user_data.pop("pending_image_prompt", None)
    await reply(
        update,
        context,
        f"🧹 Memory banks purged, {_title()}. A fresh session awaits — how shall we proceed?",
    )


async def show_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if user is None:
        return
    await reply(
        update,
        context,
        f"Your Telegram identification is `{user.id}`.\n"
        "_(Add it to ADMIN_IDS in .env to grant administrative clearance.)_",
    )


async def memory_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show what the bot remembers."""
    from ..memory import memory_status, summary_key

    services = get_services()
    user = update.effective_user
    if user is None:
        return
    count, summary_len = memory_status(services.db, user.id)
    summary = services.db.get_setting(summary_key(user.id)) or ""
    preview = (summary[:700] + "…") if len(summary) > 700 else (summary or "_(none yet)_")
    await reply(
        update,
        context,
        f"🧠 *Memory banks*\n"
        f"Stored messages: *{count}*\n"
        f"Long-term summary: *{summary_len} chars*\n\n"
        f"*Summary excerpt*\n{preview}\n\n"
        f"_/forget wipes the summary · /clear wipes everything._",
    )


async def forget_summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Wipe only the long-term summary."""
    from ..memory import summary_key

    services = get_services()
    user = update.effective_user
    if user is None:
        return
    services.db.set_setting(summary_key(user.id), None)
    await reply(update, context, "🧠 Long-term summary purged. Recent messages remain.")


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """JARVIS-style status report."""
    services = get_services()
    settings = services.settings
    uptime = int(time.monotonic() - services.started_at_monotonic)
    hours, rem = divmod(uptime, 3600)
    minutes, seconds = divmod(rem, 60)
    up = f"{hours}h {minutes:02d}m" if hours else f"{minutes}m {seconds:02d}s"
    from .speech import auto_voice_enabled

    user = update.effective_user
    voice = "engaged" if user and auto_voice_enabled(user.id) else "on request"

    await reply(
        update,
        context,
        "⚡ *Status report*\n"
        f"🔷 Arc reactor: *stable* — uptime {up}\n"
        f"🧠 Core intelligence: `{settings.chat_model}`\n"
        f"🎬 Video engine: `{settings.video_model}` + FLUX/H.264\n"
        f"🖼 Imagery module: `{settings.image_model}`\n"
        f"🎤 Auditory processor: `Whisper / {settings.transcribe_model}`\n"
        f"🔊 Speech synthesis: `{settings.tts_model} · {settings.tts_voice}` ({'enabled' if settings.tts_enabled else 'disabled'}, {voice})\n"
        "📊 Data science: `NumPy · SciPy · pandas · scikit-learn · joblib · matplotlib`\n"
        f"🛰 Uplink: `{settings.openai_base_url or 'https://openrouter.ai/api/v1'}`\n"
        f"🐍 Runtime: Python {platform.python_version()} · v{__version__}\n\n"
        f"All systems nominal, {settings.user_title}.",
    )


async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle inline buttons on the welcome screen."""
    query = update.callback_query
    if query is None:
        return
    await query.answer()
    services = get_services()

    if query.data == "newchat":
        user = update.effective_user
        if user:
            services.db.clear_history(user.id)
        await query.edit_message_text(
            "🧠 Fresh session initialized. Memory banks clear — what shall we tackle?"
        )
    elif query.data == "help":
        await query.edit_message_text(HELP_TEXT, parse_mode="Markdown")
