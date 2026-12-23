"""Paper→live readiness gate: FIFO journal, seven gates, report card."""
from __future__ import annotations

import time as _time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tradebot import verify
from tradebot.config import Settings
from tradebot.handlers import cmd_readiness
from tradebot.store import Store

OWNER = 7


def _settings(**overrides):
    base = dict(
        telegram_token="t",
        owner_id=OWNER,
        webull_app_key="k",
        webull_app_secret="s",
        region="us",
        sandbox_host="api.sandbox.webull.com",
    )
    base.update(overrides)
    return Settings(**base)


def _services(balance=100_000.0, **settings_overrides):
    client = SimpleNamespace(balance=lambda: balance)
    return SimpleNamespace(
        settings=_settings(**settings_overrides),
        client=client,
        store=Store(":memory:"),
    )


def _seed_trades(store, n=30, buy=100.0, sell=110.0):
    for i in range(n):
        store.log_order(f"b{i}", "AAPL", "BUY", 1, buy, "submitted")
        store.log_order(f"s{i}", "AAPL", "SELL", 1, sell, "submitted")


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


async def _reply_text(update):
    update.effective_message.reply_text.assert_awaited()
    return update.effective_message.reply_text.await_args.args[0]


# ── FIFO journal (shared with /stats) ────────────────────────────────

def test_journal_metrics_fifo_matching():
    store = Store(":memory:")
    store.log_order("b1", "AAPL", "BUY", 10, 100.0, "submitted")
    store.log_order("s1", "AAPL", "SELL", 10, 110.0, "submitted")   # +100
    store.log_order("b2", "MSFT", "BUY", 5, 50.0, "submitted")
    store.log_order("s2", "MSFT", "SELL", 5, 45.0, "submitted")     # -25
    m = verify.journal_metrics(store)
    assert m["n"] == 2
    assert m["wins"] == 1 and m["losses"] == 1
    assert m["win_rate"] == pytest.approx(50.0)
    assert m["total"] == pytest.approx(75.0)
    assert m["expectancy"] == pytest.approx(37.5)
    assert m["profit_factor"] == pytest.approx(4.0)  # 100 / 25
    store.close()


def test_journal_metrics_empty_store():
    m = verify.journal_metrics(Store(":memory:"))
    assert m["n"] == 0
    assert m["win_rate"] == 0.0
    assert m["profit_factor"] == 0.0
    assert m["realized"] == []


def test_profit_factor_infinite_without_losses():
    store = Store(":memory:")
    _seed_trades(store, n=3)
    m = verify.journal_metrics(store)
    assert m["profit_factor"] == float("inf")
    store.close()


# ── gates ────────────────────────────────────────────────────────────

def test_fresh_store_fails_most_gates():
    services = _services()
    services.store.log_event("boot", "start")
    gates, m = verify.evaluate(services)
    by_name = {g.name: g for g in gates}
    assert len(gates) == 7
    assert not by_name["Trades closed"].passed
    assert not by_name["Win rate"].passed
    assert not by_name["Expectancy / trade"].passed
    assert not by_name["Paper age"].passed
    assert by_name["Max drawdown"].passed        # nothing recorded → 0%
    assert by_name["Loss-cap breaches"].passed   # none


def test_all_gates_pass_on_healthy_record(monkeypatch):
    services = _services(balance=100_300.0)
    services.store.log_event("boot", "day one")
    _seed_trades(services.store, n=30)
    services.store.set_day_start_equity("2026-12-01", 100_000.0)
    services.store.set_day_start_equity("2026-12-02", 100_300.0)
    # pretend the first event is 20 days old
    base = _time.time() + 20 * 86400
    monkeypatch.setattr(verify.time, "time", lambda: base)

    gates, _m = verify.evaluate(services)
    assert all(g.passed for g in gates), [g.name for g in gates if not g.passed]


def test_drawdown_gate_fails_when_equity_drops_deep():
    services = _services(balance=88_000.0)
    services.store.log_event("boot", "day one")
    _seed_trades(services.store, n=30)
    services.store.set_day_start_equity("2026-12-01", 100_000.0)
    services.store.set_day_start_equity("2026-12-02", 88_000.0)
    gates, _m = verify.evaluate(services)
    dd = next(g for g in gates if g.name == "Max drawdown")
    assert not dd.passed
    assert dd.value == "12.0%"


def test_loss_cap_breach_gate_fails():
    services = _services()
    services.store.log_event("boot", "start")
    services.store.log_event(
        "kill", "daily loss cap breached (-250 <= -200) — auto-halt"
    )
    gates, _m = verify.evaluate(services)
    breach = next(g for g in gates if g.name == "Loss-cap breaches")
    assert not breach.passed
    assert breach.value == "1"


def test_thresholds_are_tunable():
    services = _services(ready_min_trades=2, ready_min_win_rate=40.0)
    services.store.log_event("boot", "start")
    _seed_trades(services.store, n=2)
    gates, _m = verify.evaluate(services)
    by_name = {g.name: g for g in gates}
    assert by_name["Trades closed"].passed      # 2 ≥ 2
    assert by_name["Win rate"].passed           # 100% ≥ 40%
    assert not by_name["Paper age"].passed      # untouched default 14d


def test_balance_failure_does_not_break_report():
    services = _services()

    def boom():
        raise RuntimeError("feed down")

    services.client.balance = boom
    services.store.log_event("boot", "start")
    text = verify.build_report(services)  # must not raise
    assert "READINESS" in text


# ── report card ──────────────────────────────────────────────────────

def test_report_not_ready_lists_failing_fixes():
    services = _services()
    services.store.log_event("boot", "start")
    text = verify.build_report(services)
    assert "NOT READY" in text
    assert "Trades closed" in text
    assert "→ " in text  # per-gate fix hints
    assert "go-live checklist".lower() in text.lower()


def test_report_ready_when_all_pass(monkeypatch):
    services = _services(balance=100_300.0)
    services.store.log_event("boot", "day one")
    _seed_trades(services.store, n=30)
    services.store.set_day_start_equity("2026-12-01", 100_000.0)
    base = _time.time() + 20 * 86400
    monkeypatch.setattr(verify.time, "time", lambda: base)
    text = verify.build_report(services)
    assert "✅ READY" in text
    assert "NOT READY" not in text


def test_report_flags_free_tier_ai_model():
    services = _services(ai_model="openrouter/free")
    services.store.log_event("boot", "start")
    text = verify.build_report(services)
    assert "AI_MODEL=openrouter/free" in text
    assert "openai/gpt-4o-mini" in text


# ── /readiness command ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_readiness_requires_owner():
    services = _services()
    update = _update(uid=999)
    await cmd_readiness(update, _context(services))
    assert (await _reply_text(update)) == "Not authorized."


@pytest.mark.asyncio
async def test_readiness_replies_with_report():
    services = _services()
    services.store.log_event("boot", "start")
    update = _update()
    await cmd_readiness(update, _context(services))
    text = await _reply_text(update)
    assert "READINESS — paper → live" in text
    assert "Verdict:" in text
