from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from tradebot import handlers
from tradebot.config import Settings
from tradebot.executor import TradingExecutor
from tradebot.store import Store


class FakeMoomooClient:
    provider = "moomoo"

    def __init__(self):
        self.previewed = []
        self.placed = []

    def preview(self, orders):
        self.previewed.append(orders)
        return True, {"ret_code": 0, "ret_msg": "preflight ok"}

    def place(self, orders):
        self.placed.append(orders)
        return True, {"ret_code": 0, "data": {"order_id": "9000002"}}


def _settings():
    return Settings(
        telegram_token="t",
        owner_id=7,
        trade_provider="moomoo",
        moomoo_access_token="token-test",
        moomoo_market_prefix="US",
        moomoo_market_id=100,
        fast=2,
        slow=3,
        symbols=("AAPL",),
        per_trade_notional=1000.0,
        max_positions=3,
        daily_max_loss=200.0,
    )


@pytest.mark.asyncio
async def test_executor_uses_moomoo_market_shape_without_limit_price():
    client = FakeMoomooClient()
    executor = TradingExecutor(
        _settings(),
        client,
        Store(":memory:"),
        now_fn=lambda: datetime(2026, 12, 16, 12, 0, tzinfo=ZoneInfo("America/New_York")),
    )
    result = await executor.submit_market("AAPL", "BUY", 2, 0.0)
    assert result.startswith("submitted")
    order = client.placed[0][0]
    assert order["symbol"] == "US.AAPL"
    assert order["order_type"] == "MARKET"
    assert "limit_price" not in order
    assert client.previewed[0][0]["order_type"] == "MARKET"


@pytest.mark.asyncio
async def test_executor_keeps_strategy_limit_price_for_moomoo():
    client = FakeMoomooClient()
    executor = TradingExecutor(_settings(), client, Store(":memory:"))
    result = await executor._submit("AAPL", "BUY", 2, 123.45, order_type="LIMIT")
    assert result.startswith("submitted")
    assert client.placed[0][0]["order_type"] == "LIMIT"
    assert client.placed[0][0]["limit_price"] == "123.4500"


def test_moomoo_help_describes_simulated_preflight_and_disabled_live_trading():
    text = handlers._help_text(_settings())
    assert "Moomoo SIMULATED" in text
    assert "/watchlist moomoo" in text
    assert "sim-trade" in text
    assert "live trading is disabled" in text
