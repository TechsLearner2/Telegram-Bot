"""Plain-message AI advisor: access gates, live state, brain, robustness."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from tradebot import ai
from tradebot.config import Settings
from tradebot.store import Store

OWNER = 7
GUEST = 999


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


@pytest.mark.asyncio
async def test_non_owner_is_denied_when_lock_off():
    services = _services(ai_key="sk-test")  # no passcode → owner-only
    update = _update(uid=GUEST, text="hello?")
    await ai.text_message(update, _context(services))
    assert (await _reply_text(update)) == "Not authorized."


@pytest.mark.asyncio
async def test_unconfigured_replies_not_configured_without_any_work(monkeypatch):
    services = _services(ai_key="")
    build = AsyncMock()
    ask = AsyncMock()
    monkeypatch.setattr(ai, "build_state_block", build)
    monkeypatch.setattr(ai, "ask_advisor", ask)
    update = _update(text="what now?")
    await ai.text_message(update, _context(services))
    text = await _reply_text(update)
    assert "not configured" in text
    build.assert_not_awaited()
    ask.assert_not_awaited()


@pytest.mark.asyncio
async def test_success_forwards_answer_and_live_state(monkeypatch):
    services = _services(ai_key="sk-test")
    services.store.log_event("boot", "sandbox region=us")
    captured = {}

    async def fake_ask(services_arg, question, state_block, **kwargs):
        captured["question"] = question
        captured["state"] = state_block
        return "Keep an eye on the NVDA cross; nothing actionable."

    monkeypatch.setattr(ai, "ask_advisor", fake_ask)
    update = _update(text="is NVDA risky here?")
    await ai.text_message(update, _context(services))
    text = await _reply_text(update)

    assert text == "Keep an eye on the NVDA cross; nothing actionable."
    assert captured["question"] == "is NVDA risky here?"
    state = captured["state"]
    assert "LIVE STATE" in state
    assert "10,000.00" in state
    assert "AAPL x3" in state
    assert "EMA(9/21) pullback" in state
    assert "Signal AAPL:" in state
    assert "Kill switch: off" in state
    assert "[boot]" in state


@pytest.mark.asyncio
async def test_executor_is_never_touched_and_question_is_audited(monkeypatch):
    services = _services(ai_key="sk-test")
    monkeypatch.setattr(ai, "ask_advisor", AsyncMock(return_value="ok"))
    update = _update(text="question")
    await ai.text_message(update, _context(services))
    assert services.executor.mock_calls == []
    kinds = [kind for _ts, kind, _detail in services.store.recent_events(10)]
    assert kinds == ["ai"]


@pytest.mark.asyncio
async def test_cooldown_notifies_instead_of_dropping_bursts(monkeypatch):
    services = _services(ai_key="sk-test", ai_cooldown_seconds=60.0)
    ask = AsyncMock(return_value="ok")
    monkeypatch.setattr(ai, "ask_advisor", ask)

    first = _update(text="one")
    await ai.text_message(first, _context(services))
    assert first.effective_message.reply_text.await_count == 1

    # burst message gets a visible wait-notice (never a silent drop) and
    # still must not reach the model
    second = _update(text="two")
    await ai.text_message(second, _context(services))
    second.effective_message.reply_text.assert_awaited()
    notice = second.effective_message.reply_text.await_args.args[0]
    assert "try again in" in notice and "One question at a time" in notice
    assert ask.await_count == 1


@pytest.mark.asyncio
async def test_unlocked_guest_can_chat_but_stranger_cannot(monkeypatch):
    services = _services(ai_key="sk-test", bot_passcode="secret-code")
    services.store.authorize_user(GUEST, __import__("hashlib").sha256(b"secret-code").hexdigest())
    monkeypatch.setattr(ai, "ask_advisor", AsyncMock(return_value="guest answer"))

    update = _update(uid=GUEST, text="how is the market?")
    await ai.text_message(update, _context(services))
    assert (await _reply_text(update)) == "guest answer"

    stranger = _update(uid=555, text="let me in")
    await ai.text_message(stranger, _context(services))
    assert (await _reply_text(stranger)) == "Not authorized."


@pytest.mark.asyncio
async def test_provider_failure_replies_gracefully(monkeypatch):
    services = _services(ai_key="sk-test")

    async def boom(*args, **kwargs):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(ai, "ask_advisor", boom)
    update = _update(text="q")
    await ai.text_message(update, _context(services))
    text = await _reply_text(update)
    assert text.startswith("🤖 AI request failed")
    assert "connection refused" in text


@pytest.mark.asyncio
async def test_http_status_failure_replies_with_hint(monkeypatch):
    services = _services(ai_key="sk-test")
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    response = httpx.Response(401, request=request)

    async def unauthorized(*args, **kwargs):
        raise httpx.HTTPStatusError("401", request=request, response=response)

    monkeypatch.setattr(ai, "ask_advisor", unauthorized)
    update = _update(text="q")
    await ai.text_message(update, _context(services))
    text = await _reply_text(update)
    assert "HTTP 401" in text
    assert "AI_KEY" in text


@pytest.mark.asyncio
async def test_hung_state_gathering_times_out_with_visible_reply(monkeypatch):
    services = _services(ai_key="sk-test")

    async def hang(*args, **kwargs):
        await __import__("asyncio").sleep(5)

    monkeypatch.setattr(ai, "build_state_block", hang)
    monkeypatch.setattr(ai, "STATE_TIMEOUT_SECONDS", 0.01)
    update = _update(text="q")
    await ai.text_message(update, _context(services))
    text = await _reply_text(update)
    assert "timed out" in text


def test_system_prompt_hard_rule_is_advisory_only():
    prompt = ai.SYSTEM_PROMPT
    assert "ADVISE ONLY" in prompt
    assert "kill switch" in prompt
    assert "will not act on your reply" in prompt


def test_trading_brain_is_loaded_and_bounded():
    brain = ai.trading_brain()
    assert brain, "TRADING_BRAIN.md must load"
    assert "EMA(9/21) pullback" in brain
    assert "whipsaw" in brain
    assert "expectancy" in brain
    assert len(brain) <= ai._BRAIN_CAP
    combined = ai.system_prompt()
    assert "TRADING KNOWLEDGE BASE" in combined
    assert "ADVISE ONLY" in combined


@pytest.mark.asyncio
async def test_ask_advisor_posts_brain_and_parses_answer():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": "  Hold.  "}}]}
        )

    services = _services(ai_key="sk-or-secret", ai_model="test/model")
    answer = await ai.ask_advisor(
        services, "should I worry?", "LIVE STATE — fake",
        transport=httpx.MockTransport(handler),
    )

    assert answer == "Hold."
    assert seen["url"].endswith("/chat/completions")
    assert seen["auth"] == "Bearer sk-or-secret"
    body = seen["body"]
    assert body["model"] == "test/model"
    assert body["max_tokens"] >= 1600
    system_msg = body["messages"][0]
    assert system_msg["role"] == "system"
    assert "ADVISE ONLY" in system_msg["content"]
    assert "TRADING KNOWLEDGE BASE" in system_msg["content"]
    user_msg = body["messages"][1]
    assert "LIVE STATE — fake" in user_msg["content"]
    assert "OWNER QUESTION: should I worry?" in user_msg["content"]


@pytest.mark.asyncio
async def test_ask_advisor_http_error_propagates_for_handler():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "rate limited"})

    services = _services(ai_key="sk-test")
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        await ai.ask_advisor(services, "q", "state", transport=httpx.MockTransport(handler))
    assert excinfo.value.response.status_code == 429


@pytest.mark.asyncio
async def test_ask_advisor_retries_once_on_empty_content():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(
                200, json={"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Recovered answer"}, "finish_reason": "stop"}]}
        )

    services = _services(ai_key="sk-test")
    answer = await ai.ask_advisor(services, "q", "state", transport=httpx.MockTransport(handler))
    assert answer == "Recovered answer"
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_ask_advisor_raises_descriptive_error_when_always_empty():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        body = json.loads(request.content)
        assert body["max_tokens"] >= 1600
        return httpx.Response(
            200, json={"choices": [{"message": {"content": None}, "finish_reason": "length"}]}
        )

    services = _services(ai_key="sk-test", ai_model="some/free-model")
    with pytest.raises(RuntimeError) as excinfo:
        await ai.ask_advisor(services, "q", "state", transport=httpx.MockTransport(handler))
    message = str(excinfo.value)
    assert "no text" in message
    assert "finish_reason=length" in message
    assert "AI_MODEL" in message
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_build_state_block_reports_kill_switch_and_degrades_gracefully():
    services = _services(ai_key="sk-test")
    services.store.set_kill(True)
    services.store.log_event("kill", "kill switch engaged via /kill")

    def broken_balance():
        raise RuntimeError("api down")

    services.client.balance = broken_balance
    block = await ai.build_state_block(services)

    assert "Equity: unavailable (api down)" in block
    assert "Kill switch: ACTIVE" in block
    assert "Positions: AAPL x3" in block
    assert "Signal NVDA:" in block
    assert "[kill]" in block


# ── /research + web-search plugin (ADHITHIYA pattern) ────────

@pytest.mark.asyncio
async def test_web_search_payload_attached_when_enabled():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "found it"}}]})

    services = _services(ai_key="sk-test", ai_web_search=True)
    answer = await ai.ask_advisor(
        services, "q", "state", transport=httpx.MockTransport(handler)
    )
    assert answer == "found it"
    assert seen["body"]["plugins"] == [{"type": "web", "max_search_results": 4}]


@pytest.mark.asyncio
async def test_plain_answers_omit_plugins_when_disabled():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "plain"}}]})

    services = _services(ai_key="sk-test")  # AI_WEB_SEARCH off (default)
    await ai.ask_advisor(services, "q", "state", transport=httpx.MockTransport(handler))
    assert "plugins" not in seen["body"]


@pytest.mark.asyncio
async def test_researcher_raises_descriptive_400_hint():
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["plugins"], "research must attach web plugin"
        return httpx.Response(400, json={"error": {"message": "no web here"}})

    services = _services(ai_key="sk-test")
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        await ai.researcher(services, "q", "state", transport=httpx.MockTransport(handler))
    assert excinfo.value.response.status_code == 400
    assert "web-search plugin" in str(excinfo.value)
    assert "AI_WEB_SEARCH" in str(excinfo.value)


@pytest.mark.asyncio
async def test_cmd_research_success(monkeypatch):
    services = _services(ai_key="sk-test", ai_web_search=True)
    services.store.log_event("boot", "x")
    captured = {}

    async def fake_researcher(services_arg, question, state_block, **kwargs):
        captured["question"] = question
        return "Researched answer with sources."

    monkeypatch.setattr(ai, "researcher", fake_researcher)
    update = _update(text="/research what is driving chips?")
    ctx = _context(services, ["what", "is", "driving", "chips?"])
    await ai.cmd_research(update, ctx)

    text = await _reply_text(update)
    assert text == "Researched answer with sources."
    assert captured["question"] == "what is driving chips?"
    kinds = [kind for _ts, kind, _detail in services.store.recent_events(10)]
    assert "research" in kinds
    assert services.executor.mock_calls == []


@pytest.mark.asyncio
async def test_cmd_research_empty_query_usage_hint():
    services = _services(ai_key="sk-test", ai_web_search=True)
    update = _update(text="/research")
    await ai.cmd_research(update, _context(services, []))
    text = await _reply_text(update)
    assert "Usage: /research" in text


@pytest.mark.asyncio
async def test_cmd_research_disabled_web_hint(monkeypatch):
    services = _services(ai_key="sk-test")  # web search OFF
    researcher = AsyncMock()
    monkeypatch.setattr(ai, "researcher", researcher)
    update = _update(text="/research q")
    await ai.cmd_research(update, _context(services, ["q"]))
    text = await _reply_text(update)
    assert "AI_WEB_SEARCH=1" in text
    researcher.assert_not_awaited()


@pytest.mark.asyncio
async def test_cmd_research_unconfigured(monkeypatch):
    services = _services(ai_key="")
    researcher = AsyncMock()
    monkeypatch.setattr(ai, "researcher", researcher)
    update = _update(text="/research q")
    await ai.cmd_research(update, _context(services, ["q"]))
    text = await _reply_text(update)
    assert "not configured" in text
    researcher.assert_not_awaited()


@pytest.mark.asyncio
async def test_cmd_research_denied_for_stranger_when_lock_off():
    services = _services(ai_key="sk-test", ai_web_search=True)  # lock off → owner only
    update = _update(uid=GUEST, text="/research q")
    await ai.cmd_research(update, _context(services, ["q"]))
    assert (await _reply_text(update)) == "Not authorized."


# ── on-demand ticker analysis (unlimited stocks) ────────────

def test_extract_tickers_variants():
    assert ai.extract_tickers("analyze tsla for me") == ["TSLA"]          # keyword form
    assert ai.extract_tickers("what about $NVDA?") == ["NVDA"]            # $ form
    assert ai.extract_tickers("TSLA looks ready") == ["TSLA"]             # bare uppercase
    assert ai.extract_tickers("check AAPL and MSFT") == ["AAPL", "MSFT"]  # keyword + bare
    assert ai.extract_tickers("THE MARKET IS GOOD") == []                 # prose noise
    assert ai.extract_tickers("what should I check today?") == []         # stopword AFTER keyword
    # bare-uppercase path caps at 4 and needs length >= 3 (len-2 prose skipped)
    assert len(ai.extract_tickers("TSLA AMD NVDA AAPL MSFT META NFLX")) == 4
    assert ai.extract_tickers("IS IT OK") == []


@pytest.mark.asyncio
async def test_build_ticker_block_includes_live_signal():
    services = _services(ai_key="sk-test")
    block = await ai.build_ticker_block(services, "analyze TSLA")
    assert "ON-DEMAND TICKER ANALYSIS" in block
    assert "- TSLA:" in block
    assert "→ " in block  # action arrow
    # no tickers mentioned → no block at all
    assert await ai.build_ticker_block(services, "how is my portfolio?") == ""


@pytest.mark.asyncio
async def test_text_message_appends_on_demand_block(monkeypatch):
    services = _services(ai_key="sk-test")
    captured = {}

    async def fake_ask(services_arg, question, state_block, **kwargs):
        captured["state"] = state_block
        return "ok"

    monkeypatch.setattr(ai, "ask_advisor", fake_ask)
    update = _update(text="analyze TSLA for me")
    await ai.text_message(update, _context(services))
    assert "ON-DEMAND TICKER ANALYSIS" in captured["state"]
    assert "- TSLA:" in captured["state"]


@pytest.mark.asyncio
async def test_text_message_without_tickers_has_no_on_demand_block(monkeypatch):
    services = _services(ai_key="sk-test")
    captured = {}

    async def fake_ask(services_arg, question, state_block, **kwargs):
        captured["state"] = state_block
        return "ok"

    monkeypatch.setattr(ai, "ask_advisor", fake_ask)
    update = _update(text="how is my portfolio doing today?")
    await ai.text_message(update, _context(services))
    assert "ON-DEMAND TICKER ANALYSIS" not in captured["state"]


@pytest.mark.asyncio
async def test_state_block_follows_runtime_universe():
    """The AI must analyze the /addsym–/watchlist universe, not the boot list."""
    services = _services(ai_key="sk-test")
    services.store.set_symbols(["TSLA"])
    block = await ai.build_state_block(services)
    assert "symbols: TSLA" in block
    assert "- Signal TSLA:" in block
    assert "NVDA" not in block          # boot default is NOT in the runtime list
    assert "MSFT" not in block


@pytest.mark.asyncio
async def test_state_block_follows_active_strategy():
    services = _services()
    services.store.set_state("strategy", "ema_pullback")
    block = await ai.build_state_block(services)
    assert "EMA(9/21) pullback" in block            # label follows /strategy
    assert "EMA9=" in block and "EMA21=" in block   # param text follows too
    assert "SMA(20/50)" not in block
    assert "Signal AAPL:" in block


def test_system_prompt_forbids_fixed_symbol_claims():
    """Regression: the advisor told the owner only AAPL/MSFT/NVDA were
    permitted — /addsym allows any ticker up to max_universe (20)."""
    prompt = ai.system_prompt()
    assert "/addsym" in prompt
    assert "NEVER tell the owner that only a fixed set" in prompt


# ── chat log recording + follow-up memory ────────────────────────────


@pytest.mark.asyncio
async def test_text_message_records_user_and_bot_rows(monkeypatch):
    services = _services(ai_key="sk-test", ai_cooldown_seconds=0.0)
    monkeypatch.setattr(ai, "ask_advisor", AsyncMock(return_value="Answer text."))
    update = _update(text="why is it HOLD?")
    await ai.text_message(update, _context(services))

    text = await _reply_text(update)
    assert text == "Answer text."
    rows = services.store.recent_messages(10)
    assert len(rows) == 2
    assert rows[0][2] == "user" and rows[0][3] == "why is it HOLD?"
    assert rows[1][2] == "bot" and rows[1][3] == "Answer text."


@pytest.mark.asyncio
async def test_text_message_passes_prior_thread_as_history(monkeypatch):
    services = _services(ai_key="sk-test", ai_cooldown_seconds=0.0)
    captured = {}

    async def fake_ask(services_arg, question, state_block, **kwargs):
        captured["history"] = kwargs.get("history", "")
        return "Because no dip yet."

    monkeypatch.setattr(ai, "ask_advisor", fake_ask)

    await ai.text_message(_update(text="why HOLD?"), _context(services))
    first_history = captured["history"]
    assert first_history == ""  # nothing logged yet at snapshot time

    await ai.text_message(_update(text="and when?"), _context(services))
    second_history = captured["history"]
    assert "why HOLD?" in second_history       # prior owner message
    assert "Because no dip yet." in second_history  # prior bot reply
    assert "and when?" not in second_history   # snapshot precedes logging


@pytest.mark.asyncio
async def test_failed_ai_reply_is_still_logged_as_bot_row(monkeypatch):
    services = _services(ai_key="sk-test", ai_cooldown_seconds=0.0)

    async def boom(*args, **kwargs):
        raise RuntimeError("model down")

    monkeypatch.setattr(ai, "ask_advisor", boom)
    update = _update(text="hello?")
    await ai.text_message(update, _context(services))
    text = await _reply_text(update)
    assert "AI request failed" in text
    rows = services.store.recent_messages(10)
    assert rows[-1][2] == "bot"
    assert "AI request failed" in rows[-1][3]


@pytest.mark.asyncio
async def test_ask_advisor_injects_history_section():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}}]}
        )

    services = _services(ai_key="sk-or-secret", ai_model="test/model")
    await ai.ask_advisor(
        services,
        "and now?",
        "LIVE STATE — fake",
        history="Owner: why HOLD?\nBot: No dip yet.",
        transport=httpx.MockTransport(handler),
    )
    content = seen["body"]["messages"][1]["content"]
    assert "RECENT CONVERSATION" in content
    assert "Owner: why HOLD?" in content
    assert "No dip yet." in content
    assert "OWNER QUESTION: and now?" in content

    # without history the section must be absent
    await ai.ask_advisor(
        services, "q", "state", transport=httpx.MockTransport(handler)
    )
    assert "RECENT CONVERSATION" not in seen["body"]["messages"][1]["content"]


@pytest.mark.asyncio
async def test_ask_advisor_doubles_max_tokens_when_truncated():
    """finish_reason=length → the retry gets 3200 tokens, not 1600."""
    seen_max = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_max.append(json.loads(request.content)["max_tokens"])
        if len(seen_max) == 1:
            return httpx.Response(
                200, json={"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Recovered."}, "finish_reason": "stop"}]}
        )

    services = _services(ai_key="sk-test")
    answer = await ai.ask_advisor(services, "q", "state", transport=httpx.MockTransport(handler))
    assert answer == "Recovered."
    assert seen_max == [1600, 3200]


@pytest.mark.asyncio
async def test_ask_advisor_keeps_max_tokens_when_empty_for_other_reasons():
    seen_max = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_max.append(json.loads(request.content)["max_tokens"])
        if len(seen_max) == 1:
            return httpx.Response(
                200, json={"choices": [{"message": {"content": ""}, "finish_reason": "stop"}]}
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
        )

    services = _services(ai_key="sk-test")
    answer = await ai.ask_advisor(services, "q", "state", transport=httpx.MockTransport(handler))
    assert answer == "ok"
    assert seen_max == [1600, 1600]
