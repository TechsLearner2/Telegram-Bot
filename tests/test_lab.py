from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import lab
from bot.config import Settings
from bot.tools import Toolbox


def _update(user_id: int = 7, chat_type: str = "private", message_id: int = 90) -> SimpleNamespace:
    message = SimpleNamespace(
        message_id=message_id,
        chat_id=user_id,
        edit_text=AsyncMock(),
        reply_text=AsyncMock(return_value=SimpleNamespace(message_id=message_id + 1, chat_id=user_id)),
    )
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=user_id, type=chat_type),
        effective_message=message,
        callback_query=None,
    )


def _services() -> SimpleNamespace:
    return SimpleNamespace(
        settings=SimpleNamespace(admin_ids=(7,), max_input_chars=0),
        db=SimpleNamespace(list_owner_ids=lambda: []),
    )


def test_lab_authorization_and_private_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lab, "get_services", _services)
    assert lab._authorized(_update())
    assert not lab._authorized(_update(user_id=8))
    assert not lab._authorized(_update(chat_type="group"))


def test_lab_history_is_volatile_and_bounded() -> None:
    context = SimpleNamespace(user_data={})
    for index in range(12):
        lab.remember_turn(context, f"prompt-{index}", f"answer-{index}")
    assert len(lab.history(context)) == lab.MAX_TURNS * 2
    assert lab.history(context)[0]["content"] == "prompt-4"
    lab.clear(context)
    assert lab.history(context) == []


@pytest.mark.asyncio
async def test_lab_confirmation_is_bound_to_current_message(monkeypatch: pytest.MonkeyPatch) -> None:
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
    assert context.user_data[lab.MODE_UNTIL] > lab.time.time()
    assert lab.PENDING_UNTIL not in context.user_data
    for task in tuple(context.application.bot_data.get("_lab_tasks", ())):
        task.cancel()
    await asyncio.gather(*tuple(context.application.bot_data.get("_lab_tasks", ())), return_exceptions=True)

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
    assert "read-only public" in lab.LAB_SYSTEM_PROMPT
    assert "the Python runner has no network access" in lab.LAB_SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_lab_chat_uses_ephemeral_tool_limited_path(monkeypatch: pytest.MonkeyPatch) -> None:
    ai = SimpleNamespace(chat=AsyncMock(return_value="Use a local training target only."))
    db = SimpleNamespace(touch_user=AsyncMock(), add_message=AsyncMock(), add_daily_usage=AsyncMock())
    services = SimpleNamespace(
        settings=SimpleNamespace(max_input_chars=0, admin_ids=(7,)),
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
