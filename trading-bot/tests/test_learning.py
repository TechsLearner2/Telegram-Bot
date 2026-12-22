"""Recursive learning: chat-log digest → learnings → prompt injection."""
from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from zoneinfo import ZoneInfo

from tradebot import ai
from tradebot.config import Settings
from tradebot.handlers import cmd_learn
from tradebot.store import Store

OWNER = 7
NY = ZoneInfo("America/New_York")


def _update(uid: int = OWNER):
    message = SimpleNamespace(reply_text=AsyncMock(), chat=SimpleNamespace(send_action=AsyncMock()))
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid, username="owner", first_name="Owner"),
        effective_message=message,
        effective_chat=SimpleNamespace(id=uid, type="private"),
        callback_query=None,
    )


def _context(services, args=None):
    return SimpleNamespace(bot_data={"services": services}, args=args or [])


def _services(**overrides):
    base = dict(
        telegram_token="t",
        owner_id=OWNER,
        webull_app_key="k",
        webull_app_secret="s",
        region="us",
        sandbox_host="api.sandbox.webull.com",
        ai_key="sk-test",
    )
    base.update(overrides)
    return SimpleNamespace(
        settings=Settings(**base),
        client=MagicMock(),
        store=Store(":memory:"),
        executor=MagicMock(),
    )


async def _reply_text(update):
    update.effective_message.reply_text.assert_awaited()
    return update.effective_message.reply_text.await_args.args[0]


# ── store layer ──────────────────────────────────────────────────────

def test_replace_learnings_is_atomic_and_capped():
    store = Store(":memory:")
    store.replace_learnings(["first"])
    store.replace_learnings([f"item {i}" for i in range(45)])
    items = [t for _ts, t in store.recent_learnings(100)]
    assert len(items) == 40          # cap
    assert items[0] == "item 0"      # oldest first
    assert "first" not in items      # replaced, not appended
    store.close()


def test_messages_since_returns_new_window_oldest_first():
    store = Store(":memory:")
    for i in range(12):
        store.log_message(OWNER, "user", f"m{i}")
    rows = store.messages_since(0, 5)
    assert len(rows) == 5            # newest 5 only
    assert rows[0][4] == "m7"        # oldest of that window
    assert rows[-1][4] == "m11"      # newest
    assert rows[-1][0] > rows[0][0]  # ids ascend
    # cursor at max id → nothing new
    assert store.messages_since(rows[-1][0], 5) == []
    store.close()


# ── schedule: daily 21:00 NY, no weekend skip ────────────────────────

def test_next_learning_run_before_and_after_21():
    wed_1000 = datetime(2026, 12, 16, 10, 0, tzinfo=NY)
    assert ai.next_learning_run(wed_1000) == datetime(2026, 12, 16, 21, 0, tzinfo=NY)
    wed_2200 = datetime(2026, 12, 16, 22, 0, tzinfo=NY)
    assert ai.next_learning_run(wed_2200) == datetime(2026, 12, 17, 21, 0, tzinfo=NY)


def test_next_learning_run_keeps_weekends():
    # unlike the market-bound briefing, chats happen on weekends too
    fri_2200 = datetime(2026, 12, 18, 22, 0, tzinfo=NY)   # Friday night
    assert ai.next_learning_run(fri_2200) == datetime(2026, 12, 19, 21, 0, tzinfo=NY)


# ── digest output parsing ────────────────────────────────────────────

def test_parse_learnings_none_means_unchanged():
    assert ai._parse_learnings("NONE") == []
    assert ai._parse_learnings("  none  ") == []


def test_parse_learnings_reads_bullet_variants():
    items = ai._parse_learnings("- prefers short answers\n• never claims 3-symbol cap\n* checks risk first")
    assert items == ["prefers short answers", "never claims 3-symbol cap", "checks risk first"]


def test_parse_learnings_empty_is_malformed():
    assert ai._parse_learnings("") is None
    assert ai._parse_learnings("   \n  ") is None


# ── run_learning_digest ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_digest_no_new_messages_returns_empty():
    services = _services()
    items, count, changed = await ai.run_learning_digest(services)
    assert (items, count, changed) == ([], 0, False)


@pytest.mark.asyncio
async def test_digest_happy_path_stores_items_and_advances_cursor(monkeypatch):
    services = _services()
    services.store.log_message(OWNER, "user", "always answer in 3 lines")
    services.store.log_message(OWNER, "bot", "Understood.")

    captured = {}

    async def fake_ask(services_arg, question, state_block, **kwargs):
        captured["question"] = question
        return "- Owner prefers answers of 3 lines or fewer"

    monkeypatch.setattr(ai, "ask_advisor", fake_ask)
    items, count, changed = await ai.run_learning_digest(services)

    assert changed is True and count == 2
    assert items == ["Owner prefers answers of 3 lines or fewer"]
    assert [t for _ts, t in services.store.recent_learnings(10)] == items
    assert services.store.get_state("learn_cursor") != "0"
    # transcript + current learnings both fed to the model
    assert "always answer in 3 lines" in captured["question"]
    assert "CURRENT LEARNINGS:" in captured["question"]

    # recursion: second pass sees nothing new
    items2, count2, changed2 = await ai.run_learning_digest(services)
    assert (count2, changed2) == (0, False)


@pytest.mark.asyncio
async def test_digest_none_keeps_existing_and_advances(monkeypatch):
    services = _services()
    services.store.replace_learnings(["existing learning"])
    services.store.log_message(OWNER, "user", "hello")

    async def fake_ask(*args, **kwargs):
        return "NONE"

    monkeypatch.setattr(ai, "ask_advisor", fake_ask)
    items, count, changed = await ai.run_learning_digest(services)

    assert changed is False and count == 1
    assert [t for _ts, t in services.store.recent_learnings(10)] == ["existing learning"]
    assert services.store.get_state("learn_cursor") != "0"  # window consumed


@pytest.mark.asyncio
async def test_digest_malformed_output_keeps_existing_set(monkeypatch):
    services = _services()
    services.store.replace_learnings(["existing learning"])
    services.store.log_message(OWNER, "user", "hello")

    async def fake_ask(*args, **kwargs):
        return "   "  # no usable lines

    monkeypatch.setattr(ai, "ask_advisor", fake_ask)
    items, count, changed = await ai.run_learning_digest(services)

    assert changed is False
    assert [t for _ts, t in services.store.recent_learnings(10)] == ["existing learning"]
    kinds = [k for _t, k, _d in services.store.recent_events(10)]
    assert "learnings_error" in kinds
    assert services.store.get_state("learn_cursor") != "0"  # no re-digest loop


@pytest.mark.asyncio
async def test_digest_recursive_merge_feeds_old_items_back(monkeypatch):
    services = _services()
    services.store.replace_learnings(["old preference that is now stale"])
    services.store.log_message(OWNER, "user", "scratch that — I want long answers now")

    captured = {}

    async def fake_ask(services_arg, question, state_block, **kwargs):
        captured["question"] = question
        return "- Owner prefers long, detailed answers (replaces the old 3-line rule)"

    monkeypatch.setattr(ai, "ask_advisor", fake_ask)
    items, _count, changed = await ai.run_learning_digest(services)

    # the old item was in the prompt so the model could revise it
    assert "old preference that is now stale" in captured["question"]
    assert changed is True
    new_set = [t for _ts, t in services.store.recent_learnings(10)]
    assert new_set == ["Owner prefers long, detailed answers (replaces the old 3-line rule)"]


@pytest.mark.asyncio
async def test_digest_provider_failure_does_not_advance_cursor(monkeypatch):
    services = _services()
    services.store.log_message(OWNER, "user", "hello")

    async def boom(*args, **kwargs):
        raise RuntimeError("model down")

    monkeypatch.setattr(ai, "ask_advisor", boom)
    with pytest.raises(RuntimeError):
        await ai.run_learning_digest(services)
    # window stays unconsumed → retried on the next digest pass
    assert services.store.get_state("learn_cursor") in (None, "", "0")


# ── prompt injection ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_ask_advisor_system_includes_learnings():
    services = _services(ai_key="sk-or-secret", ai_model="test/model")
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    # without learnings: no section
    await ai.ask_advisor(services, "q", "state", transport=httpx.MockTransport(handler))
    assert "LEARNINGS FROM THE OWNER'S CHAT" not in seen["body"]["messages"][0]["content"]

    services.store.replace_learnings(["Owner prefers 3-line answers"])
    await ai.ask_advisor(services, "q", "state", transport=httpx.MockTransport(handler))
    system = seen["body"]["messages"][0]["content"]
    assert "LEARNINGS FROM THE OWNER'S CHAT" in system
    assert "Owner prefers 3-line answers" in system


# ── /learn command ───────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_learn_requires_owner():
    update = _update(uid=999)
    await cmd_learn(update, _context(_services()))
    assert (await _reply_text(update)) == "Not authorized."


@pytest.mark.asyncio
async def test_learn_empty_state_points_at_digest():
    update = _update()
    await cmd_learn(update, _context(_services()))
    text = await _reply_text(update)
    assert "No learnings yet" in text
    assert "21:00 New York" in text


@pytest.mark.asyncio
async def test_learn_lists_stored_items():
    services = _services()
    services.store.replace_learnings(["prefers short answers", "no 3-symbol claims"])
    update = _update()
    await cmd_learn(update, _context(services))
    text = await _reply_text(update)
    assert "Learnings (2):" in text
    assert "• prefers short answers" in text
    assert "• no 3-symbol claims" in text
