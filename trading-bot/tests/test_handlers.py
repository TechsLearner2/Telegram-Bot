from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tradebot import handlers
from tradebot.config import Settings
from tradebot.store import Store

OWNER = 7


def _update(uid: int = OWNER):
    message = SimpleNamespace(
        reply_text=AsyncMock(),
        chat=SimpleNamespace(send_action=AsyncMock()),
    )
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid, username="owner", first_name="Owner"),
        effective_message=message,
        effective_chat=SimpleNamespace(id=uid, type="private"),
        callback_query=None,
    )


def _context(services, args=None):
    return SimpleNamespace(bot_data={"services": services}, args=args or [])


class Client:
    """Minimal fake for the read-only commands."""

    def balance(self):
        return 10_000.0

    def positions(self):
        return {"AAPL": 3.0}

    def open_orders(self):
        return []

    def bars(self, symbol, timespan, count):
        # 80-bar wave — enough for the default SMA(20/50) backtest
        closes = [100.0 - i for i in range(40)] + [60.0 + i for i in range(40)]
        return [
            {"time": i, "open": c, "high": c, "low": c, "close": c, "volume": 1}
            for i, c in enumerate(closes)
        ]


def _services(**settings_overrides):
    base = dict(
        telegram_token="t",
        owner_id=OWNER,
        webull_app_key="k",
        webull_app_secret="s",
        region="us",
        sandbox_host="api.sandbox.webull.com",
    )
    base.update(settings_overrides)
    return SimpleNamespace(
        settings=Settings(**base),
        client=Client(),
        store=Store(":memory:"),
        executor=SimpleNamespace(stop=lambda: None),
    )


async def _reply_text(update):
    update.effective_message.reply_text.assert_awaited()
    return update.effective_message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_non_owner_is_denied():
    services = _services()
    update = _update(uid=999)
    await handlers.cmd_status(update, _context(services))
    text = await _reply_text(update)
    assert text == "Not authorized."


@pytest.mark.asyncio
async def test_status_reports_sandbox_and_kill_state():
    services = _services()
    update = _update()
    await handlers.cmd_status(update, _context(services))
    text = await _reply_text(update)
    assert "SANDBOX" in text
    assert "Kill switch: 'off" not in text and "Kill switch: off" in text
    assert "SMA(20/50)" in text
    assert "AAPL" in text


@pytest.mark.asyncio
async def test_positions_listing():
    services = _services()
    update = _update()
    await handlers.cmd_positions(update, _context(services))
    text = await _reply_text(update)
    assert "AAPL" in text and "3" in text


@pytest.mark.asyncio
async def test_kill_and_resume_roundtrip():
    services = _services()
    assert not services.store.killed

    update = _update()
    await handlers.cmd_kill(update, _context(services))
    assert services.store.killed
    assert "Kill switch ENGAGED" in await _reply_text(update)
    assert any(kind == "kill" for _, kind, _ in services.store.recent_events(10))

    update = _update()
    await handlers.cmd_resume(update, _context(services))
    assert not services.store.killed
    assert "cleared" in await _reply_text(update)


@pytest.mark.asyncio
async def test_log_reads_recent_events():
    services = _services()
    services.store.log_event("boot", "started")
    update = _update()
    await handlers.cmd_log(update, _context(services, args=["5"]))
    text = await _reply_text(update)
    assert "boot" in text and "started" in text


@pytest.mark.asyncio
async def test_backtest_reports_stats():
    services = _services()
    update = _update()
    await handlers.cmd_backtest(update, _context(services, args=["aapl"]))
    text = await _reply_text(update)
    assert "Backtest AAPL" in text
    assert "Trades:" in text and "Max drawdown" in text


@pytest.mark.asyncio
async def test_backtest_usage_and_param_validation():
    services = _services()
    update = _update()
    await handlers.cmd_backtest(update, _context(services, args=[]))
    assert "Usage" in await _reply_text(update)

    update = _update()
    await handlers.cmd_backtest(update, _context(services, args=["AAPL", "50", "20"]))
    assert "fast must be < slow" in await _reply_text(update)


@pytest.mark.asyncio
async def test_help_lists_commands_and_sandbox():
    services = _services()
    update = _update()
    await handlers.cmd_help(update, _context(services))
    text = await _reply_text(update)
    assert "/kill" in text and "/backtest" in text and "SANDBOX" in text
