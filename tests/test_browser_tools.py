"""Tests for the browser "eyes" tools (engine mocked; real Chromium auto-skips)."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import bot.browser as browser
from bot.config import Settings
from bot.deps import Services, set_services
from bot.storage import Database
from bot.tools import Toolbox

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"fake-png-payload" * 4


def _state() -> browser.PageState:
    return browser.PageState(
        url="https://techslearner2.github.io/ADHITHIYA-AI/astra/",
        title="ASTRA",
        text="Score: 0\nPress Play to start",
        items=[
            {"ref": "e1", "tag": "button", "text": "Play"},
            {"ref": "e2", "tag": "a", "text": "Instructions", "href": "#how"},
        ],
    )


@pytest.fixture(autouse=True)
def _clean_engine():
    yield
    browser._pw = browser._browser = browser._context = browser._page = None


def _tool(browser_enabled: bool = True) -> Toolbox:
    return Toolbox(Settings(openai_api_key="sk-or-test", browser_enabled=browser_enabled))


# ── Schema registration ─────────────────────────────────────────────


def test_browser_tools_are_registered() -> None:
    names = {s["function"]["name"] for s in _tool().schemas()}
    assert {"browser_open", "browser_act", "browser_look"} <= names


def test_browser_tools_hidden_when_disabled() -> None:
    names = {s["function"]["name"] for s in _tool(browser_enabled=False).schemas()}
    assert not any(n.startswith("browser_") for n in names)


def test_browser_act_schema_covers_game_controls() -> None:
    schema = next(s for s in _tool().schemas() if s["function"]["name"] == "browser_act")
    props = schema["function"]["parameters"]["properties"]
    assert set(props) >= {"action", "target", "text", "key", "hold_ms", "x", "y", "amount", "enter"}
    assert "key" in schema["function"]["parameters"]["properties"]["action"]["enum"]


# ── browser_open ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_browser_open_rejects_garbage_url() -> None:
    result = await _tool().execute("browser_open", {"url": "notaurl"})
    assert "http:// or https://" in result


@pytest.mark.asyncio
async def test_browser_open_adds_missing_scheme(monkeypatch) -> None:
    seen: list[str] = []

    async def fake_open(url: str):
        seen.append(url)
        return _state()

    monkeypatch.setattr(browser, "open_url", fake_open)
    result = await _tool().execute("browser_open", {"url": "perchance.org"})
    assert seen == ["https://perchance.org"]
    assert "ASTRA" in result


@pytest.mark.asyncio
async def test_browser_open_reports_blocked_url(monkeypatch) -> None:
    async def fake_open(url: str):
        raise ValueError("Blocked internal hostname.")

    monkeypatch.setattr(browser, "open_url", fake_open)
    result = await _tool().execute("browser_open", {"url": "http://localhost/admin"})
    assert "Cannot open that URL" in result
    assert "Blocked internal hostname" in result


@pytest.mark.asyncio
async def test_browser_open_formats_state_with_items(monkeypatch) -> None:
    async def fake_open(url: str):
        return _state()

    monkeypatch.setattr(browser, "open_url", fake_open)
    result = await _tool().execute("browser_open", {"url": "https://example.com"})
    assert "URL: https://techslearner2.github.io/ADHITHIYA-AI/astra/" in result
    assert "e1 button" in result and "Play" in result
    assert "e2 a" in result and "#how" in result
    assert "interactive items" in result


# ── browser_act ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_browser_act_rejects_unknown_action() -> None:
    result = await _tool().execute("browser_act", {"action": "teleport"})
    assert "Unknown action" in result
    assert "click" in result and "reset" in result


@pytest.mark.asyncio
async def test_browser_act_without_open_page_explains(monkeypatch) -> None:
    result = await _tool().execute("browser_act", {"action": "state"})
    assert "browser_open first" in result


@pytest.mark.asyncio
async def test_browser_act_reset_without_page_is_safe() -> None:
    result = await _tool().execute("browser_act", {"action": "reset"})
    assert "reset" in result.lower()


@pytest.mark.asyncio
async def test_browser_act_dispatches_and_formats(monkeypatch) -> None:
    seen: dict = {}

    async def fake_act(action: str, **kwargs):
        seen["action"] = action
        seen.update(kwargs)
        return _state(), ""

    monkeypatch.setattr(browser, "act", fake_act)
    result = await _tool().execute(
        "browser_act",
        {"action": "click", "target": "Play", "x": 640, "y": 360},
    )
    assert seen["action"] == "click"
    assert seen["target"] == "Play"
    assert seen["x"] == 640 and seen["y"] == 360
    assert "Score: 0" in result


@pytest.mark.asyncio
async def test_browser_act_passes_game_key_params(monkeypatch) -> None:
    seen: dict = {}

    async def fake_act(action: str, **kwargs):
        seen["action"] = action
        seen.update(kwargs)
        return _state(), ""

    monkeypatch.setattr(browser, "act", fake_act)
    await _tool().execute(
        "browser_act", {"action": "key", "key": "ArrowLeft", "hold_ms": 300}
    )
    assert seen == {**seen, "action": "key", "key": "ArrowLeft", "hold_ms": 300}


# ── browser_look ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_browser_look_sends_screenshot_and_returns_vision(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(browser, "screenshot", _async_png)
    set_services(
        Services(
            settings=Settings(openai_api_key="sk-or-test"),
            db=Database(tmp_path / "bot.db"),
            ai=SimpleNamespace(chat=AsyncMock(return_value="A neon snake game, score 42.")),
        )
    )
    sent: list[tuple[str, str, bytes]] = []

    async def fake_send(path: str, filename: str) -> None:
        sent.append((path, filename, Path(path).read_bytes()))

    result = await _tool().execute("browser_look", {"question": "score?"}, send_document=fake_send)
    assert "sent to the user" in result
    assert "Vision: A neon snake game, score 42." in result
    assert len(sent) == 1
    path, filename, payload = sent[0]
    assert filename.startswith("screen_") and filename.endswith(".png")
    assert payload == PNG_BYTES
    assert not Path(path).exists(), "temp screenshot must be cleaned up"


@pytest.mark.asyncio
async def test_browser_look_share_false_stays_silent(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(browser, "screenshot", _async_png)
    set_services(
        Services(
            settings=Settings(openai_api_key="sk-or-test"),
            db=Database(tmp_path / "bot.db"),
            ai=SimpleNamespace(chat=AsyncMock(return_value="A login form.")),
        )
    )
    sent: list[str] = []

    async def fake_send(path: str, filename: str) -> None:  # noqa: ARG001
        sent.append(filename)

    result = await _tool().execute(
        "browser_look", {"share": False}, send_document=fake_send
    )
    assert sent == []
    assert "not shared" in result
    assert "Vision: A login form." in result


async def _async_png() -> bytes:
    return PNG_BYTES


# ── Disabled runtime guard ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_disabled_runtime_messages() -> None:
    tb = _tool(browser_enabled=False)
    assert "disabled" in (await tb.execute("browser_open", {"url": "https://x.com"})).lower()
    assert "disabled" in (await tb.execute("browser_act", {"action": "click"})).lower()
    assert "disabled" in (await tb.execute("browser_look", {})).lower()


# ── Real engine (skipped where Chromium is not installed) ───────────


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_real_engine_opens_clicks_and_screenshots() -> None:
    try:
        page = await browser._ensure_page()
    except browser.BrowserError as exc:
        pytest.skip(f"browser engine unavailable: {exc}")
    try:
        await page.goto(
            "data:text/html,"
            "<html><head><title>EyesOK</title></head>"
            "<body><h1>Astra</h1><button>Play</button><a href='page2'>Instructions</a></body></html>"
        )
        state = await browser._dump(page)
        assert state.title == "EyesOK"
        texts = {i.get("text") for i in state.items}
        assert {"Play", "Instructions"} <= texts

        # Click by text through the full act() path, then verify via a fresh dump.
        act_state, _note = await browser.act("click", target="Play")
        assert act_state is not None and act_state.title == "EyesOK"

        png = await browser.screenshot()
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
    finally:
        await browser.shutdown()
