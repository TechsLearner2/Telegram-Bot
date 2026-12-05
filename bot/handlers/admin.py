"""Admin-only commands: /stats, /diag, /broadcast."""
from __future__ import annotations

import logging
import platform
import sys

from telegram import Update
from telegram.ext import ContextTypes

from .. import __version__
from ..deps import get_services
from ..util import reply
from .auth import is_owner

log = logging.getLogger(__name__)


def _is_admin(update: Update) -> bool:
    user = update.effective_user
    return bool(user) and is_owner(get_services(), user.id)


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    services = get_services()
    s = services.db.stats()
    top = services.db.top_users()
    lines = [
        "*📊 Bot statistics*",
        f"👥 Users: *{s['users']}*",
        f"🟢 Active (24h): *{s['active_day']}*",
        f"💬 Messages handled: *{s['messages']}*",
        f"🖼 Images generated: *{s['images']}*",
        f"⚡ Actions today: *{s['chats_today']}*",
    ]
    if top:
        lines.append("\n*Top chatters*")
        for i, row in enumerate(top, 1):
            name = row["first_name"] or (f"@{row['username']}" if row["username"] else "anon")
            lines.append(f"{i}. {name} — {row['message_count']} msgs")
    await reply(update, context, "\n".join(lines))


async def diag(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    services = get_services()
    settings = services.settings
    history_desc = f"{settings.max_history_messages} msgs" if settings.max_history_messages > 0 else "unlimited"
    rate_desc = (
        f"{settings.rate_limit_messages} / {settings.rate_limit_window}s"
        if settings.rate_limit_messages > 0
        else "disabled"
    )
    image_desc = str(settings.daily_image_limit) if settings.daily_image_limit > 0 else "unlimited"
    await reply(
        update,
        context,
        "*🩺 Diagnostics*\n"
        f"Version: `{__version__}`\n"
        f"Python: `{platform.python_version()}`\n"
        f"Chat model: `{settings.chat_model}`\n"
        f"Video model: `{settings.video_model}`\n"
        f"Image model: `{settings.image_model}`\n"
        f"18+ SFW filter: `{'enabled' if settings.safe_image_filter else 'disabled'}`\n"
        f"STT model: `{settings.transcribe_model}`\n"
        f"Chat endpoint: `{settings.openai_base_url or 'https://openrouter.ai/api/v1'}`\n"
        f"History: `{history_desc}`\n"
        f"Rate limit: `{rate_desc}`\n"
        f"Daily image cap: `{image_desc}`\n"
        f"Admins: `{len(settings.admin_ids)}`",
    )


async def broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Usage: reply to a message with /broadcast — sends it to every known user."""
    if not _is_admin(update):
        return
    message = update.effective_message
    replied = message.reply_to_message if message else None
    if not replied:
        await message.reply_text("Reply to the message you want to broadcast with /broadcast.")
        return

    services = get_services()
    text = replied.text or replied.caption or ""
    if not text:
        await message.reply_text("Only text broadcasts are supported.")
        return

    import sqlite3

    with services.db._conn() as conn:  # noqa: SLF001 - internal but intentional
        user_ids = [r[0] for r in conn.execute("SELECT user_id FROM users").fetchall()]

    sent = failed = 0
    progress = await message.reply_text(f"📣 Broadcasting to {len(user_ids)} users…")
    for uid in user_ids:
        try:
            await context.bot.send_message(uid, text)
            sent += 1
        except Exception:  # noqa: BLE001
            failed += 1
    await progress.edit_text(f"📣 Broadcast finished — ✅ {sent} sent, ❌ {failed} failed.")
