"""The auto-trade loop: market hours → signals → risk → preview → place.

Every blocking SDK call runs in a thread; cycle() itself is async so it can
be awaited directly in tests. All decisions are logged to the store, and
any failure is recorded as an event instead of crashing the loop.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from datetime import datetime, time as dtime
from typing import Any
from zoneinfo import ZoneInfo

from .config import Settings
from .risk import check_entry, check_exit, resolve_caps
from .store import Store
from .strategy import BUY, SELL, generate_for, resolve_strategy
from .paper_orders import (
    body_ok as _body_ok,
    build_order,
    cancellation_id,
    rejection_reason,
)

logger = logging.getLogger("tradebot.executor")

NEW_YORK = ZoneInfo("America/New_York")

# Owner gets at most one strategy-error DM per 30 minutes (first one is instant).
ERROR_PING_THROTTLE = 1800.0

# Auto-research trigger: |move| beyond this % fires on_big_move (deep dive).
AUTORESEARCH_MOVE_PCT = 3.0

# Re-buy guard: never submit a BUY for the same symbol within this window.
# A BUY signal spans many cycles; if the position feed ever misses a fill,
# this makes a repeat submission impossible (belt to parsing's braces).
ENTRY_REBUY_COOLDOWN = 900.0

# Frozen-feed guard: a bar older than this while the market is open means
# the data feed stopped updating (sandbox froze at Dec-10 prices while the
# app showed live ones) — signals computed on it are wrong, so every order
# action for that symbol freezes too. Epoch-less fixtures skip the check.
STALE_BAR_SECONDS = 3 * 3600


def _bar_epoch(raw) -> float:
    """Bar `time` → epoch seconds. NEVER raises.

    Legacy Webull bars carry ISO strings such as
    '2026-12-09T17:30:00.000+0000'; Moomoo supplies Unix milliseconds and
    fixtures may carry ints.  A broken value degrades to 0.0 (fallback path),
    never killing the trading loop.
    """
    if isinstance(raw, bool):
        return 0.0
    if isinstance(raw, (int, float)):
        epoch = float(raw)
    elif isinstance(raw, str):
        s = raw.strip()
        if not s:
            return 0.0
        try:
            epoch = float(s)
        except ValueError:
            try:
                normalized = s.replace("+0000", "+00:00").replace("Z", "+00:00")
                epoch = datetime.fromisoformat(normalized).timestamp()
            except ValueError:
                return 0.0
    else:
        return 0.0
    if epoch >= 1e11:  # milliseconds → seconds
        epoch /= 1000.0
    return epoch


def session_move_pct(bars: list, closes: list[float]) -> float:
    """% move of the latest close vs the previous session close.

    Total function: with a parseable bar time (epoch seconds/ms or ISO)
    the reference is the last close strictly before today's NY midnight;
    otherwise falls back to the 5-bar change. Never raises.
    """
    if not closes:
        return 0.0
    if len(closes) >= 6:
        epoch = _bar_epoch((bars[-1] or {}).get("time"))
        if epoch >= 1e9:
            ny = datetime.fromtimestamp(epoch, tz=NEW_YORK)
            boundary = datetime(ny.year, ny.month, ny.day, tzinfo=NEW_YORK).timestamp()
            prev = next(
                (
                    float(b["close"])
                    for b in reversed(bars)
                    if _bar_epoch((b or {}).get("time")) < boundary
                    and float((b or {}).get("close") or 0) > 0
                ),
                None,
            )
            if prev:
                return (closes[-1] / prev - 1.0) * 100.0
        return (closes[-1] / closes[-6] - 1.0) * 100.0
    return 0.0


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
        client: Any,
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
        # Set by main(): async (symbol, move_pct) -> None — event-driven
        # auto-research hook (wired to ai.maybe_autoresearch).
        self.on_big_move = None
        self._last_signal: dict[str, str] = {}
        self._last_error_ping: float | None = None
        self._active_strategy: str | None = None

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
                await self._ping_error(str(exc))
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
            str(sym).upper()
            for sym in (
                o.get("symbol") or o.get("tickerSymbol") or o.get("ticker")
                for o in open_orders
            )
            if sym
        }

        # Equity-relative caps (/risk overrides → env → fixed $ fallbacks).
        caps = resolve_caps(self.store, settings, equity)
        eff = replace(
            settings,
            per_trade_notional=caps.per_trade_notional,
            daily_max_loss=caps.daily_max_loss,
        )

        # Daily loss cap → auto-halt + owner ping (mirrors /kill: cancels orders).
        if day_start is not None and (equity - day_start) <= -caps.daily_max_loss:
            if not self.store.killed:
                self.store.set_kill(True)
                self.store.log_event(
                    "kill",
                    f"daily loss cap breached ({equity - day_start:.2f} <= "
                    f"-{caps.daily_max_loss:.2f}) — auto-halt",
                )
                cancelled = 0
                for order in open_orders:
                    client_order_id = cancellation_id(
                        order, provider=getattr(self.client, "provider", "webull")
                    )
                    if not client_order_id:
                        continue
                    try:
                        ok, _ = await loop.run_in_executor(
                            None, self.client.cancel, str(client_order_id)
                        )
                        if ok:
                            cancelled += 1
                    except Exception as exc:  # noqa: BLE001
                        self.store.log_event("kill_cancel_error", str(exc)[:300])
                self.store.log_event("kill_cancelled", f"{cancelled} open order(s) cancelled")
                await self._notify(
                    f"🛑 Daily loss cap hit ({equity - day_start:,.2f} ≤ "
                    f"-{caps.daily_max_loss:,.2f}) — trading HALTED, "
                    f"{cancelled} open order(s) cancelled. Send /resume to re-arm."
                )
            summary["killed"] = True
            summary["skipped"] = "daily_loss_cap"
            return summary

        positions = await loop.run_in_executor(None, self.client.positions)

        # Strategy follows the owner's /strategy command — switching clears
        # signal memory so the first signal under the new rules re-pings.
        strategy_name = resolve_strategy(self.store, settings)
        if strategy_name != self._active_strategy:
            self._last_signal.clear()
            self._active_strategy = strategy_name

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

            # Frozen-feed guard: only real epochs (>= 1e9) are judged —
            # production ISO stamps qualify, epoch-less fixtures skip.
            last_epoch = _bar_epoch((bars[-1] or {}).get("time"))
            if last_epoch >= 1e9 and time.time() - last_epoch > STALE_BAR_SECONDS:
                age_h = (time.time() - last_epoch) / 3600.0
                summary["actions"].append(f"stale {symbol}")
                notice_key = f"stale_notice_{symbol}"
                today = self._now().date().isoformat()
                if self.store.get_state(notice_key) != today:
                    self.store.set_state(notice_key, today)
                    self.store.log_event(
                        "stale_data",
                        f"{symbol}: last bar {age_h:.0f}h old — orders frozen",
                    )
                    await self._notify(
                        f"⚠️ STALE DATA: {symbol} last bar {age_h:.0f}h old — "
                        "signals and orders frozen until the feed updates."
                    )
                continue

            # Event-driven auto-research: a watchlist/position move beyond
            # the threshold fires the hook main() wired to
            # ai.maybe_autoresearch (guarded there: toggle + cooldowns).
            if self.on_big_move is not None:
                try:
                    move = session_move_pct(bars, closes)
                except Exception as move_exc:  # noqa: BLE001 — trading must not die here
                    move = 0.0
                    self.store.log_event("move_pct_error", str(move_exc)[:200])
                if abs(move) >= AUTORESEARCH_MOVE_PCT:
                    try:
                        await self.on_big_move(symbol, move)
                    except Exception as hook_exc:  # noqa: BLE001 — never break the cycle
                        self.store.log_event(
                            "big_move_error", f"{symbol}: {hook_exc}"[:300]
                        )

            signal = generate_for(strategy_name, closes, settings)

            # Signal-change ping (HOLD→BUY/SELL only — never repeats a held signal).
            ping: str | None = None
            if signal.action in (BUY, SELL) and self._last_signal.get(symbol) != signal.action:
                ping = f"📈 SIGNAL: {signal.action} {symbol} @ {signal.price:,.2f}"
            self._last_signal[symbol] = signal.action

            # Position stop-loss — independent of the SMA cross, exits at the
            # hard % from OUR recorded entry (entry_price_<symbol> state).
            if caps.stop_loss_pct > 0 and symbol in positions and symbol not in pending_symbols:
                entry = self._entry_price(symbol)
                qty = int(positions.get(symbol, 0))
                if entry > 0 and qty >= 1 and signal.price > 0:
                    if signal.price <= entry * (1.0 - caps.stop_loss_pct / 100.0):
                        pct = (signal.price / entry - 1.0) * 100.0
                        result = await self._submit(symbol, "SELL", qty, signal.price)
                        summary["actions"].append(result)
                        if result.startswith("submitted"):
                            self.store.set_state(f"entry_price_{symbol}", "")
                            self.store.log_event(
                                "stop_loss",
                                f"{symbol} exit @ {signal.price:.2f} "
                                f"(entry {entry:.2f}, {pct:+.1f}%)",
                            )
                            await self._notify(
                                f"🛑 STOP-LOSS: SELL {symbol} x{qty} @ {signal.price:,.2f} "
                                f"({pct:+.1f}% from entry {entry:,.2f})"
                            )
                        continue

            if signal.action == BUY and symbol not in positions:
                # Re-buy guard: a BUY signal spans many cycles — never
                # re-submit the same symbol inside the cooldown window
                # even if positions()/open_orders() miss the prior fill.
                last_buy = float(self.store.get_state(f"last_buy_{symbol}") or 0.0)
                if time.time() - last_buy < ENTRY_REBUY_COOLDOWN:
                    if ping:
                        await self._notify(ping)
                        ping = None
                    summary["actions"].append(f"cooldown BUY {symbol}")
                    continue
                decision = check_entry(
                    settings=eff,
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
                    if ping:
                        await self._notify(f"{ping} — ⛔ blocked: {decision.reason}")
                        ping = None
                    continue
                if ping:
                    await self._notify(ping)
                    ping = None
                result = await self._submit(symbol, "BUY", decision.quantity, signal.price)
                summary["actions"].append(result)
                if result.startswith("submitted"):
                    self.store.set_state(f"entry_price_{symbol}", str(signal.price))
                    self.store.set_state(f"last_buy_{symbol}", str(time.time()))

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
                    if ping:
                        await self._notify(f"{ping} — ⛔ blocked: {decision.reason}")
                        ping = None
                    continue
                if ping:
                    await self._notify(ping)
                    ping = None
                result = await self._submit(symbol, "SELL", decision.quantity, signal.price)
                summary["actions"].append(result)
                if result.startswith("submitted"):
                    self.store.set_state(f"entry_price_{symbol}", "")

            if ping:
                # Signal changed but no action this cycle (e.g. already holding).
                await self._notify(ping)

        summary["market_open"] = True
        return summary

    def _entry_price(self, symbol: str) -> float:
        raw = self.store.get_state(f"entry_price_{symbol}")
        if not raw:
            return 0.0
        try:
            return float(raw)
        except ValueError:
            return 0.0

    async def _ping_error(self, message: str) -> None:
        """Throttled owner alert for repeating strategy errors."""
        now = time.monotonic()
        if (
            self._last_error_ping is not None
            and now - self._last_error_ping < ERROR_PING_THROTTLE
        ):
            return
        self._last_error_ping = now
        await self._notify(f"⚠️ Strategy error (loop still running): {message[:200]}")

    async def _submit(
        self, symbol: str, side: str, qty: int, price: float, order_type: str = "LIMIT"
    ) -> str:
        """Preflight first, place only after a clean provider response."""
        orders = build_order(
            symbol,
            side,
            qty,
            price,
            order_type=order_type,
            provider=getattr(self.client, "provider", "webull"),
            market_prefix=getattr(self.settings, "moomoo_market_prefix", "US"),
        )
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
            if isinstance(preview_body, dict) and not _body_ok(preview_body, provider=getattr(self.client, "provider", "webull")):
                # HTTP 200 with code!=0: the API deliberately rejected it —
                # tell the owner (throttled). Transient failures stay log-only.
                reason = rejection_reason(preview_body)
                await self._notice_rejection(
                    symbol,
                    f"❌ PAPER TRADE REJECTED: {side} {symbol} x{qty} — "
                    f"preview: {reason}",
                )
                # reason rides along so /buy /sell can show it inline
                return f"preview_rejected {symbol}: {reason}"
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
            if order_type == "MARKET":
                # no price claim — a market order fills where it fills
                await self._notify(
                    f"🔔 PAPER TRADE: {side} {symbol} x{qty} — MARKET order submitted"
                )
            else:
                await self._notify(
                    f"🔔 PAPER TRADE: {side} {symbol} x{qty} @ {price:,.2f} — submitted"
                )
        elif isinstance(place_body, dict) and not _body_ok(place_body, provider=getattr(self.client, "provider", "webull")):
            # HTTP 200 with code!=0 = deliberate rejection → owner DM
            # (throttled). HTTP-level failures stay log-only, no spam.
            reason = rejection_reason(place_body)
            await self._notice_rejection(
                symbol,
                f"❌ PAPER TRADE REJECTED: {side} {symbol} x{qty} — {reason}",
            )
            return f"place_rejected {symbol}: {reason}"
        return f"{status} {symbol}"

    async def submit_market(self, symbol: str, side: str, qty: int, price: float) -> str:
        """Manual owner order (/buy /sell): MARKET, and the strategy stands
        down for this symbol for the rebuy-cooldown window — the owner's
        command is final and must not be undone on the next cycle."""
        result = await self._submit(symbol, side, qty, price, order_type="MARKET")
        if result.startswith("submitted"):
            self.store.set_state(f"last_buy_{symbol}", str(time.time()))
        return result

    async def _notice_rejection(self, symbol: str, text: str) -> None:
        """Throttled owner DM for rejections (max 1 per symbol / 30 min)."""
        now = time.time()
        last = float(self.store.get_state(f"rej_notice_{symbol}") or 0.0)
        if now - last < 1800:
            return
        self.store.set_state(f"rej_notice_{symbol}", str(now))
        await self._notify(text)

    async def _notify(self, text: str) -> None:
        """Owner DM ping (trade executed). A failed DM must never break trading."""
        if self.notifier is None:
            return
        try:
            await self.notifier(text)
        except Exception:  # noqa: BLE001
            logger.warning("trade ping failed", exc_info=True)
