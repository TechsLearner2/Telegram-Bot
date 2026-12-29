from __future__ import annotations

from urllib.parse import parse_qs, urlencode, urlparse

import pytest

from tradebot.config import Settings
from tradebot.moomoo_paper import MoomooPaperClient, MoomooPaperError, parse_bars
from tradebot.paper_orders import body_ok, build_order, cancellation_id


ACCOUNT_ID = "9223372036854775807"  # full 64-bit ID must remain a string


def _settings(**overrides):
    values = dict(
        telegram_token="t",
        owner_id=7,
        trade_provider="moomoo",
        moomoo_access_token="access-test",
        moomoo_client_id="client-test",
        moomoo_account_id=ACCOUNT_ID,
        moomoo_market_prefix="US",
        moomoo_market_id=100,
        moomoo_base_url="https://webapi.moomoo.com",
    )
    values.update(overrides)
    return Settings(**values)


class FakeTransport:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __call__(self, method, url, **kwargs):
        # Match the production urllib transport: query params become part of
        # the request URL before the server receives them.
        if kwargs.get("params"):
            url += ("&" if "?" in url else "?") + urlencode(kwargs["params"])
        self.calls.append((method, url, kwargs))
        return self.handler(method, url, **kwargs)


def _ok(data):
    return 200, {"ret_code": 0, "ret_msg": "success", "data": data}


def _account_row():
    return {
        "account_id": ACCOUNT_ID,
        "market_id": 100,
        "account_type": 1,
        "account_title": "US Margin Account [Paper Trading]",
    }


def _client(handler, settings=None):
    transport = FakeTransport(handler)
    return MoomooPaperClient(settings or _settings(), transport=transport), transport


def test_us_simulated_account_balance_positions_and_orders():
    def handler(method, url, **kwargs):
        path = urlparse(url).path
        if path.endswith("/sim-trade/accounts"):
            return _ok({"accounts": [_account_row()]})
        if path.endswith("/cash-info"):
            return _ok({"total_asset": "12345.67", "balance": "10000", "mv": "2345.67"})
        if path.endswith("/positions"):
            assert parse_qs(urlparse(url).query)["market"] == ["100"]
            return _ok({"positions": [{"symbol": "AAPL", "qty": "3"}]})
        if path.endswith("/orders"):
            assert parse_qs(urlparse(url).query)["market"] == ["100"]
            return _ok(
                {
                    "orders": [
                        {
                            "order_id": "9000002",
                            "symbol": "AAPL",
                            "side": 1,
                            "status": 2,
                            "qty": "2",
                            "price": "100.00",
                            "text": "local-order",
                        },
                        {"order_id": "9000003", "symbol": "MSFT", "status": 4},
                    ]
                }
            )
        raise AssertionError(path)

    client, transport = _client(handler)
    assert client.resolve_account() == ACCOUNT_ID
    assert client.balance() == 12345.67
    assert client.positions() == {"AAPL": 3.0}
    orders = client.open_orders()
    assert len(orders) == 1
    assert orders[0]["order_id"] == "9000002"
    assert orders[0]["client_order_id"] == "local-order"
    assert all("/api/v1.0/sim-trade/" in call[1] or "/quote/" in call[1] for call in transport.calls)
    assert not any("/api/v1.0/accounts/" in call[1] for call in transport.calls)


def test_account_selection_never_substitutes_another_market():
    def handler(method, url, **kwargs):
        return _ok({"accounts": [{"account_id": "1", "market_id": 1}]})

    client, _ = _client(handler, _settings(moomoo_account_id=""))
    with pytest.raises(MoomooPaperError, match="US simulated account"):
        client.resolve_account()


def test_bars_use_us_prefix_ktype_and_normalize_milliseconds():
    def handler(method, url, **kwargs):
        parsed = urlparse(url)
        assert parsed.path == "/api/v1.0/quote/US.AAPL/history-kline"
        query = parse_qs(parsed.query)
        assert query["ktype"] == ["9"]
        assert query["num"] == ["55"]
        return _ok(
            {
                "kline_list": [
                    {
                        "time_key": 1780416000000,
                        "open": 10,
                        "high": 12,
                        "low": 9,
                        "close": 11,
                        "volume": 1200,
                    },
                    {
                        "time_key": 1780329600000,
                        "open": 8,
                        "high": 10,
                        "low": 7,
                        "close": 9,
                        "volume": 1000,
                    },
                ],
                "volume_precision": 2,
            }
        )

    client, _ = _client(handler)
    bars = client.bars("aapl", "M60", 55)
    assert [bar["close"] for bar in bars] == [9.0, 11.0]
    assert bars[0]["time"] == 1780329600000
    assert bars[0]["volume"] == 10.0


def test_daily_bars_use_ktype_two_and_cap_page_size():
    def handler(method, url, **kwargs):
        query = parse_qs(urlparse(url).query)
        assert query["ktype"] == ["2"]
        assert query["num"] == ["370"]
        return _ok({"kline_list": []})

    client, _ = _client(handler)
    assert client.bars("AAPL", "D", 400) == []


def test_market_preflight_and_place_omit_price_and_use_sim_trade():
    def handler(method, url, **kwargs):
        path = urlparse(url).path
        if path.endswith("/accounts"):
            return _ok({"accounts": [_account_row()]})
        if path.endswith("/max-buy-sell"):
            query = parse_qs(urlparse(url).query)
            assert query["order_type"] == ["3"]
            assert "price" not in query
            return _ok({"max_cash_buy_qty_round_lot": "20", "max_sell_qty_round_lot": "0"})
        if path.endswith("/orders") and method == "POST":
            payload = kwargs["payload"]
            assert payload["order_type"] == 3
            assert payload["order_side"] == 1
            assert payload["symbol"] == "US.AAPL"
            assert payload["market"] == 100
            assert "price" not in payload
            assert payload["text"] == "local-1"
            return _ok({"order_id": "9000002"})
        raise AssertionError((method, path))

    client, transport = _client(handler)
    orders = build_order(
        "AAPL", "BUY", 2, 0, client_order_id="local-1", order_type="MARKET", provider="moomoo"
    )
    assert "limit_price" not in orders[0]
    assert client.preview(orders)[0] is True
    ok, body = client.place(orders)
    assert ok is True
    assert body["data"]["order_id"] == "9000002"
    assert client._order_ids["local-1"] == "9000002"
    assert all("/sim-trade/" in call[1] for call in transport.calls if "accounts" not in call[1])


def test_limit_preflight_and_place_include_price():
    def handler(method, url, **kwargs):
        path = urlparse(url).path
        if path.endswith("/accounts"):
            return _ok({"accounts": [_account_row()]})
        if path.endswith("/max-buy-sell"):
            assert parse_qs(urlparse(url).query)["price"] == ["123.4500"]
            return _ok({"max_cash_buy_qty_round_lot": "20"})
        if path.endswith("/orders") and method == "POST":
            assert kwargs["payload"]["order_type"] == 1
            assert kwargs["payload"]["price"] == "123.4500"
            return _ok({"order_id": "9000003"})
        raise AssertionError(path)

    client, _ = _client(handler)
    orders = build_order("AAPL", "BUY", 2, 123.45, provider="moomoo")
    assert client.preview(orders)[0] is True
    assert client.place(orders)[0] is True


def test_http_200_business_rejection_is_not_acceptance():
    def handler(method, url, **kwargs):
        path = urlparse(url).path
        if path.endswith("/accounts"):
            return _ok({"accounts": [_account_row()]})
        if path.endswith("/max-buy-sell"):
            return _ok({"max_cash_buy_qty_round_lot": "1"})
        if path.endswith("/orders") and method == "POST":
            return 200, {"ret_code": -5, "ret_msg": "insufficient buying power", "error": {"message": "no funds"}}
        raise AssertionError(path)

    client, _ = _client(handler)
    orders = build_order("AAPL", "BUY", 2, 10, provider="moomoo")
    assert client.preview(orders)[0] is False
    ok, body = client.place(orders)
    assert ok is False
    assert body["ret_code"] == -5


def test_insufficient_quantity_blocks_before_place():
    def handler(method, url, **kwargs):
        if urlparse(url).path.endswith("/accounts"):
            return _ok({"accounts": [_account_row()]})
        return _ok({"max_cash_buy_qty_round_lot": "1"})

    client, transport = _client(handler)
    orders = build_order("AAPL", "BUY", 2, 10, provider="moomoo")
    ok, body = client.preview(orders)
    assert ok is False
    assert "insufficient" in body["ret_msg"]
    assert not any(method == "POST" and urlparse(url).path.endswith("/orders") for method, url, _ in transport.calls)


def test_refresh_token_renews_bearer_without_logging_token():
    calls = []

    def handler(method, url, **kwargs):
        calls.append((url, kwargs))
        if urlparse(url).path == "/oauth2/token":
            assert kwargs["form"]["grant_type"] == "refresh_token"
            return 200, {"access_token": "new-access", "expires_in": 7200}
        assert kwargs["headers"]["Authorization"] == "Bearer new-access"
        return _ok({"accounts": [_account_row()]})

    settings = _settings(moomoo_access_token="", moomoo_refresh_token="refresh-test")
    client, _ = _client(handler, settings)
    assert client.resolve_account() == ACCOUNT_ID
    assert calls[0][1]["form"]["refresh_token"] == "refresh-test"
    assert "refresh-test" not in str(calls[0][1]["headers"])


def test_non_us_and_non_official_configuration_are_refused():
    with pytest.raises(MoomooPaperError, match="US-stocks"):
        MoomooPaperClient(_settings(moomoo_market_prefix="BMS", moomoo_market_id=999), transport=lambda *a, **k: None)
    with pytest.raises(MoomooPaperError, match="official"):
        MoomooPaperClient(_settings(moomoo_base_url="https://example.com"), transport=lambda *a, **k: None)


def test_response_helpers_distinguish_ret_code_and_symbol_code():
    assert body_ok({"ret_code": 0}, provider="moomoo")
    assert not body_ok({"ret_code": -5}, provider="moomoo")
    assert body_ok({"code": "US.AAPL"}, provider="moomoo")
    assert not body_ok({"error": {"message": "bad"}}, provider="moomoo")
    assert not body_ok({"code": "bad"}, provider="webull")


def test_parse_bars_rejects_malformed_envelope_without_fake_data():
    assert parse_bars({"ret_code": 0, "data": []}) == []


def _kline(time_key, close=10):
    return {
        "time_key": time_key,
        "open": close,
        "high": close + 1,
        "low": close - 1,
        "close": close,
        "volume": 1,
    }


def test_history_follows_next_time_and_returns_newest_requested_bars():
    calls = []

    def handler(method, url, **kwargs):
        calls.append(url)
        query = parse_qs(urlparse(url).query)
        if len(calls) == 1:
            return 200, {
                "ret_code": 0,
                "data": {"kline_list": [_kline(2000, 12)], "next_time": 1999},
                "pagination": {"has_more": True},
            }
        assert query["next_time"] == ["1999"]
        assert "end" not in query
        return _ok({"kline_list": [_kline(1000, 10)]})

    client, _ = _client(handler)
    bars = client.bars("AAPL", "D", 2)
    assert [bar["close"] for bar in bars] == [10.0, 12.0]
    assert len(calls) == 2


def test_place_requires_server_order_id():
    def handler(method, url, **kwargs):
        if urlparse(url).path.endswith("/accounts"):
            return _ok({"accounts": [_account_row()]})
        return _ok({})

    client, _ = _client(handler)
    orders = build_order("AAPL", "BUY", 1, 10, provider="moomoo")
    ok, body = client.place(orders)
    assert ok is False
    assert "order_id" in body["ret_msg"]


def test_order_write_is_not_automatically_retried_after_401():
    order_posts = []
    token_refreshes = []

    def handler(method, url, **kwargs):
        path = urlparse(url).path
        if path.endswith("/accounts"):
            return _ok({"accounts": [_account_row()]})
        if path == "/oauth2/token":
            token_refreshes.append(url)
            return 200, {"access_token": "renewed-access", "expires_in": 7200}
        if method == "POST" and path.endswith("/orders"):
            order_posts.append(url)
            return 401, {"ret_code": -12102, "ret_msg": "token expired"}
        raise AssertionError(url)

    settings = _settings(moomoo_refresh_token="refresh-test")
    client, _ = _client(handler, settings)
    orders = build_order("AAPL", "BUY", 1, 10, provider="moomoo")
    ok, _ = client.place(orders)
    assert ok is False
    assert len(order_posts) == 1
    assert len(token_refreshes) == 1


def test_non_us_and_ambiguous_symbols_cannot_become_us_orders():
    with pytest.raises(ValueError, match="non-US"):
        build_order("BMS.1155", "BUY", 1, 10, provider="moomoo")
    with pytest.raises(ValueError, match="ambiguous"):
        build_order("1155", "BUY", 1, 10, provider="moomoo")
    with pytest.raises(ValueError, match="finite"):
        build_order("AAPL", "BUY", 1, float("nan"), provider="moomoo")


def test_dotted_us_symbols_and_provider_specific_cancel_ids_are_preserved():
    def handler(method, url, **kwargs):
        path = urlparse(url).path
        if path.endswith("/accounts"):
            return _ok({"accounts": [_account_row()]})
        if path.endswith("/positions"):
            return _ok({"positions": [{"symbol": "US.BRK.B", "qty": "2"}]})
        raise AssertionError(path)

    client, _ = _client(handler)
    assert client.positions() == {"BRK.B": 2.0}
    assert cancellation_id(
        {"order_id": "server", "client_order_id": "local"}, provider="moomoo"
    ) == "server"
    assert cancellation_id(
        {"orderId": "server", "clientOrderOrderId": "client"}, provider="webull"
    ) == "client"


def test_mixed_watchlist_is_not_silently_imported_as_us():
    def handler(method, url, **kwargs):
        return _ok(
            {
                "security_list": [
                    {"code": "US.AAPL", "stock_type": "STOCK"},
                    {"code": "BMS.1155", "stock_type": "STOCK"},
                ]
            }
        )

    client, _ = _client(handler)
    with pytest.raises(MoomooPaperError, match="non-US"):
        client.watchlist_symbols("Tech")
