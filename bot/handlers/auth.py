"""Zero-trust passcode lock, brute-force protection, and owner breach alerts."""
from __future__ import annotations

import hashlib
import hmac
import html
import logging
from datetime import datetime, timedelta, timezone

from telegram import Message, Update
from telegram.ext import ApplicationHandlerStop, ContextTypes

from ..deps import Services, get_services

log = logging.getLogger(__name__)

PASSCODE_OVERRIDE_KEY = "bot_passcode_override"
PASSCODE_DISABLED_SENTINEL = "__DISABLED__"
PASSCODE_HASH_PREFIX = "sha256:"
MYT = timezone(timedelta(hours=8))


def passcode_hash(passcode: str) -> str:
    return hashlib.sha256(passcode.encode("utf-8")).hexdigest()


def active_passcode_hash(services: Services) -> str:
    """Return the active SHA-256 passcode digest, or '' when passcode lock is disabled."""
    override = services.db.get_setting(PASSCODE_OVERRIDE_KEY)
    if override == PASSCODE_DISABLED_SENTINEL:
        return ""
    if override:
        cleaned = override.strip()
        if cleaned.startswith(PASSCODE_HASH_PREFIX):
            return cleaned[len(PASSCODE_HASH_PREFIX) :]
        # Migrate legacy plaintext override in-place so raw passcodes never remain on disk
        digest = passcode_hash(cleaned)
        services.db.set_setting(PASSCODE_OVERRIDE_KEY, f"{PASSCODE_HASH_PREFIX}{digest}")
        return digest
    if services.settings.bot_passcode:
        return passcode_hash(services.settings.bot_passcode)
    return ""


def active_passcode(services: Services) -> str:
    """Return non-empty marker when passcode lock is active, or '' when disabled."""
    return active_passcode_hash(services)


def owner_ids(services: Services) -> list[int]:
    """All Telegram user IDs with owner/admin privileges & breach alerts."""
    combined: list[int] = list(services.settings.admin_ids)
    for uid in services.db.list_owner_ids():
        if uid not in combined:
            combined.append(uid)
    return combined


def is_owner(services: Services, user_id: int) -> bool:
    return user_id in owner_ids(services)


def _describe_payload(message: Message | None) -> str:
    if message is None:
        return "[non-message update]"
    if message.text:
        return message.text.strip()
    if message.voice:
        return "[voice note]"
    if message.audio:
        return f"[audio: {message.audio.file_name or 'clip'}]"
    if message.photo:
        cap = f" caption={message.caption!r}" if message.caption else ""
        return f"[photo{cap}]"
    if message.document:
        return f"[document: {message.document.file_name or 'file'}]"
    if message.sticker:
        return "[sticker]"
    return "[media/other]"


def _extract_candidate(text: str) -> tuple[str | None, bool]:
    """Return (candidate_passcode, is_probe_only).

    `/start` and `/help` with no args are treated as probes (still alert the
    owner, without burning a passcode guess). `/unlock <code>`, `/pass <code>`,
    `/start <code>`, or any plain message is checked as a passcode attempt.
    """
    stripped = text.strip()
    if not stripped:
        return None, False

    parts = stripped.split(maxsplit=1)
    cmd = parts[0].lower().split("@", 1)[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in {"/start", "/help"} and not arg:
        return None, True
    if cmd in {"/unlock", "/pass", "/passcode", "/login", "/start"}:
        return (arg or None), (not bool(arg))
    if cmd.startswith("/"):
        # Any other slash command while locked counts as an unauthorized attempt.
        return stripped, False
    return stripped, False


async def _notify_owners(
    context: ContextTypes.DEFAULT_TYPE,
    services: Services,
    html_text: str,
    exclude_user_id: int | None = None,
) -> None:
    recipients = [uid for uid in owner_ids(services) if uid != exclude_user_id]
    if not recipients:
        log.warning("Security event occurred, but no owner_ids configured yet to notify.")
        return

    for uid in recipients:
        try:
            await context.bot.send_message(
                chat_id=uid,
                text=html_text,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception:  # noqa: BLE001
            log.warning("Could not deliver breach alert to owner %s", uid)


def _format_breach_alert(
    header: str,
    update: Update,
    detail: str,
    extra_line: str = "",
) -> str:
    user = update.effective_user
    chat = update.effective_chat
    now_myt = datetime.now(MYT).strftime("%Y-%m-%d %H:%M:%S MYT")

    uid = user.id if user else 0
    full_name = html.escape((user.full_name if user else "Unknown") or "Unknown")
    username = f"@{html.escape(user.username)}" if (user and user.username) else "none"
    lang = html.escape((user.language_code if user else None) or "unknown")
    chat_type = html.escape((chat.type if chat else None) or "unknown")
    safe_detail = html.escape(detail[:300])

    lines = [
        f"<b>{html.escape(header)}</b>",
        f"🕒 <code>{now_myt}</code>",
        f"👤 <b>Name:</b> {full_name}",
        f"🏷 <b>Username:</b> {username}",
        f"🆔 <b>User ID:</b> <code>{uid}</code> (lang: {lang}, chat: {chat_type})",
        f"💬 <b>Input:</b> <code>{safe_detail}</code>",
    ]
    if extra_line:
        lines.append(extra_line)
    if uid:
        lines.append(
            f"\n⚡ Actions: <code>/ban {uid}</code> · <code>/allow {uid}</code> · <code>/breaches</code>"
        )
    return "\n".join(lines)


async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group -1 guard: intercepts every update before normal handlers run."""
    services = get_services()
    user = update.effective_user
    if user is None:
        return

    # 1. Owners ALWAYS pass through (unless they typed /unlock or /setpasscode,
    #    which have their own handlers in group 0).
    if is_owner(services, user.id):
        return

    # 2. Permanently banned users are ALWAYS blocked, even if passcode is off.
    if services.db.is_banned(user.id):
        detail = _describe_payload(update.effective_message)
        services.db.log_breach(user.id, user.username, user.first_name, "banned_attempt", detail)
        if services.db.should_send_alert(user.id, cooldown_seconds=600):
            alert = _format_breach_alert("⛔ BANNED USER BLOCKED", update, detail)
            await _notify_owners(context, services, alert)
        if update.callback_query:
            await update.callback_query.answer("⛔ Access denied.", show_alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text("⛔ Access denied.")
        raise ApplicationHandlerStop

    p_hash = active_passcode_hash(services)
    if not p_hash:
        # No passcode configured — bot operates open.
        return

    # 3. Already-unlocked users pass through (unless they re-send /unlock).
    if services.db.is_user_authorized(user.id, p_hash):
        msg = update.effective_message
        if msg and msg.text and msg.text.strip().lower().startswith(("/unlock", "/pass")):
            try:
                await msg.delete()
            except Exception:  # noqa: BLE001
                pass
            await msg.reply_text("🔓 You are already unlocked.")
            raise ApplicationHandlerStop
        return

    # ── User is NOT authorized yet ───────────────────────────
    services.db.touch_user(user.id, user.username, user.first_name, user.language_code)

    # 4. Inline button press while locked
    if update.callback_query:
        q_data = update.callback_query.data or "button"
        services.db.log_breach(
            user.id, user.username, user.first_name, "unauthorized_button", q_data
        )
        if services.db.should_send_alert(user.id, cooldown_seconds=120):
            alert = _format_breach_alert(
                "🚨 BREACH ALERT — Unauthorized Button Tap", update, f"[button: {q_data}]"
            )
            await _notify_owners(context, services, alert)
        await update.callback_query.answer(
            "🔒 Locked. Send the passcode in chat first.", show_alert=True
        )
        raise ApplicationHandlerStop

    message = update.effective_message
    if message is None:
        raise ApplicationHandlerStop

    # 5. Active brute-force lockout check
    lock_rem = services.db.get_lockout_remaining(user.id)
    if lock_rem > 0:
        mins, secs = divmod(lock_rem, 60)
        wait_str = f"{mins}m {secs:02d}s" if mins else f"{secs}s"
        detail = _describe_payload(message)
        services.db.log_breach(
            user.id, user.username, user.first_name, "locked_out_probe", detail
        )
        if services.db.should_send_alert(user.id, cooldown_seconds=300):
            alert = _format_breach_alert(
                "🔒 LOCKED-OUT INTRUDER STILL PROBING",
                update,
                detail,
                extra_line=f"⏳ Cooldown remaining: <code>{wait_str}</code>",
            )
            await _notify_owners(context, services, alert)
        await message.reply_text(
            f"🔒 Too many failed passcode attempts. Try again in {wait_str}."
        )
        raise ApplicationHandlerStop

    raw_text = (message.text or "").strip()

    # 6. Allow `/id` safely without touching AI (handy for grabbing ADMIN_IDS),
    #    while still alerting the owner (throttled) that someone checked `/id`.
    if raw_text.lower().split("@", 1)[0] == "/id":
        services.db.log_breach(user.id, user.username, user.first_name, "id_probe", "/id")
        if services.db.should_send_alert(user.id, cooldown_seconds=120):
            alert = _format_breach_alert("🔍 Unauthorized /id Check", update, "/id")
            await _notify_owners(context, services, alert)
        await message.reply_text(
            f"🔒 Bot is passcode-locked.\nYour Telegram ID is: {user.id}\n\n"
            "Send the passcode to unlock."
        )
        raise ApplicationHandlerStop

    candidate, is_probe = _extract_candidate(raw_text)

    # 7. Initial `/start` or `/help` knock — prompt for passcode & notify owner (throttled)
    if is_probe:
        services.db.log_breach(
            user.id, user.username, user.first_name, "start_probe", raw_text or "/start"
        )
        if services.db.should_send_alert(user.id, cooldown_seconds=120):
            alert = _format_breach_alert(
                "🚨 SECURITY NOTICE — Someone Opened Your Bot",
                update,
                raw_text or "/start",
            )
            await _notify_owners(context, services, alert)
        await message.reply_text(
            f"🔒 {services.settings.bot_name} is passcode-protected.\n\n"
            "Reply with the passcode (or /unlock <passcode>) to verify access."
        )
        raise ApplicationHandlerStop

    # 8. Check passcode match (constant-time fixed-length SHA-256 comparison)
    if candidate and hmac.compare_digest(
        passcode_hash(candidate), p_hash
    ):
        try:
            await message.delete()
        except Exception:  # noqa: BLE001
            pass

        # If ADMIN_IDS wasn't set yet and nobody is owner, crown the first
        # valid passcode holder so breach notifications always reach the boss!
        promote_owner = len(owner_ids(services)) == 0
        services.db.authorize_user(user.id, p_hash, is_owner=promote_owner)

        if promote_owner:
            await message.reply_text(
                f"🔓 Passcode verified! Welcome, {services.settings.user_title}.\n"
                f"Your ID ({user.id}) is now registered as Owner — any future breach "
                "attempts will be reported directly to you here.\n\n"
                "Send /start or any message!"
            )
        else:
            await message.reply_text(
                "🔓 Passcode accepted! Access unlocked — send /start or your message."
            )
            unlock_notice = _format_breach_alert(
                "🔓 PASSCODE USED — User Unlocked Access",
                update,
                "[valid passcode entered]",
                extra_line=f"ℹ️ Revoke anytime with <code>/revoke {user.id}</code>",
            )
            await _notify_owners(context, services, unlock_notice, exclude_user_id=user.id)
        raise ApplicationHandlerStop

    # 9. Wrong passcode OR unauthorized media/message → record breach & alert!
    detail = _describe_payload(message)
    max_attempts = services.settings.max_passcode_attempts
    lockout_secs = services.settings.passcode_lockout_seconds
    fails, triggered_lockout = services.db.record_failed_attempt(
        user.id, max_attempts, lockout_secs
    )

    if triggered_lockout:
        mins = max(1, triggered_lockout // 60)
        services.db.log_breach(
            user.id, user.username, user.first_name, "brute_force_lockout", detail
        )
        alert = _format_breach_alert(
            f"⛔ BRUTE-FORCE LOCKOUT ({fails}/{max_attempts} Failed)",
            update,
            detail,
            extra_line=f"🔒 Auto-locked for <b>{mins} min</b>.",
        )
        await _notify_owners(context, services, alert)
        await message.reply_text(
            f"⛔ Wrong passcode ({fails}/{max_attempts}). "
            f"Access locked for {mins} minutes. The owner has been alerted."
        )
    else:
        services.db.log_breach(
            user.id, user.username, user.first_name, f"wrong_passcode_{fails}", detail
        )
        alert = _format_breach_alert(
            f"🚨 BREACH ATTEMPT — Wrong Passcode ({fails}/{max_attempts})",
            update,
            detail,
        )
        await _notify_owners(context, services, alert)
        await message.reply_text(
            f"❌ Access denied — invalid passcode ({fails}/{max_attempts} attempts).\n"
            "Enter the valid passcode to continue."
        )

    raise ApplicationHandlerStop


# ── Owner security commands (group 0) ────────────────────────
async def unlock_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reached only if caller is already owner/unlocked."""
    message = update.effective_message
    if message is None:
        return
    try:
        await message.delete()
    except Exception:  # noqa: BLE001
        pass
    await message.reply_text("🔓 You already have full access.")


async def lock_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = get_services()
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not is_owner(services, user.id):
        return

    p_hash = active_passcode_hash(services)
    unlocked = services.db.list_authorized_users(p_hash) if p_hash else []
    banned = services.db.list_banned_users()
    breaches = services.db.recent_breaches(limit=5)
    owners = owner_ids(services)

    lines = [
        "🛡 <b>Security &amp; Passcode Status</b>",
        f"🔒 <b>Lock state:</b> {'ACTIVE ✅' if p_hash else 'OFF ⚠️ (set BOT_PASSCODE or /setpasscode)'}",
        f"👑 <b>Alert recipients (Owners):</b> <code>{', '.join(map(str, owners)) or 'none'}</code>",
        f"🔓 <b>Unlocked users:</b> {len(unlocked)}",
        f"⛔ <b>Banned users:</b> {len(banned)}",
        f"🚨 <b>Recent logged breaches:</b> {len(breaches)} (use <code>/breaches</code>)",
    ]
    if unlocked:
        lines.append("\n<b>Unlocked list:</b>")
        for r in unlocked[:15]:
            tag = " (owner)" if r["is_owner"] else ""
            uname = f" @{html.escape(r['username'])}" if r["username"] else ""
            fname = html.escape(r["first_name"] or "user")
            lines.append(f"• <code>{r['user_id']}</code> — {fname}{uname}{tag}")

    lines.append(
        "\n<b>Owner commands:</b>\n"
        "<code>/setpasscode &lt;new_code|off&gt;</code>\n"
        "<code>/allow &lt;user_id&gt;</code> · <code>/revoke &lt;user_id&gt;</code>\n"
        "<code>/ban &lt;user_id&gt;</code> · <code>/unban &lt;user_id&gt;</code>\n"
        "<code>/breaches</code>"
    )
    await message.reply_text("\n".join(lines), parse_mode="HTML")


async def set_passcode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = get_services()
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not is_owner(services, user.id):
        return

    try:
        await message.delete()
    except Exception:  # noqa: BLE001
        pass

    arg = " ".join(context.args).strip()
    if not arg:
        await context.bot.send_message(
            chat_id=message.chat_id,
            text="Usage: /setpasscode <new_passcode> (or /setpasscode off to disable).",
        )
        return

    if arg.lower() in {"off", "none", "disable"}:
        services.db.set_setting(PASSCODE_OVERRIDE_KEY, PASSCODE_DISABLED_SENTINEL)
        await context.bot.send_message(
            chat_id=message.chat_id,
            text="⚠️ Passcode lock disabled. Send /setpasscode <code> anytime to re-lock.",
        )
        return

    services.db.set_setting(PASSCODE_OVERRIDE_KEY, f"{PASSCODE_HASH_PREFIX}{passcode_hash(arg)}")
    await context.bot.send_message(
        chat_id=message.chat_id,
        text=(
            "🔒 New passcode set! (Your command message was deleted for safety.)\n"
            "All previously unlocked non-owner guests must enter the new passcode."
        ),
    )


async def allow_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = get_services()
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not is_owner(services, user.id):
        return
    if not context.args or not context.args[0].lstrip("-").isdigit():
        await message.reply_text("Usage: /allow <telegram_user_id>")
        return
    target = int(context.args[0])
    p_hash = active_passcode_hash(services)
    if not p_hash:
        await message.reply_text("Passcode lock is currently OFF — everyone already has access.")
        return
    services.db.unban_user(target)
    services.db.authorize_user(target, p_hash, is_owner=False)
    await message.reply_text(f"✅ User {target} is now authorized.")


async def revoke_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = get_services()
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not is_owner(services, user.id):
        return
    if not context.args or not context.args[0].lstrip("-").isdigit():
        await message.reply_text("Usage: /revoke <telegram_user_id>")
        return
    target = int(context.args[0])
    if target in services.settings.admin_ids:
        await message.reply_text("Cannot revoke an ADMIN_IDS owner.")
        return
    removed = services.db.revoke_user(target)
    if removed:
        await message.reply_text(f"🔒 Access revoked for user {target}.")
    else:
        await message.reply_text(f"User {target} was not on the unlocked list.")


async def ban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = get_services()
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not is_owner(services, user.id):
        return
    if not context.args or not context.args[0].lstrip("-").isdigit():
        await message.reply_text("Usage: /ban <telegram_user_id> [reason]")
        return
    target = int(context.args[0])
    if is_owner(services, target):
        await message.reply_text("Cannot ban an owner.")
        return
    reason = " ".join(context.args[1:]).strip()
    services.db.ban_user(target, reason)
    await message.reply_text(f"⛔ User {target} has been permanently banned.")


async def unban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = get_services()
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not is_owner(services, user.id):
        return
    if not context.args or not context.args[0].lstrip("-").isdigit():
        await message.reply_text("Usage: /unban <telegram_user_id>")
        return
    target = int(context.args[0])
    if services.db.unban_user(target):
        await message.reply_text(f"✅ User {target} unbanned (they still need the passcode).")
    else:
        await message.reply_text(f"User {target} was not banned.")


async def breaches_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = get_services()
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not is_owner(services, user.id):
        return
    rows = services.db.recent_breaches(limit=10)
    if not rows:
        await message.reply_text("✅ Zero breach attempts recorded so far.")
        return
    lines = ["🚨 <b>Last 10 Security / Breach Events</b>"]
    for r in rows:
        ts = datetime.fromtimestamp(int(r["created_at"]), tz=MYT).strftime("%m-%d %H:%M")
        uname = f" (@{html.escape(r['username'])})" if r["username"] else ""
        fname = html.escape(r["first_name"] or "Unknown")
        ev = html.escape(r["event"])
        det = html.escape(r["detail"][:80])
        lines.append(
            f"• <code>{ts}</code> | <code>{r['user_id']}</code> {fname}{uname}\n"
            f"  <i>{ev}</i>: <code>{det}</code>"
        )
    await message.reply_text("\n".join(lines), parse_mode="HTML")
