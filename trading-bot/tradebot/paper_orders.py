"""Moomoo order construction and response handling.

The executor deals only with the normalized shape produced here. The Moomoo
adapter converts it to Moomoo's wire format at the HTTP boundary.
"""
from __future__ import annotations

import math
import uuid
from typing import Any


def _require_moomoo(provider: str) -> None:
    if provider != "moomoo":
        raise ValueError("only the Moomoo paper-trading provider is supported")


def build_order(
    symbol: str,
    side: str,
    quantity: int,
    limit_price: float,
    client_order_id: str | None = None,
    order_type: str = "LIMIT",
    *,
    provider: str = "moomoo",
    market_prefix: str = "US",
) -> list[dict[str, Any]]:
    """Build one Moomoo order without attaching a price to a MARKET order."""
    _require_moomoo(provider)
    if side not in ("BUY", "SELL"):
        raise ValueError(f"unsupported side {side!r}")
    if quantity < 1:
        raise ValueError("quantity must be >= 1")
    if order_type not in {"MARKET", "LIMIT"}:
        raise ValueError(f"unsupported order_type {order_type!r}")
    if order_type == "LIMIT" and (not math.isfinite(limit_price) or limit_price <= 0):
        raise ValueError("limit_price must be a finite number > 0")
    prefix = market_prefix.upper().strip()
    clean_symbol = symbol.upper().strip()
    if "." in clean_symbol:
        existing_prefix, _, instrument = clean_symbol.partition(".")
        if existing_prefix.upper() != prefix or not instrument:
            raise ValueError(
                f"Moomoo orders require {prefix} symbols; got {symbol!r} "
                "(non-US instruments are not substituted)"
            )
        clean_symbol = f"{prefix}.{instrument}"
    elif clean_symbol.isdigit():
        raise ValueError(
            "bare numeric tickers are ambiguous; use an explicit US symbol "
            "(for example US.AAPL), never a Malaysian ticker"
        )
    elif prefix:
        clean_symbol = f"{prefix}.{clean_symbol}"
    order: dict[str, Any] = {
        "client_order_id": client_order_id or uuid.uuid4().hex,
        "symbol": clean_symbol,
        "quantity": str(int(quantity)),
        "side": side,
        "order_type": order_type,
    }
    if order_type == "LIMIT":
        order["limit_price"] = f"{limit_price:.4f}"
    return [order]


def body_ok(body: Any, *, provider: str = "moomoo") -> bool:
    """Interpret Moomoo's business response, including HTTP-200 errors.

    Moomoo uses ``ret_code`` for most responses, but some payloads use ``code``
    for a security symbol. A non-numeric string ``code`` is therefore not an
    error when no Moomoo error field is present.
    """
    _require_moomoo(provider)
    if not isinstance(body, dict):
        return True
    if "ret_code" in body:
        try:
            return int(body["ret_code"]) == 0
        except (TypeError, ValueError):
            return False
    error = body.get("error")
    has_error = (
        bool(error)
        or bool(body.get("errmsg"))
        or body.get("errcode") not in (None, 0, "0", "")
    )
    if has_error:
        return False
    if "code" not in body:
        return True
    code = body["code"]
    if isinstance(code, str) and not code.strip().lstrip("-").isdigit():
        return True
    try:
        return int(code) == 0
    except (TypeError, ValueError):
        return False


def cancellation_id(order: dict[str, Any], *, provider: str = "moomoo") -> str:
    """Return Moomoo's server order ID, or an empty string if unavailable.

    A local client remark is never used as a cancellation ID: after a restart
    the adapter resolves it against Today's Orders before calling cancel.
    """
    _require_moomoo(provider)
    for key in ("order_id", "orderId"):
        value = order.get(key)
        if value:
            return str(value)
    return ""


def rejection_reason(body: Any) -> str:
    """Return a bounded, human-readable provider error without credentials."""
    if isinstance(body, dict):
        error = body.get("error")
        error_message = error.get("message") if isinstance(error, dict) else None
        value = (
            body.get("ret_msg")
            or body.get("message")
            or body.get("msg")
            or error_message
            or body.get("errmsg")
            or body.get("error")
            or body.get("ret_code")
            or body.get("code")
            or body
        )
        return str(value)[:150]
    return str(body)[:150]
