"""The auto-trade loop: market hours → signals → risk → preview → place.

Every blocking SDK call runs in a thread; cycle() itself is async so it can
be awaited directly in tests. All decisions are logged to the store, and
any failure is recorded as an event instead of crashing the loop.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time as dtime
from typing import Any
from zoneinfo import ZoneInfo

from .config import Settings
from .risk import check_entry, check_exit
from .store import Store
from .strategy import BUY, SELL, generate_signal
from .webull_paper import WebullPaperClient, build_order

logger = logging.getLogger("tradebot.executor")

NEW_YORK = ZoneInfo("America/New_York")


def is_market_hours(now: datetime | None = None) -> bool:
    """US regular trading hours, Mon–Fri (holiday calendar not modelled in v1)."""
    now = (now or datetime.now(NEW_YORK)).astimezone(NEW_YORK)
    if now.weekday() >= 5:
        return False
    return dtime(9, 30) <= now.time() < dtime(16, 0)


class TradingExecutor:
    def __init__(
        self,
        settings: Settings,
        client: WebullPaperClient,
        store: Store,
        *,
        now_fn=None,
    ) -> None:
        self.settings = settings
        self.client = client
        self.store = store
        self._now = now_fn or (lambda: datetime.now(NEW_YORK))
        self._stop = asyncio.Event()
        # Set by main() after the application exists: async (text) -> None.
        # Called on every successfully submitted paper order (owner DM ping).
        self.notifier = None

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        logger.info("executor loop started (sandbox, poll=%ss)", self.settings.poll_seconds)
        while not self._stop.is_set():
            try:
                await self.cycle()
            except Exception as exc:  # noqa: BLE001 — the loop must survive anything
                logger.exception("cycle failed")
                self.store.log_event("cycle_error", str(exc)[:500])
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.settings.poll_seconds)
            except asyncio.TimeoutError:
                pass

    async def cycle(self) -> dict[str, Any]:
        """One evaluation pass. Returns a summary dict (used by tests)."""
        summary: dict[str, Any] = {
            "market_open": False,
            "killed": self.store.killed,
            "actions": [],
        }
        if summary["killed"]:
            summary["skipped"] = "killed"
            return summary
        if not is_market_hours(self._now()):
            summary["skipped"] = "market_closed"
            return summary

        settings = self.settings
        loop = asyncio.get_running_loop()

        equity = await loop.run_in_executor(None, self.client.balance)
        day = self._now().date().isoformat()
        day_start = self.store.day_start_equity(day)
        if day_start is None:
            day_start = equity
            self.store.set_day_start_equity(day, equity)
            self.store.log_event("day_start_equity", f"{day}={equity:.2f}")

        open_orders = await loop.run_in_executor(None, self.client.open_orders)
        pending_symbols = {
            str(o.get("symbol", "")).upper()
            for o in open_orders
            if o.get("symbol")
        }
        positions = await loop.run_in_executor(None, self.client.positions)

        # Universe is runtime-editable (/addsym · /delsym) — read it every cycle.
        for symbol in self.store.get_symbols(settings.symbols):
            try:
                bars = await loop.run_in_executor(
                    None, lambda s=symbol: self.client.bars(s, settings.timespan, settings.slow + 5)
                )
            except Exception as exc:  # noqa: BLE001 — one bad symbol must not kill the cycle
                self.store.log_event("bars_error", f"{symbol}: {exc}"[:300])
                continue
            closes = [float(b["close"]) for b in bars]
            signal = generate_signal(closes, settings.fast, settings.slow)

            if signal.action == BUY and symbol not in positions:
                decision = check_entry(
                    settings=settings,
                    killed=self.store.killed,
                    symbol=symbol,
                    price=signal.price,
                    open_position_symbols=set(positions),
                    pending_symbols=pending_symbols,
                    day_start_equity=day_start,
                    equity=equity,
                )
                if not decision.allowed:
                    self.store.log_event("risk_block", f"BUY {symbol}: {decision.reason}")
                    summary["actions"].append(f"blocked BUY {symbol}: {decision.reason}")
                    continue
                result = await self._submit(symbol, "BUY", decision.quantity, signal.price)
                summary["actions"].append(result)

            elif signal.action == SELL and symbol in positions:
                decision = check_exit(
                    killed=self.store.killed,
                    symbol=symbol,
                    positions=positions,
                    pending_symbols=pending_symbols,
                )
                if not decision.allowed:
                    self.store.log_event("risk_block", f"SELL {symbol}: {decision.reason}")
                    summary["actions"].append(f"blocked SELL {symbol}: {decision.reason}")
                    continue
                result = await self._submit(symbol, "SELL", decision.quantity, signal.price)
                summary["actions"].append(result)

        summary["market_open"] = True
        return summary

    async def _submit(self, symbol: str, side: str, qty: int, price: float) -> str:
        """Preview first, place only on a clean preview — every step logged."""
        orders = build_order(symbol, side, qty, price)
        client_order_id = orders[0]["client_order_id"]
        loop = asyncio.get_running_loop()

        try:
            preview_ok, preview_body = await loop.run_in_executor(None, self.client.preview, orders)
        except Exception as exc:  # noqa: BLE001
            self.store.log_event("preview_error", f"{symbol}: {exc}"[:300])
            return f"preview_error {symbol}"
        if not preview_ok:
            self.store.log_order(client_order_id, symbol, side, qty, price, "preview_rejected", str(preview_body)[:300])
            self.store.log_event("preview_rejected", f"{side} {symbol} x{qty}: {str(preview_body)[:200]}")
            return f"preview_rejected {symbol}"

        try:
            place_ok, place_body = await loop.run_in_executor(None, self.client.place, orders)
        except Exception as exc:  # noqa: BLE001
            self.store.log_order(client_order_id, symbol, side, qty, price, "place_error", str(exc)[:300])
            self.store.log_event("place_error", f"{symbol}: {exc}"[:300])
            return f"place_error {symbol}"
        status = "submitted" if place_ok else "place_rejected"
        self.store.log_order(client_order_id, symbol, side, qty, price, status, str(place_body)[:300])
        self.store.log_event("order_submitted" if place_ok else "place_rejected",
                             f"{side} {symbol} x{qty} @ {price:.2f} ({client_order_id[:8]})")
        if place_ok:
            await self._notify(
                f"🔔 PAPER TRADE: {side} {symbol} x{qty} @ {price:,.2f} — submitted"
            )
        return f"{status} {symbol}"

    async def _notify(self, text: str) -> None:
        """Owner DM ping (trade executed). A failed DM must never break trading."""
        if self.notifier is None:
            return
        try:
            await self.notifier(text)
        except Exception:  # noqa: BLE001
            logger.warning("trade ping failed", exc_info=True)
