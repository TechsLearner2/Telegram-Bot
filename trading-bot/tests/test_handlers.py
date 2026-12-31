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
        # 80-bar wave — enough for the SMA(20/50) backtest + EMA(9/21) signals
        closes = [100.0 - i for i in range(40)] + [60.0 + i for i in range(40)]
        return [
            {"time": i, "open": c, "high": c, "low": c, "close": c, "volume": 1}
            for i, c in enumerate(closes)
        ]


def _services(**settings_overrides):
    base = dict(
        telegram_token="t",
        owner_id=OWNER,
        trade_provider="moomoo",
        moomoo_access_token="token-test",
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
async def test_status_reports_simulated_and_kill_state():
    services = _services()
    update = _update()
    await handlers.cmd_status(update, _context(services))
    text = await _reply_text(update)
    assert "SIMULATED" in text and "Moomoo" in text
    assert "Kill switch: 'off" not in text and "Kill switch: off" in text
    assert "EMA(9/21) pullback" in text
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
async def test_help_lists_commands_and_simulated_mode():
    services = _services()
    update = _update()
    await handlers.cmd_help(update, _context(services))
    text = await _reply_text(update)
    assert "/kill" in text and "/backtest" in text and "SIMULATED" in text


# ── unlimited symbol universe ───────────────────────────────

@pytest.mark.asyncio
async def test_symbols_lists_active_universe():
    services = _services()
    services.store.set_symbols(["AAPL", "TSLA"])
    update = _update()
    await handlers.cmd_symbols(update, _context(services))
    text = await _reply_text(update)
    assert "AAPL, TSLA" in text
    assert "/addsym" in text


@pytest.mark.asyncio
async def test_addsym_adds_and_normalizes():
    services = _services()
    update = _update()
    await handlers.cmd_addsym(update, _context(services, ["tsla", "AMD"]))
    text = await _reply_text(update)
    assert "Added to auto-trading: TSLA, AMD" in text
    assert services.store.get_symbols(services.settings.symbols) == (
        "AAPL", "MSFT", "NVDA", "TSLA", "AMD",
    )
    events = [kind for _t, kind, _d in services.store.recent_events(5)]
    assert "symbol_added" in events


@pytest.mark.asyncio
async def test_addsym_rejects_invalid_duplicates_and_cap():
    services = _services()
    update = _update()
    await handlers.cmd_addsym(update, _context(services, ["SUPERCALIFRAGILISTIC"]))
    assert "Not a valid ticker" in await _reply_text(update)

    update = _update()
    await handlers.cmd_addsym(update, _context(services, ["AAPL"]))
    assert "already in the universe" in await _reply_text(update)

    services.store.set_symbols([f"S{i}" for i in range(20)])
    update = _update()
    await handlers.cmd_addsym(update, _context(services, ["TSLA"]))
    assert "cap is 20" in await _reply_text(update)


@pytest.mark.asyncio
async def test_delsym_removes_and_protects_last_symbol():
    services = _services()
    services.store.set_symbols(["AAPL", "TSLA"])
    update = _update()
    await handlers.cmd_delsym(update, _context(services, ["TSLA"]))
    assert "Removed from auto-trading: TSLA" in await _reply_text(update)
    assert services.store.get_symbols(services.settings.symbols) == ("AAPL",)

    update = _update()
    await handlers.cmd_delsym(update, _context(services, ["AAPL"]))
    assert "at least one symbol" in await _reply_text(update)
    assert services.store.get_symbols(services.settings.symbols) == ("AAPL",)


@pytest.mark.asyncio
async def test_symbol_commands_denied_for_non_owner():
    services = _services()
    for fn, args in (
        (handlers.cmd_addsym, ["TSLA"]),
        (handlers.cmd_delsym, ["TSLA"]),
        (handlers.cmd_symbols, []),
    ):
        update = _update(uid=999)
        await fn(update, _context(services, args))
        assert (await _reply_text(update)) == "Not authorized."


# ── daily summary ping ──────────────────────────────────────

@pytest.mark.asyncio
async def test_daily_summary_content():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    services = _services()
    today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    services.store.set_day_start_equity(today, 9_900.0)
    services.store.set_symbols(["TSLA"])
    text = await handlers.build_daily_summary(services)
    assert "Daily summary" in text
    assert "10,000.00" in text          # equity
    assert "+100.00" in text            # daily P&L
    assert "AAPL×3" in text             # positions fixture
    assert "Universe: TSLA" in text
    assert "Kill switch: off" in text


def test_next_summary_run_math():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    ny = ZoneInfo("America/New_York")
    morning = datetime(2026, 12, 16, 9, 0, tzinfo=ny)
    run = handlers.next_summary_run(morning)
    assert (run.hour, run.minute) == (16, 10)
    assert run.date() == morning.date()          # same day (before 16:10)

    evening = datetime(2026, 12, 16, 17, 0, tzinfo=ny)
    run = handlers.next_summary_run(evening)
    assert (run.hour, run.minute) == (16, 10)
    assert run.date() > evening.date()           # rolls to tomorrow


# ── /risk ───────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_risk_view_then_set_then_view():
    services = _services()
    update = _update()
    await handlers.cmd_risk(update, _context(services))
    text = await _reply_text(update)
    assert "Risk configuration" in text
    assert "fixed 1,000 USD" in text
    assert "Stop-loss: 2%" in text

    update = _update()
    await handlers.cmd_risk(update, _context(services, ["trade", "1.5"]))
    assert "trade risk = 1.5%" in await _reply_text(update)
    assert services.store.get_state("risk_trade_pct") == "1.5"

    update = _update()
    await handlers.cmd_risk(update, _context(services))
    text = await _reply_text(update)
    assert "1.5% of equity" in text
    events = [kind for _t, kind, _d in services.store.recent_events(10)]
    assert "risk_change" in events


@pytest.mark.asyncio
async def test_risk_rejects_bad_input_and_non_owners():
    services = _services()
    update = _update()
    await handlers.cmd_risk(update, _context(services, ["trade", "99"]))
    assert "Out of range" in await _reply_text(update)

    update = _update()
    await handlers.cmd_risk(update, _context(services, ["frob", "1"]))
    assert "Usage" in await _reply_text(update)

    update = _update(uid=999)
    await handlers.cmd_risk(update, _context(services, ["trade", "1"]))
    assert (await _reply_text(update)) == "Not authorized."


@pytest.mark.asyncio
async def test_risk_stop_zero_disables():
    services = _services()
    update = _update()
    await handlers.cmd_risk(update, _context(services, ["stop", "0"]))
    assert "stop-loss disabled" in await _reply_text(update)
    update = _update()
    await handlers.cmd_risk(update, _context(services))
    assert "Stop-loss: off" in await _reply_text(update)


# ── /stats ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_stats_fifo_journal():
    services = _services()
    st = services.store
    st.log_order("c1", "AAPL", "BUY", 10, 10.0, "submitted")
    st.log_order("c2", "AAPL", "BUY", 5, 12.0, "submitted")
    st.log_order("c3", "AAPL", "SELL", 12, 15.0, "submitted")
    st.log_order("c4", "MSFT", "BUY", 1, 100.0, "preview_rejected")  # ignored

    update = _update()
    await handlers.cmd_stats(update, _context(services))
    text = await _reply_text(update)
    assert "Closed trades: 1" in text
    assert "win rate 100%" in text
    assert "Realized P&L: +56.00" in text       # 10×(15−10) + 2×(15−12)
    assert "expectancy +56.00" in text
    assert "Open lots: AAPL x3 @ 12.00" in text
    assert "Best: +56.00" in text


@pytest.mark.asyncio
async def test_stats_empty_and_denied():
    services = _services()
    update = _update()
    await handlers.cmd_stats(update, _context(services))
    assert "No orders yet" in await _reply_text(update)

    update = _update(uid=999)
    await handlers.cmd_stats(update, _context(services))
    assert (await _reply_text(update)) == "Not authorized."


# ── /watchlist + runtime-universe visibility ────────────────

@pytest.mark.asyncio
async def test_status_shows_runtime_universe_not_boot_default():
    services = _services()
    services.store.set_symbols(["TSLA", "COIN"])
    update = _update()
    await handlers.cmd_status(update, _context(services))
    text = await _reply_text(update)
    assert "Symbols: TSLA, COIN" in text
    assert "AAPL, MSFT, NVDA" not in text


@pytest.mark.asyncio
async def test_watchlist_view_uses_runtime_list():
    services = _services()
    services.store.set_symbols(["TSLA"])
    update = _update()
    await handlers.cmd_watchlist(update, _context(services))
    text = await _reply_text(update)
    assert "Watchlist" in text
    assert "Active: TSLA" in text
    assert "STRATEGY_SYMBOLS" in text  # persistence guidance


@pytest.mark.asyncio
async def test_watchlist_set_replaces_whole_list():
    services = _services()
    services.store.set_symbols(["OLD"])  # pre-existing entries must be replaced
    update = _update()
    await handlers.cmd_watchlist(update, _context(services, ["tsla", "amd", "coIN"]))
    text = await _reply_text(update)
    assert "Watchlist set" in text
    assert services.store.get_symbols(services.settings.symbols) == ("TSLA", "AMD", "COIN")
    assert "STRATEGY_SYMBOLS=TSLA,AMD,COIN" in text  # copy-paste permanence line
    events = [kind for _t, kind, _d in services.store.recent_events(5)]
    assert "watchlist_set" in events


@pytest.mark.asyncio
async def test_watchlist_clear_resets_to_default():
    services = _services()
    services.store.set_symbols(["TSLA"])
    update = _update()
    await handlers.cmd_watchlist(update, _context(services, ["clear"]))
    assert "reset to default" in await _reply_text(update)
    assert services.store.get_symbols(services.settings.symbols) == (
        "AAPL", "MSFT", "NVDA",
    )


@pytest.mark.asyncio
async def test_watchlist_validation_and_denial():
    services = _services()
    update = _update()
    await handlers.cmd_watchlist(update, _context(services, ["NOT A TICKER!!"]))
    assert "Not valid tickers" in await _reply_text(update)

    update = _update()
    many = [a + b for a in "ABCDEFGH" for b in "ABCDEFGH"][:21]  # valid 2-letter tickers
    await handlers.cmd_watchlist(update, _context(services, many))
    assert "cap is 20" in await _reply_text(update)

    update = _update(uid=999)
    await handlers.cmd_watchlist(update, _context(services, ["TSLA"]))
    assert (await _reply_text(update)) == "Not authorized."

    update = _update()
    await handlers.cmd_watchlist(update, _context(services, ["webull"]))
    assert "no longer supported" in await _reply_text(update)
    assert services.store.get_symbols(services.settings.symbols) == (
        "AAPL", "MSFT", "NVDA",
    )


# ── /watchlist moomoo — API import ──────────────────────────

@pytest.mark.asyncio
async def test_watchlist_moomoo_single_list_imports():
    services = _services()
    services.client.list_watchlists = lambda: [{"watchlist_id": "w1", "name": "Tech"}]
    services.client.watchlist_symbols = lambda wl_id: ["tsla", "AMD", "BAD!", "amd"]
    update = _update()
    await handlers.cmd_watchlist(update, _context(services, ["moomoo"]))
    text = await _reply_text(update)
    assert "imported from Moomoo" in text
    assert "Source: Tech (3 tickers)" in text or "Source: Tech" in text
    assert services.store.get_symbols(services.settings.symbols) == ("TSLA", "AMD")
    assert "STRATEGY_SYMBOLS=TSLA,AMD" in text
    events = [kind for _t, kind, _d in services.store.recent_events(5)]
    assert "watchlist_import" in events


@pytest.mark.asyncio
async def test_watchlist_moomoo_multiple_lists_prompt_then_name_selection():
    services = _services()
    lists = [
        {"watchlist_id": "w1", "name": "Tech"},
        {"watchlist_id": "w2", "name": "Blue Chips"},
    ]
    services.client.list_watchlists = lambda: lists
    services.client.watchlist_symbols = lambda wl_id: ["MSFT"] if wl_id == "w2" else ["TSLA"]

    update = _update()
    await handlers.cmd_watchlist(update, _context(services, ["moomoo"]))
    text = await _reply_text(update)
    assert "pick one" in text
    assert "1. Tech" in text and "2. Blue Chips" in text

    update = _update()
    await handlers.cmd_watchlist(update, _context(services, ["moomoo", "blue", "chips"]))
    assert "imported from Moomoo" in await _reply_text(update)
    assert services.store.get_symbols(services.settings.symbols) == ("MSFT",)


@pytest.mark.asyncio
async def test_watchlist_moomoo_api_error_and_empty():
    services = _services()

    def boom():
        raise RuntimeError("simulated 403")

    services.client.list_watchlists = boom
    update = _update()
    await handlers.cmd_watchlist(update, _context(services, ["moomoo"]))
    text = await _reply_text(update)
    assert "Could not list your Moomoo watchlists" in text
    assert "simulated 403" in text
    assert "Set your list manually instead" in text

    services.client.list_watchlists = lambda: []
    update = _update()
    await handlers.cmd_watchlist(update, _context(services, ["moomoo"]))
    assert "No Moomoo watchlists found" in await _reply_text(update)


@pytest.mark.asyncio
async def test_watchlist_moomoo_respects_cap_with_warning():
    services = _services()
    many = [a + b for a in "ABCDEFGH" for b in "ABCDEFGH"]  # 64 valid tickers
    services.client.list_watchlists = lambda: [{"watchlist_id": "w1", "name": "Big"}]
    services.client.watchlist_symbols = lambda wl_id: many[:25]
    update = _update()
    await handlers.cmd_watchlist(update, _context(services, ["moomoo"]))
    text = await _reply_text(update)
    assert "first 20 of 25 imported" in text
    assert len(services.store.get_symbols(services.settings.symbols)) == 20


@pytest.mark.asyncio
async def test_watchlist_moomoo_denied_for_non_owner():
    services = _services()
    services.client.list_watchlists = lambda: [{"watchlist_id": "w1", "name": "Tech"}]
    update = _update(uid=999)
    await handlers.cmd_watchlist(update, _context(services, ["moomoo"]))
    assert (await _reply_text(update)) == "Not authorized."


# ── Render env auto-persist (Public API PUT upsert) ─────────

class _FakeResp:
    def __init__(self, status):
        self.status_code = status


def _patch_render_put(monkeypatch, status=200, exc=None):
    calls = []

    class _FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def put(self, url, **kwargs):
            calls.append((url, kwargs))
            if exc is not None:
                raise exc
            return _FakeResp(status)

    monkeypatch.setattr(handlers.httpx, "AsyncClient", _FakeAsyncClient)
    return calls


@pytest.mark.asyncio
async def test_sync_render_env_disabled_without_credentials():
    services = _services()
    assert await handlers.sync_render_env(services, ["TSLA"]) == ""


@pytest.mark.asyncio
async def test_sync_render_env_upserts_single_key(monkeypatch):
    services = _services(render_api_key="rk-test", render_service_id="svc-123")
    calls = _patch_render_put(monkeypatch, status=200)
    line = await handlers.sync_render_env(services, ["TSLA", "AMD"])
    assert "Saved to Render env" in line
    assert len(calls) == 1
    url, kwargs = calls[0]
    assert url == (
        "https://api.render.com/v1/services/svc-123/env-vars/STRATEGY_SYMBOLS"
    )
    assert kwargs["json"] == {"value": "TSLA,AMD"}
    assert kwargs["headers"]["Authorization"] == "Bearer rk-test"
    events = [kind for _t, kind, _d in services.store.recent_events(5)]
    assert "render_sync" in events


@pytest.mark.asyncio
async def test_sync_render_env_error_mapping(monkeypatch):
    services = _services(render_api_key="rk", render_service_id="svc-1")
    _patch_render_put(monkeypatch, status=401)
    assert "API key rejected" in await handlers.sync_render_env(services, ["A"])
    _patch_render_put(monkeypatch, status=404)
    assert "service not found" in await handlers.sync_render_env(services, ["A"])
    _patch_render_put(monkeypatch, status=500)
    assert "HTTP 500" in await handlers.sync_render_env(services, ["A"])
    _patch_render_put(monkeypatch, exc=RuntimeError("dns down"))
    assert "Render sync failed: dns down" in await handlers.sync_render_env(
        services, ["A"]
    )


@pytest.mark.asyncio
async def test_watchlist_set_replies_with_sync_status(monkeypatch):
    services = _services(render_api_key="rk", render_service_id="svc-1")
    _patch_render_put(monkeypatch, status=200)
    update = _update()
    await handlers.cmd_watchlist(update, _context(services, ["TSLA", "AMD"]))
    text = await _reply_text(update)
    assert "Watchlist set" in text
    assert "Saved to Render env" in text
    assert "To survive redeploys, set on Render" not in text  # replaced by sync


@pytest.mark.asyncio
async def test_watchlist_set_keeps_manual_line_when_sync_fails(monkeypatch):
    services = _services(render_api_key="rk", render_service_id="svc-1")
    _patch_render_put(monkeypatch, status=500)
    update = _update()
    await handlers.cmd_watchlist(update, _context(services, ["TSLA"]))
    text = await _reply_text(update)
    assert "Render sync failed (HTTP 500)" in text
    assert "Manual fallback: `STRATEGY_SYMBOLS=TSLA`" in text


@pytest.mark.asyncio
async def test_addsym_appends_sync_line(monkeypatch):
    services = _services(render_api_key="rk", render_service_id="svc-1")
    _patch_render_put(monkeypatch, status=200)
    update = _update()
    await handlers.cmd_addsym(update, _context(services, ["TSLA"]))
    text = await _reply_text(update)
    assert "Added to auto-trading: TSLA" in text
    assert "Saved to Render env" in text


@pytest.mark.asyncio
async def test_watchlist_view_shows_autosync_on():
    services = _services(render_api_key="rk", render_service_id="svc-1")
    update = _update()
    await handlers.cmd_watchlist(update, _context(services))
    text = await _reply_text(update)
    assert "Auto-sync: 💾 ON" in text


@pytest.mark.asyncio
async def test_watchlist_instruments_error_gets_actionable_hint():
    """A failed instrument lookup keeps the universe unchanged and gives options."""
    services = _services()
    services.client.list_watchlists = lambda: [{"watchlist_id": "w1", "name": "MY Favs"}]

    def boom(wl_id):
        raise RuntimeError(
            "get_instruments failed with HTTP 400: {'code': 'INVALID_SYMBOL', "
            "'message': 'requested symbols not found in category per sandbox data'}"
        )

    services.client.watchlist_symbols = boom
    update = _update()
    await handlers.cmd_watchlist(update, _context(services, ["moomoo"]))
    text = await _reply_text(update)
    assert "Watchlist import failed" in text
    assert "INVALID_SYMBOL" in text
    assert "Moomoo US paper quotes cannot resolve" in text
    assert "US-stock/ETF-only watchlist" in text
    assert "/watchlist AAPL MSFT TSLA" in text
    # universe must remain untouched on failure
    assert services.store.get_symbols(services.settings.symbols) == (
        "AAPL", "MSFT", "NVDA",
    )


@pytest.mark.asyncio
async def test_watchlist_generic_instruments_error_still_gives_options():
    services = _services()
    services.client.list_watchlists = lambda: [{"watchlist_id": "w1", "name": "Tech"}]

    def boom(wl_id):
        raise RuntimeError("connection reset")

    services.client.watchlist_symbols = boom
    update = _update()
    await handlers.cmd_watchlist(update, _context(services, ["moomoo"]))
    text = await _reply_text(update)
    assert "Watchlist import failed" in text
    assert "connection reset" in text
    assert "Moomoo US paper quotes cannot resolve" in text
    assert "set it manually" in text


# ── /strategy — multi-strategy owner command ────────────────

@pytest.mark.asyncio
async def test_strategy_view_shows_active_and_options():
    services = _services()
    update = _update()
    await handlers.cmd_strategy(update, _context(services))
    text = await _reply_text(update)
    assert "Active strategy" in text
    assert "EMA(9/21) pullback" in text            # the one live rule
    assert "/strategy ema921" in text
    assert "/strategy sma" not in text             # SMA removed from options


@pytest.mark.asyncio
async def test_strategy_switch_ema921_applies_live():
    services = _services()
    update = _update()
    await handlers.cmd_strategy(update, _context(services, ["ema921"]))
    text = await _reply_text(update)
    assert "Strategy set" in text
    assert "EMA(9/21) pullback" in text
    assert services.store.get_state("strategy") == "ema_pullback"
    kinds = [kind for _t, kind, _d in services.store.recent_events(5)]
    assert "strategy_set" in kinds

    # view now reflects the new active strategy
    update2 = _update()
    await handlers.cmd_strategy(update2, _context(services))
    text2 = await _reply_text(update2)
    assert "Current: EMA(9/21) pullback" in text2   # active label shown
    assert "SMA(20/50)" not in text2               # never claimed again


@pytest.mark.asyncio
async def test_strategy_alias_and_unknown_input():
    services = _services()
    update = _update()
    await handlers.cmd_strategy(update, _context(services, ["pullback"]))
    assert services.store.get_state("strategy") == "ema_pullback"

    update2 = _update()
    await handlers.cmd_strategy(update2, _context(services, ["frobnicate"]))
    text = await _reply_text(update2)
    assert "Unknown strategy" in text
    # legacy sma input is rejected too — SMA is no longer a strategy
    update3 = _update()
    await handlers.cmd_strategy(update3, _context(services, ["sma"]))
    assert "Unknown strategy" in await _reply_text(update3)
    assert services.store.get_state("strategy") == "ema_pullback"  # unchanged


@pytest.mark.asyncio
async def test_strategy_denied_for_non_owner():
    services = _services()
    update = _update(uid=99)
    await handlers.cmd_strategy(update, _context(services, ["ema921"]))
    text = await _reply_text(update)
    assert "Not authorized" in text
    assert services.store.get_state("strategy") is None


@pytest.mark.asyncio
async def test_strategy_syncs_strategy_env(monkeypatch):
    services = _services(render_api_key="rk", render_service_id="svc-1")
    calls = _patch_render_put(monkeypatch, status=200)
    update = _update()
    await handlers.cmd_strategy(update, _context(services, ["ema921"]))
    text = await _reply_text(update)
    assert "Saved to Render env" in text
    url, kwargs = calls[0]
    assert url.endswith("/env-vars/STRATEGY")
    assert kwargs["json"] == {"value": "ema_pullback"}


# ── task-25: /patterns · /briefing · /autoresearch ──────────────────


@pytest.mark.asyncio
async def test_patterns_command_returns_scan():
    services = _services()
    update = _update()
    await handlers.cmd_patterns(update, _context(services, ["AAPL"]))
    text = await _reply_text(update)
    assert "AAPL" in text
    assert "bars" in text
    assert "\u2022" in text  # bullet line for flags or the empty note


@pytest.mark.asyncio
async def test_patterns_defaults_to_first_universe_symbol():
    services = _services()
    update = _update()
    await handlers.cmd_patterns(update, _context(services))
    text = await _reply_text(update)
    assert services.settings.symbols[0] in text


@pytest.mark.asyncio
async def test_patterns_rejects_bad_ticker_and_non_owner():
    services = _services()
    update = _update()
    await handlers.cmd_patterns(update, _context(services, ["BAD!"]))
    text = await _reply_text(update)
    assert "Not a valid ticker" in text

    update2 = _update(uid=999)
    await handlers.cmd_patterns(update2, _context(services, ["AAPL"]))
    text2 = await _reply_text(update2)
    assert text2 == "Not authorized."


@pytest.mark.asyncio
async def test_briefing_usage_shows_current_state():
    services = _services()
    update = _update()
    await handlers.cmd_briefing(update, _context(services))
    text = await _reply_text(update)
    assert "/briefing on|off" in text
    assert "ON" in text  # default is on


@pytest.mark.asyncio
async def test_briefing_toggle_persists_and_logs():
    services = _services()
    update = _update()
    await handlers.cmd_briefing(update, _context(services, ["off"]))
    text = await _reply_text(update)
    assert "disabled" in text
    assert services.store.get_state("briefing") == "0"
    kinds = [k for _t, k, _d in services.store.recent_events(5)]
    assert "briefing_toggle" in kinds

    # flipping again works; repeating the same value is a no-op note
    update2 = _update()
    await handlers.cmd_briefing(update2, _context(services, ["on"]))
    text2 = await _reply_text(update2)
    assert "ENABLED" in text2
    assert services.store.get_state("briefing") == "1"

    update3 = _update()
    await handlers.cmd_briefing(update3, _context(services, ["on"]))
    text3 = await _reply_text(update3)
    assert "Already ON" in text3


@pytest.mark.asyncio
async def test_autoresearch_toggle_and_usage():
    services = _services()
    update = _update()
    await handlers.cmd_autoresearch(update, _context(services))
    text = await _reply_text(update)
    assert "/autoresearch on|off" in text

    update2 = _update()
    await handlers.cmd_autoresearch(update2, _context(services, ["off"]))
    text2 = await _reply_text(update2)
    assert "disabled" in text2
    assert services.store.get_state("autoresearch") == "0"

    update3 = _update()
    await handlers.cmd_autoresearch(update3, _context(services, ["on"]))
    text3 = await _reply_text(update3)
    assert "ENABLED" in text3
    assert "\u22653%" in text3  # threshold shown to the owner
    kinds = [k for _t, k, _d in services.store.recent_events(5)]
    assert "autoresearch_toggle" in kinds


@pytest.mark.asyncio
async def test_briefing_and_autoresearch_denied_for_non_owner():
    services = _services()
    update = _update(uid=999)
    await handlers.cmd_briefing(update, _context(services, ["off"]))
    text = await _reply_text(update)
    assert text == "Not authorized."
    assert services.store.get_state("briefing") is None


@pytest.mark.asyncio
async def test_chatlog_requires_owner():
    services = _services()
    update = _update(uid=999)
    await handlers.cmd_chatlog(update, _context(services))
    text = await _reply_text(update)
    assert text == "Not authorized."


@pytest.mark.asyncio
async def test_chatlog_empty_state_points_at_next_deploy():
    services = _services()
    update = _update()
    await handlers.cmd_chatlog(update, _context(services))
    text = await _reply_text(update)
    assert "No chat log yet" in text


@pytest.mark.asyncio
async def test_chatlog_shows_stored_conversation():
    services = _services()
    services.store.log_message(OWNER, "user", "why is it HOLD?")
    services.store.log_message(OWNER, "bot", "No pullback to EMA9 yet.")
    update = _update()
    await handlers.cmd_chatlog(update, _context(services, ["5"]))
    text = await _reply_text(update)
    assert "Chat log (last 2)" in text
    assert "You: why is it HOLD?" in text
    assert "Bot: No pullback to EMA9 yet." in text


@pytest.mark.asyncio
async def test_chatlog_limit_clamped_to_100_and_paged():
    services = _services()
    for i in range(150):
        # 500-char bodies force real paging (100 lines ≫ one 3900-char message)
        services.store.log_message(OWNER, "user", f"m{i} " + "x" * 500)
    update = _update()
    await handlers.cmd_chatlog(update, _context(services, ["99999"]))
    calls = update.effective_message.reply_text.await_args_list
    assert 1 <= len(calls) <= 3  # at most 3 pages, no extra note needed
    joined = "\n".join(c.args[0] for c in calls)
    assert "m149" in joined       # the NEWEST message is always shown
    assert "omitted" in calls[0].args[0]  # older window dropped, stated
    assert "m50" not in joined    # oldest of the 100 falls outside the window
    # exactly the newest 100 were requested; nothing beyond it exists
    assert "m150" not in joined


@pytest.mark.asyncio
async def test_chatlog_bad_arg_falls_back_to_default():
    services = _services()
    services.store.log_message(OWNER, "user", "hello")
    update = _update()
    await handlers.cmd_chatlog(update, _context(services, ["abc"]))
    text = await _reply_text(update)
    assert "hello" in text


@pytest.mark.asyncio
async def test_status_shows_account_id_when_available():
    services = _services()
    services.client.resolve_account = lambda: "acct-9f32c1"
    update = _update()
    await handlers.cmd_status(update, _context(services))
    text = await _reply_text(update)
    assert "Account: acct-9f32c1" in text


@pytest.mark.asyncio
async def test_accounts_command_lists_and_marks_current():
    services = _services()
    services.client.list_accounts = lambda: [
        {"accountId": "acct-1", "equity": 1_000_000.0,
         "equity_err": "", "positions": {}, "pos_err": ""},
        {"accountId": "acct-2", "equity": "",
         "equity_err": "unexpected account", "positions": {"NVDA": 10.0},
         "pos_err": ""},
    ]
    services.client.resolve_account = lambda: "acct-1"
    update = _update()
    await handlers.cmd_accounts(update, _context(services))
    text = await _reply_text(update)
    assert "acct-1" in text and "acct-2" in text
    assert "bot uses" in text
    assert "positions: NVDA x10" in text          # smoking gun
    assert "equity unavailable" in text           # failure surfaced, not hidden
    assert "`unexpected account`" in text         # backticked: Markdown-safe
    assert "likely your app's" in text           # auto-hint (only holder)
    assert "MOOMOO_ACCOUNT_ID=acct-2" in text    # ready-to-copy pin
    assert text.index("acct-1") < text.index("acct-2")


@pytest.mark.asyncio
async def test_accounts_command_owner_only():
    update = _update()
    update.effective_user.id = 999
    await handlers.cmd_accounts(update, _context(_services()))
    assert "not authorized" in (await _reply_text(update)).lower()


@pytest.mark.asyncio
async def test_accounts_hint_when_no_account_holds_positions():
    """All five fresh (the actual Dec-24 state): the listing must say the
    app is likely on a different Moomoo user instead of hinting a pin."""
    services = _services()
    services.client.list_accounts = lambda: [
        {"accountId": "acct-1", "equity": 1_000_000.0,
         "equity_err": "", "positions": {}, "pos_err": ""},
        {"accountId": "acct-2", "equity": 1_000_000.0,
         "equity_err": "", "positions": {}, "pos_err": ""},
    ]
    services.client.resolve_account = lambda: "acct-1"
    update = _update()
    await handlers.cmd_accounts(update, _context(services))
    text = await _reply_text(update)
    assert "None of these accounts holds ANY position" in text
    assert "different Moomoo user" in text
    assert "likely your app's" not in text


# ── /buy /sell manual market orders ──────────────────────────────────


def _trade_services():
    services = _services()
    calls = []

    async def fake_submit(symbol, side, qty, price):
        calls.append({"symbol": symbol, "side": side, "qty": qty, "price": price})
        return f"submitted {symbol}"

    services.executor = SimpleNamespace(submit_market=fake_submit, calls=calls)
    return services


@pytest.mark.asyncio
async def test_buy_market_autoadds_symbol_and_submits():
    services = _trade_services()
    update = _update()
    await handlers.cmd_buy(update, _context(services, args=["tsla", "5"]))
    text = await _reply_text(update)
    assert "✅ MARKET BUY TSLA x5" in text
    call = services.executor.calls[0]
    assert call["side"] == "BUY" and call["qty"] == 5
    assert call["price"] > 0, "journal reference price from bars"
    assert "TSLA" in services.store.get_symbols(services.settings.symbols)
    assert "stop-loss now manages it" in text


@pytest.mark.asyncio
async def test_buy_usage_and_qty_validation():
    services = _trade_services()
    update = _update()
    await handlers.cmd_buy(update, _context(services, args=[]))
    assert "Usage: /buy" in await _reply_text(update)

    update = _update()
    await handlers.cmd_buy(update, _context(services, args=["NVDA", "lots"]))
    assert "whole number" in await _reply_text(update)
    assert services.executor.calls == []


@pytest.mark.asyncio
async def test_buy_blocked_when_kill_switch_on():
    services = _trade_services()
    services.store.set_kill(True)
    update = _update()
    await handlers.cmd_buy(update, _context(services, args=["NVDA", "10"]))
    assert "Kill switch" in await _reply_text(update)
    assert services.executor.calls == []


@pytest.mark.asyncio
async def test_buy_rejection_shows_reason_inline():
    services = _services()

    async def reject(symbol, side, qty, price):
        return f"preview_rejected {symbol}: limit price far from market"

    services.executor = SimpleNamespace(submit_market=reject, calls=[])
    update = _update()
    await handlers.cmd_buy(update, _context(services, args=["NVDA", "10"]))
    text = await _reply_text(update)
    assert "rejected" in text
    assert "limit price far from market" in text


@pytest.mark.asyncio
async def test_sell_defaults_to_whole_position():
    services = _trade_services()
    update = _update()
    await handlers.cmd_sell(update, _context(services, args=["AAPL"]))
    text = await _reply_text(update)
    assert "✅ MARKET SELL AAPL x3" in text  # Client fake holds AAPL: 3.0
    assert services.executor.calls[0]["side"] == "SELL"
    assert services.executor.calls[0]["qty"] == 3


@pytest.mark.asyncio
async def test_sell_clamps_to_held_and_rejects_unknown_position():
    services = _trade_services()
    update = _update()
    await handlers.cmd_sell(update, _context(services, args=["AAPL", "99"]))
    text = await _reply_text(update)
    assert services.executor.calls[0]["qty"] == 3  # no shorting via typo
    assert "clamped" in text

    update = _update()
    await handlers.cmd_sell(update, _context(services, args=["TSLA"]))
    assert "No TSLA position" in await _reply_text(update)
    assert len(services.executor.calls) == 1  # only the AAPL attempt


@pytest.mark.asyncio
async def test_sell_allowed_while_killed_but_buy_is_not():
    services = _trade_services()
    services.store.set_kill(True)
    update = _update()
    await handlers.cmd_sell(update, _context(services, args=["AAPL"]))
    assert "✅ MARKET SELL" in await _reply_text(update)
    assert services.executor.calls[0]["side"] == "SELL"


@pytest.mark.asyncio
async def test_buy_and_sell_are_owner_only():
    services = _trade_services()
    update = _update(uid=999)
    await handlers.cmd_buy(update, _context(services, args=["NVDA", "10"]))
    assert "not authorized" in (await _reply_text(update)).lower()

    update = _update(uid=999)
    await handlers.cmd_sell(update, _context(services, args=["AAPL"]))
    assert "not authorized" in (await _reply_text(update)).lower()
    assert services.executor.calls == []
