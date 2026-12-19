import pytest

from tradebot.store import Store


def test_kill_switch_roundtrip():
    store = Store(":memory:")
    assert not store.killed
    store.set_kill(True)
    assert store.killed
    store.set_kill(False)
    assert not store.killed
    store.close()


def test_day_start_equity_roundtrip():
    store = Store(":memory:")
    assert store.day_start_equity("2026-12-15") is None
    store.set_day_start_equity("2026-12-15", 12345.6789)
    assert store.day_start_equity("2026-12-15") == pytest.approx(12345.6789, abs=1e-3)
    assert store.day_start_equity("2026-12-16") is None
    store.close()


def test_events_logged_and_limited():
    store = Store(":memory:")
    for i in range(5):
        store.log_event("kind", f"detail-{i}")
    events = store.recent_events(3)
    assert len(events) == 3
    assert events[-1][2] == "detail-4"      # newest last
    assert events[0][2] == "detail-2"
    store.close()


def test_order_log_roundtrip():
    store = Store(":memory:")
    store.log_order("cid", "AAPL", "BUY", 10, 99.5, "submitted", "ok")
    row = store._conn.execute("SELECT * FROM orders").fetchone()
    assert row["symbol"] == "AAPL" and row["status"] == "submitted"
    store.close()


def test_boot_halt_on_fresh_store():
    store = Store(":memory:")
    assert not store.killed                    # raw flag unset before boot policy
    assert store.ensure_boot_halted() is True  # fresh state → halted
    assert store.killed
    assert any(kind == "boot_halted" for _, kind, _ in store.recent_events(10))
    store.close()


def test_boot_halt_respects_explicit_resume_across_restarts():
    store = Store(":memory:")
    store.ensure_boot_halted()
    store.set_kill(False)              # owner sent /resume
    assert store.ensure_boot_halted() is False   # restart with same DB
    assert not store.killed            # explicit arm survives restarts
    assert sum(1 for _, k, _ in store.recent_events(10) if k == "boot_halted") == 1

    store.set_kill(True)               # owner /kill again
    assert store.ensure_boot_halted() is False
    assert store.killed                # stays halted
    store.close()


def test_state_overwrite():
    store = Store(":memory:")
    store.set_state("k", "1")
    store.set_state("k", "2")
    assert store.get_state("k") == "2"
    store.clear_state("k")
    assert store.get_state("k") is None
    store.close()


def test_symbol_universe_default_override_and_reset():
    store = Store(":memory:")
    # no override → boot default passes through
    assert store.get_symbols(("AAPL", "MSFT")) == ("AAPL", "MSFT")
    # runtime override: normalized + deduped on read
    store.set_symbols(["tsla", "AMD", "TSLA"])
    assert store.get_symbols(("AAPL",)) == ("TSLA", "AMD")
    # empty override → back to default (never an empty universe)
    store.set_symbols([])
    assert store.get_symbols(("AAPL",)) == ("AAPL",)


def test_order_history_returns_only_submitted_fills():
    store = Store(":memory:")
    store.log_order("c1", "AAPL", "BUY", 10, 10.0, "submitted")
    store.log_order("c2", "AAPL", "BUY", 10, 10.0, "preview_rejected")
    store.log_order("c3", "MSFT", "SELL", 2, 15.0, "submitted")
    rows = store.order_history()
    assert [r["symbol"] for r in rows] == ["AAPL", "MSFT"]
    assert [r["side"] for r in rows] == ["BUY", "SELL"]
