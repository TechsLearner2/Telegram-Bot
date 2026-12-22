"""Auto-research trigger, briefing schedule & state-line additions (task-25)."""
from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from zoneinfo import ZoneInfo

from tradebot import ai
from tradebot.config import Settings
from tradebot.store import Store

OWNER = 7
NY = ZoneInfo("America/New_York")


def _update(uid: int = OWNER, text: str | None = None):
    message = SimpleNamespace(
        text=text,
        reply_text=AsyncMock(),
        delete=AsyncMock(),
        chat=SimpleNamespace(send_action=AsyncMock()),
    )
    return SimpleNamespace(
        effective_user=SimpleNamespace(
            id=uid, username="owner", first_name="Owner", full_name="Owner",
            language_code="en",
        ),
        effective_message=message,
        effective_chat=SimpleNamespace(id=uid, type="private"),
        callback_query=None,
    )


def _context(services, args=None):
    return SimpleNamespace(bot_data={"services": services}, args=args or [])


class Client:
    def balance(self):
        return 10_000.0

    def positions(self):
        return {"AAPL": 3.0}

    def open_orders(self):
        return []

    def bars(self, symbol, timespan, count):
        closes = [100.0 - i for i in range(40)] + [60.0 + i for i in range(40)]
        return [
            {"time": i, "open": c, "high": c, "low": c, "close": c, "volume": 1}
            for i, c in enumerate(closes)
        ]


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
        client=Client(),
        store=Store(":memory:"),
        executor=MagicMock(),
    )


async def _reply_text(update):
    update.effective_message.reply_text.assert_awaited()
    return update.effective_message.reply_text.await_args.args[0]


# ── state block additions ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_state_block_has_time_patterns_and_ml_lines():
    services = _services(ai_key="sk-test")
    block = await ai.build_state_block(services)
    assert "- Time:" in block
    assert "New York" in block
    assert "UTC" in block
    assert "- Patterns AAPL:" in block
    assert "- ML AAPL: P(up)=" in block
    assert "walk-forward acc" in block


@pytest.mark.asyncio
async def test_state_block_survives_missing_patterns():
    # client bars without high/low/volume must not break the state block
    services = _services(ai_key="sk-test")

    def bare_bars(symbol, timespan, count):
        # oscillating ramp: mixed up/down labels so the model is trainable
        return [
            {"close": 100.0 + i * 0.1 + (0.6 if i % 2 else -0.6)}
            for i in range(80)
        ]

    services.client.bars = bare_bars
    block = await ai.build_state_block(services)
    assert "Signal AAPL:" in block
    assert "- Time:" in block
    # ML falls back to zero volumes and still runs
    assert "- ML AAPL: P(up)=" in block


# ── next_briefing_run schedule ───────────────────────────────────────

def test_next_briefing_run_same_day_before_eight():
    wed_0700 = datetime(2026, 12, 16, 7, 0, tzinfo=NY)   # Wednesday
    assert ai.next_briefing_run(wed_0700) == datetime(2026, 12, 16, 8, 0, tzinfo=NY)


def test_next_briefing_run_after_eight_rolls_to_tomorrow():
    wed_0900 = datetime(2026, 12, 16, 9, 0, tzinfo=NY)
    assert ai.next_briefing_run(wed_0900) == datetime(2026, 12, 17, 8, 0, tzinfo=NY)


def test_next_briefing_run_friday_evening_skips_weekend():
    fri_1700 = datetime(2026, 12, 18, 17, 0, tzinfo=NY)  # Friday
    assert ai.next_briefing_run(fri_1700) == datetime(2026, 12, 21, 8, 0, tzinfo=NY)


def test_next_briefing_run_weekend_rolls_to_monday():
    sat = datetime(2026, 12, 19, 10, 0, tzinfo=NY)       # Saturday
    sun = datetime(2026, 12, 20, 10, 0, tzinfo=NY)       # Sunday
    assert ai.next_briefing_run(sat) == datetime(2026, 12, 21, 8, 0, tzinfo=NY)
    assert ai.next_briefing_run(sun) == datetime(2026, 12, 21, 8, 0, tzinfo=NY)


# ── maybe_autoresearch guards ────────────────────────────────────────

@pytest.mark.asyncio
async def test_autoresearch_skipped_without_ai_key(monkeypatch):
    services = _services(ai_key="")
    researcher_calls = []

    async def fake_researcher(*args, **kwargs):
        researcher_calls.append(args)
        return "DD"

    monkeypatch.setattr(ai, "researcher", fake_researcher)
    sent = []

    async def send(text):
        sent.append(text)

    await ai.maybe_autoresearch(services, "AAPL", 3.5, send=send)
    assert not researcher_calls and not sent


@pytest.mark.asyncio
async def test_autoresearch_skipped_when_toggle_off(monkeypatch):
    services = _services(ai_key="sk-test", autoresearch=False)
    services.store.set_state("autoresearch", "0")
    researcher_calls = []

    async def fake_researcher(*args, **kwargs):
        researcher_calls.append(args)
        return "DD"

    monkeypatch.setattr(ai, "researcher", fake_researcher)
    sent = []

    async def send(text):
        sent.append(text)

    await ai.maybe_autoresearch(services, "AAPL", 3.5, send=send)
    assert not researcher_calls and not sent
    kinds = [k for _t, k, _d in services.store.recent_events(10)]
    assert "autoresearch" in kinds  # the skip itself is logged


@pytest.mark.asyncio
async def test_autoresearch_fires_once_then_global_cooldown(monkeypatch):
    services = _services(ai_key="sk-test", autoresearch=True)
    researcher_calls = []

    async def fake_researcher(services_arg, question, state_block, **kwargs):
        assert hasattr(services_arg, "settings"), "must pass services, not ai_key"
        researcher_calls.append(question)
        return "Deep dive text."

    monkeypatch.setattr(ai, "researcher", fake_researcher)
    sent = []

    async def send(text):
        sent.append(text)

    await ai.maybe_autoresearch(services, "AAPL", 3.5, send=send)
    assert len(sent) == 1
    assert "Auto-research AAPL" in sent[0]
    assert "Deep dive text." in sent[0]
    assert researcher_calls and "AAPL" in researcher_calls[0]

    # same symbol again → per-day cooldown (state stamped before awaits)
    await ai.maybe_autoresearch(services, "AAPL", 4.1, send=send)
    assert len(sent) == 1

    # different symbol → global 30-minute quiet period still blocks
    await ai.maybe_autoresearch(services, "MSFT", 5.0, send=send)
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_autoresearch_skipped_while_ai_busy(monkeypatch):
    services = _services(ai_key="sk-test")
    services.store.set_state("_state", json.dumps({"_ai_busy": 1}))
    researcher_calls = []

    async def fake_researcher(*args, **kwargs):
        researcher_calls.append(args)
        return "DD"

    monkeypatch.setattr(ai, "researcher", fake_researcher)
    sent = []

    async def send(text):
        sent.append(text)

    await ai.maybe_autoresearch(services, "AAPL", 3.5, send=send)
    assert not researcher_calls and not sent


@pytest.mark.asyncio
async def test_autoresearch_failure_is_logged_not_raised(monkeypatch):
    services = _services(ai_key="sk-test")

    async def boom(*args, **kwargs):
        raise RuntimeError("model down")

    monkeypatch.setattr(ai, "researcher", boom)
    sent = []

    async def send(text):
        sent.append(text)

    await ai.maybe_autoresearch(services, "NVDA", 3.5, send=send)  # must not raise
    assert not sent
    kinds = [k for _t, k, _d in services.store.recent_events(20)]
    assert "autoresearch_error" in kinds


# ── briefing run text ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_run_briefing_uses_watchlist_context(monkeypatch):
    services = _services(ai_key="sk-test")
    services.store.set_symbols(["AAPL", "MSFT"])
    captured = {}

    async def fake_researcher(services_arg, question, state_block, **kwargs):
        # regression: production used to pass ai_key here (crashed the brief)
        assert hasattr(services_arg, "settings"), "must pass services, not ai_key"
        captured["question"] = question
        return "Bullish pre-market."

    monkeypatch.setattr(ai, "researcher", fake_researcher)
    text = await ai.run_briefing(services)
    assert text == "Bullish pre-market."
    assert "pre-market research brief" in captured["question"]
    assert "AAPL" in captured["question"]
    assert "09:30 New York" in captured["question"]


@pytest.mark.asyncio
async def test_state_block_shows_universe_capacity():
    services = _services(ai_key="sk-test")
    block = await ai.build_state_block(services)
    # 3 default symbols of a 20 cap, with the add command spelled out
    assert "3/20" in block
    assert "/addsym adds any ticker" in block
    assert "AAPL, MSFT, NVDA" in block
