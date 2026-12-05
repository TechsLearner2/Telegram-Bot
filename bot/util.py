"""Shared helpers: message chunking, Markdown sanitising, message context."""
from __future__ import annotations

import base64
import logging
import re

from telegram import Message, Update
from telegram.ext import ContextTypes

log = logging.getLogger(__name__)

TELEGRAM_LIMIT = 4000  # stay safely under Telegram's 4096 hard cap
QUOTE_PREVIEW = 280

MD_V2_SPECIALS = re.compile(r"([_*\[\]()~`>#+\-=|{}.!\\])")


def md_escape(text: str) -> str:
    """Escape plain text so it is safe inside MarkdownV2."""
    return MD_V2_SPECIALS.sub(r"\\\1", text)


_MD_STRIP = re.compile(r"[*_`~\[\]()>#|]")


def speech_text(markdown: str, limit: int = 3800) -> str:
    """Turn a Markdown reply into clean text suitable for TTS."""
    text = re.sub(r"<think>.*?</think>", " ", markdown, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"```[\s\S]*?```", " code snippet. ", text)
    text = re.sub(r"\[([^\]]+)\]\(https?://[^\s)]+\)", r"\1", text)
    text = _MD_STRIP.sub(" ", text)
    text = re.sub(r"https?://\S+", "the link", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        cut = text.rfind(". ", 0, limit)
        text = text[: cut + 1] if cut > limit // 2 else text[:limit]
    return text


def chunk_text(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    """Split long text into chunks <= limit, preferring paragraph boundaries."""
    text = text.strip()
    if len(text) <= limit:
        return [text] if text else []

    chunks: list[str] = []
    while text:
        if len(text) <= limit:
            chunks.append(text)
            break
        cut = text.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    return chunks


def message_context(message: Message) -> str:
    """If the user replied to a message, prepend it as quoted context."""
    replied = message.reply_to_message
    if not replied:
        return ""
    quoted = (replied.text or replied.caption or "").strip()
    if replied.document:
        fname = getattr(replied.document, "file_name", None) or "uploaded_file"
        safe_name = re.sub(r"[^\w.\- ()+]", "_", fname).strip() or "uploaded_file"
        doc_tag = f"uploaded file at workspace path 'uploads/{safe_name}'"
        quoted = f"{doc_tag} — {quoted}" if quoted else doc_tag
    elif not quoted:
        if replied.voice or replied.audio:
            quoted = "[voice message]"
        elif replied.photo:
            quoted = "[photo]"
        else:
            return ""
    if len(quoted) > QUOTE_PREVIEW:
        quoted = quoted[:QUOTE_PREVIEW].rsplit(" ", 1)[0] + "…"
    quoted = quoted.replace("[", "(").replace("]", ")")
    return f'[replying to: "{quoted}"]\n'


def user_label(update: Update) -> str:
    user = update.effective_user
    if user is None:
        return "there"
    return user.first_name or (f"@{user.username}" if user.username else "there")


async def photo_data_url(
    message: Message, bot, max_bytes: int = 4_500_000
) -> str | None:
    """Download an optimal-resolution photo on `message` as a vision data URL.

    Picks the largest photo under 900 KB when available (~1280px in Telegram)
    so base64 Vision requests travel fast over tunnels without hitting TPM caps.
    """
    if not message.photo:
        return None
    chosen = message.photo[-1]
    for candidate in reversed(message.photo):
        fsize = getattr(candidate, "file_size", None) or 0
        if 0 < fsize <= 900_000:
            chosen = candidate
            break
    tg_file = await bot.get_file(chosen.file_id)
    raw = bytes(await tg_file.download_as_bytearray())
    if len(raw) > max_bytes:
        return None
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


async def typing_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Best-effort 'typing…' indicator."""
    try:
        await context.bot.send_chat_action(
            chat_id=update.effective_chat.id, action="typing"
        )
    except Exception:  # noqa: BLE001 - cosmetic only
        pass


async def reply(update: Update, context: ContextTypes.DEFAULT_TYPE, markdown: str) -> None:
    """Send Markdown (Telegram 'Markdown' parse mode) with a plain-text fallback."""
    message = update.effective_message
    if message is None:
        return
    for chunk in chunk_text(markdown):
        try:
            await message.reply_text(chunk, parse_mode="Markdown", disable_web_page_preview=True)
        except Exception:  # noqa: BLE001 - malformed markdown etc.
            log.warning("Markdown send failed, retrying as plain text")
            await message.reply_text(chunk, disable_web_page_preview=True)
