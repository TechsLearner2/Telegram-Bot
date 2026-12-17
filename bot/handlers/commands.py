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
        "⚠️ My AI brain has been removed: chat, vision, images, video, voice and "
        "the lab now reply with a notice instead of thinking.\n\n"
        "Still at your service:\n\n"
        "📄 *Files* — drop PDFs, Word, Excel, PowerPoint, ZIP, CSV, HTML, or code files.\n"
        "🐍 *Python sandbox* — NumPy, SciPy, pandas, scikit-learn, joblib & matplotlib.\n"
        "🔐 *Security* — passcode lock, bans, breaches, stats & broadcast (owner/admin).\n\n"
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
    "• *Files* — drop `.pdf`, `.docx`, `.xlsx`, `.pptx`, `.zip`, `.csv`, `.html`, `.ipynb`, `.db`, "
    "or any code/text file; `/files` lists your workspace\n"
    "• *Python sandbox* — NumPy, SciPy, pandas, scikit-learn, joblib & matplotlib\n"
    "• *Security* — passcode lock, allow/revoke, ban/unban, breaches, stats (owner/admin)\n"
    "• *Diagnostics* — `/status`, `/diag`, `/broadcast` (owner/admin)\n\n"
    "⚠️ *AI removed* — free chat, vision, image/video generation, voice replies and the "
    "`/lab` ethical-hacking lab depended on the AI brain and now answer with this notice.\n\n"
    "*Commands*\n"
    "/start — boot sequence\n"
    "/help — this briefing\n"
    "/files — list uploaded & workspace files\n"
    "/clear — fresh session, memory purged (/newchat, /reset)\n"
    "/voice — toggle spoken replies\n"
    "/status — system diagnostics\n"
    "/memory — what I remember about you\n"
    "/forget — wipe the long-term summary\n"
    "/lockstatus — security & passcode status\n"
    "/id — your Telegram user ID\n"
    "/lab — removed with the AI (/lab status still reports sandbox policy)"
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

    await reply(
        update,
        context,
        "⚡ *Status report*\n"
        f"🔷 Arc reactor: *stable* — uptime {up}\n"
        "🧠 AI brain: *removed* — commands only\n"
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
