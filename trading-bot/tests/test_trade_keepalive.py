"""Regression tests for the trading bot in-app Render keep-alive."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from tradebot import keepalive


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"trading bot is awake")
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *a):  # keep test output clean
        pass


def _server() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler)
    Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_health_url_prefers_explicit_keep_alive_url(monkeypatch) -> None:
    monkeypatch.setenv("KEEP_ALIVE_URL", "https://example.com/custom")
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://svc.onrender.com")
    assert keepalive.health_url() == "https://example.com/custom"


def test_health_url_uses_render_external_url_with_health_path(monkeypatch) -> None:
    monkeypatch.delenv("KEEP_ALIVE_URL", raising=False)
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://svc.onrender.com")
    assert keepalive.health_url() == "https://svc.onrender.com/health"


def test_health_url_appends_health_to_bare_keep_alive_url(monkeypatch) -> None:
    monkeypatch.setenv("KEEP_ALIVE_URL", "https://svc.onrender.com/")
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://other.onrender.com")
    assert keepalive.health_url() == "https://svc.onrender.com/health"


def test_health_url_disabled_when_nothing_configured(monkeypatch) -> None:
    monkeypatch.delenv("KEEP_ALIVE_URL", raising=False)
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    assert keepalive.health_url() is None


def test_health_url_explicit_off_disables_even_with_render_url(monkeypatch) -> None:
    monkeypatch.setenv("KEEP_ALIVE_URL", "off")
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://svc.onrender.com")
    assert keepalive.health_url() is None


def test_health_url_rejects_invalid_explicit_url_without_fallback(monkeypatch) -> None:
    monkeypatch.setenv("KEEP_ALIVE_URL", "not-a-url")
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://svc.onrender.com")
    assert keepalive.health_url() is None


def test_interval_is_clamped_and_defaults(monkeypatch) -> None:
    monkeypatch.delenv("KEEP_ALIVE_INTERVAL", raising=False)
    assert keepalive._interval() == keepalive.DEFAULT_INTERVAL
    monkeypatch.setenv("KEEP_ALIVE_INTERVAL", "5")  # never hammer Render
    assert keepalive._interval() == keepalive.MIN_INTERVAL
    monkeypatch.setenv("KEEP_ALIVE_INTERVAL", "garbage")
    assert keepalive._interval() == keepalive.DEFAULT_INTERVAL


def test_ping_succeeds_against_health_endpoint_and_fails_when_down() -> None:
    server = _server()
    try:
        url = f"http://127.0.0.1:{server.server_port}/health"
        assert keepalive.ping(url, timeout=3) is True
        assert keepalive.ping(url + "/missing", timeout=3) is False
    finally:
        server.shutdown()
        server.server_close()
    # Nothing listening on port 1 → connection refused → False, never a raise.
    assert keepalive.ping("http://127.0.0.1:1/health", timeout=1) is False


def test_start_is_noop_without_configuration(monkeypatch) -> None:
    monkeypatch.delenv("KEEP_ALIVE_URL", raising=False)
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    keepalive.start()  # must not raise or spawn anything
