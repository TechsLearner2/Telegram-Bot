import pytest

from tradebot.config import Settings
from tradebot.webull_paper import (
    PaperTradingError,
    WebullPaperClient,
    build_order,
    parse_bars,
)


def _settings(**overrides) -> Settings:
    base = dict(
        telegram_token="t",
        owner_id=7,
        webull_app_key="k",
        webull_app_secret="s",
        region="us",
        environment="sandbox",
        sandbox_host="api.sandbox.webull.com",
    )
    base.update(overrides)
    return Settings(**base)


class FakeRes:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


class FakeAccountV2:
    def __init__(self):
        self.balance_body = {"totalAsset": "25000.5"}
        self.position_body = [
            {"symbol": "AAPL", "position": "12"},
            {"symbol": "MSFT", "position": "0"},
            {"symbol": "bad", "position": "x"},
        ]

    def get_account_list(self):
        return FakeRes(200, [{"accountId": "acct-1"}])

    def get_account_balance(self, account_id):
        assert account_id == "acct-1"
        return FakeRes(200, self.balance_body)

    def get_account_position(self, account_id):
        assert account_id == "acct-1"
        return FakeRes(200, self.position_body)


class FakeOrderV3:
    def __init__(self):
        self.preview_status = 200
        self.place_status = 200
        self.open_body = []

    def preview_order(self, account_id, orders, client_combo_order_id=None):
        return FakeRes(self.preview_status, {"ok": True})

    def place_order(self, account_id, orders, client_combo_order_id=None):
        return FakeRes(self.place_status, {"orderId": "o-1"})

    def get_order_open(self, account_id):
        return FakeRes(200, self.open_body)

    def cancel_order(self, account_id, client_order_id):
        return FakeRes(200, {"cancelled": True})


class FakeMarketData:
    def __init__(self):
        self.body = {
            "result": [
                {
                    "symbol": "AAPL",
                    "result": [
                        {"time": "2026-12-15", "open": "1", "high": "2",
                         "low": "0.5", "close": "1.5", "volume": "100"},
                        {"time": "bad-row", "open": "x"},
                    ],
                }
            ]
        }

    def get_batch_history_bar(self, symbols, category, timespan, count="200", **kw):
        assert symbols == ["AAPL"] and category == "US_STOCK"
        return FakeRes(200, self.body)


def _fake_sdk():
    from types import SimpleNamespace

    return {
        "trade": SimpleNamespace(account_v2=FakeAccountV2(), order_v3=FakeOrderV3()),
        "data": SimpleNamespace(market_data=FakeMarketData()),
    }


# ── guards ───────────────────────────────────────────────

def test_client_refuses_non_sandbox_environment():
    with pytest.raises(PaperTradingError, match="sandbox"):
        WebullPaperClient(_settings(environment="production"),
                          sdk=_fake_sdk())


def test_client_refuses_host_mismatch():
    with pytest.raises(PaperTradingError, match="mismatch"):
        WebullPaperClient(_settings(sandbox_host="api.webull.com"), sdk=_fake_sdk())


def test_client_refuses_non_sandbox_host_in_map(monkeypatch):
    import tradebot.webull_paper as wp

    monkeypatch.setattr(wp, "SANDBOX_HOSTS", {"xx": "api.webull.com"})
    with pytest.raises(PaperTradingError, match="non-sandbox"):
        WebullPaperClient(_settings(region="xx", sandbox_host="api.webull.com"),
                          sdk=_fake_sdk())


# ── order building ───────────────────────────────────────

def test_build_order_shape():
    orders = build_order("aapl", "BUY", 5, 123.4567, client_order_id="cid1")
    assert len(orders) == 1
    order = orders[0]
    assert order["symbol"] == "AAPL"
    assert order["side"] == "BUY"
    assert order["quantity"] == "5"
    assert order["order_type"] == "LIMIT"
    assert order["limit_price"] == "123.4567"
    assert order["market"] == "US"
    assert order["instrument_type"] == "EQUITY"
    assert order["time_in_force"] == "DAY"
    assert order["client_order_id"] == "cid1"


@pytest.mark.parametrize("kwargs", [
    {"side": "HOLD"},
    {"quantity": 0},
    {"limit_price": 0},
])
def test_build_order_validates(kwargs):
    params = {"symbol": "AAPL", "side": "BUY", "quantity": 1, "limit_price": 10.0}
    params.update(kwargs)
    with pytest.raises(ValueError):
        build_order(**params)


# ── parsing ──────────────────────────────────────────────

def test_parse_bars_grouped_envelope():
    payload = {"result": [{"symbol": "AAPL", "result": [
        {"time": "t", "open": "1", "high": "2", "low": "0.5", "close": "1.5", "volume": "9"},
    ]}]}
    bars = parse_bars(payload)
    assert len(bars) == 1
    assert bars[0]["close"] == 1.5 and bars[0]["volume"] == 9.0


def test_parse_bars_flat_list_and_junk_rows():
    bars = parse_bars([
        {"time": "t", "open": 1, "high": 2, "low": 0.5, "close": 1.5},
        "not-a-dict",
        {"close": "NaN?"},          # missing fields → skipped
    ])
    assert len(bars) == 1


def test_parse_bars_empty_and_wrong_type():
    assert parse_bars(None) == []
    assert parse_bars({"result": []}) == []
    assert parse_bars("boom") == []


# ── live-ish wrapper against fake SDK ────────────────────

def test_account_balance_positions_and_orders():
    client = WebullPaperClient(_settings(), sdk=_fake_sdk())
    assert client.resolve_account() == "acct-1"
    assert client.balance() == pytest.approx(25000.5)
    positions = client.positions()
    assert positions == {"AAPL": 12.0}   # zero/invalid rows dropped
    assert client.open_orders() == []


def test_bars_call_and_parse():
    client = WebullPaperClient(_settings(), sdk=_fake_sdk())
    bars = client.bars("aapl", "M60", 55)
    assert len(bars) == 1 and bars[0]["close"] == 1.5


def test_preview_and_place_flags():
    sdk = _fake_sdk()
    client = WebullPaperClient(_settings(), sdk=sdk)
    orders = build_order("AAPL", "BUY", 1, 10.0)
    ok, body = client.preview(orders)
    assert ok and body == {"ok": True}
    ok, body = client.place(orders)
    assert ok and body == {"orderId": "o-1"}

    sdk["trade"].order_v3.preview_status = 500
    ok, _ = client.preview(orders)
    assert not ok


def test_errors_raise_paper_trading_error():
    sdk = _fake_sdk()
    sdk["trade"].account_v2.get_account_list = lambda: FakeRes(500, {"err": 1})
    client = WebullPaperClient(_settings(), sdk=sdk)
    with pytest.raises(PaperTradingError, match="get_account_list"):
        client.resolve_account()


def test_sdk_connect_failure_becomes_paper_trading_error(monkeypatch):
    """TradeClient init hits the network (token check) — unreachable hosts or
    bad credentials must surface as PaperTradingError, not a raw traceback."""
    import webull.trade.trade_client as trade_mod

    def boom(*args, **kwargs):
        raise RuntimeError("TLS/SSL connection has been closed")

    monkeypatch.setattr(trade_mod, "TradeClient", boom)
    with pytest.raises(PaperTradingError, match="cannot initialize sandbox SDK"):
        WebullPaperClient(_settings())


# ── balance parsing across Webull payload generations ───────

# Exact payload from Render logs (2026-12-18) that broke the live bot:
LIVE_BALANCE_PAYLOAD = {
    "total_asset_currency": "USD",
    "total_net_liquidation_value": "1000000.00",
    "total_market_value": "0.00",
    "total_cash_balance": "1000000.00",
    "total_unrealized_profit_loss": "0.00",
    "total_day_profit_loss": "0.00",
    "day_trades_left": "UNLIMITED",
    "maintenance_margin": "0.00",
    "open_margin_calls": [],
    "account_currency_assets": [
        {
            "currency": "USD",
            "net_liquidation_value": "1000000.00",
            "market_value": "0.00",
            "cash_balance": "1000000.00",
            "option_buying_power": "1000000.00",
            "day_buying_power": "4000000",
            "overnight_buying_power": "2000000.00",
            "night_trading_buying_power": "1000000.00",
            "unrealized_profit_loss": "0.00",
            "day_profit_loss": "0.00",
        }
    ],
}


def test_parse_balance_live_webull_payload():
    from tradebot.webull_paper import parse_balance

    assert parse_balance(LIVE_BALANCE_PAYLOAD) == 1_000_000.0


def test_parse_balance_legacy_shapes_still_work():
    from tradebot.webull_paper import parse_balance

    assert parse_balance({"totalAsset": "25000.5"}) == 25000.5
    assert parse_balance({"total_asset": 100}) == 100.0
    assert parse_balance({"data": {"netLiquidation": "42"}}) == 42.0
    assert parse_balance({"data": {"equity": 7.5}}) == 7.5
    assert parse_balance(
        {"account_currency_assets": [{"net_liquidation_value": "10.5"}]}
    ) == 10.5


def test_parse_balance_prefers_newest_key():
    from tradebot.webull_paper import parse_balance

    # When several keys coexist, total_net_liquidation_value wins.
    body = {"totalAsset": "1.0", "total_net_liquidation_value": "2.0"}
    assert parse_balance(body) == 2.0


def test_parse_balance_garbage_still_raises():
    import pytest

    from tradebot.webull_paper import PaperTradingError, parse_balance

    for bad in (None, [1, 2], "1000", {"foo": "bar"}, {"totalAsset": "not-a-number"}):
        with pytest.raises(PaperTradingError):
            parse_balance(bad)


# ── watchlist API (official app-key auth) ───────────────────

class FakeWatchlist:
    def __init__(self, lists_body, instruments_body):
        self.lists_body = lists_body
        self.instruments_body = instruments_body

    def get_watchlist(self):
        return FakeRes(200, self.lists_body)

    def get_instruments(self, watchlist_id):
        return FakeRes(200, self.instruments_body)


def _wl_client(lists_body, instruments_body=None, status=200):
    from types import SimpleNamespace

    class _WL:
        def get_watchlist(self):
            return FakeRes(status, lists_body)

        def get_instruments(self, watchlist_id):
            return FakeRes(status, instruments_body or [])

    return WebullPaperClient(_settings(), sdk={"data": SimpleNamespace(watchlist=_WL())})


def test_list_watchlists_parses_list_and_wrapped_shapes():
    client = _wl_client([{"watchlist_id": "w1", "name": "Tech"}])
    assert client.list_watchlists() == [{"watchlist_id": "w1", "name": "Tech"}]

    client = _wl_client({"data": [{"watchlist_id": "w2", "name": "Blue"}]})
    assert client.list_watchlists() == [{"watchlist_id": "w2", "name": "Blue"}]


def test_watchlist_symbols_extracts_uppercase_and_dedupes():
    instruments = [
        {"symbol": "tsla"},
        {"symbol": "TSLA"},
        {"symbol": "AMD", "name": "Advanced Micro"},
        {"ticker": "coIN"},
        {"name": "row without a symbol"},
        "not-a-dict",
    ]
    client = _wl_client([], instruments)
    assert client.watchlist_symbols("w1") == ["TSLA", "AMD", "COIN"]


def test_watchlist_api_http_error_raises():
    import pytest

    client = _wl_client({"msg": "nope"}, status=500)
    with pytest.raises(PaperTradingError, match="get_watchlist failed"):
        client.list_watchlists()


def test_watchlist_garbage_body_raises():
    import pytest

    client = _wl_client("unexpected-shape")
    with pytest.raises(PaperTradingError, match="cannot parse watchlists"):
        client.list_watchlists()


# ── shape-tolerant rows (repeat-"submitted" bug regression) ──────────


def test_rows_handles_every_known_wrap():
    from tradebot.webull_paper import _rows

    assert _rows([{"a": 1}, "junk"]) == [{"a": 1}]
    assert _rows({"data": [{"a": 1}]}) == [{"a": 1}]
    assert _rows({"data": {"list": [{"a": 1}]}}) == [{"a": 1}]
    assert _rows({"data": {"rows": [{"a": 1}]}}) == [{"a": 1}]
    # dict-of-rows fallback (iteration order preserved)
    assert _rows({"data": {"NVDA": {"symbol": "NVDA"}}}) == [{"symbol": "NVDA"}]
    # non-lists and garbage → empty, never a crash, never dict keys
    assert _rows({"data": {"list": "nope"}}) == []
    assert _rows({"data": [1, "x", {"ok": 1}]}) == [{"ok": 1}]
    assert _rows(None) == []
    assert _rows("junk") == []
    assert _rows(42) == []


def test_positions_parses_wrapped_data_list_payload():
    """Regression: production wrapped rows in data.list — the old parser
    iterated dict KEYS, got no dict rows, returned {} forever, and the
    executor re-bought every cycle ('submitted' DM spam)."""
    client = WebullPaperClient(_settings(), sdk=_fake_sdk())
    client._sdk["trade"].account_v2.position_body = {
        "code": 0,
        "data": {"list": [{"symbol": "NVDA", "position": "7"}]},
    }
    assert client.positions() == {"NVDA": 7.0}


def test_positions_accepts_ticker_symbol_and_quantity_aliases():
    client = WebullPaperClient(_settings(), sdk=_fake_sdk())
    client._sdk["trade"].account_v2.position_body = {
        "data": [{"tickerSymbol": "nvda", "quantity": "3.5"}],
    }
    assert client.positions() == {"NVDA": 3.5}


def test_open_orders_parses_wrapped_payload():
    client = WebullPaperClient(_settings(), sdk=_fake_sdk())
    client._sdk["trade"].order_v3.open_body = {
        "data": {"list": [{"tickerSymbol": "NVDA", "orderId": "o1"}]},
    }
    orders = client.open_orders()
    assert orders == [{"tickerSymbol": "NVDA", "orderId": "o1"}]


# ── HTTP 200 ≠ accepted (code!=0 rejection) ─────────────────────────


def test_body_ok_reads_webull_error_codes():
    from tradebot.webull_paper import _body_ok

    assert _body_ok(None) is True                  # non-dict bodies: status rules
    assert _body_ok({"orderId": "x"}) is True      # no code key → success shape
    assert _body_ok({"code": 0}) is True
    assert _body_ok({"code": "0", "data": {}}) is True
    assert _body_ok({"code": 711003}) is False     # wrapped rejection
    assert _body_ok({"code": "bad"}) is False


def test_rejection_reason_prefers_message():
    from tradebot.webull_paper import rejection_reason

    body = {"code": 711003, "message": "limit price out of range"}
    assert rejection_reason(body) == "limit price out of range"
    assert rejection_reason({"code": 42}) == "42"
    assert "something" in rejection_reason("something broke")


def test_place_with_error_code_is_rejected_despite_http_200():
    """Regression: rejected LIMITs came back HTTP 200 + code!=0 and were
    reported to the owner as 'submitted' every cycle."""
    from tradebot.webull_paper import rejection_reason

    client = WebullPaperClient(_settings(), sdk=_fake_sdk())
    client._sdk["trade"].order_v3.preview_order = lambda *a, **k: FakeRes(
        200, {"code": 0}
    )
    client._sdk["trade"].order_v3.place_order = lambda *a, **k: FakeRes(
        200, {"code": 711003, "message": "limit price far from market"}
    )
    orders = [{"symbol": "NVDA"}]
    ok, body = client.preview(orders)
    assert ok is True
    ok, body = client.place(orders)
    assert ok is False
    assert rejection_reason(body) == "limit price far from market"


# ── account pin + /accounts listing ─────────────────────────────────


def test_resolve_account_honors_pinned_env_id():
    """WEBULL_ACCOUNT_ID pin wins even when the list would return nothing
    or a different first account — bot and app must watch the same money."""
    settings = _settings(webull_account_id="PINNED-ACCT-9")
    client = WebullPaperClient(settings, sdk=_fake_sdk())
    client._sdk["trade"].account_v2.get_account_list = lambda: FakeRes(200, [])
    assert client.resolve_account() == "PINNED-ACCT-9"
    # cached on second call
    assert client.resolve_account() == "PINNED-ACCT-9"


def test_resolve_account_ignores_blank_pin():
    settings = _settings(webull_account_id="   ")
    client = WebullPaperClient(settings, sdk=_fake_sdk())
    assert client.resolve_account() == "acct-1"  # falls back to first listed


def test_list_accounts_reports_ids_equity_positions_and_errors():
    client = WebullPaperClient(_settings(), sdk=_fake_sdk())

    class MultiAcc:
        def get_account_list(self):
            return FakeRes(
                200,
                [
                    {"accountId": "acct-1"},
                    {"accountId": "acct-2", "accountType": "demo"},
                    {"no_id": True},
                    "garbage",
                ],
            )

        def get_account_balance(self, account_id):
            if account_id == "acct-2":
                raise RuntimeError("unexpected account")
            return FakeRes(200, {"totalAsset": "1000000"})

        def get_account_position(self, account_id):
            if account_id == "acct-2":
                # the app's account: holds the 10 NVDA
                return FakeRes(200, [{"symbol": "NVDA", "position": "10"}])
            return FakeRes(200, [])

    client._sdk["trade"].account_v2 = MultiAcc()
    out = client.list_accounts()
    assert [a["accountId"] for a in out] == ["acct-1", "acct-2"]
    assert out[0]["equity"] == 1000000.0
    assert out[0]["positions"] == {}
    assert out[0]["equity_err"] == ""
    assert out[1]["type"] == "demo"
    assert out[1]["equity"] == ""            # balance failed → recorded, not fatal
    assert "unexpected account" in out[1]["equity_err"]
    assert out[1]["positions"] == {"NVDA": 10.0}   # the smoking gun


def test_positions_wrapper_still_reads_resolved_account():
    client = WebullPaperClient(_settings(), sdk=_fake_sdk())
    assert client.positions() == {"AAPL": 12.0}


# ── account-#2 shapes: cash+market balance, symbol-as-key positions ─


def test_parse_balance_cash_plus_market_value_shape():
    """Account #2 of five: NO net-liquidation key at all — only
    total_cash_balance + total_market_value (position value)."""
    from tradebot.webull_paper import parse_balance

    body = {
        "total_asset_currency": "USD",
        "total_market_value": "1362.00",
        "total_cash_balance": "998622.40",
    }
    assert parse_balance(body) == 999984.40


def test_parse_balance_prefers_net_liq_over_cash_sum():
    from tradebot.webull_paper import parse_balance

    body = {
        "total_net_liquidation_value": "1000000.00",
        "total_market_value": "0.00",
        "total_cash_balance": "1000000.00",
    }
    assert parse_balance(body) == 1_000_000.0


def test_rows_symbol_comes_from_dict_key():
    from tradebot.webull_paper import _rows

    body = {"data": {"NVDA": {"position": "10"}}}
    rows = _rows(body)
    assert rows == [{"position": "10", "symbol": "NVDA"}]


def test_rows_nested_positions_dict_extracted():
    from tradebot.webull_paper import _rows

    body = {"data": {"positions": {"NVDA": {"position": "10"}}}}
    rows = _rows(body)
    assert len(rows) == 1
    assert rows[0]["symbol"] == "NVDA"
    assert rows[0]["position"] == "10"


def test_rows_wrapper_keys_never_become_symbols():
    from tradebot.webull_paper import _rows

    body = {"data": {"data": {"list": [{"symbol": "AAPL"}]}}}
    rows = _rows(body)
    assert all(r.get("symbol") != "DATA" for r in rows)


def test_list_accounts_surfaces_position_errors():
    client = WebullPaperClient(_settings(), sdk=_fake_sdk())

    class PosBoom:
        def get_account_list(self):
            return FakeRes(200, [{"accountId": "acct-1"}])

        def get_account_balance(self, account_id):
            return FakeRes(200, {"totalAsset": "1000000"})

        def get_account_position(self, account_id):
            raise RuntimeError("position endpoint down")

    client._sdk["trade"].account_v2 = PosBoom()
    out = client.list_accounts()
    assert out[0]["positions"] == {}
    assert "position endpoint down" in out[0]["pos_err"]
    assert out[0]["equity"] == 1000000.0  # balance still reported


def test_parse_balance_account_2_exact_live_shape():
    """The exact payload /accounts surfaced for H1I68… — no net-liq key,
    no total_cash_balance; cash lives in assets[0].buying_power."""
    from tradebot.webull_paper import parse_balance

    body = {
        "total_asset_currency": "USD",
        "total_market_value": "0.00",
        "total_unrealized_profit_loss": "0.00",
        "total_day_profit_loss": "0.00",
        "account_currency_assets": [
            {
                "currency": "USD",
                "market_value": "0.00",
                "buying_power": "1000000.00",
                "unrealized_profit_loss": "0.00",
                "day_profit_loss": "0.00",
            }
        ],
    }
    assert parse_balance(body) == 1_000_000.0


def test_parse_balance_buying_power_plus_market_value_with_positions():
    from tradebot.webull_paper import parse_balance

    body = {
        "total_market_value": "1362.10",
        "account_currency_assets": [
            {"currency": "USD", "market_value": "1362.10",
             "buying_power": "998622.30"}
        ],
    }
    assert parse_balance(body) == 999984.40


# ── manual MARKET orders (/buy /sell) ────────────────────────────────


def test_build_order_market_carries_no_price():
    order = build_order("nvda", "BUY", 10, 0.0, order_type="MARKET")[0]
    assert order["order_type"] == "MARKET"
    assert "limit_price" not in order, "a market order must never inherit a price"
    assert order["symbol"] == "NVDA"
    assert order["quantity"] == "10"
    assert order["side"] == "BUY"


def test_build_order_market_skips_price_validation_limit_enforces():
    build_order("NVDA", "SELL", 1, 0.0, order_type="MARKET")  # no raise
    with pytest.raises(ValueError):
        build_order("NVDA", "SELL", 1, 0.0)  # LIMIT still requires > 0
    with pytest.raises(ValueError):
        build_order("NVDA", "SELL", 1, 10.0, order_type="TRAIL_STOP")
