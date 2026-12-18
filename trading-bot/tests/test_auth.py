"""ADHITHIYA-style passcode security port: gate, lockout, bans, commands."""
from __future__ import annotations

import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.ext import ApplicationHandlerStop

from tradebot import auth
from tradebot.config import Settings
from tradebot.store import Store

OWNER = 7
GUEST = 999
PASSCODE = "secret-code-123"
PASS_HASH = hashlib.sha256(PASSCODE.encode()).hexdigest()


def _update(uid: int, text: str | None = None):
    message = SimpleNamespace(
        text=text,
        reply_text=AsyncMock(),
        delete=AsyncMock(),
    )
    return SimpleNamespace(
        effective_user=SimpleNamespace(
            id=uid, username="user", first_name="User", full_name="User",
            language_code="en",
        ),
        effective_message=message,
        effective_chat=SimpleNamespace(id=uid, type="private"),
        callback_query=None,
    )


def _context(services):
    return SimpleNamespace(
        bot_data={"services": services},
        args=[],
        bot=SimpleNamespace(send_message=AsyncMock()),
    )


def _services(**overrides):
    base = dict(
        telegram_token="t",
        owner_id=OWNER,
        webull_app_key="k",
        webull_app_secret="s",
        region="us",
        sandbox_host="api.sandbox.webull.com",
    )
    base.update(overrides)
    return SimpleNamespace(
        settings=Settings(**base),
        store=Store(":memory:"),
        client=SimpleNamespace(),
        executor=SimpleNamespace(),
    )


# ── gate behavior ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_owner_always_passes_gate_even_when_locked():
    services = _services(bot_passcode=PASSCODE)
    await auth.gate(_update(OWNER, "/status"), _context(services))  # no raise


@pytest.mark.asyncio
async def test_stranger_passes_gate_when_lock_off():
    services = _services()  # no BOT_PASSCODE
    await auth.gate(_update(GUEST, "hello"), _context(services))  # no raise


@pytest.mark.asyncio
async def test_stranger_start_probe_gets_passcode_prompt_and_breach_logged():
    services = _services(bot_passcode=PASSCODE)
    update = _update(GUEST, "/start")
    with pytest.raises(ApplicationHandlerStop):
        await auth.gate(update, _context(services))
    reply = update.effective_message.reply_text.await_args.args[0]
    assert "passcode-protected" in reply
    events = [row["event"] for row in services.store.recent_breaches(10)]
    assert "start_probe" in events


@pytest.mark.asyncio
async def test_correct_passcode_unlocks_and_deletes_message():
    services = _services(bot_passcode=PASSCODE)
    update = _update(GUEST, PASSCODE)
    with pytest.raises(ApplicationHandlerStop):
        await auth.gate(update, _context(services))
    reply = update.effective_message.reply_text.await_args.args[0]
    assert "Passcode accepted" in reply
    update.effective_message.delete.assert_awaited()
    assert services.store.is_user_authorized(GUEST, PASS_HASH)
    # second message now passes the gate
    await auth.gate(_update(GUEST, "/status"), _context(services))


@pytest.mark.asyncio
async def test_unlock_alias_with_argument_unlocks():
    services = _services(bot_passcode=PASSCODE)
    update = _update(GUEST, f"/unlock {PASSCODE}")
    with pytest.raises(ApplicationHandlerStop):
        await auth.gate(update, _context(services))
    assert services.store.is_user_authorized(GUEST, PASS_HASH)


@pytest.mark.asyncio
async def test_wrong_passcode_records_failure_and_alerts_owner():
    services = _services(bot_passcode=PASSCODE)
    update = _update(GUEST, "wrong-code")
    ctx = _context(services)
    with pytest.raises(ApplicationHandlerStop):
        await auth.gate(update, ctx)
    reply = update.effective_message.reply_text.await_args.args[0]
    assert "invalid passcode (1/5" in reply
    events = [row["event"] for row in services.store.recent_breaches(10)]
    assert "wrong_passcode_1" in events
    # owner got the breach alert DM
    ctx.bot.send_message.assert_awaited()


@pytest.mark.asyncio
async def test_brute_force_lockout_after_max_attempts():
    services = _services(bot_passcode=PASSCODE, max_passcode_attempts=3,
                         passcode_lockout_seconds=900)
    ctx = _context(services)
    for i in range(2):
        with pytest.raises(ApplicationHandlerStop):
            await auth.gate(_update(GUEST, f"bad-{i}"), ctx)
    # third failure triggers the lockout
    update = _update(GUEST, "bad-3")
    with pytest.raises(ApplicationHandlerStop):
        await auth.gate(update, ctx)
    reply = update.effective_message.reply_text.await_args.args[0]
    assert "Access locked for" in reply
    assert services.store.get_lockout_remaining(GUEST) > 0
    # further probes get the cooldown message
    probe = _update(GUEST, "still trying")
    with pytest.raises(ApplicationHandlerStop):
        await auth.gate(probe, ctx)
    assert "Too many failed passcode attempts" in probe.effective_message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_banned_user_blocked_even_with_lock_off():
    services = _services()  # lock off
    services.store.ban_user(GUEST, "spam")
    update = _update(GUEST, "hello")
    with pytest.raises(ApplicationHandlerStop):
        await auth.gate(update, _context(services))
    assert update.effective_message.reply_text.await_args.args[0] == "⛔ Access denied."
    events = [row["event"] for row in services.store.recent_breaches(10)]
    assert "banned_attempt" in events


@pytest.mark.asyncio
async def test_id_probe_answered_safely_with_alert():
    services = _services(bot_passcode=PASSCODE)
    update = _update(GUEST, "/id")
    with pytest.raises(ApplicationHandlerStop):
        await auth.gate(update, _context(services))
    reply = update.effective_message.reply_text.await_args.args[0]
    assert f"Your Telegram ID is: {GUEST}" in reply
    assert "passcode-locked" in reply
    events = [row["event"] for row in services.store.recent_breaches(10)]
    assert "id_probe" in events


@pytest.mark.asyncio
async def test_unlock_from_already_unlocked_guest_gets_notice():
    services = _services(bot_passcode=PASSCODE)
    services.store.authorize_user(GUEST, PASS_HASH)
    update = _update(GUEST, "/unlock whatever")
    with pytest.raises(ApplicationHandlerStop):
        await auth.gate(update, _context(services))
    assert "already unlocked" in update.effective_message.reply_text.await_args.args[0]


# ── can_access (handler-level permission) ────────────────────

def test_can_access_owner_always():
    services = _services(bot_passcode=PASSCODE)
    assert auth.can_access(services, OWNER) is True


def test_can_access_stranger_false_when_lock_off():
    services = _services()
    assert auth.can_access(services, GUEST) is False


def test_can_access_requires_unlock_when_lock_on():
    services = _services(bot_passcode=PASSCODE)
    assert auth.can_access(services, GUEST) is False
    services.store.authorize_user(GUEST, PASS_HASH)
    assert auth.can_access(services, GUEST) is True
    # changing the passcode invalidates old unlocks
    services.store.set_state(
        auth.PASSCODE_OVERRIDE_KEY, f"{auth.PASSCODE_HASH_PREFIX}{auth.passcode_hash('new-code')}"
    )
    assert auth.can_access(services, GUEST) is False


def test_passcode_off_via_setpasscode_disables_lock():
    services = _services(bot_passcode=PASSCODE)
    assert auth.active_passcode_hash(services) != ""
    services.store.set_state(auth.PASSCODE_OVERRIDE_KEY, auth.PASSCODE_DISABLED_SENTINEL)
    assert auth.active_passcode_hash(services) == ""


# ── owner security commands ──────────────────────────────────

@pytest.mark.asyncio
async def test_lock_status_reports_active_state():
    services = _services(bot_passcode=PASSCODE)
    services.store.authorize_user(GUEST, PASS_HASH)
    update = _update(OWNER, "/lockstatus")
    await auth.lock_status(update, _context(services))
    reply = update.effective_message.reply_text.await_args.args[0]
    assert "ACTIVE" in reply
    assert str(GUEST) in reply


@pytest.mark.asyncio
async def test_lock_status_denied_for_non_owner():
    services = _services(bot_passcode=PASSCODE)
    update = _update(GUEST, "/lockstatus")
    await auth.lock_status(update, _context(services))
    update.effective_message.reply_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_passcode_roundtrip_and_off():
    services = _services(bot_passcode=PASSCODE)
    update = _update(OWNER, "/setpasscode brand-new-code")
    ctx = _context(services)
    ctx.args = ["brand-new-code"]
    await auth.set_passcode(update, ctx)
    assert auth.active_passcode_hash(services) == auth.passcode_hash("brand-new-code")

    ctx.args = ["off"]
    await auth.set_passcode(update, ctx)
    assert auth.active_passcode_hash(services) == ""


@pytest.mark.asyncio
async def test_allow_and_revoke_guest():
    services = _services(bot_passcode=PASSCODE)
    ctx = _context(services)
    ctx.args = [str(GUEST)]
    await auth.allow_command(_update(OWNER, "/allow"), ctx)
    assert services.store.is_user_authorized(GUEST, PASS_HASH)

    await auth.revoke_command(_update(OWNER, "/revoke"), ctx)
    assert not services.store.is_user_authorized(GUEST, PASS_HASH)


@pytest.mark.asyncio
async def test_ban_and_unban():
    services = _services(bot_passcode=PASSCODE)
    ctx = _context(services)
    ctx.args = [str(GUEST), "abuse"]
    await auth.ban_command(_update(OWNER, "/ban"), ctx)
    assert services.store.is_banned(GUEST)
    # banning also clears any unlock
    assert not services.store.is_user_authorized(GUEST, PASS_HASH)

    ctx.args = [str(GUEST)]
    await auth.unban_command(_update(OWNER, "/unban"), ctx)
    assert not services.store.is_banned(GUEST)


@pytest.mark.asyncio
async def test_cannot_ban_or_revoke_owner():
    services = _services(bot_passcode=PASSCODE)
    ctx = _context(services)
    ctx.args = [str(OWNER)]
    await auth.ban_command(_update(OWNER, "/ban"), ctx)
    assert not services.store.is_banned(OWNER)
    revoke_update = _update(OWNER, "/revoke")
    revoke_ctx = _context(services)
    revoke_ctx.args = [str(OWNER)]
    await auth.revoke_command(revoke_update, revoke_ctx)
    assert "Cannot revoke the owner" in revoke_update.effective_message.reply_text.await_args.args[0]

    ban_update = _update(OWNER, "/ban")
    ban_ctx = _context(services)
    ban_ctx.args = [str(OWNER)]
    await auth.ban_command(ban_update, ban_ctx)
    assert "Cannot ban the owner" in ban_update.effective_message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_breaches_lists_events_and_empty_state():
    services = _services(bot_passcode=PASSCODE)
    empty = _update(OWNER, "/breaches")
    await auth.breaches_command(empty, _context(services))
    assert "Zero breach" in empty.effective_message.reply_text.await_args.args[0]

    services.store.log_breach(GUEST, "user", "User", "wrong_passcode_1", "bad code")
    update = _update(OWNER, "/breaches")
    await auth.breaches_command(update, _context(services))
    reply = update.effective_message.reply_text.await_args.args[0]
    assert "wrong_passcode_1" in reply
    assert str(GUEST) in reply


@pytest.mark.asyncio
async def test_unlock_command_reports_already_full_access():
    services = _services(bot_passcode=PASSCODE)
    update = _update(OWNER, "/unlock")
    await auth.unlock_command(update, _context(services))
    assert "already have full access" in update.effective_message.reply_text.await_args.args[0]
