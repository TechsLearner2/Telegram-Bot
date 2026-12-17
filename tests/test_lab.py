from __future__ import annotations

import asyncio
import base64
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import lab
from bot.config import Settings, _lab_access_code_hash, _lab_totp_secret
from telegram.ext import ApplicationHandlerStop
from bot.tools import Toolbox


def _update(user_id: int = 7, chat_type: str = "private", message_id: int = 90) -> SimpleNamespace:
    message = SimpleNamespace(
        message_id=message_id,
        chat_id=user_id,
        edit_text=AsyncMock(),
        reply_text=AsyncMock(return_value=SimpleNamespace(message_id=message_id + 1, chat_id=user_id)),
    )
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id, username="owner", first_name="Owner"),
        effective_chat=SimpleNamespace(id=user_id, type=chat_type),
        effective_message=message,
        callback_query=None,
    )


def _services() -> SimpleNamespace:
    return SimpleNamespace(
        settings=SimpleNamespace(
            admin_ids=(7,),
            lab_owner_id=7,
            lab_access_code_hash=hashlib.sha256(b"x" * 32).hexdigest(),
            lab_totp_secret=base64.b32encode(b"0123456789abcdef").decode().rstrip("="),
            max_input_chars=0,
        ),
        db=SimpleNamespace(
            list_owner_ids=lambda: [],
            log_breach=lambda *args: None,
            recent_breaches=lambda limit: [],
            should_send_alert=lambda user_id, cooldown_seconds: True,
        ),
    )


def test_lab_secret_requires_long_runtime_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAB_ACCESS_CODE", "short")
    assert _lab_access_code_hash() == ""
    secret = "s" * 32
    monkeypatch.setenv("LAB_ACCESS_CODE", secret)
    assert _lab_access_code_hash() == hashlib.sha256(secret.encode()).hexdigest()
    totp = base64.b32encode(b"0123456789abcdef").decode().rstrip("=")
    monkeypatch.setenv("LAB_TOTP_SECRET", totp)
    assert _lab_totp_secret() == totp
    monkeypatch.setenv("LAB_TOTP_SECRET", "not-base32!?" )
    assert _lab_totp_secret() == ""


def test_google_authenticator_totp_rfc_vector() -> None:
    secret = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
    assert lab.verify_totp(secret, "287082", at_time=59, window=0)
    assert not lab.verify_totp(secret, "287083", at_time=59, window=0)
    assert not lab.verify_totp(secret, "12x456", at_time=59, window=0)


def test_lab_authorization_and_private_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lab, "get_services", _services)
    assert lab._authorized(_update())
    assert not lab._authorized(_update(user_id=8))
    assert not lab._authorized(_update(chat_type="group"))


def test_lab_history_is_volatile_and_bounded() -> None:
    context = SimpleNamespace(user_data={})
    for index in range(lab.MAX_TURNS + 4):
        lab.remember_turn(context, f"prompt-{index}", f"answer-{index}")
    assert len(lab.history(context)) == lab.MAX_TURNS * 2
    # range(MAX_TURNS + 4) inserted: the oldest survivor is the 5th prompt.
    assert lab.history(context)[0]["content"] == "prompt-4"
    lab.clear(context)
    assert lab.history(context) == []


@pytest.mark.asyncio
async def test_both_access_factors_are_consumed_before_normal_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lab, "get_services", _services)
    monkeypatch.setattr(lab, "verify_totp", lambda secret, code: code == "123456")
    update = _update()
    update.effective_message.text = "x" * 32
    update.effective_message.delete = AsyncMock()
    context = SimpleNamespace(
        user_data={
            lab.CHALLENGE_UNTIL: lab.time.time() + 60,
            lab.CHALLENGE_STEP: "access_code",
        },
        application=SimpleNamespace(bot_data={}),
        bot=SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=101, chat_id=7)),
            delete_message=AsyncMock(),
        ),
    )
    with pytest.raises(ApplicationHandlerStop):
        await lab.guard(update, context)
    update.effective_message.delete.assert_awaited_once()
    assert context.user_data[lab.CHALLENGE_STEP] == "totp"
    assert lab.PENDING_MESSAGE not in context.user_data
    assert lab.MODE_UNTIL not in context.user_data

    totp_update = _update(message_id=102)
    totp_update.effective_message.text = "123456"
    totp_update.effective_message.delete = AsyncMock()
    with pytest.raises(ApplicationHandlerStop):
        await lab.guard(totp_update, context)
    totp_update.effective_message.delete.assert_awaited_once()
    assert lab.CHALLENGE_UNTIL not in context.user_data
    assert lab.CHALLENGE_STEP not in context.user_data
    assert context.user_data[lab.PENDING_MESSAGE] == 101
    assert lab.MODE_UNTIL not in context.user_data
    tasks = tuple(context.application.bot_data.get("_lab_tasks", ()))
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_wrong_codes_are_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lab, "get_services", _services)
    context = SimpleNamespace(
        user_data={},
        application=SimpleNamespace(bot_data={}),
        bot=SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=101, chat_id=7)),
            delete_message=AsyncMock(),
        ),
    )
    for attempt in range(lab.MAX_CODE_ATTEMPTS):
        update = _update(message_id=100 + attempt)
        update.effective_message.text = "incorrect-code"
        update.effective_message.delete = AsyncMock()
        context.user_data[lab.CHALLENGE_UNTIL] = lab.time.time() + 60
        with pytest.raises(ApplicationHandlerStop):
            await lab.guard(update, context)
        update.effective_message.delete.assert_awaited_once()
    assert lab.CHALLENGE_LOCK_UNTIL in context.user_data
    assert lab.CHALLENGE_UNTIL not in context.user_data
    alerts = [
        call.kwargs.get("text", "")
        for call in context.bot.send_message.await_args_list
        if "LAB SECURITY ALERT" in call.kwargs.get("text", "")
    ]
    assert len(alerts) == 1
    assert "incorrect-code" not in alerts[0]
    tasks = tuple(context.application.bot_data.get("_lab_tasks", ()))
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_lab_confirmation_reports_removal_instead_of_activating(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lab, "get_services", _services)
    query = SimpleNamespace(
        data="lab:confirm",
        message=SimpleNamespace(message_id=90, chat_id=7, edit_text=AsyncMock()),
        answer=AsyncMock(),
    )
    update = _update()
    update.callback_query = query
    context = SimpleNamespace(
        user_data={
            lab.PENDING_UNTIL: lab.time.time() + 60,
            lab.PENDING_MESSAGE: 90,
        },
        application=SimpleNamespace(bot_data={}),
        bot=SimpleNamespace(delete_message=AsyncMock()),
    )
    await lab.callback(update, context)
    # A valid confirmation no longer activates lab mode: removal notice instead.
    assert lab.MODE_UNTIL not in context.user_data
    query.answer.assert_awaited_once()
    assert "removed" in str(query.answer.call_args.args[0])

    # A stale binding is still rejected before the removal notice.
    stale = SimpleNamespace(
        user_data={
            lab.PENDING_UNTIL: lab.time.time() + 60,
            lab.PENDING_MESSAGE: 999,
        },
        application=SimpleNamespace(bot_data={}),
        bot=SimpleNamespace(delete_message=AsyncMock()),
    )
    query.answer.reset_mock()
    await lab.callback(update, stale)
    assert lab.MODE_UNTIL not in stale.user_data
    query.answer.assert_awaited_once()
    assert "expired" in str(query.answer.call_args.args[0])


@pytest.mark.asyncio
async def test_lab_idle_expiry_drops_history(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lab, "get_services", _services)
    context = SimpleNamespace(user_data={
        lab.MODE_UNTIL: lab.time.time() - 1,
        lab.MODE_HISTORY: [{"role": "user", "content": "sensitive"}],
    })
    assert not lab.is_active(context, _update())
    assert lab.MODE_HISTORY not in context.user_data
    assert lab.consume_expired(context)


def test_lab_confirmation_discloses_web_access_scope() -> None:
    # Discloses the env-driven sandbox network policy instead of claiming a
    # flat "no network access", plus the opted-in read-only public web surface.
    assert "read-only public" in lab.LAB_SYSTEM_PROMPT
    assert "LAB_NETWORK_MODE" in lab.LAB_SYSTEM_PROMPT
    assert "the Python runner has no network access" not in lab.LAB_SYSTEM_PROMPT
    assert "browser_open/browser_act/browser_look" in lab.LAB_SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_lab_chat_uses_ephemeral_tool_limited_path(monkeypatch: pytest.MonkeyPatch) -> None:
    ai = SimpleNamespace(chat=AsyncMock(return_value="Use a local training target only."))
    db = SimpleNamespace(touch_user=AsyncMock(), add_message=AsyncMock(), add_daily_usage=AsyncMock())
    services = SimpleNamespace(
        settings=SimpleNamespace(max_input_chars=0, admin_ids=(7,), lab_owner_id=7),
        rate_limiter=SimpleNamespace(is_allowed=lambda _: True),
        db=db,
        ai=ai,
    )
    monkeypatch.setattr(lab, "get_services", lambda: services)

    message = SimpleNamespace(
        text="Explain a safe local SQL injection lab.",
        message_id=90,
        chat_id=7,
        reply_text=AsyncMock(return_value=SimpleNamespace(message_id=91, chat_id=7)),
        reply_document=AsyncMock(return_value=SimpleNamespace(message_id=92, chat_id=7)),
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=7),
        effective_chat=SimpleNamespace(id=7, type="private"),
        effective_message=message,
    )
    context = SimpleNamespace(
        user_data={lab.MODE_UNTIL: lab.time.time() + 60, lab.MODE_HISTORY: []},
        application=SimpleNamespace(bot_data={}),
        bot=SimpleNamespace(
            send_chat_action=AsyncMock(),
            delete_message=AsyncMock(),
        ),
    )
    await lab.text_message(update, context)

    call = ai.chat.await_args.kwargs
    assert call["user_id"] is None
    assert call["privacy_mode"] is True
    assert call["allowed_tools"] == lab.LAB_TOOLS
    assert db.touch_user.await_count == db.add_message.await_count == 0
    assert lab.history(context)[0]["content"] == message.text
    tasks = tuple(context.application.bot_data.get("_lab_tasks", ()))
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def test_lab_toolbox_is_narrowly_allowlisted() -> None:
    toolbox = Toolbox(
        Settings(),
        user_id=None,
        allowed_tools=lab.LAB_TOOLS,
        privacy_mode=True,
    )
    names = {schema["function"]["name"] for schema in toolbox.schemas()}
    assert names == lab.LAB_TOOLS
    assert asyncio.run(toolbox.execute("workspace_delete", {"path": "anything"})).startswith(
        "This tool is disabled"
    )
    assert "Do not claim the bot is a VM" in lab.LAB_SYSTEM_PROMPT
    assert "Never edit the live bot source" in lab.LAB_SYSTEM_PROMPT
    assert "reviewable code drafts" in lab.LAB_SYSTEM_PROMPT


def test_lab_tools_include_browser_eyes() -> None:
    assert {"browser_open", "browser_act", "browser_look"} <= lab.LAB_TOOLS


def test_network_notice_reflects_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = SimpleNamespace(lab_network_mode="off", lab_target_allowlist=())
    monkeypatch.setattr(lab, "get_services", lambda: SimpleNamespace(settings=settings))
    assert "Outbound network is disabled" in lab._network_notice()

    settings.lab_network_mode = "allowlist"
    settings.lab_target_allowlist = ("127.0.0.1", "10.0.0.0/8")
    notice = lab._network_notice()
    assert "127.0.0.1" in notice and "10.0.0.0/8" in notice

    settings.lab_network_mode = "all"
    assert "FULL outbound network access" in lab._network_notice()

    # Settings objects without the new attributes still produce a safe notice.
    monkeypatch.setattr(
        lab, "get_services", lambda: SimpleNamespace(settings=SimpleNamespace())
    )
    assert "Outbound network is disabled" in lab._network_notice()


def test_network_mode_env_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAB_NETWORK_MODE", "ALLOWLIST")
    monkeypatch.setenv("LAB_TARGET_ALLOWLIST", "127.0.0.1, 10.10.10.0/24; Lab.Example.com")
    settings = Settings()
    assert settings.lab_network_mode == "allowlist"
    assert settings.lab_target_allowlist == (
        "127.0.0.1",
        "10.10.10.0/24",
        "lab.example.com",
    )

    monkeypatch.setenv("LAB_NETWORK_MODE", "yolo")
    assert Settings().lab_network_mode == "off"

    monkeypatch.delenv("LAB_NETWORK_MODE", raising=False)
    monkeypatch.delenv("LAB_TARGET_ALLOWLIST", raising=False)
    fresh = Settings()
    assert fresh.lab_network_mode == "off"
    assert fresh.lab_target_allowlist == ()


@pytest.mark.asyncio
async def test_lab_status_reports_network_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    services = _services()
    services.settings.lab_network_mode = "allowlist"
    services.settings.lab_target_allowlist = ("127.0.0.1", "lab.example.com")
    monkeypatch.setattr(lab, "get_services", lambda: services)
    update = _update()
    context = SimpleNamespace(
        user_data={},
        application=SimpleNamespace(bot_data={}),
        bot=SimpleNamespace(),
    )
    sent: list[str] = []

    async def reply(update_, context_, text, *args, **kwargs):
        sent.append(text)

    context.args = ["status"]
    monkeypatch.setattr(lab, "ephemeral_reply", reply)
    await lab.command(update, context)
    assert sent, "status must reply"
    text = sent[0]
    assert "Lab status" in text
    assert "Session:" in text
    assert "allowlist" in text and "127.0.0.1" in text
    assert "MFA:" in text
    # /lab status must not activate the mode.
    assert not lab.is_active(context, update)


def test_sandbox_network_policy_modes() -> None:
    """TCP loopback policy: off / allowlist / CIDR / all, plus bind+AF_UNIX denial."""
    import socket
    import threading
    import time as _time

    from bot.sandbox import run_python, wrap_script

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    port = listener.getsockname()[1]

    def serve() -> None:
        deadline = _time.time() + 60
        while _time.time() < deadline:
            try:
                listener.settimeout(1.0)
                conn, _ = listener.accept()
            except (TimeoutError, OSError):
                continue
            with conn:
                conn.settimeout(2)
                try:
                    conn.recv(16)
                    conn.sendall(b"PONG")
                except OSError:
                    pass

    threading.Thread(target=serve, daemon=True).start()
    script = (
        "import socket\n"
        f"s = socket.create_connection(('127.0.0.1', {port}), 2)\n"
        "s.sendall(b'PING')\n"
        "print(s.recv(16).decode())\n"
    )
    try:
        # off: nothing leaves, original offline message.
        result = run_python(wrap_script(script), timeout=20, keep_files=False, net_mode="off")
        assert result.exit_code != 0
        assert "Outbound network access is disabled in sandbox." in result.stderr

        # allowlist without our target: refused by policy, no packet.
        result = run_python(
            wrap_script(script),
            timeout=20,
            keep_files=False,
            net_mode="allowlist",
            net_allowlist=("10.255.255.1",),
        )
        assert result.exit_code != 0
        assert "Sandbox network policy blocked outbound" in result.stderr

        # allowlist with the exact host: end-to-end connect works.
        result = run_python(
            wrap_script(script),
            timeout=20,
            keep_files=False,
            net_mode="allowlist",
            net_allowlist=("127.0.0.1",),
        )
        assert result.exit_code == 0, result.stderr
        assert "PONG" in result.stdout

        # CIDR entries cover the loopback range too.
        result = run_python(
            wrap_script(script),
            timeout=20,
            keep_files=False,
            net_mode="allowlist",
            net_allowlist=("127.0.0.0/8",),
        )
        assert result.exit_code == 0 and "PONG" in result.stdout, result.stderr

        # all: full egress from the host...
        result = run_python(wrap_script(script), timeout=20, keep_files=False, net_mode="all")
        assert result.exit_code == 0 and "PONG" in result.stdout, result.stderr

        # ...but listeners stay denied in every mode.
        result = run_python(
            wrap_script("import socket\nsocket.socket().bind(('127.0.0.1', 0))"),
            timeout=20,
            keep_files=False,
            net_mode="all",
        )
        assert result.exit_code != 0
        assert "Listening sockets are disabled in sandbox." in result.stderr

        # AF_UNIX stays denied in every mode too.
        result = run_python(
            wrap_script("import socket\nsocket.socket(socket.AF_UNIX).connect('/tmp/x.sock')"),
            timeout=20,
            keep_files=False,
            net_mode="all",
        )
        assert result.exit_code != 0
        assert "Sandbox network policy blocked outbound" in result.stderr
    finally:
        listener.close()
