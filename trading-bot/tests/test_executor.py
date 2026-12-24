from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from tradebot.config import Settings
from tradebot.executor import TradingExecutor, is_market_hours
from tradebot.store import Store

NY = ZoneInfo("America/New_York")
WED_NOON = datetime(2026, 12, 16, 12, 0, tzinfo=NY)    # Wednesday
SAT_NOON = datetime(2026, 12, 19, 12, 0, tzinfo=NY)    # Saturday

# EMA(9/21) pullback fixtures (the only live strategy; see test_strategy):
# flat base -> rally -> dip below EMA9 -> reclaim = BUY; long base -> break = SELL.
BUY_SERIES = [100.0] * 30 + [101, 102, 103, 104, 105, 96.0, 102.0]  # BUY @ 102
SELL_SERIES = [100.0] * 30 + [95.0, 90.0]                          # SELL @ 90


def _bars(closes):
    return [
        {"time": i, "open": c, "high": c, "low": c, "close": c, "volume": 1}
        for i, c in enumerate(closes)
    ]


class FakeClient:
    def __init__(self, closes=None, equity=10_000.0, positions=None,
                 open_orders=None, preview_status=200, place_status=200):
        self.closes = closes or []
        self.equity = equity
        self._positions = positions or {}
        self._open_orders = open_orders or []
        self.preview_status = preview_status
        self.place_status = place_status
        self.placed = []
        self.previewed = []
        self.bars_error = False

    def balance(self):
        return self.equity

    def positions(self):
        return dict(self._positions)

    def open_orders(self):
        return list(self._open_orders)

    def bars(self, symbol, timespan, count):
        if self.bars_error:
            raise RuntimeError("feed down")
        return _bars(self.closes)

    def preview(self, orders):
        self.previewed.append(orders)
        return self.preview_status == 200, {"ok": self.preview_status == 200}

    def place(self, orders):
        self.placed.append(orders)
        return self.place_status == 200, {"orderId": "o-1"}

    def cancel(self, client_order_id):
        return True, {}


def _settings(**overrides) -> Settings:
    base = dict(
        telegram_token="t",
        owner_id=7,
        webull_app_key="k",
        webull_app_secret="s",
        region="us",
        sandbox_host="api.sandbox.webull.com",
        fast=2,
        slow=3,
        symbols=("AAPL",),
        per_trade_notional=1000.0,
        max_positions=3,
        daily_max_loss=200.0,
    )
    base.update(overrides)
    return Settings(**base)


def _executor(settings, client, store, now=WED_NOON):
    return TradingExecutor(settings, client, store, now_fn=lambda: now)


# ── market hours ─────────────────────────────────────────

def test_market_hours_gate():
    assert is_market_hours(WED_NOON)
    assert not is_market_hours(SAT_NOON)
    assert not is_market_hours(datetime(2026, 12, 16, 8, 0, tzinfo=NY))   # pre-open
    assert not is_market_hours(datetime(2026, 12, 16, 16, 0, tzinfo=NY))   # at close
    assert is_market_hours(datetime(2026, 12, 16, 15, 59, tzinfo=NY))


# ── cycle behaviour ──────────────────────────────────────

@pytest.mark.asyncio
async def test_cycle_skips_when_market_closed():
    store = Store(":memory:")
    client = FakeClient(closes=BUY_SERIES)
    summary = await _executor(_settings(), client, store, now=SAT_NOON).cycle()
    assert summary["skipped"] == "market_closed"
    assert not client.placed


@pytest.mark.asyncio
async def test_kill_switch_stops_cycle():
    store = Store(":memory:")
    store.set_kill(True)
    client = FakeClient(closes=BUY_SERIES)
    summary = await _executor(_settings(), client, store).cycle()
    assert summary["killed"]
    assert summary["skipped"] == "killed"
    assert not client.placed


@pytest.mark.asyncio
async def test_buy_flow_previews_then_places_and_logs():
    store = Store(":memory:")
    client = FakeClient(closes=BUY_SERIES)
    summary = await _executor(_settings(), client, store).cycle()

    assert summary["market_open"] is True
    assert client.previewed, "preview must happen"
    assert len(client.placed) == 1, "exactly one order placed"
    order = client.placed[0][0]
    assert order["side"] == "BUY"
    assert order["symbol"] == "AAPL"
    assert order["quantity"] == "9"           # 1000 notional / 102 price
    assert order["order_type"] == "LIMIT"

    row = store._conn.execute("SELECT status, side FROM orders").fetchone()
    assert row["status"] == "submitted" and row["side"] == "BUY"

    day = WED_NOON.date().isoformat()
    assert store.day_start_equity(day) == pytest.approx(10_000.0)


@pytest.mark.asyncio
async def test_sell_flow_closes_held_position():
    store = Store(":memory:")
    client = FakeClient(closes=SELL_SERIES, positions={"AAPL": 10.0})
    await _executor(_settings(), client, store).cycle()
    assert len(client.placed) == 1
    order = client.placed[0][0]
    assert order["side"] == "SELL"
    assert order["quantity"] == "10"


@pytest.mark.asyncio
async def test_daily_loss_cap_blocks_buys():
    # Since the safety pack, a breached cap AUTO-HALTS the cycle up front
    # (see test_daily_loss_cap_auto_halts_and_pings) — no entries, no loop.
    store = Store(":memory:")
    store.set_day_start_equity(WED_NOON.date().isoformat(), 12_000.0)
    client = FakeClient(closes=BUY_SERIES, equity=10_000.0)  # -2000 vs cap 200
    summary = await _executor(_settings(), client, store).cycle()
    assert not client.placed
    assert store.killed is True
    assert summary["skipped"] == "daily_loss_cap"


@pytest.mark.asyncio
async def test_preview_rejection_never_places():
    store = Store(":memory:")
    client = FakeClient(closes=BUY_SERIES, preview_status=400)
    await _executor(_settings(), client, store).cycle()
    assert not client.placed
    row = store._conn.execute("SELECT status FROM orders").fetchone()
    assert row["status"] == "preview_rejected"


@pytest.mark.asyncio
async def test_pending_order_blocks_duplicate_entry():
    store = Store(":memory:")
    client = FakeClient(
        closes=BUY_SERIES,
        open_orders=[{"client_order_id": "x", "symbol": "AAPL"}],
    )
    summary = await _executor(_settings(), client, store).cycle()
    assert not client.placed
    assert any("blocked BUY" in action for action in summary["actions"])


@pytest.mark.asyncio
async def test_bars_failure_is_logged_not_fatal():
    store = Store(":memory:")
    client = FakeClient(closes=BUY_SERIES)
    client.bars_error = True
    summary = await _executor(_settings(), client, store).cycle()
    assert summary["market_open"] is True
    assert any(kind == "bars_error" for _, kind, _ in store.recent_events(20))
    assert not client.placed


# ── unlimited universe + trade pings ────────────────────────

@pytest.mark.asyncio
async def test_cycle_trades_runtime_symbol_universe():
    """The strategy must follow /addsym overrides, not just boot settings."""
    store = Store(":memory:")
    store.set_symbols(["MSFT"])  # boot settings say AAPL
    client = FakeClient(closes=BUY_SERIES, equity=10_000.0)
    ex = _executor(_settings(), client, store)
    summary = await ex.cycle()
    assert summary["market_open"] is True
    assert client.placed, "BUY signal on the active universe symbol must submit"
    assert client.placed[0][0]["symbol"] == "MSFT"


@pytest.mark.asyncio
async def test_submit_pings_owner_on_success():
    store = Store(":memory:")
    client = FakeClient()
    ex = _executor(_settings(), client, store)
    pings: list[str] = []

    async def notifier(text: str) -> None:
        pings.append(text)

    ex.notifier = notifier
    result = await ex._submit("AAPL", "BUY", 3, 250.0)
    assert result.startswith("submitted")
    assert len(pings) == 1
    assert "PAPER TRADE: BUY AAPL x3 @ 250.00" in pings[0]


@pytest.mark.asyncio
async def test_submit_never_pings_on_failure():
    store = Store(":memory:")
    client = FakeClient(place_status=500)
    ex = _executor(_settings(), client, store)
    pings: list[str] = []

    async def notifier(text: str) -> None:
        pings.append(text)

    ex.notifier = notifier
    result = await ex._submit("AAPL", "BUY", 3, 250.0)
    assert result == "place_rejected AAPL"
    assert pings == []


@pytest.mark.asyncio
async def test_notifier_failure_does_not_break_submit():
    store = Store(":memory:")
    client = FakeClient()
    ex = _executor(_settings(), client, store)

    async def boom(text: str) -> None:
        raise RuntimeError("telegram down")

    ex.notifier = boom
    result = await ex._submit("AAPL", "BUY", 3, 250.0)
    assert result.startswith("submitted")  # trading survives a failed DM


# ── safety & risk pack ──────────────────────────────────────

@pytest.mark.asyncio
async def test_daily_loss_cap_auto_halts_and_pings():
    store = Store(":memory:")
    store.set_day_start_equity("2026-12-16", 10_500.0)   # day start above equity
    client = FakeClient(closes=BUY_SERIES, equity=10_000.0)  # P&L -500 ≤ -200
    ex = _executor(_settings(), client, store)
    pings: list[str] = []

    async def notifier(text: str) -> None:
        pings.append(text)

    ex.notifier = notifier
    summary = await ex.cycle()

    assert store.killed is True
    assert summary["skipped"] == "daily_loss_cap"
    assert any("Daily loss cap" in p for p in pings)
    assert not client.placed, "no entries may fire once the cap trips"
    events = [kind for _t, kind, _d in store.recent_events(10)]
    assert "kill" in events


@pytest.mark.asyncio
async def test_signal_ping_fires_once_per_change_and_entry_recorded():
    store = Store(":memory:")
    client = FakeClient(closes=BUY_SERIES, equity=10_000.0)
    ex = _executor(_settings(), client, store)
    pings: list[str] = []

    async def notifier(text: str) -> None:
        pings.append(text)

    ex.notifier = notifier
    await ex.cycle()                     # HOLD → BUY: signal ping + trade ping
    assert float(store.get_state("entry_price_AAPL")) == 102.0
    client._positions = {"AAPL": 3.0}    # now holding
    await ex.cycle()                     # BUY again: no new signal ping

    signal_pings = [p for p in pings if p.startswith("📈 SIGNAL")]
    assert len(signal_pings) == 1
    assert "BUY AAPL" in signal_pings[0]
    assert len([p for p in pings if "PAPER TRADE" in p]) == 1


@pytest.mark.asyncio
async def test_stop_loss_exits_and_pings():
    store = Store(":memory:")
    store.set_state("entry_price_AAPL", "30.0")           # entry far above market
    # low-price series: stop = 29.40, last close 29 < stop → STOP-LOSS fires
    client = FakeClient(closes=[30.0, 29.0], equity=10_000.0, positions={"AAPL": 3.0})
    ex = _executor(_settings(), client, store)            # default stop 2% → 29.40
    pings: list[str] = []

    async def notifier(text: str) -> None:
        pings.append(text)

    ex.notifier = notifier
    summary = await ex.cycle()

    assert client.placed, "stop-loss must submit the SELL"
    assert any("STOP-LOSS" in p for p in pings)
    assert store.get_state("entry_price_AAPL") == ""      # entry cleared
    events = [kind for _t, kind, _d in store.recent_events(10)]
    assert "stop_loss" in events
    assert any(str(a).startswith("submitted") for a in summary["actions"])


@pytest.mark.asyncio
async def test_blocked_signal_pings_the_reason():
    store = Store(":memory:")
    store.set_symbols(["AAPL"])
    client = FakeClient(closes=BUY_SERIES, equity=10_000.0, positions={"MSFT": 5.0})
    ex = _executor(_settings(max_positions=1), client, store)
    pings: list[str] = []

    async def notifier(text: str) -> None:
        pings.append(text)

    ex.notifier = notifier
    await ex.cycle()

    blocked = [p for p in pings if "SIGNAL: BUY AAPL" in p and "blocked" in p]
    assert blocked, f"expected a blocked-signal ping, got: {pings}"
    assert "max positions" in blocked[0]


@pytest.mark.asyncio
async def test_error_ping_fires_then_throttles():
    import time as time_mod

    import tradebot.executor as exmod

    store = Store(":memory:")
    client = FakeClient()
    ex = _executor(_settings(), client, store)
    pings: list[str] = []

    async def notifier(text: str) -> None:
        pings.append(text)

    ex.notifier = notifier
    await ex._ping_error("boom one")                       # first → always pings
    ex._last_error_ping = time_mod.monotonic()             # just pinged
    await ex._ping_error("boom two")                       # inside window → throttled
    ex._last_error_ping = time_mod.monotonic() - (exmod.ERROR_PING_THROTTLE + 1)
    await ex._ping_error("boom three")                     # past window → pings
    assert len(pings) == 2
    assert "boom one" in pings[0] and "boom three" in pings[1]
    assert "Strategy error" in pings[0]


@pytest.mark.asyncio
async def test_default_strategy_is_ema_and_legacy_store_migrates():
    """EMA(9/21) is the only live rule; stale sma_cross values normalize."""
    store = Store(":memory:")
    client = FakeClient(closes=BUY_SERIES, equity=10_000.0)
    ex = _executor(_settings(), client, store)
    pings: list[str] = []

    async def notifier(text: str) -> None:
        pings.append(text)

    ex.notifier = notifier
    await ex.cycle()                                # default ema_pullback → BUY
    signal_pings = [p for p in pings if p.startswith("📈 SIGNAL")]
    assert len(signal_pings) == 1 and "BUY AAPL" in signal_pings[0]
    assert ex._active_strategy == "ema_pullback"
    assert ex._last_signal.get("AAPL") == "BUY"

    # Legacy value left over from before the SMA removal: migrates to EMA,
    # same rules → no re-announce, no duplicate entry while holding.
    client._positions = {"AAPL": 3.0}
    store.set_state("strategy", "sma_cross")
    await ex.cycle()
    assert ex._active_strategy == "ema_pullback"     # normalized, not sma
    assert ex._last_signal.get("AAPL") == "BUY"      # re-primed under EMA
    assert len(client.placed) == 1                   # no duplicate entry
    assert len([p for p in pings if p.startswith("📈 SIGNAL")]) == 1


# ── task-25: big-move hook + session move detection ─────────────────


def test_session_move_pct_five_bar_fallback():
    from tradebot.executor import session_move_pct

    closes = [100.0] * 5 + [106.0]
    pct = session_move_pct(_bars(closes), closes)
    assert pct == pytest.approx(6.0, abs=1e-9)


def test_session_move_pct_uses_previous_session_close():
    from datetime import datetime as _dt

    from tradebot.executor import session_move_pct

    yesterday = _dt(2026, 12, 15, 16, 0, tzinfo=NY).timestamp()
    today_open = _dt(2026, 12, 16, 9, 35, tzinfo=NY).timestamp()
    today_now = _dt(2026, 12, 16, 11, 0, tzinfo=NY).timestamp()
    bars = [
        {"time": yesterday, "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1},
        {"time": yesterday + 60, "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1},
        {"time": yesterday + 120, "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1},
        {"time": yesterday + 180, "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1},
        {"time": today_open, "open": 100.0, "high": 103.0, "low": 100.0, "close": 103.0, "volume": 1},
        {"time": today_now, "open": 103.0, "high": 103.5, "low": 103.0, "close": 103.4, "volume": 1},
    ]
    closes = [b["close"] for b in bars]
    # prev session close = 100 (last bar before today's NY midnight), now 103.4
    pct = session_move_pct(bars, closes)
    assert pct == pytest.approx(3.4, abs=1e-9)


@pytest.mark.asyncio
async def test_on_big_move_hook_fires_on_threshold_cross():
    store = Store(":memory:")
    client = FakeClient(closes=[100.0] * 30 + [100.0, 100.0, 100.0, 100.0, 100.0, 106.0])
    executor = _executor(_settings(), client, store)
    fired = []

    async def hook(symbol, move_pct):
        fired.append((symbol, move_pct))

    executor.on_big_move = hook
    summary = await executor.cycle()
    assert summary["market_open"] is True
    assert len(fired) == 1
    symbol, pct = fired[0]
    assert symbol == "AAPL"
    assert pct == pytest.approx(6.0, abs=1e-6)


@pytest.mark.asyncio
async def test_on_big_move_hook_quiet_on_flat_series():
    store = Store(":memory:")
    client = FakeClient(closes=[100.0] * 36)
    executor = _executor(_settings(), client, store)
    fired = []

    async def hook(symbol, move_pct):
        fired.append(symbol)

    executor.on_big_move = hook
    await executor.cycle()
    assert not fired


@pytest.mark.asyncio
async def test_on_big_move_hook_error_does_not_kill_cycle():
    store = Store(":memory:")
    client = FakeClient(closes=[100.0] * 30 + [100.0, 100.0, 100.0, 100.0, 100.0, 106.0])
    executor = _executor(_settings(), client, store)

    async def hook(symbol, move_pct):
        raise RuntimeError("ai down")

    executor.on_big_move = hook
    summary = await executor.cycle()  # must not raise
    assert summary["market_open"] is True
    kinds = [k for _t, k, _d in store.recent_events(50)]
    assert "big_move_error" in kinds


# ── hotfix: production ISO bar times must never crash the cycle ──────
# Exact format from the live error ping: could not convert string to
# float: '2026-12-09T17:30:00.000+0000'

ISO_T = "2026-12-09T17:30:00.000+0000"


def test_bar_epoch_accepts_production_iso_string():
    from datetime import datetime as _dt, timezone

    from tradebot.executor import _bar_epoch

    epoch = _bar_epoch(ISO_T)
    assert epoch > 1e9
    assert _dt.fromtimestamp(epoch, tz=timezone.utc) == _dt(
        2026, 12, 9, 17, 30, tzinfo=timezone.utc
    )


def test_bar_epoch_never_raises_on_anything():
    from tradebot.executor import _bar_epoch

    for garbage in (None, "", "not-a-date", "2026-13-45T99:99:99", True, [1], {"t": 1}):
        assert _bar_epoch(garbage) == 0.0
    assert _bar_epoch(1765000000) == 1765000000.0
    assert _bar_epoch(1765000000000) == 1765000000.0  # milliseconds → seconds


def test_session_move_pct_with_iso_times_uses_prev_session():
    from tradebot.executor import session_move_pct

    stamps = [
        "2026-12-15T16:00:00.000+0000",
        "2026-12-15T17:00:00.000+0000",
        "2026-12-15T18:00:00.000+0000",
        "2026-12-15T19:00:00.000+0000",   # yesterday's session (before today's NY midnight)
        "2026-12-16T14:30:00.000+0000",
        "2026-12-16T16:00:00.000+0000",   # today
    ]
    closes = [100.0] * 4 + [103.0, 103.4]
    bars = [
        {"time": s, "open": c, "high": c, "low": c, "close": c, "volume": 1}
        for s, c in zip(stamps, closes)
    ]
    # prev-session close = 100 → (103.4 / 100 - 1) = +3.4%
    assert session_move_pct(bars, closes) == pytest.approx(3.4, abs=1e-6)


def test_session_move_pct_garbage_times_fall_back_to_five_bar():
    from tradebot.executor import session_move_pct

    closes = [100.0] * 5 + [106.0]
    bars = [{"time": "garbage", "close": c} for c in closes]
    assert session_move_pct(bars, closes) == pytest.approx(6.0, abs=1e-9)


@pytest.mark.asyncio
async def test_cycle_survives_iso_bar_times():
    """Regression: ISO time strings crashed session_move_pct BEFORE
    generate_for — every cycle died pre-signal with the exact error ping
    from production ('could not convert string to float: 2026-12-09T…')."""
    store = Store(":memory:")
    client = FakeClient(closes=[100.0] * 36)

    def iso_bars(symbol, timespan, count):
        return [
            {"time": ISO_T, "open": c, "high": c, "low": c, "close": c, "volume": 1}
            for c in client.closes
        ]

    client.bars = iso_bars
    executor = _executor(_settings(), client, store)
    fired = []

    async def hook(symbol, move_pct):
        fired.append(symbol)

    executor.on_big_move = hook
    summary = await executor.cycle()  # must not raise

    assert summary["market_open"] is True
    kinds = [k for _t, k, _d in store.recent_events(100)]
    assert "cycle_error" not in kinds
    assert "move_pct_error" not in kinds
    assert not fired  # flat closes → 0% move → hook stays quiet


# ── re-buy guard: 'submitted' DM must never repeat per cycle ────────


@pytest.mark.asyncio
async def test_buy_not_resubmitted_when_position_feed_stays_empty():
    """The production bug: positions() returned {} (payload shape), so
    'symbol not in positions' stayed true and every cycle re-submitted
    the BUY — one 'PAPER TRADE … submitted' DM per minute."""
    store = Store(":memory:")
    client = FakeClient(closes=BUY_SERIES)
    client.positions = lambda: {}  # feed misses the fill forever
    executor = _executor(_settings(), client, store)

    await executor.cycle()
    assert len(client.placed) == 1, "first BUY submits"

    for _ in range(3):
        summary = await executor.cycle()
    assert len(client.placed) == 1, "cooldown must block re-submission"
    assert any("cooldown" in a for a in summary["actions"])
    orders = [k for _t, k, _d in store.recent_events(50)]
    assert orders.count("order_submitted") == 1


@pytest.mark.asyncio
async def test_cooldown_expires_and_allows_rebuy():
    import time as _t

    from tradebot.executor import ENTRY_REBUY_COOLDOWN

    store = Store(":memory:")
    client = FakeClient(closes=BUY_SERIES)
    client.positions = lambda: {}
    executor = _executor(_settings(), client, store)
    await executor.cycle()
    assert len(client.placed) == 1

    store.set_state("last_buy_AAPL", str(_t.time() - ENTRY_REBUY_COOLDOWN - 5))
    await executor.cycle()
    assert len(client.placed) == 2, "expired cooldown allows a fresh entry"


@pytest.mark.asyncio
async def test_pending_symbols_recognise_ticker_symbol_alias():
    store = Store(":memory:")
    client = FakeClient(closes=BUY_SERIES)
    client.open_orders = lambda: [{"tickerSymbol": "AAPL", "orderId": "o1"}]
    executor = _executor(_settings(), client, store)
    summary = await executor.cycle()
    assert client.placed == [], "pending order must block the entry"
    kinds = [k for _t, k, _d in store.recent_events(50)]
    assert "risk_block" in kinds
    assert any("pending" in a for a in summary["actions"])


# ── frozen-feed guard + rejection notices ────────────────────────────


@pytest.mark.asyncio
async def test_stale_feed_blocks_orders_and_notifies_once_per_day():
    """The live incident: sandbox bars froze at Dec-10 prices while the
    app showed live ones — the bot kept submitting LIMITs at 127.02."""
    store = Store(":memory:")
    client = FakeClient(closes=BUY_SERIES)
    stale_iso = "2026-12-10T14:30:00.000+0000"  # far older than 3h
    client.bars = lambda s, t, n: [
        {"time": stale_iso, "open": c, "high": c, "low": c, "close": c, "volume": 1}
        for c in client.closes
    ]
    executor = _executor(_settings(), client, store)
    pings = []

    async def notifier(text: str) -> None:
        pings.append(text)

    executor.notifier = notifier

    summary = await executor.cycle()
    assert client.placed == [], "stale feed must never place orders"
    assert any("stale" in a for a in summary["actions"])
    assert any("STALE DATA" in p for p in pings)

    await executor.cycle()
    assert client.placed == []
    assert sum("STALE DATA" in p for p in pings) == 1, "one notice per day"


@pytest.mark.asyncio
async def test_fresh_epoch_feed_trades_normally():
    import time as _t

    store = Store(":memory:")
    client = FakeClient(closes=BUY_SERIES)
    fresh_epoch = _t.time() - 600  # 10 minutes old → fresh
    client.bars = lambda s, t, n: [
        {"time": fresh_epoch, "open": c, "high": c, "low": c, "close": c, "volume": 1}
        for c in client.closes
    ]
    executor = _executor(_settings(), client, store)
    await executor.cycle()
    assert len(client.placed) == 1, "fresh data must trade normally"


@pytest.mark.asyncio
async def test_rejected_place_notifies_owner_with_reason():
    store = Store(":memory:")
    client = FakeClient(closes=BUY_SERIES)
    client.place = lambda orders: (
        False,
        {"code": 711003, "message": "limit price far from market"},
    )
    executor = _executor(_settings(), client, store)
    pings = []

    async def notifier(text: str) -> None:
        pings.append(text)

    executor.notifier = notifier
    await executor.cycle()

    rej = [p for p in pings if "REJECTED" in p]
    assert len(rej) == 1
    assert "BUY AAPL" in rej[0]
    assert "limit price far from market" in rej[0]
    # never claims submitted
    assert not any("submitted" in p for p in pings)

    # second cycle retries but the notice is throttled (30 min window)
    await executor.cycle()
    assert sum("REJECTED" in p for p in pings) == 1


# ── manual MARKET path ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_submit_market_sends_market_order_and_no_price_claim():
    store = Store(":memory:")
    client = FakeClient()
    ex = _executor(_settings(), client, store)
    pings = []

    async def notifier(text: str) -> None:
        pings.append(text)

    ex.notifier = notifier
    result = await ex._submit("NVDA", "BUY", 10, 136.2, order_type="MARKET")
    assert result.startswith("submitted")
    # the wire order was a real MARKET with no limit_price
    assert client.previewed[0][0]["order_type"] == "MARKET"
    assert "limit_price" not in client.previewed[0][0]
    assert client.placed[0][0]["order_type"] == "MARKET"
    # the DM must not claim a fill price a market order never promised
    assert "MARKET order submitted" in pings[0]
    assert "@" not in pings[0]


@pytest.mark.asyncio
async def test_submit_market_stamps_strategy_hands_off():
    store = Store(":memory:")
    client = FakeClient()
    ex = _executor(_settings(), client, store)

    async def notifier(text: str) -> None:
        pass

    ex.notifier = notifier
    result = await ex.submit_market("NVDA", "BUY", 10, 136.0)
    assert result.startswith("submitted")
    assert float(store.get_state("last_buy_NVDA") or 0.0) > 0, \
        "owner command → strategy stands down for the cooldown window"

    # a FAILED manual order must not stamp anything
    store2 = Store(":memory:")
    ex2 = _executor(_settings(), FakeClient(place_status=500), store2)
    ex2.notifier = notifier
    r2 = await ex2.submit_market("TSLA", "SELL", 5, 136.0)
    assert not r2.startswith("submitted")
    assert not store2.get_state("last_buy_TSLA")


@pytest.mark.asyncio
async def test_rejection_result_carries_reason_for_manual_reply():
    store = Store(":memory:")
    client = FakeClient()

    def reject_preview(orders):
        return False, {"code": 711003, "message": "market closed for this symbol"}

    client.preview = reject_preview
    ex = _executor(_settings(), client, store)

    async def notifier(text: str) -> None:
        pass

    ex.notifier = notifier
    result = await ex.submit_market("NVDA", "BUY", 10, 136.0)
    assert result.startswith("preview_rejected NVDA:")
    assert "market closed for this symbol" in result
