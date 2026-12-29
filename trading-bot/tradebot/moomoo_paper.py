"""Moomoo OpenAPI simulated-trading client (US stocks/ETFs only).

This module intentionally contains no live-trading path.  Every account,
position, order, cancellation, and preflight request uses the documented
``/api/v1.0/sim-trade/`` namespace.  Quotes use Moomoo's ``MARKET.CODE``
format and are requested as US securities only.

Authentication is OAuth 2.1 Bearer authentication.  A refresh token may be
supplied for access-token renewal; tokens are never written to logs.  The
HTTP transport is injectable so contract tests never need real credentials.
"""
from __future__ import annotations

import json
import math
import threading
import time
import uuid
from datetime import datetime
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from .config import Settings
from .paper_errors import PaperTradingError
from .paper_orders import body_ok, rejection_reason
from .paper_orders import build_order as _provider_build_order

NEW_YORK = ZoneInfo("America/New_York")
SIM_TRADE_PREFIX = "/api/v1.0/sim-trade"
OPEN_ORDER_STATUSES = {1, 2, 3}  # pending new, submitted, partially filled


class MoomooPaperError(PaperTradingError):
    """A Moomoo transport, authentication, or response-contract error."""


# ktype values from Moomoo's Historical Candlesticks documentation.
_KTYPES = {
    "1M": 1,  # one minute (the bot's M60/M15-style prefix convention)
    "M1": 1,
    "5M": 6,
    "M5": 6,
    "15M": 7,
    "M15": 7,
    "30M": 8,
    "M30": 8,
    "M60": 9,
    "60M": 9,
    "D": 2,
    "1D": 2,
    "W": 3,
    "1W": 3,
    "M": 4,  # month; use M1/M60 for minute bars
    "Y": 5,
    "1Y": 5,
}


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _data(body: Any) -> Any:
    return body.get("data") if isinstance(body, dict) else body


def _bare_symbol(value: Any, prefix: str = "US") -> str:
    """Strip only Moomoo's market prefix, preserving dotted US tickers."""
    text = str(value or "").upper()
    market_prefix = f"{prefix.upper()}."
    return text[len(market_prefix):] if text.startswith(market_prefix) else text


def _remark(value: Any) -> str:
    raw = str(value or uuid.uuid4().hex)
    return raw.encode("utf-8")[:100].decode("utf-8", "ignore")


def parse_balance(body: Any) -> float:
    """Read net assets from Moomoo's simulated cash-info response."""
    data = _data(body)
    if isinstance(data, dict):
        value = _number(data.get("total_asset"))
        if value is not None:
            return value
        # Defensive fallback for older responses which omit total_asset.
        cash = _number(data.get("balance"))
        market_value = _number(data.get("mv"))
        if cash is not None and market_value is not None:
            return cash + market_value
    raise MoomooPaperError("cannot parse Moomoo cash-info response")


def parse_bars(body: Any) -> list[dict[str, Any]]:
    """Normalize Moomoo kline rows to the bot's ascending OHLCV shape."""
    data = _data(body)
    rows = data.get("kline_list") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    precision = max(0, int(_number(data.get("volume_precision")) or 0))
    scale = 10 ** precision
    bars: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or _number(row.get("time_key")) is None:
            continue
        try:
            bars.append(
                {
                    # Keep milliseconds: the executor's timestamp helper
                    # already handles both seconds and milliseconds.
                    "time": row["time_key"],
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": float(row.get("volume") or 0) / scale,
                }
            )
        except (KeyError, TypeError, ValueError):
            continue
    bars.sort(key=lambda bar: _number(bar.get("time")) or 0.0)
    return bars


def build_order(
    symbol: str,
    side: str,
    quantity: int,
    limit_price: float,
    client_order_id: str | None = None,
    order_type: str = "LIMIT",
    *,
    market_prefix: str = "US",
) -> list[dict[str, Any]]:
    """Build a normalized Moomoo order without importing the executor."""
    return _provider_build_order(
        symbol,
        side,
        quantity,
        limit_price,
        client_order_id,
        order_type,
        provider="moomoo",
        market_prefix=market_prefix,
    )


def _urllib_transport(
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    form: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30,
) -> tuple[int, Any]:
    """Small stdlib HTTP transport; no SDK or third-party HTTP dependency."""
    if params:
        url += ("&" if "?" in url else "?") + urlencode(params)
    request_headers = dict(headers or {})
    data: bytes | None = None
    if form is not None:
        data = urlencode(form).encode()
        request_headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif payload is not None:
        data = json.dumps(payload).encode()
        request_headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=request_headers, method=method.upper())
    try:
        with urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed official host
            raw = response.read().decode("utf-8", "replace")
            status = response.status
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        status = exc.code
    except (URLError, TimeoutError, OSError) as exc:
        raise MoomooPaperError(f"Moomoo HTTP request failed: {exc}") from exc
    try:
        body: Any = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        body = raw
    return status, body


class MoomooPaperClient:
    """Thin synchronous client for Moomoo paper accounts and US quotes."""

    provider = "moomoo"

    def __init__(
        self,
        settings: Settings,
        transport: Callable[..., tuple[int, Any]] | Any | None = None,
        *,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        if getattr(settings, "trade_provider", "moomoo") != "moomoo":
            raise MoomooPaperError("Moomoo client requires TRADE_PROVIDER=moomoo")
        prefix = str(getattr(settings, "moomoo_market_prefix", "US")).upper()
        market_id = int(getattr(settings, "moomoo_market_id", 100))
        if prefix != "US" or market_id != 100:
            raise MoomooPaperError(
                "Moomoo rebuild is US-stocks/ETFs only; Malaysia paper trading is not verified"
            )
        base_url = str(getattr(settings, "moomoo_base_url", "https://webapi.moomoo.com")).rstrip("/")
        if base_url != "https://webapi.moomoo.com":
            raise MoomooPaperError("refusing a non-official Moomoo API host")
        if not getattr(settings, "moomoo_access_token", "") and not getattr(
            settings, "moomoo_refresh_token", ""
        ):
            raise MoomooPaperError("Moomoo OAuth access or refresh token is required")
        self.settings = settings
        self._base_url = base_url
        self._prefix = prefix
        self._market_id = market_id
        self._access_token = str(getattr(settings, "moomoo_access_token", "") or "")
        self._access_token_expires_at: float | None = None
        self._refresh_token = str(getattr(settings, "moomoo_refresh_token", "") or "")
        self._client_id = str(getattr(settings, "moomoo_client_id", "") or "")
        self._client_secret = str(getattr(settings, "moomoo_client_secret", "") or "")
        self._now_fn = now_fn
        self._account: dict[str, Any] | None = None
        self._order_ids: dict[str, str] = {}
        self._token_lock = threading.Lock()
        if transport is None:
            self._transport = _urllib_transport
        elif callable(transport):
            self._transport = transport
        elif callable(getattr(transport, "request", None)):
            self._transport = transport.request
        else:
            raise TypeError("transport must be callable or provide request()")

    # ── HTTP and OAuth ─────────────────────────────────────
    def _refresh_access_token(self) -> None:
        if not self._refresh_token or not self._client_id:
            raise MoomooPaperError(
                "Moomoo access token expired; set MOOMOO_CLIENT_ID and "
                "MOOMOO_REFRESH_TOKEN to renew it"
            )
        with self._token_lock:
            # Another worker may have renewed the token while this one waited.
            if (
                self._access_token
                and self._access_token_expires_at is not None
                and self._now_fn() < self._access_token_expires_at
            ):
                return
            form = {
                "grant_type": "refresh_token",
                "refresh_token": self._refresh_token,
                "client_id": self._client_id,
            }
            if self._client_secret:
                form["client_secret"] = self._client_secret
            ok, body = self._request(
                "POST",
                "/oauth2/token",
                form=form,
                auth=False,
                allow_error=False,
            )
            if not ok or not isinstance(body, dict) or not body.get("access_token"):
                raise MoomooPaperError("Moomoo token refresh did not return an access token")
            self._access_token = str(body["access_token"])
            expires_in = _number(body.get("expires_in"))
            if expires_in is not None and math.isfinite(expires_in) and expires_in > 0:
                # Refresh five minutes early for normal two-hour tokens.  For
                # unusually short tokens, avoid a tight refresh loop.
                early = 300 if expires_in > 300 else 0
                self._access_token_expires_at = self._now_fn() + max(0, expires_in - early)
            else:
                self._access_token_expires_at = None
            if body.get("refresh_token"):
                self._refresh_token = str(body["refresh_token"])

    def _ensure_token(self) -> None:
        expired = (
            self._access_token_expires_at is not None
            and self._now_fn() >= self._access_token_expires_at
        )
        if self._refresh_token and (not self._access_token or expired):
            self._refresh_access_token()
        if not self._access_token:
            raise MoomooPaperError("Moomoo OAuth access token is missing")

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        form: dict[str, Any] | None = None,
        auth: bool = True,
        allow_error: bool = False,
        _retry: bool = True,
    ) -> tuple[bool, Any]:
        """Perform one request and interpret HTTP *and* Moomoo ret_code."""
        if auth:
            self._ensure_token()
        headers = {"Accept": "application/json"}
        if auth:
            headers["Authorization"] = f"Bearer {self._access_token}"
        try:
            status, body = self._transport(
                method.upper(),
                self._base_url + path,
                params=params,
                payload=payload,
                form=form,
                headers=headers,
                timeout=30,
            )
        except MoomooPaperError as exc:
            if allow_error:
                return False, {"error": str(exc)[:300]}
            raise
        except Exception as exc:  # noqa: BLE001 - normalize injected transports too
            if allow_error:
                return False, {"error": f"Moomoo request failed: {exc}"[:300]}
            raise MoomooPaperError(f"Moomoo request failed: {exc}") from exc

        # OAuth access tokens commonly expire after two hours.  Refresh once,
        # then retry the original request; never retry an order write blindly.
        # Only safe read requests are retried after a token refresh.  A POST
        # order/cancel result is unknown after a transport or auth failure;
        # inspect Today's Orders before any manual retry.
        is_read = method.upper() in {"GET", "HEAD"}
        if auth and status == 401 and self._refresh_token:
            if is_read and _retry:
                self._refresh_access_token()
                return self._request(
                    method,
                    path,
                    params=params,
                    payload=payload,
                    form=form,
                    auth=auth,
                    allow_error=allow_error,
                    _retry=False,
                )
            if not is_read:
                # Renew for a later explicit call, but never repeat this POST.
                try:
                    self._refresh_access_token()
                except MoomooPaperError:
                    if not allow_error:
                        raise
        ok = 200 <= int(status) < 300 and body_ok(body, provider="moomoo")
        if not ok and not allow_error:
            reason = rejection_reason(body) if isinstance(body, dict) else f"HTTP {status}"
            raise MoomooPaperError(f"Moomoo {method} {path} failed: {reason}")
        return ok, body

    def _api(self, method: str, path: str, **kwargs: Any) -> Any:
        _, body = self._request(method, path, **kwargs)
        return body

    # ── Simulated account selection ────────────────────────
    def _account_rows(self) -> list[dict[str, Any]]:
        body = self._api("GET", f"{SIM_TRADE_PREFIX}/accounts")
        data = _data(body)
        rows = data.get("accounts") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise MoomooPaperError("Moomoo simulated account list has an unexpected shape")
        return [row for row in rows if isinstance(row, dict)]

    def _account_record(self) -> dict[str, Any]:
        if self._account is not None:
            return self._account
        rows = self._account_rows()
        pinned = str(getattr(self.settings, "moomoo_account_id", "") or "").strip()
        if pinned:
            matches = [row for row in rows if str(row.get("account_id") or "") == pinned]
            if not matches:
                raise MoomooPaperError(
                    "MOOMOO_ACCOUNT_ID does not match a simulated account returned by Moomoo"
                )
            row = matches[0]
        else:
            # US stocks and ETFs share market_id=100.  Never substitute an HK,
            # China, or other market account for the requested US paper account.
            matches = [row for row in rows if int(row.get("market_id") or 0) == self._market_id]
            if not matches:
                raise MoomooPaperError(
                    "No Moomoo US simulated account (market_id=100) was returned; "
                    "create/authorize a US paper account first"
                )
            row = matches[0]
        account_id = str(row.get("account_id") or "").strip()
        if not account_id:
            raise MoomooPaperError("Moomoo returned a simulated account without account_id")
        if int(row.get("market_id") or 0) != self._market_id:
            raise MoomooPaperError("Selected Moomoo account market does not match US paper trading")
        self._account = {**row, "account_id": account_id, "market_id": self._market_id}
        return self._account

    def resolve_account(self) -> str:
        return str(self._account_record()["account_id"])

    def list_accounts(self) -> list[dict[str, Any]]:
        """List simulated accounts, retaining each account's own market ID."""
        output: list[dict[str, Any]] = []
        for row in self._account_rows():
            account_id = str(row.get("account_id") or "")
            if not account_id:
                continue
            market_id = int(row.get("market_id") or 0)
            item: dict[str, Any] = {
                "accountId": account_id,
                "account_id": account_id,
                "type": str(row.get("account_type") or ""),
                "account_title": str(row.get("account_title") or ""),
                "market_id": market_id,
                "equity": "",
                "equity_err": "",
                "positions": {},
                "pos_err": "",
            }
            try:
                cash = self._api("GET", f"{SIM_TRADE_PREFIX}/{account_id}/cash-info")
                item["equity"] = parse_balance(cash)
            except Exception as exc:  # noqa: BLE001 - one account must not hide the others
                item["equity_err"] = str(exc)[:300]
            try:
                item["positions"] = self._positions_for(account_id, market_id)
            except Exception as exc:  # noqa: BLE001
                item["pos_err"] = str(exc)[:300]
            output.append(item)
        return output

    # ── Funds and positions ────────────────────────────────
    def balance(self) -> float:
        account_id = self.resolve_account()
        body = self._api("GET", f"{SIM_TRADE_PREFIX}/{account_id}/cash-info")
        return parse_balance(body)

    def _positions_for(self, account_id: str, market_id: int) -> dict[str, float]:
        body = self._api(
            "GET",
            f"{SIM_TRADE_PREFIX}/{account_id}/positions",
            params={"market": market_id},
        )
        data = _data(body)
        rows = data.get("positions") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise MoomooPaperError("Moomoo position list has an unexpected shape")
        positions: dict[str, float] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = _bare_symbol(row.get("symbol"), self._prefix)
            quantity = _number(row.get("qty"))
            if symbol and quantity is not None and quantity != 0:
                positions[symbol] = positions.get(symbol, 0.0) + quantity
        return positions

    def positions(self) -> dict[str, float]:
        account = self._account_record()
        return self._positions_for(str(account["account_id"]), int(account["market_id"]))

    # ── Historical bars ────────────────────────────────────
    def bars(self, symbol: str, timespan: str, count: int) -> list[dict[str, Any]]:
        clean = str(symbol).upper().strip()
        if "." in clean:
            prefix, clean = clean.split(".", 1)
            if prefix.upper() != self._prefix:
                raise MoomooPaperError(f"only {self._prefix} quote symbols are supported")
        elif clean.isdigit():
            raise MoomooPaperError(
                "bare numeric tickers are ambiguous; use an explicit US symbol, "
                "not a Malaysian ticker"
            )
        ktype = _KTYPES.get(str(timespan).upper())
        if ktype is None:
            raise MoomooPaperError(f"unsupported Moomoo timespan {timespan!r}")
        count = max(1, int(count))
        base_params: dict[str, Any] = {
            "ktype": ktype,
            "autype": 0,
            "num": min(count, 370),
            "extended_time": 0,
        }
        now = datetime.fromtimestamp(self._now_fn(), tz=NEW_YORK)
        if ktype == 2:
            base_params["end"] = now.date().isoformat()
        else:
            base_params["end"] = now.isoformat(timespec="seconds")
        path = f"/api/v1.0/quote/{self._prefix}.{clean}/history-kline"
        params = dict(base_params)
        bars: list[dict[str, Any]] = []
        seen_cursors: set[str] = set()
        # Count-mode pages are capped at 370.  Follow Moomoo's opaque cursor
        # until the requested number is available, then retain the newest bars.
        for _ in range(20):
            body = self._api("GET", path, params=params)
            bars.extend(parse_bars(body))
            data = _data(body)
            pagination = body.get("pagination") if isinstance(body, dict) else None
            has_more = bool(pagination.get("has_more")) if isinstance(pagination, dict) else False
            if not has_more or len(bars) >= count:
                break
            page_token = str(pagination.get("next_page_token") or "") if isinstance(pagination, dict) else ""
            next_time = str(data.get("next_time") or "") if isinstance(data, dict) else ""
            cursor = page_token or next_time
            if not cursor or cursor in seen_cursors:
                raise MoomooPaperError("Moomoo history pagination returned no usable cursor")
            seen_cursors.add(cursor)
            params = dict(base_params)
            params["num"] = min(370, max(1, count - len(bars)))
            params.pop("end", None)
            if page_token:
                params["page_token"] = page_token
            else:
                params["next_time"] = next_time
        # Sort and deduplicate across pages; the executor expects ascending
        # bars and uses the final element as the latest observation.
        unique = {str(bar.get("time")): bar for bar in bars}
        ordered = sorted(unique.values(), key=lambda bar: _number(bar.get("time")) or 0.0)
        return ordered[-count:]

    # ── Watchlists (quote API, read-only) ──────────────────
    def list_watchlists(self) -> list[dict[str, Any]]:
        body = self._api(
            "GET", "/api/v1.0/quote/user-security-group", params={"group_type": "CUSTOM"}
        )
        data = _data(body)
        rows = data.get("group_list") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise MoomooPaperError("Moomoo watchlist group response has an unexpected shape")
        return [
            {"id": str(row.get("group_name") or ""), "name": str(row.get("group_name") or "")}
            for row in rows
            if isinstance(row, dict) and row.get("group_name")
        ]

    def watchlist_symbols(self, watchlist_id: str) -> list[str]:
        body = self._api(
            "GET", "/api/v1.0/quote/user-security", params={"group_name": watchlist_id}
        )
        data = _data(body)
        rows = data.get("security_list") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise MoomooPaperError("Moomoo watchlist response has an unexpected shape")
        symbols: list[str] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            code = str(row.get("code") or "")
            prefix, separator, symbol = code.partition(".")
            if not separator or prefix.upper() != self._prefix or not symbol:
                raise MoomooPaperError(
                    f"watchlist contains non-US instrument {code or '<unknown>'!r}; "
                    "use a US-stock/ETF-only watchlist"
                )
            stock_type = str(row.get("stock_type") or "").upper()
            if stock_type and stock_type not in {"STOCK", "ETF"}:
                raise MoomooPaperError(
                    f"watchlist instrument {code} is {stock_type}; "
                    "this milestone supports US stocks/ETFs only"
                )
            clean = symbol.upper()
            if clean.isdigit():
                raise MoomooPaperError(
                    f"watchlist instrument {code} has an ambiguous numeric symbol"
                )
            if clean not in symbols:
                symbols.append(clean)
        return symbols

    # ── Open orders and cancellation ───────────────────────
    def open_orders(self) -> list[dict[str, Any]]:
        account = self._account_record()
        account_id = str(account["account_id"])
        body = self._api(
            "GET",
            f"{SIM_TRADE_PREFIX}/{account_id}/orders",
            params={"market": int(account["market_id"])},
        )
        data = _data(body)
        rows = data.get("orders") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise MoomooPaperError("Moomoo order list has an unexpected shape")
        output: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict) or int(row.get("status") or 0) not in OPEN_ORDER_STATUSES:
                continue
            order_id = str(row.get("order_id") or "")
            if not order_id:
                continue
            local_id = str(row.get("text") or "") or order_id
            self._order_ids[local_id] = order_id
            self._order_ids[order_id] = order_id
            raw_side = row.get("side")
            try:
                side_code = int(raw_side)
            except (TypeError, ValueError):
                side_code = raw_side
            output.append(
                {
                    "order_id": order_id,
                    # The executor historically calls this field client_order_id.
                    # Keep the server ID available separately for cancellation.
                    "client_order_id": local_id,
                    "symbol": _bare_symbol(row.get("symbol"), self._prefix),
                    "side": {1: "BUY", 2: "SELL"}.get(side_code, str(raw_side or "")),
                    "quantity": str(row.get("qty") or ""),
                    "price": str(row.get("price") or ""),
                    "status": row.get("status"),
                }
            )
        return output

    def cancel(self, client_order_id: str) -> tuple[bool, Any]:
        account = self._account_record()
        account_id = str(account["account_id"])
        requested = str(client_order_id)
        order_id = self._order_ids.get(requested, requested)
        if order_id == requested:
            # Resolve a local remark ID after a process restart as well.
            for order in self.open_orders():
                if requested in {str(order.get("order_id")), str(order.get("client_order_id"))}:
                    order_id = str(order["order_id"])
                    break
        if not order_id or not order_id.isdigit():
            return False, {"ret_code": -3, "ret_msg": "unknown Moomoo order ID"}
        return self._request(
            "POST",
            f"{SIM_TRADE_PREFIX}/{account_id}/orders/{order_id}/cancel",
            payload={"market": int(account["market_id"])},
            allow_error=True,
        )

    # ── Preflight and simulated order placement ────────────
    @staticmethod
    def _order_type(order: dict[str, Any]) -> int:
        value = order.get("order_type")
        if value in ("LIMIT", 1, "1"):
            return 1
        if value in ("MARKET", 3, "3"):
            return 3
        raise MoomooPaperError(f"unsupported Moomoo order type {value!r}")

    def _wire_payload(self, order: dict[str, Any]) -> dict[str, Any]:
        order_type = self._order_type(order)
        side = str(order.get("side") or "").upper()
        if side not in {"BUY", "SELL"}:
            raise MoomooPaperError(f"unsupported Moomoo order side {side!r}")
        quantity = str(order.get("quantity") or order.get("qty") or "")
        quantity_number = _number(quantity)
        if quantity_number is None or not math.isfinite(quantity_number) or quantity_number < 1:
            raise MoomooPaperError("Moomoo order quantity must be a finite number >= 1")
        symbol = str(order.get("symbol") or "").upper()
        if "." in symbol:
            existing_prefix, _, instrument = symbol.partition(".")
            if existing_prefix.upper() != self._prefix or not instrument:
                raise MoomooPaperError(
                    f"Moomoo orders require {self._prefix} symbols; non-US instruments "
                    "are not substituted"
                )
            symbol = f"{self._prefix}.{instrument}"
        elif symbol.isdigit():
            raise MoomooPaperError("bare numeric tickers are ambiguous; use an explicit US symbol")
        else:
            symbol = f"{self._prefix}.{symbol}"
        payload: dict[str, Any] = {
            "market": int(self._account_record()["market_id"]),
            "symbol": symbol,
            "order_type": order_type,
            "order_side": 1 if side == "BUY" else 2,
            "qty": quantity,
            # US regular session only; do not send time_in_force (read-only).
            "order_trade_time_type": 1,
            # Correlate the server ID with the executor's local order log.
            "text": _remark(order.get("client_order_id")),
        }
        if order_type == 1:
            price = order.get("limit_price", order.get("price"))
            price_number = _number(price)
            if price_number is None or not math.isfinite(price_number) or price_number <= 0:
                raise MoomooPaperError("Moomoo LIMIT orders require a finite positive price")
            payload["price"] = str(price)
        # MARKET deliberately has no price key, not null/empty/zero.
        return payload

    def _preflight(self, order: dict[str, Any]) -> tuple[bool, Any]:
        account = self._account_record()
        payload = self._wire_payload(order)
        params: dict[str, Any] = {
            "market": int(account["market_id"]),
            "symbol": payload["symbol"],
            "order_type": payload["order_type"],
        }
        if payload["order_type"] == 1:
            params["price"] = payload["price"]
        ok, body = self._request(
            "GET",
            f"{SIM_TRADE_PREFIX}/{account['account_id']}/max-buy-sell",
            params=params,
            allow_error=True,
        )
        if not ok:
            return False, body
        data = _data(body)
        if not isinstance(data, dict):
            return False, {"ret_code": -3, "ret_msg": "invalid max-buy-sell response"}
        field = (
            "max_cash_buy_qty_round_lot"
            if payload["order_side"] == 1
            else "max_sell_qty_round_lot"
        )
        maximum = _number(data.get(field))
        requested = float(payload["qty"])
        if maximum is None or not math.isfinite(maximum) or maximum < requested:
            return False, {
                "ret_code": -5,
                "ret_msg": f"insufficient {field}: requested {requested:g}, available {maximum}",
            }
        return True, {"ret_code": 0, "ret_msg": "preflight ok", "data": data}

    def preview(self, orders: list[dict[str, Any]]) -> tuple[bool, Any]:
        """Run Moomoo's quantity preflight; this is not a full order preview.

        Moomoo's simulated API has no Webull-style preview endpoint.  The
        executor therefore gets a real max-buy/sell check before placement,
        while final business validation remains the place-order response.
        """
        if not orders:
            return False, {"ret_code": -3, "ret_msg": "no orders supplied"}
        checks: list[Any] = []
        for order in orders:
            ok, body = self._preflight(order)
            if not ok:
                return False, body
            checks.append(body)
        return True, {"ret_code": 0, "ret_msg": "preflight ok", "checks": checks}

    def place(self, orders: list[dict[str, Any]]) -> tuple[bool, Any]:
        """Place only through Moomoo's simulated order endpoint.

        Placement is not idempotent.  On a transport failure the caller must
        inspect Today's Orders before retrying; this client never auto-retries
        a write after an unknown result.
        """
        if not orders:
            return False, {"ret_code": -3, "ret_msg": "no orders supplied"}
        account = self._account_record()
        account_id = str(account["account_id"])
        last_body: Any = None
        for order in orders:
            try:
                payload = self._wire_payload(order)
            except MoomooPaperError as exc:
                return False, {"ret_code": -3, "ret_msg": str(exc)}
            ok, body = self._request(
                "POST",
                f"{SIM_TRADE_PREFIX}/{account_id}/orders",
                payload=payload,
                allow_error=True,
            )
            last_body = body
            if not ok:
                return False, body
            if not isinstance(body, dict):
                return False, {"ret_code": -5, "ret_msg": "order response is not an object"}
            data = _data(body)
            server_id = str(data.get("order_id") or "") if isinstance(data, dict) else ""
            if not server_id:
                return False, {
                    "ret_code": -5,
                    "ret_msg": "Moomoo accepted response omitted order_id; inspect Today's Orders",
                }
            local_id = str(order.get("client_order_id") or "")
            if local_id:
                self._order_ids[local_id] = server_id
            self._order_ids[server_id] = server_id
        return True, last_body


# Backwards-compatible alias for callers that use the generic client name.
MoomooClient = MoomooPaperClient
