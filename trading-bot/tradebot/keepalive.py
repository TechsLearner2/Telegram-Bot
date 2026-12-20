"""Keep the Render service awake by pinging its own public health endpoint.

Render free-tier web services spin down after ~15 minutes without inbound
HTTP traffic — the bot's outbound Telegram polling does NOT count — which
stops the executor loop and goes unnoticed for hours. A background thread
that requests the public ``/health`` URL every ``KEEP_ALIVE_INTERVAL``
seconds (default 600) passes through Render's router, counts as activity,
and prevents the spin-down while this process is alive.

This only works while the process is running — an already-sleeping service
is woken by the external pinger in ``.github/workflows/keep-alive.yml``
(belt & suspenders; same two-layer design as the ADHITHIYA service).
"""
from __future__ import annotations

import logging
import os
import threading
import time
from urllib.parse import urlparse
from urllib.request import Request, urlopen

log = logging.getLogger("tradebot.keepalive")

# Render spins down at 15 minutes (900 s) of idle; ping every 10 minutes.
DEFAULT_INTERVAL = 600
MIN_INTERVAL = 60

_OFF_VALUES = {"off", "0", "false", "no", "disabled"}


def health_url() -> str | None:
    """Resolve the URL to ping.

    Order: ``KEEP_ALIVE_URL`` (full URL, wins over everything) →
    ``RENDER_EXTERNAL_URL`` (set automatically by Render) + ``/health`` →
    ``None`` when nothing is configured. Setting ``KEEP_ALIVE_URL`` to
    ``off``/``false`` disables the keep-alive explicitly. An invalid
    explicit URL disables it with a warning instead of silently falling
    back, so misconfiguration is visible in the logs.
    """
    raw = (os.getenv("KEEP_ALIVE_URL") or "").strip()
    if raw.lower() in _OFF_VALUES:
        return None
    if not raw:
        base = (os.getenv("RENDER_EXTERNAL_URL") or "").strip()
        if not base:
            return None
        raw = base
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        log.warning(
            "keep-alive URL %r is not a valid http(s) address; keep-alive disabled",
            raw,
        )
        return None
    if not parsed.path or parsed.path == "/":
        return f"{parsed.scheme}://{parsed.netloc}/health"
    return raw.rstrip("/")


def ping(url: str, timeout: float = 30.0) -> bool:
    """GET ``url``; True on a 2xx response, False on any failure."""
    try:
        request = Request(url, headers={"User-Agent": "trading-keepalive/1.0"})
        with urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", None) or response.getcode()
        return 200 <= int(status) < 300
    except Exception as exc:  # noqa: BLE001 — a dead ping must never kill the loop
        log.warning("keep-alive ping to %s failed: %s", url, exc)
        return False


def _interval() -> int:
    try:
        value = int(os.getenv("KEEP_ALIVE_INTERVAL", "") or DEFAULT_INTERVAL)
    except ValueError:
        value = DEFAULT_INTERVAL
    return max(MIN_INTERVAL, value)


def _loop(url: str, interval: int) -> None:
    announced = False
    while True:
        time.sleep(interval)
        if ping(url):
            if not announced:
                log.info("keep-alive: ping ok (%s)", url)
                announced = True
            else:
                log.debug("keep-alive: ping ok (%s)", url)
        else:
            announced = False  # re-announce at INFO once recovery happens


def start() -> None:
    """Arm the keep-alive thread (daemon); no-op when unconfigured."""
    url = health_url()
    if not url:
        log.info(
            "keep-alive disabled: set KEEP_ALIVE_URL, or deploy on Render "
            "where RENDER_EXTERNAL_URL is provided automatically"
        )
        return
    interval = _interval()
    threading.Thread(
        target=_loop, args=(url, interval), name="keep-alive", daemon=True
    ).start()
    log.info("keep-alive armed: pinging %s every %ds", url, interval)
