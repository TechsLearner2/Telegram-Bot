"""Universal file/document upload handler (PDF, DOCX, XLSX, PPTX, ZIP, code, CSV, HTML, DB, images, audio)."""
from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path

from telegram import Update
from telegram.ext import ContextTypes

from ..ai import AIError
from ..deps import Services, get_services
from ..file_reader import extract_file
from ..memory import load_context, maybe_compress
from ..util import md_escape, message_context, reply
from ..workspace import Workspace

log = logging.getLogger(__name__)

TELEGRAM_BOT_DOWNLOAD_LIMIT = 20 * 1024 * 1024  # 20 MB Telegram Bot API cap
INLINE_PREVIEW_CHARS = 9_000
BINARY_SIDECAR_EXTS = {
    ".pdf", ".docx", ".xlsx", ".xlsm", ".pptx", ".zip", ".tar", ".tgz", ".gz", ".db", ".sqlite", ".sqlite3", ".ipynb"
}


def make_delivery_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE, services: Services):
    """Shared `send_message` and `send_document` tool callbacks for any handler."""
    chat_id = update.effective_chat.id
    title = services.settings.user_title or "boss"

    async def _send_to_user(text: str) -> None:
        try:
            await context.bot.send_message(chat_id=chat_id, text=text, parse_mode="Markdown")
        except Exception:  # noqa: BLE001
            await context.bot.send_message(chat_id=chat_id, text=text)

    async def _send_document_to_user(path: str, filename: str) -> None:
        ext = Path(filename).suffix.lower()
        try:
            with open(path, "rb") as handle:
                if ext == ".mp4" and os.path.getsize(path) <= 45_000_000:
                    await context.bot.send_video(
                        chat_id=chat_id,
                        video=handle,
                        filename=filename,
                        caption=f"🎬 `{filename}`",
                        parse_mode="Markdown",
                        supports_streaming=True,
                    )
                elif ext in {".png", ".jpg", ".jpeg", ".webp"} and os.path.getsize(path) <= 9_500_000:
                    await context.bot.send_photo(
                        chat_id=chat_id,
                        photo=handle,
                        caption=f"🖼 {filename}",
                    )
                else:
                    await context.bot.send_document(
                        chat_id=chat_id,
                        document=handle,
                        filename=filename,
                        caption=f"📎 `{filename}` — here you go, {title}.",
                        parse_mode="Markdown",
                    )
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    return _send_to_user, _send_document_to_user


def _safe_filename(name: str | None) -> str:
    base = Path(name or "uploaded_file").name
    cleaned = re.sub(r"[^\w.\- ()+]", "_", base).strip()
    return cleaned or "uploaded_file"


def _get_workspace(services: Services, user_id: int) -> Workspace:
    root = services.settings.workspace_dir
    if not root.is_absolute():
        root = Path.cwd() / root
    return Workspace(root, user_id)


async def document_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle any uploaded file (`filters.Document.ALL`)."""
    services = get_services()
    settings = services.settings
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None or message.document is None:
        return

    doc = message.document
    services.db.touch_user(user.id, user.username, user.first_name, user.language_code)

    if not services.rate_limiter.is_allowed(user.id):
        wait = services.rate_limiter.retry_after(user.id)
        await message.reply_text(f"⏳ Give me about {wait}s and send that again.")
        return

    filename = _safe_filename(doc.file_name)
    if doc.file_size and doc.file_size > TELEGRAM_BOT_DOWNLOAD_LIMIT:
        mb = doc.file_size / (1024 * 1024)
        await message.reply_text(
            f"⚠️ `{filename}` is {mb:.1f} MB — Telegram's Bot API caps direct bot "
            "downloads at 20 MB. Split/compress it under 20 MB (or paste a public "
            "link) and I'll read it right away!",
            parse_mode="Markdown",
        )
        return

    try:
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
    except Exception:  # noqa: BLE001
        pass

    try:
        tg_file = await context.bot.get_file(doc.file_id)
        raw_bytes = bytes(await tg_file.download_as_bytearray())
    except Exception as exc:  # noqa: BLE001
        log.exception("Failed to download Telegram document")
        await message.reply_text(f"⚠️ Couldn't download `{filename}` from Telegram: {exc}")
        return

    # Save raw file into persistent workspace (`uploads/<filename>`)
    ws = _get_workspace(services, user.id)
    rel_upload_path = f"uploads/{filename}"
    await asyncio.to_thread(ws.write_bytes, rel_upload_path, raw_bytes)

    # Extract readable structure/text off the main loop
    extracted = await asyncio.to_thread(extract_file, raw_bytes, filename, doc.mime_type)

    # Save `.extracted.txt` sidecar for binary docs (PDF, DOCX, XLSX, PPTX, ZIP, SQLite, IPYNB)
    ext = Path(filename).suffix.lower()
    if extracted.kind == "text" and extracted.full_text and (
        ext in BINARY_SIDECAR_EXTS or filename.lower().endswith((".tar.gz", ".tar.bz2", ".tar.xz"))
    ):
        await asyncio.to_thread(
            ws.write, f"{rel_upload_path}.extracted.txt", extracted.full_text
        )

    caption = (message.caption or "").strip()
    reply_ctx = message_context(message)
    system_prompt = services.db.get_setting("system_prompt") or settings.system_prompt
    history = await load_context(services.db, user.id, settings)
    send_msg, send_doc = make_delivery_callbacks(update, context, services)

    # ── Branch A: Audio file uploaded as Document ────────────
    if extracted.kind == "audio":
        try:
            transcript = await services.ai.transcribe(raw_bytes, filename)
        except AIError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return
        user_ask = caption or "Respond naturally to this audio recording."
        full_prompt = (
            f"{reply_ctx}[Uploaded audio '{filename}' — transcript]:\n{transcript}\n\n"
            f"User request: {user_ask}"
        )
        try:
            answer = await services.ai.chat(
                system_prompt,
                history,
                full_prompt,
                send_message=send_msg,
                send_document=send_doc,
                user_id=user.id,
            )
        except AIError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return

        services.db.add_message(
            user.id, "user", f"[Uploaded audio {rel_upload_path}]: {transcript[:1500]} | {caption}"
        )
        services.db.add_message(user.id, "assistant", answer)
        services.db.bump_counter(user.id, "message_count")
        await maybe_compress(services.db, services.ai, user.id, settings)
        short_tr = md_escape(transcript[:600] + ("…" if len(transcript) > 600 else ""))
        await reply(update, context, f"🎧 _{short_tr}_\n\n{answer}")
        return

    # ── Branch B: Image uploaded uncompressed as Document ────
    if extracted.kind == "image" and extracted.image_data_url:
        user_ask = caption or (
            "Examine this image carefully. If it contains text, math/science "
            "questions, code, or diagrams, read and solve/explain them clearly."
        )
        try:
            answer = await services.ai.chat(
                system_prompt,
                history,
                reply_ctx + user_ask,
                image_data_url=extracted.image_data_url,
                send_message=send_msg,
                send_document=send_doc,
                user_id=user.id,
            )
        except AIError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return

        services.db.add_message(
            user.id, "user", f"[Uploaded image {rel_upload_path}] {caption or '(examined image)'}"
        )
        services.db.add_message(user.id, "assistant", answer)
        services.db.bump_counter(user.id, "message_count")
        await maybe_compress(services.db, services.ai, user.id, settings)
        await reply(update, context, answer)
        return

    # ── Branch C: PDF / Office / Code / HTML / CSV / ZIP / DB / Binary ──
    body = extracted.full_text
    total_len = len(body)
    preview = body[:INLINE_PREVIEW_CHARS]
    truncation_note = ""
    if total_len > INLINE_PREVIEW_CHARS:
        truncation_note = (
            f"\n\n[NOTE TO ASSISTANT: Showing first {INLINE_PREVIEW_CHARS:,} of "
            f"{total_len:,} extracted chars. The complete file & extracted text are "
            f"saved at workspace path '{rel_upload_path}'. Call "
            f"`workspace_search(query=..., path='{rel_upload_path}')`, "
            f"`workspace_read(path='{rel_upload_path}', offset={INLINE_PREVIEW_CHARS})`, "
            f"or `run_python` on './{rel_upload_path}' whenever you need more pages/data!]"
        )

    user_instruction = caption or (
        "Read this uploaded file, give a clear concise overview of what's inside, "
        "and answer or solve anything obvious (or ask what specific part to focus on)."
    )

    full_prompt = (
        f"{reply_ctx}[Uploaded File Saved at `{rel_upload_path}` — {extracted.summary}]\n"
        f"--- BEGIN FILE CONTENT ---\n{preview}\n--- END FILE CONTENT ---"
        f"{truncation_note}\n\n"
        f"User message: {user_instruction}"
    )

    try:
        answer = await services.ai.chat(
            system_prompt,
            history,
            full_prompt,
            send_message=send_msg,
            send_document=send_doc,
            user_id=user.id,
        )
    except AIError as exc:
        await message.reply_text(f"⚠️ {exc}")
        return
    except Exception:  # noqa: BLE001
        log.exception("Document AI analysis failed")
        await message.reply_text("⚠️ Something went wrong reading that file. Try asking again!")
        return

    # Store compact reference + snippet in history so follow-up messages know the path
    # without re-stuffing 18k chars every single turn.
    hist_snippet = body[:1200].replace("\n", " ")
    services.db.add_message(
        user.id,
        "user",
        (
            f"[Uploaded {extracted.summary} → saved at '{rel_upload_path}'. "
            f"Use workspace_read/workspace_search/run_python on '{rel_upload_path}' for full contents. "
            f"Excerpt: {hist_snippet}] {caption}"
        ).strip(),
    )
    services.db.add_message(user.id, "assistant", answer)
    services.db.bump_counter(user.id, "message_count")
    services.db.add_daily_usage(user.id, "chat", 1)
    await maybe_compress(services.db, services.ai, user.id, settings)

    await reply(update, context, answer)


async def files_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List files stored in the user's persistent workspace (`/files`)."""
    services = get_services()
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return
    ws = _get_workspace(services, user.id)
    entries = ws.list()
    count, total_bytes = ws.usage()
    if not entries:
        await reply(
            update,
            context,
            "📂 *Your workspace is empty*\n\n"
            "Drop any PDF, Word, Excel, PowerPoint, ZIP, HTML, CSV, image, or code "
            "file into chat and I'll read and save it here automatically.",
        )
        return
    listing = "\n".join(f"• `{e}`" for e in entries[:40])
    kb = total_bytes / 1024
    await reply(
        update,
        context,
        f"📂 *Workspace Files* ({count} files, {kb:,.1f} KB)\n\n{listing}\n\n"
        "_Ask me anything about these files anytime, or ask me to edit/send one back!_",
    )
