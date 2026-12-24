"""Sandbox-only Webull client.

Hard guarantees:
  * The API host comes exclusively from config.SANDBOX_HOSTS — a fixed
    sandbox/UAT map. No environment variable can supply a host, so this
    client physically cannot reach production endpoints.
  * The official SDK (`webull-openapi-python-sdk`) is imported lazily and
    only when no fake SDK is injected, so unit tests run without it.
  * Every call is synchronous; the executor wraps calls in asyncio.to_thread.
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from .config import SANDBOX_HOSTS, Settings

logger = logging.getLogger("tradebot.webull")

ORDER_MARKET = "US"
ORDER_INSTRUMENT_TYPE = "EQUITY"
ORDER_SESSION = "CORE"          # regular trading hours only
ORDER_TIF = "DAY"
ORDER_ENTRUST_TYPE = "QTY"


class PaperTradingError(RuntimeError):
    """Raised when the sandbox API rejects a call or returns an unexpected shape."""


# Equity keys seen across Webull/SDK payload generations, newest first.
# Live shape observed 2026-12: {'total_net_liquidation_value': '1000000.00', ...}
_BALANCE_KEYS = (
    "total_net_liquidation_value",
    "totalAsset",
    "total_asset",
    "netLiquidation",
    "equity",
    "total_net_liquidation",
    "net_liquidation_value",
)


def _number(val) -> float | None:
    """Float from a possibly-stringy payload value, else None."""
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _first_number(source: dict) -> float | None:
    for key in _BALANCE_KEYS:
        val = source.get(key)
        if val is None:
            continue
        try:
            return float(val)
        except (TypeError, ValueError):
            continue
    return None


def parse_balance(body) -> float:
    """Extract total equity from any known balance payload shape.

    Webull has changed key names across API/SDK versions — newest shape
    first, then legacy keys, then a nested ``data`` dict, then the first
    ``account_currency_assets`` entry as a last resort.
    """
    if isinstance(body, dict):
        found = _first_number(body)
        if found is not None:
            return found
        data = body.get("data")
        if isinstance(data, dict):
            found = _first_number(data)
            if found is not None:
                return found
        assets = body.get("account_currency_assets")
        if isinstance(assets, list) and assets and isinstance(assets[0], dict):
            for key in ("net_liquidation_value", "netLiquidation", "equity"):
                val = assets[0].get(key)
                if val is None:
                    continue
                try:
                    return float(val)
                except (TypeError, ValueError):
                    continue
        # Account variant without any net-liquidation key (seen live on one
        # of five sandbox accounts): cash + position market value = equity.
        # That shape carries cash as account_currency_assets[0].buying_power
        # (cash account: buying power == cash).
        assets0 = (
            assets[0]
            if isinstance(assets, list) and assets and isinstance(assets[0], dict)
            else None
        )
        cash = _number(body.get("total_cash_balance"))
        if cash is None and assets0 is not None:
            cash = _number(assets0.get("buying_power"))
        if cash is not None:
            market = _number(body.get("total_market_value"))
            if market is None and assets0 is not None:
                market = _number(assets0.get("market_value"))
            return cash + (market or 0.0)
    raise PaperTradingError(f"cannot parse balance from {body!r}")


def build_order(
    symbol: str,
    side: str,
    quantity: int,
    limit_price: float,
    client_order_id: str | None = None,
    order_type: str = "LIMIT",
) -> list[dict[str, Any]]:
    """One simple equity order in the shape the V3 place/preview API expects.

    LIMIT (strategy entries, stop-losses) carries a price. MARKET (manual
    owner /buy /sell) carries NO price at all — a market order must never
    inherit a stale limit price from a frozen feed.
    """
    if side not in ("BUY", "SELL"):
        raise ValueError(f"unsupported side {side!r}")
    if quantity < 1:
        raise ValueError("quantity must be >= 1")
    if order_type == "MARKET":
        return [
            {
                "client_order_id": client_order_id or uuid.uuid4().hex,
                "symbol": symbol.upper(),
                "instrument_type": ORDER_INSTRUMENT_TYPE,
                "market": ORDER_MARKET,
                "order_type": "MARKET",
                "quantity": str(int(quantity)),
                "support_trading_session": ORDER_SESSION,
                "side": side,
                "time_in_force": ORDER_TIF,
                "entrust_type": ORDER_ENTRUST_TYPE,
            }
        ]
    if order_type != "LIMIT":
        raise ValueError(f"unsupported order_type {order_type!r}")
    if limit_price <= 0:
        raise ValueError("limit_price must be > 0")
    return [
        {
            "client_order_id": client_order_id or uuid.uuid4().hex,
            "symbol": symbol.upper(),
            "instrument_type": ORDER_INSTRUMENT_TYPE,
            "market": ORDER_MARKET,
            "order_type": "LIMIT",
            "limit_price": f"{limit_price:.4f}",
            "quantity": str(int(quantity)),
            "support_trading_session": ORDER_SESSION,
            "side": side,
            "time_in_force": ORDER_TIF,
            "entrust_type": ORDER_ENTRUST_TYPE,
        }
    ]


def parse_bars(payload: Any) -> list[dict[str, float | str | None]]:
    """Normalize the bars response envelope into a flat list of OHLCV dicts.

    Handles: {"result": [...]} wrappers, grouped batch responses
    [{"symbol": ..., "result": [...]}], and bare lists. Bad rows are skipped.
    """
    data = payload
    if isinstance(data, dict):
        data = data.get("result", data)
    if isinstance(data, list) and data and isinstance(data[0], dict) and "result" in data[0]:
        data = data[0]["result"]
    if not isinstance(data, list):
        return []

    bars: list[dict[str, float | str | None]] = []
    for raw in data:
        if not isinstance(raw, dict):
            continue
        try:
            bars.append(
                {
                    "time": raw.get("time"),
                    "open": float(raw["open"]),
                    "high": float(raw["high"]),
                    "low": float(raw["low"]),
                    "close": float(raw["close"]),
                    "volume": float(raw.get("volume") or 0),
                }
            )
        except (KeyError, TypeError, ValueError):
            continue
    return bars


def _json_body(res: Any) -> Any:
    try:
        return res.json()
    except Exception:  # noqa: BLE001 — body is diagnostic only
        return None


def _body_ok(body: Any) -> bool:
    """HTTP 200 is not acceptance — Webull wraps errors in code != 0.

    A rejected LIMIT (e.g. price far from market) comes back as
    HTTP 200 + {"code": <nonzero>, "message": ...}; trusting the status
    alone made every rejected order look 'submitted' to the owner.
    """
    if isinstance(body, dict) and "code" in body:
        try:
            return int(body["code"]) == 0
        except (TypeError, ValueError):
            return False
    return True


def rejection_reason(body: Any) -> str:
    """Human-readable reason from a rejected preview/place body."""
    if isinstance(body, dict):
        return str(
            body.get("message")
            or body.get("msg")
            or body.get("error")
            or body.get("code")
            or body
        )[:150]
    return str(body)[:150]


def _require_ok(res: Any, what: str) -> Any:
    status = getattr(res, "status_code", None)
    if status != 200:
        raise PaperTradingError(
            f"{what} failed with HTTP {status}: {_json_body(res)!r}"
        )
    return _json_body(res)


def _rows(body) -> list[dict]:
    """Rows from any known list-payload shape.

    Webull wraps lists inconsistently across endpoints and SDK versions
    (bare list, data: [...], data: {list: [...]}, dict-of-rows). The old
    code only handled the bare list — a dict `data` made iteration yield
    KEYS, every row failed the isinstance check, and positions()/orders()
    silently returned empty forever (which re-armed entry every cycle).
    """
    if isinstance(body, list):
        return [r for r in body if isinstance(r, dict)]
    if not isinstance(body, dict):
        return []
    data = body.get("data")
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        for key in ("list", "rows", "data", "orders", "positions"):
            val = data.get(key)
            if isinstance(val, list):
                return [r for r in val if isinstance(r, dict)]
            if isinstance(val, dict):
                rows = _dict_rows(val)
                if rows:
                    return rows
        rows = _dict_rows(data)
        if rows:
            return rows
    return []


def _dict_rows(mapping: dict) -> list[dict]:
    """dict-of-rows → row list; ticker-shaped KEYS become the row symbol.

    Payloads like ``data: {"NVDA": {"position": "10"}}`` carry the symbol
    as the KEY — the row dicts lack a symbol field, so positions() used to
    drop them silently (bot blind to its own holding).
    """
    rows: list[dict] = []
    for key, val in mapping.items():
        if not isinstance(val, dict):
            continue
        if not any(k in val for k in ("symbol", "tickerSymbol", "ticker")):
            sk = str(key)
            core = sk.replace(".", "").replace("-", "")
            # UPPERCASE ticker shape only — wrapper keys like "data" or
            # "summary" must never become fake symbols.
            if core.isalpha() and len(sk) <= 6 and sk == sk.upper():
                val = {**val, "symbol": sk}
        rows.append(val)
    return rows


class WebullPaperClient:
    """Thin wrapper over the official SDK, injectable for tests."""

    def __init__(self, settings: Settings, sdk: dict[str, Any] | None = None) -> None:
        if settings.environment != "sandbox":
            raise PaperTradingError("client refuses non-sandbox configuration")
        host = SANDBOX_HOSTS.get(settings.region)
        if not host or host != settings.sandbox_host:
            raise PaperTradingError("sandbox host mismatch — refusing to connect")
        if "sandbox" not in host and "uat" not in host:
            raise PaperTradingError(f"refusing non-sandbox host {host!r}")
        self.settings = settings
        self._sdk = sdk if sdk is not None else self._connect(settings)
        self._account_id: str | None = None

    @staticmethod
    def _connect(settings: Settings) -> dict[str, Any]:
        try:
            from webull.core.client import ApiClient
            from webull.data.data_client import DataClient
            from webull.trade.trade_client import TradeClient
        except ImportError as exc:  # pragma: no cover - env problem, not logic
            raise PaperTradingError(
                "webull-openapi-python-sdk is not installed "
                "(pip install webull-openapi-python-sdk)"
            ) from exc

        try:
            host = SANDBOX_HOSTS[settings.region]
            api = ApiClient(settings.webull_app_key, settings.webull_app_secret, settings.region)
            api.add_endpoint(settings.region, host)
            # TradeClient's initializer performs a token check against the
            # sandbox host — network failures surface here as SDK exceptions.
            return {"api": api, "trade": TradeClient(api), "data": DataClient(api)}
        except PaperTradingError:
            raise
        except Exception as exc:  # noqa: BLE001 — normalize SDK/network errors
            raise PaperTradingError(
                f"cannot initialize sandbox SDK (host={settings.sandbox_host}): {exc}"
            ) from exc

    # ── account ───────────────────────────────────────────
    def resolve_account(self) -> str:
        if self._account_id:
            return self._account_id
        pinned = (getattr(self.settings, "webull_account_id", "") or "").strip()
        if pinned:
            self._account_id = pinned
            return pinned
        res = self._sdk["trade"].account_v2.get_account_list()
        body = _require_ok(res, "get_account_list")
        accounts = body if isinstance(body, list) else (body or {}).get("data") or []
        if not accounts:
            raise PaperTradingError("no sandbox accounts returned — apply for paperTrade keys first")
        first = accounts[0]
        account_id = first.get("accountId") or first.get("account_id") or first.get("id")
        if not account_id:
            raise PaperTradingError(f"cannot find account id in {first!r}")
        self._account_id = str(account_id)
        return self._account_id

    def list_watchlists(self) -> list[dict]:
        """All watchlists visible to these app credentials (official sample
        authenticates exactly like this — app key/secret + region)."""
        res = self._sdk["data"].watchlist.get_watchlist()
        body = _require_ok(res, "get_watchlist")
        rows = body if isinstance(body, list) else None
        if rows is None and isinstance(body, dict):
            rows = body.get("data") or body.get("list") or body.get("result")
        if not isinstance(rows, list):
            raise PaperTradingError(f"cannot parse watchlists from {body!r}")
        return [row for row in rows if isinstance(row, dict)]

    def watchlist_symbols(self, watchlist_id: str) -> list[str]:
        """Tickers inside one watchlist — uppercase, order preserved."""
        res = self._sdk["data"].watchlist.get_instruments(watchlist_id=watchlist_id)
        body = _require_ok(res, "get_instruments")
        rows = body if isinstance(body, list) else None
        if rows is None and isinstance(body, dict):
            rows = body.get("data") or body.get("list") or body.get("result")
        if not isinstance(rows, list):
            raise PaperTradingError(f"cannot parse watchlist instruments from {body!r}")
        out: list[str] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or row.get("ticker") or "").strip().upper()
            if sym and sym not in out:
                out.append(sym)
        return out

    def list_accounts(self) -> list[dict[str, Any]]:
        """Every sandbox account with its equity — app-vs-bot reconciliation.

        The bot silently uses the first account Webull returns (or the
        WEBULL_ACCOUNT_ID pin); when the app shows a different account
        with different fills, /accounts lets the owner match them by id.
        """
        res = self._sdk["trade"].account_v2.get_account_list()
        body = _require_ok(res, "get_account_list")
        accounts = body if isinstance(body, list) else (body or {}).get("data") or []
        out: list[dict[str, Any]] = []
        for acc in accounts:
            if not isinstance(acc, dict):
                continue
            account_id = str(
                acc.get("accountId") or acc.get("account_id") or acc.get("id") or ""
            )
            if not account_id:
                continue
            equity: Any = ""
            equity_err = ""
            try:
                bres = self._sdk["trade"].account_v2.get_account_balance(account_id)
                equity = parse_balance(_json_body(bres))
            except Exception as exc:  # noqa: BLE001 — one bad balance must not kill the list
                equity_err = str(exc)[:400]
            pos_err = ""
            try:
                positions = self._positions_for(account_id)
            except Exception as exc:  # noqa: BLE001
                positions, pos_err = {}, str(exc)[:400]
            out.append(
                {
                    "accountId": account_id,
                    "type": str(acc.get("accountType") or acc.get("type") or ""),
                    "equity": equity,
                    "equity_err": equity_err,
                    "positions": positions,
                    "pos_err": pos_err,
                }
            )
        return out

    def balance(self) -> float:
        """Total equity (cash + positions) of the sandbox account."""
        account_id = self.resolve_account()
        res = self._sdk["trade"].account_v2.get_account_balance(account_id)
        body = _require_ok(res, "get_account_balance")
        return parse_balance(body)

    def _positions_for(self, account_id: str) -> dict[str, float]:
        """Open positions of ONE account — shape-tolerant."""
        res = self._sdk["trade"].account_v2.get_account_position(account_id)
        body = _require_ok(res, "get_account_position")
        out: dict[str, float] = {}
        for row in _rows(body):
            symbol = (
                row.get("symbol")
                or row.get("tickerSymbol")
                or row.get("ticker")
            )
            qty = (
                row.get("position")
                if row.get("position") is not None
                else row.get("quantity")
                if row.get("quantity") is not None
                else row.get("qty")
                if row.get("qty") is not None
                else row.get("holdPosition")
            )
            if symbol and qty is not None:
                try:
                    quantity = float(qty)
                except (TypeError, ValueError):
                    continue
                if quantity > 0:
                    out[str(symbol).upper()] = quantity
        return out

    def positions(self) -> dict[str, float]:
        """Open positions of the resolved account as {symbol: quantity}."""
        return self._positions_for(self.resolve_account())

    def open_orders(self) -> list[dict[str, Any]]:
        account_id = self.resolve_account()
        res = self._sdk["trade"].order_v3.get_order_open(account_id)
        body = _require_ok(res, "get_order_open")
        return _rows(body)

    # ── market data ───────────────────────────────────────
    def bars(self, symbol: str, timespan: str, count: int) -> list[dict[str, Any]]:
        res = self._sdk["data"].market_data.get_batch_history_bar(
            [symbol.upper()], "US_STOCK", timespan, count=str(count)
        )
        body = _require_ok(res, f"get_batch_history_bar({symbol})")
        return parse_bars(body)

    # ── orders ────────────────────────────────────────────
    def preview(self, orders: list[dict[str, Any]]) -> tuple[bool, Any]:
        account_id = self.resolve_account()
        res = self._sdk["trade"].order_v3.preview_order(account_id, orders)
        status = getattr(res, "status_code", None)
        body = _json_body(res)
        return status == 200 and _body_ok(body), body

    def place(self, orders: list[dict[str, Any]]) -> tuple[bool, Any]:
        account_id = self.resolve_account()
        res = self._sdk["trade"].order_v3.place_order(account_id, orders)
        status = getattr(res, "status_code", None)
        body = _json_body(res)
        return status == 200 and _body_ok(body), body

    def cancel(self, client_order_id: str) -> tuple[bool, Any]:
        account_id = self.resolve_account()
        res = self._sdk["trade"].order_v3.cancel_order(account_id, client_order_id)
        status = getattr(res, "status_code", None)
        body = _json_body(res)
        return status == 200, body
